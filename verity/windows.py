"""Optical drives on Windows, through its own device calls (DeviceIoControl).

A drive is named by its letter: "D:".  Windows itself gives the table of contents, ISRCs and
catalogue number, the drive's name and what kind of disc is in it, so none of that needs an
extra tool; the audio is read by cd-paranoia, as on macOS.

The parsing is plain Python on bytes, so it is tested on every system.
"""
from __future__ import annotations

import contextlib
import os
import struct
import sys

IOCTL_CDROM_READ_TOC = 0x24000
IOCTL_CDROM_READ_Q_CHANNEL = 0x2402C
IOCTL_CDROM_GET_CONFIGURATION = 0x24058
IOCTL_STORAGE_CHECK_VERIFY2 = 0x2D0800
IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
IOCTL_STORAGE_EJECT_MEDIA = 0x2D4808
GENERIC_READ = 0x80000000
SESSION_GAP = 11400                 # lead-out + lead-in between an audio and a data session
LEADOUT = 0xAA


# ============================================================ what the drive's answers mean
def parse_toc(data: bytes) -> tuple[list[tuple[int, int, int, int]], int]:
    """CDROM_TOC → ([(number, start LBA, sectors, control bits)], lead-out LBA)."""
    if len(data) < 12:
        raise ValueError("the table of contents is too short")
    first, last = data[2], data[3]
    entries, leadout = [], None
    for i in range((len(data) - 4) // 8):
        _res, ctl, number, _r, _h, m, s, f = data[4 + i * 8:12 + i * 8]
        lba = (m * 60 + s) * 75 + f - 150
        if number == LEADOUT:
            leadout = lba
            break
        if first <= number <= last:
            entries.append((number, lba, ctl & 0x0F))
    if leadout is None or not entries:
        raise ValueError("the table of contents has no lead-out")
    out = []
    for i, (number, start, ctl) in enumerate(entries):
        end = leadout
        if i + 1 < len(entries):
            end = entries[i + 1][1]
            if not ctl & 4 and entries[i + 1][2] & 4:       # audio, then a data session
                end = max(start, end - SESSION_GAP)
        out.append((number, start, end - start, ctl))
    return out, leadout


def parse_device(data: bytes) -> tuple[str, str, str]:
    """STORAGE_DEVICE_DESCRIPTOR → (vendor, model, revision)."""
    if len(data) < 24:
        return "", "", ""

    def text(offset: int) -> str:
        if not 0 < offset < len(data):
            return ""
        return data[offset:].split(b"\0", 1)[0].decode("ascii", "replace").strip()
    return tuple(text(o) for o in struct.unpack_from("<III", data, 12))


def parse_q_text(data: bytes, length: int) -> str:
    """The MCN (13 digits) or ISRC (12 characters) from a Q sub-channel answer."""
    if len(data) < 9 + length or not data[8] & 0x80:
        return ""
    text = data[9:9 + length].decode("ascii", "replace").strip("\0 ")
    return text if text.isalnum() and text.strip("0") else ""


def kind_of_profile(profile: int) -> str | None:
    """'cd', 'dvd' or 'bluray' from the MMC profile of the disc in the drive."""
    if 0x08 <= profile <= 0x0A:
        return "cd"
    if 0x10 <= profile <= 0x2B or 0x50 <= profile <= 0x5A:
        return "dvd"
    if 0x40 <= profile <= 0x43:
        return "bluray"
    return None


def media_kind_for(controls: list[int] | None, profile: int, files: set[str]) -> str:
    """audio / dvd / bluray / data for a disc that's in the drive."""
    if controls and any(not c & 4 for c in controls):
        return "audio"
    names = {f.upper() for f in files}
    if "BDMV" in names:
        return "bluray"
    if "VIDEO_TS" in names:
        return "dvd"
    kind = kind_of_profile(profile)
    return kind if kind in ("dvd", "bluray") else "data"


# ============================================================ asking the drive
def _kernel32():
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD,
                                  ctypes.POINTER(w.DWORD), w.LPVOID]
    k.DeviceIoControl.restype = w.BOOL
    k.GetVolumeInformationW.argtypes = [w.LPCWSTR, w.LPWSTR, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID,
                                        w.LPWSTR, w.DWORD]
    k.GetDriveTypeW.argtypes = [w.LPCWSTR]
    k.SetErrorMode(1)               # no "insert a disc" boxes
    return k


@contextlib.contextmanager
def _open(device: str, access: int = GENERIC_READ):
    import ctypes
    k = _kernel32()
    h = k.CreateFileW("\\\\.\\" + letter(device), access, 3, None, 3, 0, None)
    if h is None or h == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield k, h
    finally:
        k.CloseHandle(h)


def _ask(k, h, code: int, send: bytes = b"", size: int = 0) -> bytes:
    import ctypes
    from ctypes import wintypes as w
    out = ctypes.create_string_buffer(size) if size else None
    got = w.DWORD(0)
    if not k.DeviceIoControl(h, code, send or None, len(send), out, size, ctypes.byref(got), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return out.raw[:got.value] if size else b""


def letter(device: str) -> str:
    """'D:' from 'D:', 'd:\\' or '\\\\.\\D:'."""
    d = (device or "").replace("\\\\.\\", "").rstrip("\\/")
    return d.upper() if len(d) == 2 and d[1] == ":" else d


def drives() -> list[tuple[str, str, str, str]]:
    """(letter, vendor, model, revision) for each CD/DVD/Blu-ray drive."""
    k = _kernel32()
    mask, out = k.GetLogicalDrives(), []
    for i in range(26):
        d = f"{chr(65 + i)}:"
        if not mask >> i & 1 or k.GetDriveTypeW(d + "\\") != 5:        # DRIVE_CDROM
            continue
        info = ("", "", "")
        try:
            with _open(d, 0) as (k2, h):
                info = parse_device(_ask(k2, h, IOCTL_STORAGE_QUERY_PROPERTY, bytes(12), 1024))
        except OSError:
            pass
        out.append((d, *info))
    return out


def has_media(device: str) -> bool | None:
    """Whether a disc is in and ready.  None if the drive is gone."""
    try:
        with _open(device, 0) as (k, h):
            try:
                _ask(k, h, IOCTL_STORAGE_CHECK_VERIFY2)
                return True
            except OSError:
                return False
    except OSError:
        return None


def read_toc(device: str):
    with _open(device) as (k, h):
        return parse_toc(_ask(k, h, IOCTL_CDROM_READ_TOC, b"", 804))


def read_codes(device: str, tracks: list[int]) -> tuple[str, dict[int, str]]:
    """(media catalogue number, {track: ISRC}); empty when the disc has none."""
    mcn, isrc = "", {}
    try:
        with _open(device) as (k, h):
            with contextlib.suppress(OSError):
                mcn = parse_q_text(_ask(k, h, IOCTL_CDROM_READ_Q_CHANNEL, bytes([2, 0]), 24), 13)
            for n in tracks:
                with contextlib.suppress(OSError):
                    code = parse_q_text(_ask(k, h, IOCTL_CDROM_READ_Q_CHANNEL, bytes([3, n]), 24), 12)
                    if code:
                        isrc[n] = code
    except OSError:
        pass
    return mcn, isrc


def _profile(device: str) -> int:
    try:
        with _open(device) as (k, h):
            data = _ask(k, h, IOCTL_CDROM_GET_CONFIGURATION, bytes(8 + 2 * struct.calcsize("P")), 8)
            return struct.unpack_from(">H", data, 6)[0] if len(data) >= 8 else 0
    except OSError:
        return 0


def volume_label(device: str) -> str | None:
    """The disc's name; None when it has no files Windows can read (an audio CD)."""
    import ctypes
    k, name = _kernel32(), ctypes.create_unicode_buffer(261)
    if not k.GetVolumeInformationW(letter(device) + "\\", name, 261, None, None, None, None, 0):
        return None
    return name.value


def media_kind(device: str) -> str | None:
    if not has_media(device):
        return None
    try:
        controls = [t[3] for t in read_toc(device)[0]]
    except (OSError, ValueError):
        controls = None
    files: set[str] = set()
    with contextlib.suppress(OSError):
        files = set(os.listdir(letter(device) + "\\"))
    return media_kind_for(controls, _profile(device), files)


def eject(device: str) -> None:
    with contextlib.suppress(OSError):
        with _open(device) as (k, h):
            _ask(k, h, IOCTL_STORAGE_EJECT_MEDIA)


# ============================================================ programs
NO_WINDOW = 0x08000000


def quiet_subprocesses() -> None:
    """Every tool Verity runs is a console program; keep Windows from flashing a console
    window for each one."""
    import subprocess
    if sys.platform != "win32" or getattr(subprocess.Popen, "_verity_quiet", False):
        return

    class Popen(subprocess.Popen):
        _verity_quiet = True

        def __init__(self, *args, creationflags=0, **kw):
            super().__init__(*args, creationflags=creationflags | NO_WINDOW, **kw)
    subprocess.Popen = Popen


def tool_dirs() -> list[str]:
    """Where the installers of the tools Verity uses put them (they don't all add
    themselves to the PATH)."""
    env = os.environ.get
    roots = [env("ProgramFiles", r"C:\Program Files"), env("ProgramFiles(x86)", r"C:\Program Files (x86)")]
    subs = ["MKVToolNix", "MakeMKV", os.path.join("VideoLAN", "VLC"), "mpv", os.path.join("ffmpeg", "bin")]
    out = [os.path.join(r, s) for r in roots for s in subs]
    out.append(os.path.join(env("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"))
    return out


# ============================================================ MakeMKV's settings (registry)
MAKEMKV_KEY = r"Software\MakeMKV"
OURS = r"Software\Verity"
SELECT = "app_DefaultSelectionString"


def makemkv_setting(name: str) -> str:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, MAKEMKV_KEY) as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return ""


class SelectEverything:
    """While MakeMKV runs for Verity, its default selection is "everything" (see
    makemkv.select_all_env).  On Windows that setting is in the registry, so the person's own
    choice is noted down first and put back afterwards, or at the next start after a crash."""

    def __init__(self):
        import threading
        self._lock, self._users = threading.Lock(), 0

    def __enter__(self):
        import winreg as r
        with self._lock:
            self._users += 1
            if self._users > 1:
                return self
            self._restore()
            old = makemkv_setting(SELECT)
            with r.CreateKey(r.HKEY_CURRENT_USER, OURS) as k:
                r.SetValueEx(k, "MakeMKVSelection", 0, r.REG_SZ, old)
            with r.CreateKey(r.HKEY_CURRENT_USER, MAKEMKV_KEY) as k:
                r.SetValueEx(k, SELECT, 0, r.REG_SZ, "+sel:all")
        return self

    def __exit__(self, *_):
        with self._lock:
            self._users -= 1
            if not self._users:
                self._restore()

    @staticmethod
    def _restore():
        import winreg as r
        try:
            with r.OpenKey(r.HKEY_CURRENT_USER, OURS, 0, r.KEY_READ | r.KEY_WRITE) as k:
                old = r.QueryValueEx(k, "MakeMKVSelection")[0]
                with r.CreateKey(r.HKEY_CURRENT_USER, MAKEMKV_KEY) as m:
                    if old:
                        r.SetValueEx(m, SELECT, 0, r.REG_SZ, old)
                    else:
                        with contextlib.suppress(OSError):
                            r.DeleteValue(m, SELECT)
                r.DeleteValue(k, "MakeMKVSelection")
        except OSError:
            pass


select_everything = SelectEverything()
