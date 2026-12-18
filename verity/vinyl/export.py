"""Cut recorded sides into tracks and save them as verified FLAC (and/or WAV).

Each track is cut sample-exactly from the side recording at its own resolution (24-bit,
up to 192 kHz), optionally de-clicked with FFmpeg, encoded with `flac --verify`, and then
checked again: the MD5 that FLAC stores for the decoded audio must equal the MD5 of the
audio Verity handed it.  The log records every side's checks and every file's checksums.
"""
from __future__ import annotations

import datetime
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import wave
from dataclasses import dataclass, field

from .. import __version__
from ..metadata import AlbumMeta, TrackMeta
from ..ripper import expand_pattern, safe_component
from .analyze import SideReport, mmss

KINDS = {"vinyl": "Vinyl", "cassette": "Cassette", "reel": "Reel-to-reel", "dat": "DAT",
         "other": "Analogue"}


@dataclass
class Side:
    letter: str
    path: str
    report: SideReport | None = None
    tracks: list[tuple[float, float]] = field(default_factory=list)
    meta: list[TrackMeta] = field(default_factory=list)    # titles as edited, per track


@dataclass
class Session:
    kind: str = "vinyl"
    source: str = ""                 # input device description
    rate: int = 96000
    sides: list[Side] = field(default_factory=list)
    album: AlbumMeta = field(default_factory=AlbumMeta)
    declick: bool = False

    def track_list(self) -> list[tuple[Side, int, float, float]]:
        """(side, index on side, start, end) for every track, in playing order."""
        return [(s, i, a, b) for s in self.sides for i, (a, b) in enumerate(s.tracks)]

    def release_track(self, side: Side, i: int, k: int) -> TrackMeta:
        """The release's track for side.letter's i-th track (k-th overall): by side letter
        when the release has them ("B2"), else in order."""
        from .meta import sides
        tracks = self.album.tracks
        per_side = sides(self.album)
        if per_side.get(side.letter):
            idx = per_side[side.letter]
            return tracks[idx[i]] if i < len(idx) else TrackMeta()
        return tracks[k] if not per_side and k < len(tracks) else TrackMeta()

    def track_meta(self) -> list[TrackMeta]:
        """One TrackMeta per cut track: edited titles first, then the release's."""
        out = []
        for k, (side, i, _a, _b) in enumerate(self.track_list()):
            t = side.meta[i] if i < len(side.meta) and side.meta[i].title else \
                self.release_track(side, i, k)
            out.append(TrackMeta(t.title or f"Track {side.letter}{i + 1}", t.artist,
                                 position=t.position or f"{side.letter}{i + 1}",
                                 mb_recording_id=t.mb_recording_id, mb_track_id=t.mb_track_id,
                                 mb_artist_id=t.mb_artist_id))
        return out


@dataclass
class TrackOut:
    number: int
    position: str
    title: str
    side: str
    start: float
    end: float
    files: list[str] = field(default_factory=list)
    md5: str = ""
    verified: bool | None = None
    sha256: dict[str, str] = field(default_factory=dict)
    peak_db: float = -120.0
    message: str = ""


@dataclass
class ExportResult:
    folder: str = ""
    tracks: list[TrackOut] = field(default_factory=list)
    log_path: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.tracks) and all(t.verified is not False and not t.message
                                         for t in self.tracks)


def _cut(src: str, start: float, end: float, dest: str) -> tuple[str, float]:
    """Copy [start, end) of a WAV to dest; returns (MD5 of the audio, peak dBFS)."""
    import numpy as np
    from .analyze import db, decode
    md5 = hashlib.md5()
    peak = 0
    with wave.open(src, "rb") as r, wave.open(dest, "wb") as w:
        rate = r.getframerate()
        w.setnchannels(r.getnchannels()); w.setsampwidth(r.getsampwidth()); w.setframerate(rate)
        a, b = max(int(round(start * rate)), 0), min(int(round(end * rate)), r.getnframes())
        r.setpos(a)
        left = b - a
        while left > 0:
            n = min(left, rate * 5)
            raw = r.readframes(n)
            if not raw:
                break
            w.writeframes(raw)
            md5.update(raw)
            s = decode(raw, r.getsampwidth(), r.getnchannels())
            if len(s):
                peak = max(peak, int(np.abs(s.astype(np.int64)).max()))
            left -= n
    return md5.hexdigest(), db(peak / (2 ** 31 - 1))


def _wav_md5(path: str) -> str:
    md5 = hashlib.md5()
    with wave.open(path, "rb") as r:
        while True:
            raw = r.readframes(1 << 18)
            if not raw:
                break
            md5.update(raw)
    return md5.hexdigest()


def _declick(src: str, dest: str) -> str:
    """FFmpeg's adeclick; '' on success, else why it was skipped."""
    if not shutil.which("ffmpeg"):
        return "FFmpeg isn't installed, so clicks weren't removed"
    with wave.open(src, "rb") as r:
        codec = {2: "pcm_s16le", 3: "pcm_s24le", 4: "pcm_s32le"}.get(r.getsampwidth(), "pcm_s24le")
    p = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", src, "-af", "adeclick",
                        "-c:a", codec, dest], capture_output=True, text=True)
    return "" if p.returncode == 0 and os.path.exists(dest) else \
        f"click removal failed ({(p.stderr or '').strip()[-200:]})"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def export(session: Session, cfg, progress=lambda *a: None,
           cancel: threading.Event | None = None) -> ExportResult:
    from mutagen.flac import FLAC
    from ..tagging import tag_flac, tag_wav
    album = session.album
    metas = session.track_meta()
    total = len(metas)
    res = ExportResult()
    if not total:
        return res
    fmt = cfg.vinyl_format
    pattern = cfg.naming_various if album.compilation else cfg.naming
    kind = KINDS.get(session.kind, "Analogue")
    work = tempfile.mkdtemp(prefix="verity-vinyl-")
    try:
        for n, ((side, i, start, end), tm) in enumerate(zip(session.track_list(), metas), 1):
            if cancel and cancel.is_set():
                break
            progress(n - 1, total, tm.title)
            out = TrackOut(n, tm.position, tm.title, side.letter, start, end)
            res.tracks.append(out)
            base = os.path.join(cfg.output_dir, expand_pattern(
                pattern, album, n, tm.title, tm.artist or album.album_artist))
            os.makedirs(os.path.dirname(base), exist_ok=True)
            res.folder = os.path.dirname(base)
            cut = os.path.join(work, f"{n:02d}.wav")
            out.md5, out.peak_db = _cut(side.path, start, end, cut)
            if session.declick:
                clean = os.path.join(work, f"{n:02d}.declick.wav")
                why = _declick(cut, clean)
                if why:
                    out.message = why
                else:
                    cut = clean
                    out.md5 = _wav_md5(cut)
            extra = {"MEDIA": kind, "SIDE": side.letter, "POSITION": tm.position,
                     "SOURCE": f"{kind} recording" + (f" via {session.source}" if session.source else "")}
            if fmt in ("flac", "both"):
                dest = base + ".flac"
                p = subprocess.run(["flac", f"-{cfg.flac_level}", "--verify", "--silent", "-f",
                                    "-o", dest, cut], capture_output=True, text=True)
                if p.returncode != 0:
                    out.verified = False
                    out.message = (p.stderr or "flac failed").strip()[-300:]
                    continue
                stored = "%032x" % FLAC(dest).info.md5_signature
                out.verified = stored == out.md5
                if not out.verified:
                    out.message = "FLAC's audio checksum doesn't match the recording"
                tag_flac(dest, album, tm, n, total, extra, cfg.embed_cover)
                out.files.append(dest)
            if fmt in ("wav", "both"):
                dest = base + ".wav"
                shutil.copyfile(cut, dest)
                tag_wav(dest, album, tm, n, total, extra, cfg.embed_cover)
                if out.verified is None:
                    out.verified = _wav_md5(dest) == out.md5
                out.files.append(dest)
            for f in out.files:
                out.sha256[os.path.basename(f)] = _sha256(f)
        progress(total, total, "")
        if res.folder and album.cover and cfg.save_cover_file:
            ext = ".png" if album.cover_mime == "image/png" else ".jpg"
            with open(os.path.join(res.folder, "cover" + ext), "wb") as fh:
                fh.write(album.cover)
        if res.folder:
            res.log_path = os.path.join(res.folder, safe_component(album.album or "Recording") + ".log")
            with open(res.log_path, "w", encoding="utf-8") as fh:
                fh.write(log_text(session, res))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return res


def log_text(session: Session, res: ExportResult) -> str:
    a = session.album
    kind = KINDS.get(session.kind, "Analogue")
    L = [f"Verity {__version__} — {kind.lower()} recording log, "
         f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}", "",
         f"Artist        {a.album_artist}", f"Album         {a.album}"]
    for k, v in (("Year", a.date), ("Label", a.label), ("Catalog", a.catalog),
                 ("Tags from", a.source if a.source != "manual" else ""), ("Release", a.comment)):
        if v:
            L.append(f"{k:<14}{v}")
    L += [f"Source        {kind}" + (f", recorded from {session.source}" if session.source else ""),
          f"Format        {session.rate / 1000:g} kHz" +
          (f" / {session.sides[0].report.bits}-bit" if session.sides and session.sides[0].report else ""),
          f"Click removal {'FFmpeg adeclick' if session.declick else 'none (as recorded)'}", ""]
    for s in session.sides:
        r = s.report
        L.append(f"Side {s.letter}  ({os.path.basename(s.path)})")
        if r:
            L += [f"  Length          {mmss(r.seconds)}",
                  "  Peak            " + " / ".join(f"{p:.2f}" for p in r.peak_db) + " dBFS",
                  f"  Loudness        {r.rms_db:.1f} dBFS (music), surface noise {r.noise_db:.1f} dBFS",
                  f"  Clipped samples {r.clipped}",
                  f"  Dropouts        {len(r.dropouts)}" +
                  ("" if not r.dropouts else "  (" + ", ".join(
                      f"{mmss(t)} {ms:.0f} ms" for t, ms in r.dropouts[:10]) + ")"),
                  "  DC offset       " + " / ".join(f"{d * 100:.3f}%" for d in r.dc_offset)]
            for p in r.problems:
                L.append(f"  ! {p}")
        L.append(f"  Tracks          {len(s.tracks)}")
        L.append("")
    L.append("Tracks")
    for t in res.tracks:
        state = {True: "verified", False: "NOT VERIFIED", None: "-"}[t.verified]
        L.append(f"  {t.number:2d}. {t.position:<4} {t.title}")
        L.append(f"      side {t.side} {mmss(t.start)}–{mmss(t.end)} ({mmss(t.end - t.start)}), "
                 f"peak {t.peak_db:.2f} dBFS")
        L.append(f"      audio MD5 {t.md5}  {state}")
        for name, h in t.sha256.items():
            L.append(f"      {name}  SHA-256 {h}")
        if t.message:
            L.append(f"      ! {t.message}")
    sides_ok = all(s.report and s.report.ok for s in session.sides)
    L += ["", "Result: " + ("all tracks saved and verified" if res.ok else "SEE PROBLEMS ABOVE")
          + ("" if sides_ok else "; the recording itself has problems (see sides above)"), ""]
    return "\n".join(L)
