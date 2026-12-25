"""The secure-ripping engine.

For every track:
  1. Test pass  – cdparanoia reads the track with the drive's read offset applied.
  2. Copy pass  – read again; CRC32 of both passes must match (EAC "Test & Copy").
     If they differ, keep re-reading until two passes agree or attempts run out.
  3. AccurateRip – v1 and v2 checksums are compared with the online database.
  4. Encode      – FLAC (flac --verify) and/or WAV, tags + cover art written.
  5. Re-verify   – the finished FLAC is decoded again and its CRC must equal the rip CRC.
Finally an EAC-style log, a cue sheet and an M3U playlist are written.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import numpy as np

from . import __version__, accuraterip as ar
from .config import Config
from .metadata import AlbumMeta
from .tagging import tag_flac, tag_wav
from .toc import BYTES_PER_SECTOR, TOC, Drive, Track, msf, msf_cue, paranoia_binary

WORDS_PER_SECTOR = BYTES_PER_SECTOR // 2


class RipCancelled(Exception):
    pass


class RipError(RuntimeError):
    pass


# ============================================================ cdparanoia reader
PROBLEM_EVENTS = ("scratch", "scratch repair", "skip", "dropped", "duped",
                  "transport error", "drift")
_PROGRESS = re.compile(r"^##:\s*(-?\d+)\s+\[(.*?)\]\s+@\s+(\d+)")


@dataclass
class ReadStats:
    events: Counter = field(default_factory=Counter)
    seconds: float = 0.0

    @property
    def problems(self) -> int:
        return sum(self.events[e] for e in PROBLEM_EVENTS)

    @property
    def skips(self) -> int:
        return self.events["skip"]


class ParanoiaReader:
    """Runs cdparanoia (or libcdio's cd-paranoia) for a single track."""

    def __init__(self, device: str, offset: int, cfg: Config):
        from .platform import install_hint
        from .toc import cd_device
        self.binary = paranoia_binary()
        if not self.binary:
            raise RipError(f"cdparanoia not found. Install it with: {install_hint('cdparanoia')}")
        self.device, self.offset, self.cfg = cd_device(device), offset, cfg
        self._proc: subprocess.Popen | None = None

    def describe(self) -> str:
        return os.path.basename(self.binary)

    def read(self, track: Track, out_wav: str, progress: Callable[[float], None],
             cancel: threading.Event) -> ReadStats:
        cmd = [self.binary, "-d", self.device, "-O", str(self.offset), "-e", "-w"]
        if self.cfg.never_skip_retries > 0:
            cmd.append(f"--never-skip={self.cfg.never_skip_retries}")
        if self.cfg.abort_on_skip:
            cmd.append("-X")
        if self.cfg.read_speed > 0:
            cmd += ["-S", str(self.cfg.read_speed)]
        if track.number == 0:
            # Hidden track one audio: sectors 0 .. start-of-track-1 minus one, addressed
            # from the very start of the disc ("track 0"), as whipper does.
            cmd += [f"0[{hmsf(track.start)}]-0[{hmsf(track.end)}]", out_wav]
        else:
            cmd += [f"{track.number}-{track.number}", out_wav]

        folder = None
        if os.name == "nt":
            # cd-paranoia can't open paths with letters outside Windows's old code page
            # (Japanese album names, say), so give it just the file's name
            folder, cmd[-1] = os.path.dirname(os.path.abspath(out_wav)), os.path.basename(out_wav)
        stats, t0 = ReadStats(), time.monotonic()
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                      text=True, errors="replace", bufsize=1, cwd=folder)
        last_msgs = []
        try:
            for line in self._proc.stderr:
                if cancel.is_set():
                    self._proc.kill()
                    raise RipCancelled()
                m = _PROGRESS.match(line)
                if not m:
                    if line.strip():
                        last_msgs = (last_msgs + [line.strip()])[-4:]
                    continue
                func, word = m.group(2), int(m.group(3))
                if func not in ("wrote", "finished", "read", "verify", "overlap", "backoff"):
                    stats.events[func] += 1
                if func in ("read", "wrote", "verify"):
                    sector = word / WORDS_PER_SECTOR
                    progress(min(1.0, max(0.0, (sector - track.start) / track.length)))
            rc = self._proc.wait()
        finally:
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc = None
        if cancel.is_set():
            raise RipCancelled()
        if rc != 0 or not os.path.exists(out_wav):
            raise RipError(f"cdparanoia failed on track {track.number} (exit {rc}): "
                           + " | ".join(last_msgs))
        stats.seconds = time.monotonic() - t0
        progress(1.0)
        return stats


# ============================================================ helpers
def hmsf(sectors: int) -> str:
    """cdparanoia span position: hh:mm:ss.ff (ff = sectors)."""
    s, f = divmod(sectors, 75)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{f:02d}"


def read_pcm(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (2, 2, 44100):
            raise RipError(f"{path}: unexpected WAV format")
        return w.readframes(w.getnframes())


def write_wav(path: str, pcm: bytes) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(pcm)


def crc32(pcm: bytes) -> int:
    return zlib.crc32(pcm) & 0xFFFFFFFF


def peak_percent(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    s = np.frombuffer(pcm, dtype="<i2")
    return float(np.abs(s.astype(np.int32)).max()) / 32768 * 100


_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# names Windows keeps for devices, with or without an extension
_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.I)


def safe_component(s: str) -> str:
    s = _BAD.sub("_", s).strip().rstrip(". ")
    if os.name == "nt" and _RESERVED.fullmatch(s):
        s = "_" + s
    return (s or "_")[:180]


def expand_pattern(pattern: str, album: AlbumMeta, number: int, title: str,
                   artist: str) -> str:
    multi = album.disc_total > 1
    values = {
        "albumartist": album.album_artist or artist, "artist": artist or album.album_artist,
        "album": album.album, "title": title, "year": album.year or "0000",
        "date": album.date, "genre": album.genre, "label": album.label,
        "catalog": album.catalog, "tracknumber": f"{number:02d}",
        "discnumber": str(album.disc_number), "disctotal": str(album.disc_total),
        "disc": f"{album.disc_number}-" if multi else "",
    }
    parts = []
    for comp in pattern.split("/"):
        out = re.sub(r"%(\w+)%", lambda m: safe_component(values.get(m.group(1).lower(), ""))
                     if values.get(m.group(1).lower(), "") else "", comp)
        out = re.sub(r"\s{2,}", " ", out).strip(" -") or "_"
        parts.append(out)
    return os.path.join(*parts)


# ============================================================ results
@dataclass
class TrackResult:
    track: Track
    title: str = ""
    files: list[str] = field(default_factory=list)
    crcs: list[int] = field(default_factory=list)     # one per pass
    test_crc: int | None = None
    copy_crc: int | None = None
    ar_v1: int = 0
    ar_v2: int = 0
    ar: ar.ARResult = field(default_factory=lambda: ar.ARResult("unavailable"))
    peak: float = 0.0
    stats: list[ReadStats] = field(default_factory=list)
    file_verified: bool | None = None
    status: str = "pending"          # pending | ok | suspicious | failed | cancelled
    message: str = ""

    agreed: bool = False             # two independent reads produced identical audio

    @property
    def crc_match(self) -> bool:
        return self.agreed

    @property
    def problems(self) -> int:
        return sum(s.problems for s in self.stats)


@dataclass
class DiscResult:
    toc: TOC
    album: AlbumMeta
    drive: Drive
    offset: int
    tracks: list[TrackResult] = field(default_factory=list)
    album_dir: str = ""
    log_path: str = ""
    started: datetime = field(default_factory=datetime.now)
    finished: datetime | None = None
    ar_available: bool = False
    ar_in_db: bool = False
    cancelled: bool = False

    @property
    def all_ok(self) -> bool:
        counted = [t for t in self.tracks if t.track.number != 0]   # hidden track is a bonus
        return bool(counted) and all(t.status == "ok" for t in counted)


# ============================================================ engine
Event = Callable[..., None]


class Ripper:
    def __init__(self, cfg: Config, toc: TOC, album: AlbumMeta, drive: Drive, offset: int,
                 selected: list[int] | None = None, on_event: Event | None = None,
                 reader=None):
        self.cfg, self.toc, self.album, self.drive, self.offset = cfg, toc, album, drive, offset
        self.selected = selected or ([0] if toc.has_htoa and cfg.rip_htoa else []) + \
            [t.number for t in toc.audio_tracks]
        self.emit = on_event or (lambda *a, **k: None)
        self.reader = reader or ParanoiaReader(drive.device, offset, cfg)
        self.cancel_event = threading.Event()
        self.flac = shutil.which("flac")
        if cfg.output_format in ("flac", "both") and not self.flac:
            from .platform import install_hint
            raise RipError(f"The 'flac' encoder is not installed ({install_hint('flac')})")

    def cancel(self):
        self.cancel_event.set()

    # ---------------------------------------------------------------------------
    def run(self) -> DiscResult:
        res = DiscResult(self.toc, self.album, self.drive, self.offset)
        audio = self.toc.audio_tracks
        n_total = len(audio)

        # AccurateRip lookup up-front
        ar_resp = None
        if self.cfg.accuraterip:
            self.emit("message", text="Querying AccurateRip…")
            try:
                ar_resp = ar.fetch(self.toc)
                res.ar_available = True
                res.ar_in_db = ar_resp is not None and bool(ar_resp.pressings)
                if res.ar_in_db:
                    self.emit("message", text=f"AccurateRip: disc found "
                                              f"({len(ar_resp.pressings)} pressing(s))")
                else:
                    self.emit("message", text="AccurateRip: disc not in database")
            except ar.ARLookupError as exc:
                self.emit("message", text=f"AccurateRip: {exc}")

        compilation = self.album.compilation
        pattern = self.cfg.naming_various if compilation else self.cfg.naming
        root = os.path.expanduser(self.cfg.output_dir)
        first_rel = expand_pattern(pattern, self.album, 1, "x", "x")
        res.album_dir = os.path.join(root, os.path.dirname(first_rel))
        os.makedirs(res.album_dir, exist_ok=True)
        tmpdir = tempfile.mkdtemp(prefix=".verity-", dir=res.album_dir)

        try:
            if self.toc.has_htoa and 0 in self.selected:
                self._rip_htoa(res, n_total, tmpdir, pattern, root)
            for idx, track in enumerate(audio):
                if res.cancelled:
                    break
                if track.number not in self.selected:
                    continue
                meta = self.album.tracks[idx]
                tr = TrackResult(track, meta.title)
                res.tracks.append(tr)
                self.emit("track_start", number=track.number)
                try:
                    self._rip_track(tr, idx, n_total, ar_resp, res.ar_available, tmpdir,
                                    pattern, root)
                except RipCancelled:
                    tr.status, tr.message = "cancelled", "Cancelled"
                    res.cancelled = True
                    self.emit("track_done", result=tr)
                    break
                except Exception as exc:
                    tr.status, tr.message = "failed", str(exc)
                self.emit("track_done", result=tr)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        res.finished = datetime.now()
        if res.tracks and not res.cancelled:
            self._write_extras(res)
        return res

    def _rip_htoa(self, res, n_total, tmpdir, pattern, root):
        track = Track(0, 0, self.toc.htoa_length)
        tr = TrackResult(track, self.album.htoa.title)
        res.tracks.append(tr)
        self.emit("track_start", number=0)
        self.emit("message", text=f"Hidden track before track 1: {msf(track.length)} — reading…")
        try:
            self._rip_track(tr, -1, n_total, None, False, tmpdir, pattern, root)
        except RipCancelled:
            tr.status, tr.message = "cancelled", "Cancelled"
            res.cancelled = True
        except Exception as exc:
            tr.status = "skipped"
            tr.message = f"Drive could not read the hidden track ({exc})"
        self.emit("track_done", result=tr)

    # ---------------------------------------------------------------------------
    def _rip_track(self, tr: TrackResult, idx: int, n_total: int, ar_resp, ar_avail: bool,
                   tmpdir: str, pattern: str, root: str):
        track = tr.track
        hidden = idx < 0
        is_first, is_last = idx == 0, idx == n_total - 1
        expected_bytes = track.length * BYTES_PER_SECTOR
        passes: dict[int, str] = {}       # crc -> wav path
        max_passes = max(1, self.cfg.max_attempts) if self.cfg.test_and_copy else 1
        good_pcm = None

        for attempt in range(1, max_passes + 1):
            label = ("Test" if attempt == 1 else "Copy" if attempt == 2 else f"Re-read {attempt - 2}") \
                if self.cfg.test_and_copy else "Copy"
            wav = os.path.join(tmpdir, f"t{track.number:02d}_p{attempt}.wav")
            stats = self.reader.read(
                track, wav,
                lambda f, a=attempt, lb=label: self.emit("progress", number=track.number,
                                                         phase=lb, fraction=f),
                self.cancel_event)
            tr.stats.append(stats)
            pcm = read_pcm(wav)
            if len(pcm) != expected_bytes:
                raise RipError(f"track {track.number}: read {len(pcm)} bytes, "
                               f"expected {expected_bytes}")
            c = crc32(pcm)
            tr.crcs.append(c)
            self.emit("message", text=f"Track {track.number:02d} {label.lower()} CRC {c:08X}"
                                      + (f"  ({stats.problems} correction events)"
                                         if stats.problems else ""))

            if attempt == 1:
                tr.ar_v1, tr.ar_v2 = ar.checksums(pcm, is_first, is_last)
                tr.ar = self._ar_verify(ar_resp, idx, tr.ar_v1, tr.ar_v2, ar_avail)
                tr.peak = peak_percent(pcm)
                if (self.cfg.test_and_copy and self.cfg.skip_copy_if_accurate
                        and tr.ar.status == "accurate"):
                    tr.test_crc = tr.copy_crc = c
                    tr.agreed = True
                    good_pcm = pcm
                    tr.message = "Copy pass skipped: AccurateRip match"
                    break

            if c in passes:               # two independent reads agree
                tr.test_crc, tr.copy_crc = tr.crcs[0], c
                tr.agreed = True
                good_pcm = pcm
                if tr.crcs[0] != c:       # first pass was the odd one out
                    tr.ar_v1, tr.ar_v2 = ar.checksums(pcm, is_first, is_last)
                    tr.ar = self._ar_verify(ar_resp, idx, tr.ar_v1, tr.ar_v2, ar_avail)
                    tr.peak = peak_percent(pcm)
                break
            passes[c] = wav
            if not self.cfg.test_and_copy:
                tr.test_crc, tr.copy_crc = None, c
                good_pcm = pcm
                break
        else:
            # no two passes agreed; keep the last read but flag it
            tr.test_crc, tr.copy_crc = tr.crcs[0], tr.crcs[-1]
            good_pcm = pcm
            if tr.ar.status == "accurate":    # first pass matched AccurateRip: keep it
                good_pcm = read_pcm(passes[tr.crcs[0]])
                tr.copy_crc = tr.crcs[0]
            else:
                tr.ar_v1, tr.ar_v2 = ar.checksums(pcm, is_first, is_last)
                tr.ar = self._ar_verify(ar_resp, idx, tr.ar_v1, tr.ar_v2, ar_avail)

        # ---- hidden track that is only digital silence: nothing to keep
        if hidden and tr.peak == 0.0 and peak_percent(good_pcm) == 0.0:
            tr.status, tr.message = "skipped", "Hidden track is digital silence — not saved"
            return

        # ---- output files
        meta = self.album.htoa if hidden else self.album.tracks[idx]
        rel = expand_pattern(pattern, self.album, track.number, meta.title,
                             meta.artist or self.album.album_artist)
        base = os.path.join(root, rel)
        os.makedirs(os.path.dirname(base), exist_ok=True)
        extra = {"ACCURATERIPRESULT": tr.ar.describe(),
                 "ACCURATERIPCRC": f"{tr.ar_v2:08X}" if tr.ar.version != 1 else f"{tr.ar_v1:08X}",
                 "RIPCRC32": f"{tr.copy_crc:08X}"}
        clean_wav = os.path.join(tmpdir, f"t{track.number:02d}_final.wav")
        write_wav(clean_wav, good_pcm)

        if self.cfg.output_format in ("wav", "both"):
            out = base + ".wav"
            shutil.copyfile(clean_wav, out)
            tag_wav(out, self.album, meta, track.number, n_total, extra, self.cfg.embed_cover)
            tr.files.append(out)
        if self.cfg.output_format in ("flac", "both"):
            out = base + ".flac"
            self.emit("progress", number=track.number, phase="Encoding", fraction=0.0)
            p = subprocess.run([self.flac, f"-{self.cfg.flac_level}", "--verify", "--silent",
                                "--force", "-o", out, clean_wav], capture_output=True, text=True)
            if p.returncode != 0:
                raise RipError(f"FLAC encoding failed: {p.stderr.strip()[-300:]}")
            tag_flac(out, self.album, meta, track.number, n_total, extra, self.cfg.embed_cover)
            tr.file_verified = self._verify_flac(out, tr.copy_crc)
            tr.files.append(out)
        for p_ in os.listdir(tmpdir):
            if p_.startswith(f"t{track.number:02d}_"):
                os.remove(os.path.join(tmpdir, p_))

        # ---- verdict
        reasons = []
        if self.cfg.test_and_copy and not tr.crc_match:
            reasons.append("test and copy CRCs differ")
        elif len(tr.crcs) > 2:
            reasons.append(f"needed {len(tr.crcs)} reads before two matched")
        if any(s.skips for s in tr.stats):
            reasons.append("cdparanoia skipped unreadable data")
        if tr.ar.status == "mismatch":
            reasons.append("AccurateRip mismatch")
        if tr.file_verified is False:
            reasons.append("FLAC file did not decode to the ripped audio")
        if tr.file_verified is False:
            tr.status = "failed"
        elif tr.ar.status == "accurate":
            tr.status = "ok"                 # independent proof the audio is correct
        elif (self.cfg.test_and_copy and not tr.crc_match) or any(s.skips for s in tr.stats):
            tr.status = "suspicious"
        else:
            tr.status = "ok"                 # consistent reads; AR shown separately
        tr.message = "; ".join(reasons) if reasons else (tr.message or "Copy OK")

    @staticmethod
    def _ar_verify(ar_resp, idx, v1, v2, avail):
        if idx < 0:
            return ar.ARResult("hidden")
        return ar.verify_track(ar_resp, idx, v1, v2, avail)

    def _verify_flac(self, path: str, expected_crc: int) -> bool:
        p = subprocess.run([self.flac, "-d", "-c", "--silent", "--force-raw-format",
                            "--endian=little", "--sign=signed", path], capture_output=True)
        return p.returncode == 0 and crc32(p.stdout) == expected_crc

    # ---------------------------------------------------------------------------
    def _write_extras(self, res: DiscResult):
        a = self.album
        stem = safe_component(f"{a.album_artist} - {a.album}" if a.album_artist else a.album)
        if self.cfg.save_cover_file and a.cover:
            ext = ".png" if "png" in a.cover_mime else ".jpg"
            with open(os.path.join(res.album_dir, "cover" + ext), "wb") as fh:
                fh.write(a.cover)
        if self.cfg.write_m3u:
            with open(os.path.join(res.album_dir, stem + ".m3u"), "w", encoding="utf-8") as fh:
                fh.write("#EXTM3U\n")
                for t in res.tracks:
                    if t.files:
                        meta = meta_for(a, res.toc, t.track.number)
                        fh.write(f"#EXTINF:{int(t.track.seconds)},{meta.artist} - {meta.title}\n")
                        fh.write(os.path.relpath(t.files[0], res.album_dir).replace(os.sep, "/") + "\n")
        if self.cfg.write_cue:
            with open(os.path.join(res.album_dir, stem + ".cue"), "w", encoding="utf-8") as fh:
                fh.write(make_cue(res))
        if self.cfg.write_log:
            res.log_path = os.path.join(res.album_dir, stem + ".log")
            with open(res.log_path, "w", encoding="utf-8") as fh:
                fh.write(make_log(res, self.cfg, self.reader.describe()))


# ============================================================ reports
def _q(s: str) -> str:
    return s.replace('"', "'")


def meta_for(album: AlbumMeta, toc: TOC, number: int):
    if number == 0:
        return album.htoa
    return album.tracks[[t.number for t in toc.audio_tracks].index(number)]


def make_cue(res: DiscResult) -> str:
    """Cue sheet for one-file-per-track rips with gaps appended (EAC's default
    "non-compliant" layout): each pre-gap lives at the end of the previous file and is
    marked there with INDEX 00, hidden audio before track 1 is its own file."""
    a, toc = res.album, res.toc
    files = {t.track.number: os.path.relpath(t.files[0], res.album_dir).replace(os.sep, "/")
             for t in res.tracks if t.files}
    lines = []
    out = lines.append
    if a.genre:
        out(f'REM GENRE "{_q(a.genre)}"')
    if a.date:
        out(f"REM DATE {a.year}")
    out(f"REM DISCID {toc.freedb_id():08X}")
    out(f'REM COMMENT "Verity {__version__}"')
    if toc.mcn:
        out(f"CATALOG {toc.mcn}")
    out(f'PERFORMER "{_q(a.album_artist)}"')
    out(f'TITLE "{_q(a.album)}"')

    def header(t: Track):
        meta = meta_for(a, toc, t.number)
        out(f"  TRACK {t.number:02d} AUDIO")
        out(f'    TITLE "{_q(meta.title)}"')
        out(f'    PERFORMER "{_q(meta.artist or a.album_artist)}"')
        isrc = meta.isrc or t.isrc
        if isrc:
            out(f"    ISRC {isrc}")
        if t.pre_emphasis:
            out("    FLAGS PRE")

    audio = toc.audio_tracks
    current = None                       # number of the file most recently opened
    for i, t in enumerate(audio):
        if t.number not in files:
            current = None
            continue
        if i == 0:
            if 0 in files:               # hidden track saved: it *is* track 1's index 00
                out(f'FILE "{_q(files[0])}" WAVE')
                header(t)
                out("    INDEX 00 00:00:00")
                out(f'FILE "{_q(files[t.number])}" WAVE')
            else:
                out(f'FILE "{_q(files[t.number])}" WAVE')
                header(t)
                if t.pregap:             # silent / unread pre-gap: let players recreate it
                    out(f"    PREGAP {msf_cue(t.pregap)}")
        else:
            prev = audio[i - 1]
            if t.pregap and current == prev.number:
                header(t)
                out(f"    INDEX 00 {msf_cue(t.start - t.pregap - prev.start)}")
                out(f'FILE "{_q(files[t.number])}" WAVE')
            else:
                out(f'FILE "{_q(files[t.number])}" WAVE')
                header(t)
        out("    INDEX 01 00:00:00")
        for n, lba in enumerate(t.indexes, start=2):
            out(f"    INDEX {n:02d} {msf_cue(lba - t.start)}")
        current = t.number
    return "\n".join(lines) + "\n"


def make_log(res: DiscResult, cfg: Config, reader_name: str) -> str:
    a, toc = res.album, res.toc
    L = []
    w = L.append
    w(f"Verity {__version__} secure CD extraction log")
    w(f"Extraction started {res.started:%Y-%m-%d %H:%M:%S}")
    w("")
    w(f"{a.album_artist} / {a.album}")
    w("")
    if toc.extra.get("source"):                        # split from a cue sheet image
        w(f"Source image: {toc.extra['source']}")
        w("Read engine : cue sheet split (the image's own offset correction is kept)")
    else:
        w(f"Used drive  : {res.drive.vendor} {res.drive.model} {res.drive.revision}".rstrip()
          + f"   ({res.drive.device})")
        w(f"Read engine : {reader_name} (full paranoia, never-skip retries "
          f"{cfg.never_skip_retries or 'default'})")
        w(f"Read offset correction           : {res.offset:+d}")
        w(f"Test & copy                      : {'Yes' if cfg.test_and_copy else 'No'}"
          f" (max {cfg.max_attempts} passes)")
    w(f"Output format                    : {cfg.output_format.upper()}"
      + (f" (level {cfg.flac_level}, verified)" if cfg.output_format != "wav" else ""))
    w(f"Metadata source                  : {a.source}"
      + (f" ({a.mb_release_id})" if a.mb_release_id else ""))
    w("")
    w("TOC of the extracted CD" if not toc.extra.get("source") else "TOC from the cue sheet")
    w("")
    w("     Track |   Start  |  Length  | Start sector | End sector ")
    w("    ---------------------------------------------------------")
    for t in toc.tracks:
        kind = "" if t.audio else "  (data)"
        w(f"      {t.number:3d}  | {msf(t.start, True):>8} | {msf(t.length, True):>8} |"
          f"    {t.start:7d}   |  {t.end:7d}{kind}")
    w("")
    w(f"MusicBrainz disc ID : {toc.musicbrainz_id()}")
    w(f"freedb disc ID      : {toc.freedb_id():08x}")
    w(f"AccurateRip ID      : {'-'.join(f'{x:08x}' for x in toc.accuraterip_ids())}")
    if toc.mcn:
        w(f"Media catalog number: {toc.mcn}")
    if toc.extra.get("source"):
        w("Gaps                : from the cue sheet, appended to the previous track")
    else:
        w("Gap detection       : " + ("done (cdrdao sub-channel scan), gaps appended to previous track"
                                       if toc.gaps_detected else "not done"))
    if toc.has_htoa:
        h = next((t for t in res.tracks if t.track.number == 0), None)
        state = ("extracted" if h and h.files else h.message if h else "not extracted")
        w(f"Hidden track (HTOA) : {msf(toc.htoa_length)} before track 1 — {state}")
    if toc.extra.get("toc_note"):
        w(f"NOTE: {toc.extra['toc_note']}")
    w("")
    if not res.ar_available:
        w("AccurateRip: not checked (offline or disabled)")
    elif not res.ar_in_db:
        w("AccurateRip: disc not present in database")
    w("")
    for t in res.tracks:
        meta = meta_for(a, toc, t.track.number)
        w("Hidden track one audio (before track 1)" if t.track.number == 0
          else f"Track {t.track.number:2d}")
        w("")
        for f in t.files:
            w(f"     Filename {f}")
        w("")
        if t.track.pre_emphasis:
            w("     Pre-emphasis flag set (audio kept as on disc)")
        w(f"     Title             {meta.artist} - {meta.title}")
        if toc.gaps_detected and t.track.number != 0:
            w(f"     Pre-gap length    {msf(t.track.pregap)}"
              + (f"   ({len(t.track.indexes)} extra index mark(s))" if t.track.indexes else ""))
        w(f"     Peak level        {t.peak:.1f} %")
        w(f"     Passes            {len(t.crcs)}")
        events = sum((s.events for s in t.stats), Counter())
        if events:
            w("     Paranoia events   " + ", ".join(f"{k} {v}" for k, v in sorted(events.items())))
        if t.test_crc is not None and cfg.test_and_copy:
            w(f"     Test CRC          {t.test_crc:08X}")
        if t.copy_crc is not None:
            w(f"     Copy CRC          {t.copy_crc:08X}")
        if len(t.crcs) > 2:
            w(f"     All pass CRCs     {' '.join(f'{c:08X}' for c in t.crcs)}")
        if t.ar.status in ("accurate", "mismatch"):
            w(f"     AccurateRip v1    {t.ar_v1:08X}   v2 {t.ar_v2:08X}")
        w(f"     {t.ar.describe()}")
        if t.file_verified is not None:
            w(f"     FLAC re-verify    {'OK' if t.file_verified else 'FAILED'}")
        w(f"     {t.message}" if t.status != "ok" else "     Copy OK")
        w("")
    w("")
    main = [t for t in res.tracks if t.track.number != 0]
    ok = [t for t in main if t.status == "ok"]
    acc = [t for t in main if t.ar.status == "accurate"]
    if res.ar_in_db:
        w(f"{len(acc)} of {len(main)} tracks accurately ripped (AccurateRip)")
    if len(ok) == len(main):
        w("No errors occurred")
    else:
        w(f"There were errors: {len(main) - len(ok)} track(s) suspicious or failed")
        for t in main:
            if t.status != "ok":
                w(f"     Track {t.track.number:2d}: {t.message}")
    w("")
    w("End of status report")
    w("")
    w(f"Extraction finished {res.finished or datetime.now():%Y-%m-%d %H:%M:%S}")
    return "\n".join(L) + "\n"
