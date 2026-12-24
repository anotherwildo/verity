"""Notice discs going in and out of the drive, and what kind of disc it is.

The drive's state comes from the CDROM_DRIVE_STATUS ioctl, which only asks the drive
whether it has media (it doesn't spin the disc up), so it is cheap to poll every couple
of seconds.  The disc type comes from udev's ID_CDROM_MEDIA_* properties.
"""
from __future__ import annotations

import os

from . import platform as plat
import shutil
import subprocess

CDROM_DRIVE_STATUS = 0x5326
CDSL_CURRENT = 0x7FFFFFFF
NO_INFO, NO_DISC, TRAY_OPEN, NOT_READY, DISC_OK = 0, 1, 2, 3, 4


def drive_status(device: str) -> int | None:
    """One of NO_DISC / TRAY_OPEN / NOT_READY / DISC_OK, or None if it can't be asked."""
    if plat.IS_MAC:
        has = plat.mac_has_media(device)
        return None if has is None else (DISC_OK if has else NO_DISC)
    if plat.IS_WIN:
        from . import windows
        has = windows.has_media(device)
        return None if has is None else (DISC_OK if has else NO_DISC)
    import fcntl
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        return fcntl.ioctl(fd, CDROM_DRIVE_STATUS, CDSL_CURRENT)
    except OSError:
        return None
    finally:
        os.close(fd)


def udev_properties(device: str) -> dict:
    if not shutil.which("udevadm"):
        return {}
    try:
        out = subprocess.run(["udevadm", "info", "--query=property", f"--name={device}"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def classify(props: dict) -> str | None:
    """'audio' (audio CD, including enhanced CDs), 'dvd', 'bluray', 'data', or None
    when udev hasn't looked at the disc yet."""
    if props.get("ID_CDROM_MEDIA") != "1":
        return None
    keys = {k for k, v in props.items() if v == "1"}
    if any(k.startswith("ID_CDROM_MEDIA_BD") for k in keys):
        return "bluray"
    if any(k.startswith("ID_CDROM_MEDIA_DVD") or k.startswith("ID_CDROM_MEDIA_HDDVD") for k in keys):
        return "dvd"
    try:
        audio = int(props.get("ID_CDROM_MEDIA_TRACK_COUNT_AUDIO", "0") or 0)
    except ValueError:
        audio = 0
    return "audio" if audio > 0 else "data"


def has_media(device: str) -> bool | None:
    """udev's view of whether the drive holds a disc (None if udev can't say)."""
    if plat.IS_MAC:
        return plat.mac_has_media(device)
    if plat.IS_WIN:
        from . import windows
        return windows.has_media(device)
    props = udev_properties(device)
    if not props:
        return None
    return props.get("ID_CDROM_MEDIA") == "1"


def media_kind(device: str) -> str | None:
    if plat.IS_MAC:
        return plat.mac_media_kind(device)
    if plat.IS_WIN:
        from . import windows
        return windows.media_kind(device)
    return classify(udev_properties(device))


class Watcher:
    """Turns successive polls into 'inserted' / 'removed' events.

    poll() returns ("inserted", kind), ("removed", None) or None.  An insert is only
    reported once udev has classified the disc, which can take a moment after the tray
    closes, so a disc that is DISC_OK but not yet classified is retried on the next poll.
    """

    def __init__(self, device: str, status=drive_status, kind=media_kind, media=None):
        self.device = device
        self._status, self._kind = status, kind
        self._media = media or has_media
        self.present = False            # a disc has been reported as inserted
        self.kind: str | None = None

    def poll(self):
        st = self._status(self.device)
        if st in (None, NO_INFO):
            # Some (often USB) drives don't answer the status ioctl: ask udev instead.
            has = self._media(self.device)
            if has is None:
                return None
            st = DISC_OK if has else NO_DISC
        if st == DISC_OK:
            if self.present:
                return None
            kind = self._kind(self.device)
            if kind is None:
                return None             # udev hasn't caught up yet
            self.present, self.kind = True, kind
            return ("inserted", kind)
        if st in (NO_DISC, TRAY_OPEN) and self.present:
            self.present, self.kind = False, None
            return ("removed", None)
        return None
