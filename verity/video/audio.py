"""Audio-only rips of DVDs and Blu-rays: concert discs, Blu-ray Pure Audio, music DVDs.

The chosen title is ripped losslessly to a temporary MKV (with MakeMKV or FFmpeg, as for
video), then one of its audio tracks is split at the chapter marks into FLAC files.

  • Lossless sources (LPCM, Dolby TrueHD / MLP, DTS-HD Master Audio) are decoded bit
    for bit, keeping their sample rate, bit depth and channels (e.g. 24-bit/96 kHz 5.1).
  • Lossy sources (Dolby Digital, DTS core, AAC) can be saved too, but FLAC can only hold
    the decoded result; Verity says so in the log.

Every FLAC is checked: its decoded audio must have the same MD5 as that stretch of the
disc's audio track, and its own internal MD5 must pass `flac -t`.

Lossy tracks can instead be kept in their original format (output "original", or "auto",
the default, which does this only for lossy tracks): the Dolby Digital / DTS / AAC data is
copied untouched into one Matroska audio file (.mka) per chapter.  Compressed audio can
only be cut between its frames (about 1/30 s), so chapter boundaries move by at most a
frame, and Verity checks that the files joined together hold exactly the disc's data.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime

from .. import __version__
from ..config import Config
from ..metadata import AlbumMeta, TrackMeta
from ..ripper import expand_pattern, safe_component
from ..tagging import tag_flac
from .disc import VideoDisc, VideoTitle
from .makemkv import Cancelled

LOSSLESS = {"truehd", "mlp", "pcm_bluray", "pcm_dvd", "pcm_s16le", "pcm_s24le", "pcm_s16be",
            "pcm_s24be", "pcm_s32le", "flac", "alac"}
NICE = {"truehd": "Dolby TrueHD", "mlp": "MLP", "pcm_bluray": "LPCM", "pcm_dvd": "LPCM",
        "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "dts": "DTS", "aac": "AAC",
        "mp2": "MPEG audio", "flac": "FLAC"}


class AudioError(RuntimeError):
    pass


@dataclass
class AudioStream:
    index: int                  # position among the file's audio streams (0:a:N)
    codec: str
    profile: str = ""
    channels: int = 2
    layout: str = ""
    sample_rate: int = 48000
    bits: int = 16
    language: str = ""
    title: str = ""

    @property
    def lossless(self) -> bool:
        return self.codec in LOSSLESS or (self.codec == "dts" and "MA" in self.profile)

    def describe(self) -> str:
        name = NICE.get(self.codec, self.codec)
        if self.codec == "dts" and self.profile:
            name = {"DTS-HD MA": "DTS-HD Master Audio", "DTS-HD HRA": "DTS-HD High Res"} \
                .get(self.profile, f"DTS ({self.profile})")
        ch = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(self.channels, f"{self.channels} ch")
        rate = f"{self.sample_rate / 1000:g} kHz"
        s = f"{name} {ch}, " + (f"{self.bits}-bit/{rate}" if self.lossless else rate)
        if self.language and self.language != "und":
            s += f", {self.language}"
        if self.title:
            s += f", “{self.title}”"
        return s + ("" if self.lossless else " (lossy)")


@dataclass
class Chapter:
    start: float
    end: float
    title: str = ""


def probe_audio(path: str) -> tuple[list[AudioStream], list[Chapter], float]:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_chapters",
                        "-show_format", "-of", "json", path], capture_output=True, text=True,
                       timeout=300)
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise AudioError(f"ffprobe couldn't read {os.path.basename(path)}")
    streams = []
    for s in data.get("streams") or []:
        if s.get("codec_type") != "audio":
            continue
        bits = int(s.get("bits_per_raw_sample") or 0) or \
            {"s16": 16, "s16p": 16}.get(s.get("sample_fmt", ""), 24)
        tags = s.get("tags") or {}
        streams.append(AudioStream(
            len(streams), s.get("codec_name", ""), s.get("profile") or "",
            int(s.get("channels") or 2), s.get("channel_layout") or "",
            int(s.get("sample_rate") or 48000), bits,
            tags.get("language", ""), tags.get("title", "")))
    duration = float((data.get("format") or {}).get("duration") or 0)
    chapters = []
    for c in data.get("chapters") or []:
        chapters.append(Chapter(float(c["start_time"]), float(c["end_time"]),
                                (c.get("tags") or {}).get("title", "")))
    chapters = [c for c in chapters if c.end - c.start > 0.5]
    if not chapters and duration:
        chapters = [Chapter(0.0, duration)]
    return streams, chapters, duration


def pick_stream(streams: list[AudioStream], preference: str = "best") -> AudioStream:
    """best: lossless first, then most channels, highest rate/bits.
    stereo / surround: as best, but prefer 2-channel / multichannel tracks."""
    if not streams:
        raise AudioError("This title has no audio track.")

    def score(s: AudioStream):
        want = 0
        if preference == "stereo":
            want = 1 if s.channels <= 2 else 0
        elif preference == "surround":
            want = 1 if s.channels > 2 else 0
        return (s.lossless, want, s.channels if preference != "stereo" else 0,
                s.sample_rate, s.bits, -s.index)
    return max(streams, key=score)


# ============================================================ MusicBrainz track names
MB_FORMATS = ("Blu-ray", "DVD-Video", "DVD-Audio", "DVD", "Blu-ray-R", "HD-DVD")


def mb_search(album: str, artist: str = "", fetch=None) -> list[AlbumMeta]:
    """Releases on MusicBrainz issued on DVD or Blu-ray, with their track lists."""
    from ..metadata import MB_ROOT, _get
    fetch = fetch or (lambda url: json.loads(_get(url).decode("utf-8")))
    q = f'release:"{album}"' + (f' AND artist:"{artist}"' if artist else "")
    q += " AND (" + " OR ".join(f'format:"{f}"' for f in MB_FORMATS) + ")"
    found = fetch(f"{MB_ROOT}/release/?query={urllib.parse.quote(q)}&limit=8&fmt=json")
    out = []
    for rel in (found.get("releases") or [])[:5]:
        full = fetch(f"{MB_ROOT}/release/{rel['id']}?inc=recordings+artist-credits+labels&fmt=json")
        for medium in full.get("media") or []:
            tracks = medium.get("tracks") or []
            if not tracks:
                continue
            credit = "".join(c.get("name", "") + c.get("joinphrase", "")
                             for c in full.get("artist-credit") or [])
            meta = AlbumMeta(
                album=full.get("title", ""), album_artist=credit,
                date=full.get("date", ""), source=f"MusicBrainz ({medium.get('format') or '?'})",
                mb_release_id=full.get("id", ""), country=full.get("country", ""),
                tracks=[TrackMeta(t.get("title", ""), "".join(
                    c.get("name", "") + c.get("joinphrase", "")
                    for c in (t.get("artist-credit") or [])) or credit) for t in tracks])
            labels = full.get("label-info") or []
            if labels:
                meta.label = ((labels[0].get("label") or {}).get("name") or "")
                meta.catalog = labels[0].get("catalog-number") or ""
            out.append(meta)
    return out


# ============================================================ extraction
def _pcm_args(st: AudioStream) -> tuple[list[str], str]:
    """Sample format for FLAC and the matching raw PCM codec for MD5 comparison."""
    if st.bits <= 16:
        return ["-sample_fmt", "s16"], "pcm_s16le"
    return ["-sample_fmt", "s32", "-bits_per_raw_sample", str(min(st.bits, 24))], "pcm_s32le"


def _ffmpeg_md5(args: list[str]) -> str:
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin"] + args + ["-f", "md5", "-"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise AudioError(r.stderr.strip()[-300:] or "ffmpeg failed")
    return r.stdout.strip().split("=")[-1]


OUTPUT_MODES = ("auto", "flac", "original", "wav")
CONTAINER_NOTE = "Matroska audio (.mka), the original data untouched"


def wants_original(mode: str, st: AudioStream) -> bool:
    return mode == "original" or (mode == "auto" and not st.lossless)


def _packets_md5(args: list[str]) -> str:
    """MD5 of the compressed audio packets themselves (no decoding)."""
    return _ffmpeg_md5(args + ["-c:a", "copy"])


@dataclass
class AudioTrackResult:
    number: int
    title: str
    path: str = ""
    seconds: float = 0.0
    md5: str = ""
    status: str = "pending"             # ok | suspicious | failed | cancelled
    message: str = ""


@dataclass
class AudioRipResult:
    tracks: list[AudioTrackResult] = field(default_factory=list)
    album_dir: str = ""
    log_path: str = ""
    stream: AudioStream | None = None
    original_format: bool = False
    wav: bool = False
    joined_check: str = ""              # result of the "segments add up to the disc" check
    rip_problems: list[str] = field(default_factory=list)
    cancelled: bool = False

    @property
    def all_ok(self) -> bool:
        return bool(self.tracks) and not self.rip_problems and \
            all(t.status == "ok" for t in self.tracks)


class AudioRipper:
    """Rip one title and save its audio, chapter by chapter, as tagged and verified FLAC."""

    def __init__(self, cfg: Config, disc: VideoDisc, backend, title: VideoTitle,
                 album: AlbumMeta, preference: str = "best", stream_index: int | None = None,
                 skip: set[int] | None = None, source_mkv: str = "",
                 on_event=lambda kind, **kw: None, output: str = "auto"):
        self.cfg, self.disc, self.backend, self.title = cfg, disc, backend, title
        self.output = output if output in OUTPUT_MODES else "auto"
        self.album, self.preference, self.stream_index = album, preference, stream_index
        self.skip = skip or set()
        self.source_mkv = source_mkv          # tests / already-ripped titles
        self.emit = on_event
        self._cancel = threading.Event()
        if not shutil.which("ffmpeg"):
            raise AudioError("FFmpeg is needed to decode the disc's audio.")

    def cancel(self):
        self._cancel.set()
        try:
            self.backend.cancel()
        except Exception:
            pass

    def run(self) -> AudioRipResult:
        res = AudioRipResult()
        root = os.path.expanduser(self.cfg.output_dir)
        work = os.path.join(root, f".verity-tmp-{os.getpid()}")
        started = datetime.now()
        try:
            mkv = self.source_mkv
            if not mkv:
                self.emit("message", text=f"Ripping title {self.title.index} with {self.backend.name}…")
                rep = self.backend.rip(self.disc, self.title, work,
                                       lambda f: self.emit("progress", phase="ripping", fraction=f),
                                       self._cancel)
                res.rip_problems += rep.errors[:10]
                if rep.hash_failures:
                    res.rip_problems.append(f"{rep.hash_failures} AACS hash check failure(s)")
                if not rep.path:
                    raise AudioError("The title couldn't be ripped: " + "; ".join(rep.errors[:3]))
                mkv = rep.path
            streams, chapters, _dur = probe_audio(mkv)
            if self.stream_index is not None:
                if not 0 <= self.stream_index < len(streams):
                    raise AudioError(f"There's no audio track {self.stream_index}.")
                st = streams[self.stream_index]
            else:
                st = pick_stream(streams, self.preference)
            res.stream = st
            self.emit("message", text=f"Audio: {st.describe()}, {len(chapters)} chapter(s)")
            if wants_original(self.output, st):
                res.original_format = True
                self.emit("message", text="Keeping the audio in its original format (.mka)")
                self._extract_original(res, mkv, st, chapters, root, work)
            else:
                self._extract(res, mkv, st, chapters, root, wav=self.output == "wav")
        except Cancelled:
            res.cancelled = True
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if res.tracks and not res.cancelled:
            self._write_extras(res, started)
        return res

    def _album_for(self, chapters: list[Chapter]) -> AlbumMeta:
        a = self.album
        names = list(a.tracks)
        while len(names) < len(chapters):
            n = len(names) + 1
            title = chapters[n - 1].title
            if not title or title.lower().startswith("chapter"):
                title = f"Track {n:02d}"
            names.append(TrackMeta(title, a.album_artist))
        a.tracks = names[:len(chapters)]
        return a

    def _extract(self, res: AudioRipResult, mkv: str, st: AudioStream,
                 chapters: list[Chapter], root: str, wav: bool = False) -> None:
        """Decode to FLAC (or WAV), chapter by chapter, and check each file's audio."""
        res.wav = wav
        album = self._album_for(chapters)
        keep = [i for i in range(len(chapters)) if i + 1 not in self.skip]
        fmt_args, raw = _pcm_args(st)
        pattern = self.cfg.naming_various if album.compilation else self.cfg.naming
        res.album_dir = os.path.join(root, os.path.dirname(expand_pattern(pattern, album, 1, "x", "x")))
        os.makedirs(res.album_dir, exist_ok=True)
        level = max(0, min(12, self.cfg.flac_level))
        for n, i in enumerate(keep, 1):
            if self._cancel.is_set():
                raise Cancelled()
            ch, meta = chapters[i], album.tracks[i]
            tr = AudioTrackResult(n, meta.title, seconds=ch.end - ch.start)
            res.tracks.append(tr)
            self.emit("track_start", number=n)
            span = ["-ss", f"{ch.start:.6f}", "-to", f"{ch.end:.6f}", "-i", mkv,
                    "-map", f"0:a:{st.index}"]
            out = os.path.join(root, expand_pattern(pattern, album, n, meta.title,
                                                    meta.artist or album.album_artist)
                               + (".wav" if wav else ".flac"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            if wav:
                # WAV has no real tags; the few INFO fields players read are filled in
                enc = ["-c:a", "pcm_s16le" if st.bits <= 16 else "pcm_s24le", "-rf64", "auto"]
                for k, v in (("title", meta.title), ("artist", meta.artist or album.album_artist),
                             ("album", album.album), ("date", album.date), ("track", str(n))):
                    if v:
                        enc += ["-metadata", f"{k}={v}"]
            else:
                enc = ["-c:a", "flac", "-compression_level", str(level)] + fmt_args
            p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y"] + span + enc +
                               ["-map_metadata", "-1", "-map_chapters", "-1", out],
                               capture_output=True, text=True)
            if p.returncode != 0 or not os.path.exists(out):
                tr.status, tr.message = "failed", "encoding failed: " + p.stderr.strip()[-200:]
                self.emit("track_done", result=tr)
                continue
            tr.path = out
            self.emit("progress", phase="verifying", fraction=n / len(keep))
            problems = []
            try:
                src = _ffmpeg_md5(span + ["-c:a", raw])
                dst = _ffmpeg_md5(["-i", out, "-map", "0:a", "-c:a", raw])
                tr.md5 = dst
                if src != dst:
                    problems.append(f"decoded {'WAV' if wav else 'FLAC'} differs from the disc's audio")
            except AudioError as exc:
                problems.append(f"couldn't verify: {exc}")
            if not wav and shutil.which("flac"):
                t = subprocess.run(["flac", "-t", "--silent", out], capture_output=True)
                if t.returncode != 0:
                    problems.append("FLAC integrity test failed")
            if not wav:
                extra = {"SOURCEMEDIA": self.disc.kind_name if self.disc else "",
                         "SOURCEAUDIO": st.describe(),
                         "VERITY_AUDIO_MD5": tr.md5}
                tag_flac(out, album, meta, n, len(keep), extra, self.cfg.embed_cover)
            tr.status = "failed" if any("differs" in x for x in problems) else \
                "suspicious" if problems or res.rip_problems else "ok"
            tr.message = "; ".join(problems) or ("Verified" if tr.status == "ok"
                                                  else "disc read reported errors")
            self.emit("track_done", result=tr)

    def _extract_original(self, res: AudioRipResult, mkv: str, st: AudioStream,
                          chapters: list[Chapter], root: str, work: str) -> None:
        """Copy the compressed audio, cut at the chapter marks, into tagged .mka files."""
        album = self._album_for(chapters)
        keep = [i for i in range(len(chapters)) if i + 1 not in self.skip]
        pattern = self.cfg.naming_various if album.compilation else self.cfg.naming
        res.album_dir = os.path.join(root, os.path.dirname(expand_pattern(pattern, album, 1, "x", "x")))
        os.makedirs(res.album_dir, exist_ok=True)
        segdir = os.path.join(work, "segments")
        os.makedirs(segdir, exist_ok=True)
        # one pass with the segment muxer: cuts fall on frame boundaries and the pieces
        # follow each other exactly, with nothing lost or repeated between them
        cuts = ",".join(f"{c.start:.6f}" for c in chapters[1:])
        cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", mkv, "-map", f"0:a:{st.index}",
               "-c:a", "copy", "-map_metadata", "-1", "-map_chapters", "-1", "-f", "segment",
               "-reset_timestamps", "1"]
        if cuts:
            cmd += ["-segment_times", cuts]
        cmd.append(os.path.join(segdir, "%03d.mka"))
        p = subprocess.run(cmd, capture_output=True, text=True)
        segs = sorted(os.path.join(segdir, n) for n in os.listdir(segdir))
        if p.returncode != 0 or not segs:
            raise AudioError("Couldn't cut the audio: " + p.stderr.strip()[-300:])
        if len(segs) != len(chapters):
            self.emit("message", text=f"note: {len(chapters)} chapters but {len(segs)} pieces "
                                      "(chapters shorter than one audio frame are merged)")
        # the pieces joined back together must be exactly the disc's audio data
        try:
            listing = os.path.join(segdir, "list.txt")
            with open(listing, "w", encoding="utf-8") as fh:
                fh.writelines(f"file '{s}'\n" for s in segs)
            whole = _packets_md5(["-i", mkv, "-map", f"0:a:{st.index}"])
            joined = _packets_md5(["-f", "concat", "-safe", "0", "-i", listing, "-map", "0:a"])
            res.joined_check = "OK" if whole == joined else "MISMATCH"
        except AudioError as exc:
            res.joined_check = f"not checked ({exc})"
        if res.joined_check == "MISMATCH":
            res.rip_problems.append("the cut pieces don't add up to the disc's audio data")
        cover = None
        if album.cover:
            cover = os.path.join(work, "cover.png" if "png" in album.cover_mime else "cover.jpg")
            with open(cover, "wb") as fh:
                fh.write(album.cover)
        ext_name = NICE.get(st.codec, st.codec)
        kept = [k for k in keep if k < len(segs)]
        for n, i in enumerate(kept, 1):
            if self._cancel.is_set():
                raise Cancelled()
            meta = album.tracks[i]
            ch = chapters[i]
            tr = AudioTrackResult(n, meta.title, seconds=ch.end - ch.start)
            res.tracks.append(tr)
            self.emit("track_start", number=n)
            out = os.path.join(root, expand_pattern(pattern, album, n, meta.title,
                                                    meta.artist or album.album_artist) + ".mka")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            tags = {"title": meta.title, "artist": meta.artist or album.album_artist,
                    "album_artist": album.album_artist, "album": album.album,
                    "date": album.date, "genre": album.genre, "track": f"{n}/{len(kept)}",
                    "comment": f"Verity {__version__}: {st.describe()} from "
                               f"{self.disc.kind_name if self.disc else 'disc'}, data untouched"}
            cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", segs[i], "-map", "0:a",
                   "-c", "copy"]
            for k, v in tags.items():
                if v:
                    cmd += ["-metadata", f"{k}={v}"]
            if cover and self.cfg.embed_cover:
                cmd += ["-attach", cover, "-metadata:s:t",
                        f"mimetype={'image/png' if cover.endswith('png') else 'image/jpeg'}",
                        "-metadata:s:t", f"filename={os.path.basename(cover)}"]
            cmd.append(out)
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0 or not os.path.exists(out):
                tr.status, tr.message = "failed", "saving failed: " + p.stderr.strip()[-200:]
                self.emit("track_done", result=tr)
                continue
            tr.path = out
            self.emit("progress", phase="verifying", fraction=n / max(1, len(kept)))
            try:
                src = _packets_md5(["-i", segs[i], "-map", "0:a"])
                dst = _packets_md5(["-i", out, "-map", "0:a"])
                tr.md5 = dst
                problems = [] if src == dst else ["saved file differs from the disc's audio data"]
            except AudioError as exc:
                problems = [f"couldn't verify: {exc}"]
            tr.status = "failed" if any("differs" in x for x in problems) else \
                "suspicious" if problems or res.rip_problems else "ok"
            tr.message = "; ".join(problems) or (f"Verified, original {ext_name} data"
                                                  if tr.status == "ok" else "disc read reported errors")
            self.emit("track_done", result=tr)

    def _write_extras(self, res: AudioRipResult, started: datetime) -> None:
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
                    if t.path:
                        fh.write(f"#EXTINF:{int(t.seconds)},{a.album_artist} - {t.title}\n")
                        fh.write(os.path.relpath(t.path, res.album_dir).replace(os.sep, "/") + "\n")
        if not self.cfg.write_log:
            return
        st = res.stream
        d = self.disc
        L = [f"Verity {__version__} audio extraction log from {started:%d %B %Y, %H:%M}", "",
             f"{a.album_artist} / {a.album}", ""]
        rows = [("Source", f"{d.kind_name} '{d.label}', title {self.title.index} "
                           f"({self.title.source_file})" if d else self.source_mkv),
                ("Ripping backend", self.backend.name if self.backend else "-"),
                ("Audio track", st.describe() if st else "-"),
                ("Output", CONTAINER_NOTE if res.original_format else
                           ("WAV (uncompressed PCM), " if res.wav else
                            f"FLAC level {self.cfg.flac_level}, ") +
                           f"{st.bits if st and st.bits <= 24 else 24}-bit, "
                           f"{st.sample_rate if st else '?'} Hz, {st.channels if st else '?'} ch"),
                ("Metadata source", a.source + (f" ({a.mb_release_id})" if a.mb_release_id else ""))]
        L += [f"{k:<20}: {v}" for k, v in rows]
        if st and not st.lossless and not res.original_format:
            L += ["", "NOTE: this audio track is lossy on the disc. The FLAC files hold it "
                      "exactly as decoded, but can't be better than the source."]
        if res.original_format:
            L += [f"{'Pieces match disc':<20}: {res.joined_check}",
                  "", "NOTE: the disc's compressed audio is kept as it is. Cuts fall between "
                      "audio frames, so a track can start or end up to one frame (about 1/30 s) "
                      "away from the chapter mark; nothing is lost or repeated between tracks."]
        for p in res.rip_problems:
            L.append(f"Disc read problem   : {p}")
        L += ["", "Verification: each file's audio data is compared (MD5) with the same stretch "
                  "of the disc's audio track" + ("." if res.original_format else
                                                 ", after decoding; FLAC's own MD5 is tested too."), ""]
        for t in res.tracks:
            L += [f"Track {t.number:2d}  {t.title}",
                  f"     Filename          {t.path or '-'}",
                  f"     Length            {int(t.seconds // 60)}:{t.seconds % 60:06.3f}",
                  f"     Audio MD5         {t.md5 or '-'}",
                  f"     Status            {t.status.capitalize()} ({t.message})", ""]
        ok = sum(t.status == "ok" for t in res.tracks)
        L += [f"{ok} of {len(res.tracks)} tracks extracted and verified", "",
              "==== End of log ===="]
        res.log_path = os.path.join(res.album_dir, stem + ".log")
        with open(res.log_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(L) + "\n")
