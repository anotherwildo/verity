"""Play a title straight from the disc, to see what it is before ripping.

FFmpeg reads the title exactly as Verity numbers it (DVD title / Blu-ray playlist) and
passes it, without re-encoding, to a video player: mpv, VLC, or FFmpeg's own ffplay.

Encrypted discs: DVDs use libdvdcss.  For Blu-ray, MakeMKV's libmmbd can stand in for
libaacs/libbdplus (libbluray loads whatever LIBAACS_PATH / LIBBDPLUS_PATH point to), so a
disc MakeMKV can read can be previewed too.  UHD previews work only where MakeMKV
supports the drive.
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import threading

from .disc import VideoDisc, VideoTitle
from .ffmpeg import ffmpeg_has_bluray, ffmpeg_has_dvd

PLAYERS = ("mpv", "vlc", "ffplay")


class PlayError(RuntimeError):
    pass


def find_player(preferred: str = "") -> str | None:
    for name in ([preferred] if preferred else []) + list(PLAYERS):
        if name and shutil.which(name):
            return name
    return None


def mmbd_path() -> str | None:
    """MakeMKV's libmmbd, if makemkv-oss is installed."""
    for pattern in ("/usr/lib64/libmmbd.so*", "/usr/lib/libmmbd.so*", "/usr/local/lib*/libmmbd.so*",
                    "/usr/lib/x86_64-linux-gnu/libmmbd.so*"):
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[0]
    return None


def title_number(title: VideoTitle, kind: str) -> int:
    """The number FFmpeg uses: DVD title (MakeMKV reports it as '01') or Blu-ray playlist
    ('00800.mpls').  The FFmpeg backend's own title numbers are already these."""
    src = title.source_file or ""
    if kind == "dvd":
        return int(src) if src.isdigit() else title.index
    if src[:5].isdigit():
        return int(src[:5])
    return title.index


def reader_command(disc: VideoDisc, title: VideoTitle, start: float = 0) -> list[str]:
    n = title_number(title, disc.kind)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.1f}"]
    if disc.kind == "dvd":
        cmd += ["-f", "dvdvideo", "-title", str(n), "-i", disc.device or disc.root]
    else:
        cmd += ["-playlist", str(n), "-i", f"bluray:{disc.root}"]
    return cmd + ["-map", "0", "-map", "-0:d?", "-c", "copy", "-ignore_unknown",
                  "-f", "matroska", "-"]


def player_command(player: str, label: str) -> list[str]:
    if player == "mpv":
        return ["mpv", f"--force-media-title={label}", "--cache=yes", "-"]
    if player == "vlc":
        return ["vlc", "--meta-title", label, "--play-and-exit", "-"]
    return ["ffplay", "-hide_banner", "-autoexit", "-window_title", label, "-i", "-"]


def reader_env(kind: str) -> dict:
    env = dict(os.environ)
    if kind in ("bluray", "uhd"):
        lib = mmbd_path()
        if lib:
            env.setdefault("LIBAACS_PATH", lib)
            env.setdefault("LIBBDPLUS_PATH", lib)
    return env


def cannot_play(kind: str) -> str:
    """'' if a preview can be attempted, else why not."""
    if not shutil.which("ffmpeg"):
        return "FFmpeg isn't installed."
    if not find_player():
        return "No video player found: install mpv (sudo dnf install mpv) or VLC."
    if kind == "dvd" and not ffmpeg_has_dvd():
        return "This FFmpeg can't read DVDs (it needs the dvdvideo demuxer, as in RPM Fusion's ffmpeg)."
    if kind != "dvd" and not ffmpeg_has_bluray():
        return "This FFmpeg was built without Blu-ray support (libbluray)."
    return ""


class Preview:
    """One running preview: FFmpeg reading the disc, piped into the player."""

    def __init__(self, disc: VideoDisc, title: VideoTitle, start: float = 0,
                 player: str = "", label: str = ""):
        why = cannot_play(disc.kind)
        if why:
            raise PlayError(why)
        self.player_name = find_player(player)
        label = label or f"Title {title.index}"
        self.reader = subprocess.Popen(reader_command(disc, title, start), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=reader_env(disc.kind))
        self.player = subprocess.Popen(player_command(self.player_name, label),
                                       stdin=self.reader.stdout, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        self.reader.stdout.close()      # the player owns the pipe now
        self.errors = ""
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self):
        self.player.wait()
        if self.reader.poll() is None:
            self.reader.terminate()
        try:
            self.errors = self.reader.stderr.read().decode("utf-8", "replace").strip()
        except Exception:
            pass

    @property
    def running(self) -> bool:
        return self.player.poll() is None

    def stop(self):
        for p in (self.player, self.reader):
            if p.poll() is None:
                p.terminate()
