"""Split a single-file CD image (album.flac / album.wav + album.cue) into tracks.

The cue sheet becomes a TOC, so the image goes through exactly the same pipeline as a
disc: an ImageReader stands in for cdparanoia, every track is checked against
AccurateRip (the image was usually ripped offset-corrected, as EAC does), tagged from the
cue sheet or MusicBrainz, encoded to FLAC/WAV with a re-verify, and logged.

Gaps are appended to the previous track (EAC's default, and what the rest of Verity
does).  Audio before track 1's INDEX 01 is the hidden track (HTOA).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import wave
from dataclasses import dataclass, field, replace

import numpy as np

from .metadata import AlbumMeta, TrackMeta
from .ripper import BYTES_PER_SECTOR, RipCancelled, RipError, ReadStats
from .toc import TOC, Drive, Track

SAMPLES_PER_SECTOR = 588
FFMPEG_FORMATS = (".ape", ".wv", ".tta", ".m4a", ".alac", ".tak", ".aiff", ".aif", ".ogg", ".opus")


class CueError(RuntimeError):
    pass


@dataclass
class CueTrack:
    number: int
    file: str = ""
    title: str = ""
    performer: str = ""
    songwriter: str = ""
    isrc: str = ""
    pre_emphasis: bool = False
    audio: bool = True
    indexes: dict = field(default_factory=dict)     # index number -> frame (1/75 s)


@dataclass
class CueSheet:
    path: str
    title: str = ""
    performer: str = ""
    date: str = ""
    genre: str = ""
    catalog: str = ""
    comment: str = ""
    disc_number: int = 1
    disc_total: int = 1
    files: list[str] = field(default_factory=list)
    tracks: list[CueTrack] = field(default_factory=list)


def read_text(path: str) -> str:
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")    # older EAC on Western Windows


def _arg(rest: str) -> str:
    rest = rest.strip()
    if rest.startswith('"'):
        end = rest.find('"', 1)
        return rest[1:end] if end > 0 else rest[1:]
    return rest


def _frames(mmssff: str) -> int:
    m, s, f = (int(x) for x in mmssff.strip().split(":"))
    return (m * 60 + s) * 75 + f


def parse_cue(path: str) -> CueSheet:
    cue = CueSheet(path)
    cur: CueTrack | None = None
    current_file = ""
    for line in read_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        key, _, rest = line.partition(" ")
        key = key.upper()
        if key == "REM":
            sub, _, val = rest.partition(" ")
            sub, val = sub.upper(), _arg(val)
            if sub == "DATE":
                cue.date = val
            elif sub == "GENRE":
                cue.genre = val
            elif sub == "COMMENT":
                cue.comment = val
            elif sub == "DISCNUMBER" and val.isdigit():
                cue.disc_number = int(val)
            elif sub == "TOTALDISCS" and val.isdigit():
                cue.disc_total = int(val)
        elif key == "FILE":
            m = re.match(r'^\s*("([^"]*)"|(\S+))', rest)
            current_file = (m.group(2) if m.group(2) is not None else m.group(3)) if m else ""
            cue.files.append(current_file)
        elif key == "TRACK":
            parts = rest.split()
            cur = CueTrack(int(parts[0]), current_file,
                           audio=(len(parts) < 2 or parts[1].upper() == "AUDIO"))
            cue.tracks.append(cur)
        elif key == "TITLE":
            if cur:
                cur.title = _arg(rest)
            else:
                cue.title = _arg(rest)
        elif key == "PERFORMER":
            if cur:
                cur.performer = _arg(rest)
            else:
                cue.performer = _arg(rest)
        elif key == "SONGWRITER" and cur:
            cur.songwriter = _arg(rest)
        elif key == "CATALOG":
            cue.catalog = _arg(rest)
        elif key == "ISRC" and cur:
            cur.isrc = _arg(rest)
        elif key == "FLAGS" and cur:
            cur.pre_emphasis = "PRE" in rest.upper().split()
        elif key == "INDEX" and cur:
            num, _, t = rest.strip().partition(" ")
            cur.indexes[int(num)] = _frames(t)
    if not cue.tracks:
        raise CueError("The cue sheet has no tracks.")
    return cue


def find_image(cue: CueSheet) -> str:
    """The audio file the cue sheet points at.  Rippers often rename the image after
    writing the cue (album.wav → album.flac), so also try other extensions."""
    folder = os.path.dirname(os.path.abspath(cue.path))
    name = cue.files[0]
    candidates = [name, os.path.basename(name.replace("\\", "/"))]
    stems = {os.path.splitext(c)[0] for c in candidates}
    stems.add(os.path.splitext(os.path.basename(cue.path))[0])
    for c in candidates:
        p = os.path.join(folder, c)
        if os.path.isfile(p):
            return p
    for stem in stems:
        for ext in (".flac", ".wav") + FFMPEG_FORMATS:
            p = os.path.join(folder, stem + ext)
            if os.path.isfile(p):
                return p
    raise CueError(f"Can't find the audio file '{name}' next to the cue sheet.")


def cue_to_toc(cue: CueSheet, total_sectors: int) -> TOC:
    audio = [t for t in cue.tracks if t.audio]
    tracks = []
    for i, ct in enumerate(audio):
        if 1 not in ct.indexes:
            raise CueError(f"Track {ct.number} has no INDEX 01.")
        start = ct.indexes[1]
        nxt = audio[i + 1] if i + 1 < len(audio) else None
        end = (nxt.indexes.get(1) if nxt else total_sectors)
        if end is None or end <= start:
            raise CueError(f"Track {ct.number}'s position doesn't fit the cue sheet.")
        t = Track(ct.number, start, end - start, pre_emphasis=ct.pre_emphasis, isrc=ct.isrc)
        if 0 in ct.indexes and i > 0:
            t.pregap = start - ct.indexes[0]
        t.indexes = [ct.indexes[k] for k in sorted(ct.indexes) if k >= 2]
        tracks.append(t)
    if tracks[-1].start >= total_sectors:
        raise CueError("The audio file is shorter than the cue sheet says.")
    toc = TOC(tracks, total_sectors, mcn=cue.catalog if re.fullmatch(r"\d{13}", cue.catalog or "") else "")
    toc.gaps_detected = any(t.pregap for t in tracks) or any(0 in c.indexes for c in audio)
    return toc


def cue_album(cue: CueSheet, toc: TOC) -> AlbumMeta:
    by_no = {c.number: c for c in cue.tracks}
    artists = {by_no[t.number].performer for t in toc.audio_tracks if by_no[t.number].performer}
    album = AlbumMeta(
        album=cue.title, album_artist=cue.performer or (next(iter(artists)) if len(artists) == 1 else ""),
        date=cue.date, genre=cue.genre, catalog=cue.catalog if not toc.mcn else "",
        barcode=toc.mcn, comment=cue.comment, disc_number=cue.disc_number,
        disc_total=cue.disc_total, source="cue sheet",
        compilation=len(artists) > 1 and (cue.performer or "").lower() in ("", "various artists",
                                                                           "various"),
        tracks=[TrackMeta(by_no[t.number].title or f"Track {t.number:02d}",
                          by_no[t.number].performer or cue.performer, t.isrc)
                for t in toc.audio_tracks])
    return album


def find_cover(folder: str) -> tuple[bytes, str] | None:
    for name in ("cover", "folder", "front", "Cover", "Folder", "Front", "albumart"):
        for ext, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png")):
            p = os.path.join(folder, name + ext)
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    return fh.read(), mime
    return None


# ============================================================ the image reader
class ImageReader:
    """Plays the part of cdparanoia: 'reads' a track by slicing the decoded image."""

    def __init__(self, image: str, workdir: str | None = None):
        self.image = image
        self.notes: list[str] = []
        self._tmp = tempfile.mkdtemp(prefix="verity-image-", dir=workdir)
        self.wav = os.path.join(self._tmp, "image.wav")
        self._decode()
        with wave.open(self.wav, "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (2, 2, 44100):
                self.close()
                raise CueError(
                    f"{os.path.basename(image)} is {w.getframerate()} Hz, "
                    f"{w.getsampwidth() * 8}-bit, {w.getnchannels()} channel(s). Only CD audio "
                    "(44.1 kHz, 16-bit stereo) can be split into CD tracks.")
            self.samples = w.getnframes()
            offset = self._data_offset()
        self.pcm = np.memmap(self.wav, dtype="<i2", mode="r", offset=offset,
                             shape=(self.samples * 2,))
        extra = self.samples % SAMPLES_PER_SECTOR
        self.sectors = -(-self.samples // SAMPLES_PER_SECTOR)
        if extra:
            self.notes.append(f"The image ends {SAMPLES_PER_SECTOR - extra} samples short of a "
                              "whole CD sector, so it isn't an exact CD image; the last track "
                              "is padded with silence to a whole sector and won't match "
                              "AccurateRip.")

    def _decode(self):
        ext = os.path.splitext(self.image)[1].lower()
        if ext == ".wav":
            try:
                with wave.open(self.image, "rb"):
                    pass
                try:
                    os.symlink(os.path.abspath(self.image), self.wav)
                except OSError:                     # Windows only lets administrators do that
                    shutil.copyfile(self.image, self.wav)
                return
            except (wave.Error, EOFError):
                pass                                # e.g. WAVE_FORMAT_EXTENSIBLE: use ffmpeg
        if ext == ".flac" and shutil.which("flac"):
            t = subprocess.run(["flac", "-t", "--silent", self.image], capture_output=True, text=True)
            if t.returncode != 0:
                self.notes.append("Source FLAC failed its integrity test: "
                                  + (t.stderr.strip().splitlines() or ["?"])[-1])
            else:
                self.notes.append("Source FLAC integrity test (MD5) passed.")
            p = subprocess.run(["flac", "-d", "--silent", "-f", "-o", self.wav, self.image],
                               capture_output=True, text=True)
            if p.returncode == 0:
                return
        if not shutil.which("ffmpeg"):
            raise CueError(f"Can't decode {os.path.basename(self.image)}: install flac or ffmpeg.")
        p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", self.image, "-map", "0:a:0",
                            "-c:a", "pcm_s16le", "-f", "wav", self.wav],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise CueError(f"Couldn't decode {os.path.basename(self.image)}: {p.stderr.strip()[-300:]}")

    def _data_offset(self) -> int:
        with open(self.wav, "rb") as fh:
            head = fh.read(1 << 16)
        pos = 12
        while pos + 8 <= len(head):
            cid, size = head[pos:pos + 4], int.from_bytes(head[pos + 4:pos + 8], "little")
            if cid == b"data":
                return pos + 8
            pos += 8 + size + (size & 1)
        raise CueError("Couldn't find the audio data in the decoded image.")

    def describe(self) -> str:
        return f"image file ({os.path.basename(self.image)})"

    def read(self, track: Track, out_wav: str, progress, cancel: threading.Event) -> ReadStats:
        if cancel.is_set():
            raise RipCancelled()
        a = track.start * SAMPLES_PER_SECTOR * 2
        b = (track.start + track.length) * SAMPLES_PER_SECTOR * 2
        data = np.asarray(self.pcm[a:min(b, len(self.pcm))])
        if len(data) < b - a:                         # pad a short final sector
            data = np.concatenate([data, np.zeros(b - a - len(data), dtype="<i2")])
        if len(data) * 2 != track.length * BYTES_PER_SECTOR:
            raise RipError(f"track {track.number} lies outside the image")
        with wave.open(out_wav, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
            w.writeframes(data.astype("<i2").tobytes())
        progress(1.0)
        return ReadStats()

    def close(self):
        self.pcm = None
        shutil.rmtree(self._tmp, ignore_errors=True)


@dataclass
class Image:
    cue: CueSheet
    image: str
    toc: TOC
    album: AlbumMeta
    reader: ImageReader
    drive: Drive

    def close(self):
        self.reader.close()


def open_image(cue_path: str) -> Image:
    """Parse the cue, decode the image and build the TOC and cue-sheet tags."""
    cue = parse_cue(cue_path)
    if len({f for f in cue.files}) > 1:
        raise CueError("This cue sheet points at several files, so the album is already split "
                       "into tracks.")
    image = find_image(cue)
    reader = ImageReader(image)
    try:
        toc = cue_to_toc(cue, reader.sectors)
    except Exception:
        reader.close()
        raise
    notes = reader.notes[:]
    if any(not t.audio for t in cue.tracks):
        notes.append("The cue sheet lists a data track; only the audio tracks are split "
                     "(AccurateRip may not match without the data track's position).")
    toc.extra["toc_note"] = " ".join(notes)
    toc.extra["source"] = image
    album = cue_album(cue, toc)
    cover = find_cover(os.path.dirname(os.path.abspath(cue_path)))
    if cover:
        album.cover, album.cover_mime = cover
    drive = Drive(image, "Image", os.path.basename(image))
    return Image(cue, image, toc, album, reader, drive)


def split_config(cfg):
    """Reading a file twice proves nothing, so Test & Copy is turned off for images."""
    return replace(cfg, test_and_copy=False, rip_htoa=cfg.rip_htoa)
