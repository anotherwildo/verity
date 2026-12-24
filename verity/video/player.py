"""Play a title straight from the disc, to see what it is before ripping.

How it plays depends on the player:

* mpv opens the disc itself (dvd:// title, bd://mpls/<playlist>), so seeking works.
* Any other player (the desktop's default video player, such as Dragon Player, VLC,
  Haruna or Celluloid) gets a stream: FFmpeg reads the title exactly as Verity numbers it
  (DVD title / Blu-ray playlist), without re-encoding, and Verity serves it on
  http://127.0.0.1:<port>/ for the player to open like any web video.
* ffplay, FFmpeg's own minimal player, reads the same stream from a pipe.

Encrypted discs: DVDs use libdvdcss.  For Blu-ray, MakeMKV's libmmbd can stand in for
libaacs/libbdplus (libbluray loads whatever LIBAACS_PATH / LIBBDPLUS_PATH point to), so a
disc MakeMKV can read can be previewed too.
"""
from __future__ import annotations

import configparser
import glob
import http.server
import os
import shlex
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time

from .disc import VideoDisc, VideoTitle
from .ffmpeg import ffmpeg_has_bluray, ffmpeg_has_dvd

PLAYERS = ("system", "mpv", "vlc", "ffplay")
PLAYER_NAMES = {"system": "Your default video player", "mpv": "mpv", "vlc": "VLC",
                "ffplay": "ffplay"}


class PlayError(RuntimeError):
    pass


# ------------------------------------------------------------ the desktop's default player
def _desktop_dirs() -> list[str]:
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [home] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    dirs += ["/var/lib/flatpak/exports/share", os.path.expanduser("~/.local/share/flatpak/exports/share")]
    return [os.path.join(d, "applications") for d in dirs if d]


def default_video_app(query=None) -> tuple[str, list[str]] | None:
    """(name, Exec argv with field codes) of the desktop's default app for MKV video."""
    from .. import platform as plat
    if plat.IS_MAC and query is None:
        # macOS: the players that can open a stream (QuickTime can't play MKV)
        for name, app in (("IINA", "/Applications/IINA.app"), ("VLC", "/Applications/VLC.app")):
            if os.path.isdir(app):
                return name, ["open", "-a", app, "%U"]
        return None
    if plat.IS_WIN and query is None:
        # the players that can open a stream (Windows's own can't be handed one)
        for name, exe in (("VLC", "vlc"), ("mpv", "mpv")):
            path = plat.which(exe)
            if path:
                return name, [path, "%U"]
        return None
    if query is None:
        def query(mime):
            if not shutil.which("xdg-mime"):
                return ""
            try:
                return subprocess.run(["xdg-mime", "query", "default", mime], capture_output=True,
                                      text=True, timeout=5).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                return ""
    for mime in ("video/x-matroska", "video/mp4"):
        desktop = query(mime).split(";")[0].strip()
        if not desktop:
            continue
        for d in _desktop_dirs():
            path = os.path.join(d, desktop)
            if os.path.isfile(path):
                parsed = parse_desktop(path)
                if parsed:
                    return parsed
    return None


def parse_desktop(path: str) -> tuple[str, list[str]] | None:
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    try:
        cp.read(path, encoding="utf-8")
        entry = cp["Desktop Entry"]
        name, exe = entry.get("Name", os.path.basename(path)), entry.get("Exec", "")
    except (KeyError, configparser.Error, UnicodeDecodeError):
        return None
    try:
        argv = shlex.split(exe)
    except ValueError:
        return None
    return (name, argv) if argv else None


def exec_with_url(argv: list[str], url: str) -> list[str]:
    """Fill a desktop file's Exec line with one URL (%u %U %f %F), dropping other codes."""
    out, placed = [], False
    for a in argv:
        if a in ("%u", "%U", "%f", "%F"):
            if not placed:
                out.append(url); placed = True
        elif a in ("%i", "%c", "%k", "%d", "%D", "%n", "%N", "%v", "%m"):
            continue
        else:
            out.append(a.replace("%%", "%"))
    if not placed:
        out.append(url)
    return out


def app_kind(argv: list[str]) -> str:
    """'mpv' / 'vlc' when the default app is one of those, so they can open the disc."""
    joined = " ".join(argv).lower()
    exe = os.path.basename(argv[0]).lower().removesuffix(".exe")
    if exe == "mpv" or "io.mpv.mpv" in joined:
        return "mpv"
    if exe == "vlc" or "org.videolan.vlc" in joined:
        return "vlc"
    return ""


# ------------------------------------------------------------ reading the disc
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
        cmd += ["-playlist", str(n), "-i", f"bluray:{disc.root or disc.device}"]
    return cmd + ["-map", "0", "-map", "-0:d?", "-c", "copy", "-ignore_unknown",
                  "-f", "matroska", "-"]


def reader_env(kind: str) -> dict:
    env = dict(os.environ)
    if kind in ("bluray", "uhd"):
        lib = mmbd_path()
        if lib:
            env.setdefault("LIBAACS_PATH", lib)
            env.setdefault("LIBBDPLUS_PATH", lib)
    return env


def mpv_command(disc: VideoDisc, title: VideoTitle, start: float, label: str,
                exe: str = "mpv") -> list[str]:
    n = title_number(title, disc.kind)
    cmd = [exe, "--force-window=immediate", f"--force-media-title={label}", "--msg-level=all=error"]
    if start > 0:
        cmd.append(f"--start={start:.1f}")
    if disc.kind == "dvd":
        # mpv numbers DVD titles from 0
        return cmd + [f"--dvd-device={disc.device or disc.root}", f"dvd://{max(n - 1, 0)}"]
    return cmd + [f"--bluray-device={disc.root or disc.device}", f"bd://mpls/{n}"]


def cannot_read(kind: str) -> str:
    """'' if FFmpeg can read this kind of disc for a stream, else why not."""
    if not shutil.which("ffmpeg"):
        return "FFmpeg isn't installed."
    if kind == "dvd" and not ffmpeg_has_dvd():
        return "This FFmpeg can't read DVDs (it needs the dvdvideo demuxer, as in RPM Fusion's ffmpeg)."
    if kind != "dvd" and not ffmpeg_has_bluray():
        return "This FFmpeg was built without Blu-ray support (libbluray)."
    return ""


def cannot_play(kind: str) -> str:
    """Kept for callers that only need a yes/no before trying."""
    return cannot_read(kind)


# ------------------------------------------------------------ one-shot local stream
class _Stream(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StreamServer:
    """Serves the FFmpeg reader's output at http://127.0.0.1:<port>/<name>.mkv.  Each request
    starts its own reader (a player may connect twice: once to probe, once to play)."""

    def __init__(self, command: list[str], env: dict, name: str = "title"):
        self.command, self.env = command, env
        self.errors: list[str] = []
        self.readers: list[subprocess.Popen] = []
        self.served = 0
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self.end_headers()

            def do_GET(self):
                proc = subprocess.Popen(owner.command, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, env=owner.env)
                owner.readers.append(proc)
                threading.Thread(target=owner._collect, args=(proc,), daemon=True).start()
                first = proc.stdout.read(64 * 1024)
                if not first:
                    proc.wait()
                    self.send_error(502, "FFmpeg couldn't read the title")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                owner.served += 1
                try:
                    self.wfile.write(first)
                    while True:
                        chunk = proc.stdout.read(256 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    if proc.poll() is None:
                        proc.terminate()

        self.httpd = _Stream(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/{name}.mkv"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _collect(self, proc):
        try:
            text = proc.stderr.read().decode("utf-8", "replace").strip()
        except Exception:
            text = ""
        proc.wait()
        if text and proc.returncode not in (0, -15, 255):
            self.errors.append(text)

    def stop(self):
        for p in self.readers:
            if p.poll() is None:
                p.terminate()
        self.httpd.shutdown()
        self.httpd.server_close()


# ------------------------------------------------------------ choosing a player
def resolve_player(choice: str = "system", default_app=default_video_app) -> tuple[str, str, list[str]]:
    """(kind, display name, argv template).  kind is mpv / vlc / ffplay / app."""
    order = [choice] if choice and choice != "system" else []
    if choice in ("", "system"):
        app = default_app()
        if app:
            name, argv = app
            k = app_kind(argv)
            if k == "mpv":
                return "mpv", name, argv
            return "app", name, argv
        order = ["mpv", "vlc", "ffplay"]
    for k in order + [p for p in ("mpv", "vlc", "ffplay") if p not in order]:
        exe = shutil.which(k)
        if exe:
            return (k if k != "vlc" else "app"), PLAYER_NAMES[k], [exe, "%U"]
    from ..platform import IS_MAC, IS_WIN, install_hint
    raise PlayError(f"No video player found. Install one ({install_hint('mpv')})"
                    + ("." if IS_MAC or IS_WIN else ", or set a default video player in System Settings → "
                       "Default Applications."))


class Preview:
    """One running preview."""

    def __init__(self, disc: VideoDisc, title: VideoTitle, start: float = 0,
                 player: str = "system", label: str = "", default_app=default_video_app):
        label = label or f"Title {title.index}"
        kind, self.player_name, argv = resolve_player(player, default_app)
        self.server: StreamServer | None = None
        self.started = time.monotonic()
        self.log = tempfile.TemporaryFile()
        env = reader_env(disc.kind)
        if kind == "mpv":
            exe = argv[0] if argv[0] != "flatpak" else "mpv"
            if argv[0] == "flatpak":
                cmd = [a for a in argv if not a.startswith("%")]
                cmd = cmd + mpv_command(disc, title, start, label)[1:]
            else:
                cmd = mpv_command(disc, title, start, label, exe)
            self.how = "opening the disc directly"
            self.player = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=self.log, env=env)
            return
        why = cannot_read(disc.kind)
        if why:
            raise PlayError(why)
        reader = reader_command(disc, title, start)
        if kind == "ffplay":
            self.how = "through FFmpeg"
            self.server = StreamServer(reader, env)
            cmd = [argv[0], "-hide_banner", "-autoexit", "-window_title", label, self.server.url]
        else:
            self.how = "streamed from FFmpeg"
            self.server = StreamServer(reader, env)
            cmd = exec_with_url(argv, self.server.url)
        self.player = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=self.log, env=env)

    @property
    def running(self) -> bool:
        return self.player.poll() is None

    @property
    def errors(self) -> str:
        """What went wrong, if anything: reader errors first, then the player's own."""
        parts = list(self.server.errors) if self.server else []
        if not self.running and self.player.returncode not in (0, None, -15):
            try:
                self.log.seek(0)
                text = self.log.read().decode("utf-8", "replace").strip()
            except Exception:
                text = ""
            if text:
                parts.append(text)
        return "\n".join(parts)

    @property
    def streamed(self) -> int:
        return self.server.served if self.server else 0

    def stop(self):
        """Stop the stream (and the player, if Verity is still its parent).  Players that
        hand off to an already-open window exit at once, so the stream outlives them until
        the next Play, the next disc or Verity closing."""
        if self.player.poll() is None:
            self.player.terminate()
        if self.server:
            self.server.stop()
