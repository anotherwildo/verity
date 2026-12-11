"""FFmpeg backend: lossless remux to MKV using the libraries already on the system.

  DVD      – FFmpeg's `dvdvideo` demuxer (libdvdread/libdvdnav).  libdvdread loads
             libdvdcss by itself when it is installed, so CSS discs just work.
  Blu-ray  – FFmpeg's `bluray:` protocol (libbluray).  libbluray uses libaacs (and
             libbdplus) when they are installed and a KEYDB.cfg holds keys for the disc.
  UHD      – not possible: AACS 2.0 needs MakeMKV.

Verity contains no decryption code; it only reports which of these pieces are present.
"""
from __future__ import annotations

import ctypes.util
import os
import shutil
import subprocess
import threading
from functools import lru_cache

from .disc import VideoTitle, read_bluray_titles, read_dvd_titles
from .makemkv import Cancelled, RipReport

KEYDB_PATHS = ("~/.config/aacs/KEYDB.cfg", "~/.aacs/KEYDB.cfg", "/etc/xdg/aacs/KEYDB.cfg")


class FFmpegError(RuntimeError):
    pass


@lru_cache(maxsize=None)
def _ffmpeg_list(flag: str) -> str:
    try:
        return subprocess.run(["ffmpeg", "-hide_banner", flag], capture_output=True,
                              text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def ffmpeg_has_dvd() -> bool:
    return bool(shutil.which("ffmpeg")) and " dvdvideo " in _ffmpeg_list("-demuxers")


def ffmpeg_has_bluray() -> bool:
    return bool(shutil.which("ffmpeg")) and any(
        line.strip() == "bluray" for line in _ffmpeg_list("-protocols").splitlines())


def has_lib(name: str) -> bool:
    return ctypes.util.find_library(name) is not None


def keydb_path() -> str | None:
    for p in KEYDB_PATHS:
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            return p
    return None


def capabilities() -> dict:
    """What this system can do without MakeMKV, for the UI and `verity video info`."""
    return {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "dvdvideo": ffmpeg_has_dvd(),
        "bluray": ffmpeg_has_bluray(),
        "libdvdcss": has_lib("dvdcss"),
        "libaacs": has_lib("aacs"),
        "libbdplus": has_lib("bdplus"),
        "keydb": keydb_path() or "",
        "mkvpropedit": bool(shutil.which("mkvpropedit")),
    }


def unsupported_reason(kind: str) -> str:
    """'' if the FFmpeg backend can attempt this disc type, else why not."""
    if not shutil.which("ffmpeg"):
        return "FFmpeg isn't installed."
    if kind == "uhd":
        return "UHD Blu-ray (AACS 2.0) can only be read with MakeMKV."
    if kind == "dvd":
        if not ffmpeg_has_dvd():
            return ("This FFmpeg was built without the dvdvideo demuxer "
                    "(needs FFmpeg 7+ with libdvdnav/libdvdread).")
        return ""
    if not ffmpeg_has_bluray():
        return "This FFmpeg was built without libbluray."
    if not has_lib("aacs"):
        return "libaacs isn't installed, so encrypted Blu-rays can't be read without MakeMKV."
    return ""


class FFmpegBackend:
    name = "FFmpeg"

    def __init__(self, min_length: int = 120):
        self.min_length = min_length
        self.blocked = "" if shutil.which("ffmpeg") else "FFmpeg isn't installed."
        self._proc: subprocess.Popen | None = None

    def cancel(self):
        if self._proc and self._proc.poll() is None:
            self._proc.kill()

    def scan(self, disc, progress=lambda f: None, cancel=None):
        from .makemkv import DiscInfo
        if disc.kind == "dvd":
            titles = [t for t in read_dvd_titles(disc.root) if t.duration >= self.min_length]
        else:
            titles = read_bluray_titles(disc.root, self.min_length)
        progress(1.0)
        return DiscInfo(name=disc.best_name, volume=disc.label, titles=titles)

    def command(self, disc, title: VideoTitle, out_path: str) -> list[str]:
        src = disc.device or disc.root
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
               "-progress", "pipe:1", "-nostats"]
        if disc.kind == "dvd":
            cmd += ["-f", "dvdvideo", "-title", str(title.index), "-i", src]
        else:
            cmd += ["-playlist", str(title.index), "-i", f"bluray:{disc.root}"]
        cmd += ["-map", "0", "-map", "-0:d?", "-c", "copy", "-ignore_unknown",
                "-max_interleave_delta", "0", out_path]
        return cmd

    def rip(self, disc, title: VideoTitle, out_dir: str, progress=lambda f: None,
            cancel: threading.Event | None = None) -> RipReport:
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, f"title_{title.index:05d}.mkv")
        self._proc = subprocess.Popen(self.command(disc, title, out), stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True, errors="replace",
                                      bufsize=1)
        errors: list[str] = []
        err_thread = threading.Thread(
            target=lambda: errors.extend(l.strip() for l in self._proc.stderr if l.strip()),
            daemon=True)
        err_thread.start()
        try:
            for line in self._proc.stdout:
                if cancel is not None and cancel.is_set():
                    self._proc.kill()
                    raise Cancelled()
                if line.startswith("out_time_us=") and title.duration:
                    try:
                        progress(min(1.0, int(line.split("=")[1]) / 1e6 / title.duration))
                    except ValueError:
                        pass
            rc = self._proc.wait()
        finally:
            if self._proc and self._proc.poll() is None:
                self._proc.kill()
            self._proc = None
        err_thread.join(5)
        report = RipReport()
        report.messages = errors[:]
        if rc != 0:
            hint = ""
            if disc.kind != "dvd" and any("aacs" in e.lower() or "encrypted" in e.lower()
                                          for e in errors):
                hint = (" libaacs couldn't decrypt this disc (no key in KEYDB.cfg, or BD+). "
                        "Install MakeMKV to rip it.")
            report.errors.append(f"ffmpeg exited with code {rc}.{hint}")
        report.errors += [e for e in errors if "error" in e.lower()][:20]
        if os.path.exists(out) and os.path.getsize(out) > 0:
            report.path = out
        if title.chapter_times and report.path and shutil.which("mkvpropedit"):
            add_chapters(report.path, title.chapter_times)
        progress(1.0)
        return report


def chapters_text(times: list[float]) -> str:
    """Simple (OGM) chapter file that mkvpropedit understands."""
    out = []
    for i, t in enumerate(times, 1):
        ms = int(round(t * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        out.append(f"CHAPTER{i:02d}={h:02d}:{m:02d}:{s:02d}.{ms:03d}")
        out.append(f"CHAPTER{i:02d}NAME=Chapter {i:02d}")
    return "\n".join(out) + "\n"


def add_chapters(path: str, times: list[float]) -> None:
    """libbluray doesn't pass chapters to FFmpeg, so add them from the MPLS marks."""
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write(chapters_text(times))
        tmp = fh.name
    try:
        subprocess.run(["mkvpropedit", path, "--chapters", tmp], capture_output=True,
                       timeout=120)
    finally:
        os.unlink(tmp)
