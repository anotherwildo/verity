"""What differs between Linux, macOS and Windows: finding drives, what's in them, mounting,
ejecting, and where the tools live.

On Linux a drive is its block device (/dev/sr0).  On macOS a drive's disk device changes
with every disc (/dev/disk4, /dev/disk5…), so a drive is named by its position in
`drutil list`: "drive:1", and resolve() turns that into the current /dev/diskN.  On Windows
a drive is its letter ("D:"); see windows.py.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

MAC_TOOL_DIRS = ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/local/sbin"]
MAKEMKV_APP = "/Applications/MakeMKV.app/Contents/MacOS"


def bundled_bin() -> str:
    """Tools shipped inside Verity.app (Contents/Resources/bin) or the Windows app, if any."""
    base = getattr(sys, "_MEIPASS", "")
    for p in (os.path.join(base, "bin"), os.path.join(os.path.dirname(sys.executable), "..", "Resources", "bin")):
        if p and os.path.isdir(p):
            return os.path.abspath(p)
    return ""


def setup_path() -> None:
    """An app started from the Finder gets a bare PATH; add Homebrew's and our own.  On
    Windows, add the tools that come with Verity and the places others install to."""
    if IS_WIN:
        from . import windows
        windows.quiet_subprocesses()
        have = os.environ.get("PATH", "").split(os.pathsep)
        extra = [d for d in [bundled_bin()] + windows.tool_dirs()
                 if d and os.path.isdir(d) and d not in have]
        if extra:
            os.environ["PATH"] = os.pathsep.join(extra + have)
        return
    if not IS_MAC:
        return
    import glob
    have = os.environ.get("PATH", "").split(os.pathsep)
    apps = sorted(glob.glob("/Applications/MKVToolNix*.app/Contents/MacOS"))[-1:]
    extra = [d for d in [bundled_bin()] + MAC_TOOL_DIRS + apps
             if d and os.path.isdir(d) and d not in have]
    if extra:
        os.environ["PATH"] = os.pathsep.join(extra + have)
    # python-discid finds Homebrew's libdiscid through ctypes, which reads this at call time
    libs = [d for d in ("/opt/homebrew/lib", "/usr/local/lib") if os.path.isdir(d)]
    old = [d for d in os.environ.get("DYLD_FALLBACK_LIBRARY_PATH", "").split(os.pathsep) if d]
    os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(
        old + [d for d in libs + ["/usr/lib"] if d not in old])


def _run(cmd: list[str], timeout: float = 20) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ============================================================ macOS drives (drutil)
def parse_drutil_list(text: str) -> list[tuple[int, str, str, str]]:
    """(index, vendor, product, revision) from `drutil list` (fixed-width columns)."""
    lines = text.splitlines()
    head = next((i for i, l in enumerate(lines) if "Vendor" in l and "Product" in l), None)
    if head is None:
        return []
    h = lines[head]
    cols = [h.index("Vendor"), h.index("Product"), h.index("Rev")]
    end_rev = h.index("Bus") if "Bus" in h else None
    out = []
    for l in lines[head + 1:]:
        m = re.match(r"\s*(\d+)\s", l)
        if not m:
            continue
        vendor = l[cols[0]:cols[1]].strip()
        product = l[cols[1]:cols[2]].strip()
        rev = l[cols[2]:end_rev].strip() if end_rev else l[cols[2]:].split()[0] if l[cols[2]:].split() else ""
        out.append((int(m.group(1)), vendor, product, rev))
    return out


def parse_drutil_status(text: str) -> dict:
    """{"type": "CD-ROM" | "DVD-ROM" | "BD-ROM" | … | "", "device": "/dev/disk4" | ""}"""
    t = re.search(r"Type:\s*(.+?)(?:\s{2,}|$)", text, re.M)
    n = re.search(r"Name:\s*(/dev/\S+)", text)
    typ = t.group(1).strip() if t else ""
    if typ.lower().startswith("no media"):
        typ = ""
    return {"type": typ, "device": n.group(1) if n else ""}


def mac_drives() -> list[tuple[int, str, str, str]]:
    return parse_drutil_list(_run(["drutil", "list"]))


def drive_index(device: str) -> int | None:
    m = re.fullmatch(r"drive:(\d+)", device or "")
    return int(m.group(1)) if m else None


def mac_status(device: str) -> dict:
    i = drive_index(device)
    if i is None:                          # already a /dev/diskN: find its drive
        for idx, *_ in mac_drives():
            st = parse_drutil_status(_run(["drutil", "-drive", str(idx), "status"]))
            if st["device"] and st["device"] == device:
                return st
        return {"type": "", "device": ""}
    return parse_drutil_status(_run(["drutil", "-drive", str(i), "status"]))


def disk_info(dev: str) -> dict:
    try:
        out = subprocess.run(["diskutil", "info", "-plist", dev], capture_output=True, timeout=20).stdout
        return plistlib.loads(out) if out else {}
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        return {}


def resolve(device: str) -> str:
    """The device to open right now: /dev/diskN for "drive:N" on macOS, else as given."""
    if not IS_MAC or drive_index(device) is None:
        return device
    dev = mac_status(device)["device"]
    if not dev:
        raise OSError(f"No disc in drive {drive_index(device)}")
    return dev


def media_kind_for(typ: str, info: dict) -> str | None:
    """audio / dvd / bluray / data / None from drutil's type and diskutil's info."""
    t = typ.upper()
    if not t:
        return None
    if t.startswith("BD"):
        return "bluray"
    if t.startswith("DVD") or t.startswith("HD-DVD"):
        return "dvd"
    if t.startswith("CD"):
        fs = (info.get("FilesystemType") or info.get("FilesystemName") or "").lower()
        return "audio" if "cdda" in fs or "audio" in fs else "data"
    return "data"


def mac_media_kind(device: str) -> str | None:
    st = mac_status(device)
    if not st["type"]:
        return None
    return media_kind_for(st["type"], disk_info(st["device"]) if st["device"] else {})


def mac_has_media(device: str) -> bool | None:
    out = _run(["drutil", "-drive", str(drive_index(device) or 1), "status"])
    if not out:
        return None
    return bool(parse_drutil_status(out)["type"])


def unmount(device: str) -> None:
    """Audio CDs are mounted by macOS (cddafs); reading them needs the drive to ourselves."""
    if IS_MAC:
        subprocess.run(["diskutil", "unmountDisk", resolve(device)], capture_output=True, timeout=60)


def mount_point(device: str) -> str | None:
    if IS_WIN:
        from . import windows
        return None if windows.volume_label(device) is None else windows.letter(device) + "\\"
    if not IS_MAC:
        return None
    return disk_info(resolve(device)).get("MountPoint") or None


def mount(device: str) -> str | None:
    if IS_WIN:                             # Windows does it by itself
        return mount_point(device)
    dev = resolve(device)
    mp = disk_info(dev).get("MountPoint")
    if not mp:
        subprocess.run(["diskutil", "mount", dev], capture_output=True, timeout=60)
        mp = disk_info(dev).get("MountPoint")
    return mp or None


def volume_label(device: str) -> str:
    if IS_WIN:
        from . import windows
        return windows.volume_label(device) or ""
    try:
        return disk_info(resolve(device)).get("VolumeName") or ""
    except OSError:
        return ""


def eject(device: str) -> None:
    if IS_WIN:
        from . import windows
        return windows.eject(device)
    i = drive_index(device)
    if i is not None:
        subprocess.run(["drutil", "-drive", str(i), "eject"], capture_output=True, timeout=60)
    else:
        subprocess.run(["diskutil", "eject", device], capture_output=True, timeout=60)


def cdrdao_device(device: str) -> str:
    """cdrdao names drives by IOKit service on macOS."""
    i = drive_index(device) or 1
    return f"IOCompactDiscServices/{i - 1}" if i > 1 else "IOCompactDiscServices"


def which(*names: str) -> str | None:
    setup_path()
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def makemkv_binary() -> str | None:
    p = which("makemkvcon", "makemkvcon64")
    if p:
        return p
    if IS_MAC:
        app = os.path.join(MAKEMKV_APP, "makemkvcon")
        if os.access(app, os.X_OK):
            return app
    return None


def install_hint(tool: str) -> str:
    """How to get a missing tool on this system."""
    mac = {"cdparanoia": "brew install libcdio-paranoia", "cdrdao": "brew install cdrdao",
           "flac": "brew install flac", "ffmpeg": "brew install ffmpeg",
           "mkvtoolnix": "brew install mkvtoolnix", "libdiscid": "brew install libdiscid",
           "makemkv": "download MakeMKV from makemkv.com and drag it to Applications",
           "mpv": "brew install mpv (or install IINA or VLC)"}
    linux = {"cdparanoia": "sudo dnf install cdparanoia", "cdrdao": "sudo dnf install cdrdao",
             "flac": "sudo dnf install flac", "ffmpeg": "sudo dnf install ffmpeg",
             "mkvtoolnix": "sudo dnf install mkvtoolnix", "libdiscid": "sudo dnf install libdiscid",
             "makemkv": "install MakeMKV (makemkv.com)", "mpv": "sudo dnf install mpv"}
    windows = {"cdparanoia": "reinstall Verity, which includes it", "flac": "reinstall Verity, which includes it",
               "cdrdao": "there's no version for Windows", "ffmpeg": "winget install Gyan.FFmpeg",
               "mkvtoolnix": "winget install MoritzBunkus.MKVToolNix",
               "makemkv": "download MakeMKV from makemkv.com and run its installer",
               "mpv": "winget install VideoLAN.VLC"}
    return (mac if IS_MAC else windows if IS_WIN else linux).get(tool, tool)


# what each tool is for, and the command that shows it's installed
TOOLS = [("cdparanoia", "Audio CD ripping", ("cdparanoia", "cd-paranoia")),
         ("flac", "Saving FLAC files", ("flac",)),
         ("ffmpeg", "Vinyl & tape recording, DVD audio", ("ffmpeg",)),
         ("cdrdao", "CD pregaps and hidden tracks (optional)", ("cdrdao",)),
         ("mkvtoolnix", "Tracks tab and MKV tags", ("mkvmerge",)),
         ("makemkv", "DVD and Blu-ray ripping", ())]


def missing_tools() -> list[tuple[str, str, str]]:
    """(tool, what it's for, how to install) for each tool that isn't installed."""
    out = []
    for tool, purpose, cmds in TOOLS:
        if tool == "cdrdao" and IS_WIN:
            continue                       # nothing to install
        found = makemkv_binary() if tool == "makemkv" else which(*cmds)
        if not found:
            out.append((tool, purpose, install_hint(tool)))
    return out


def winget_commands(missing) -> str:
    return "\n".join(install_hint(t) for t, _, _ in missing if install_hint(t).startswith("winget "))


def brew_command(missing) -> str:
    pkgs = [install_hint(t).split("brew install ", 1)[1].split()[0]
            for t, _, _ in missing if install_hint(t).startswith("brew install ")]
    return "brew install " + " ".join(pkgs) if pkgs else ""
