import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from verity import platform as plat  # noqa: E402
from verity.vinyl import capture as cap  # noqa: E402
from verity.video import makemkv as mk  # noqa: E402

DRUTIL_LIST = """   Vendor   Product           Rev   Bus       SupportLevel
1  PIONEER  BD-RW   BDR-XD07  1.00  USB       Unsupported
2  ASUS     BW-16D1HT         3.10  ATAPI     Unsupported
"""

DRUTIL_STATUS = """ Vendor   Product           Rev 
 PIONEER  BD-RW   BDR-XD07  1.00

           Type: CD-ROM               Name: /dev/disk4
       Sessions: 1                  Tracks: 12 
   Overwritable:   00:00:00         blocks:        0 /   0.00MB /   0.00MiB
"""


def test_drutil_parsing():
    assert plat.parse_drutil_list(DRUTIL_LIST) == [(1, "PIONEER", "BD-RW   BDR-XD07", "1.00"),
                                                   (2, "ASUS", "BW-16D1HT", "3.10")]
    assert plat.parse_drutil_status(DRUTIL_STATUS) == {"type": "CD-ROM", "device": "/dev/disk4"}
    assert plat.parse_drutil_status("  Type: No Media Inserted\n") == {"type": "", "device": ""}
    assert plat.drive_index("drive:2") == 2 and plat.drive_index("/dev/sr0") is None


def test_media_kinds():
    assert plat.media_kind_for("CD-ROM", {"FilesystemType": "cddafs"}) == "audio"
    assert plat.media_kind_for("CD-ROM", {"FilesystemType": "cd9660"}) == "data"
    assert plat.media_kind_for("DVD-ROM", {}) == "dvd"
    assert plat.media_kind_for("BD-ROM", {}) == "bluray"
    assert plat.media_kind_for("", {}) is None
    assert plat.cdrdao_device("drive:1") == "IOCompactDiscServices"
    assert plat.cdrdao_device("drive:2") == "IOCompactDiscServices/1"


def test_resolve_on_linux_is_a_no_op(monkeypatch):
    monkeypatch.setattr(plat, "IS_MAC", False)
    assert plat.resolve("/dev/sr0") == "/dev/sr0"


def test_resolve_on_mac(monkeypatch):
    monkeypatch.setattr(plat, "IS_MAC", True)
    monkeypatch.setattr(plat, "_run", lambda cmd, timeout=20: DRUTIL_STATUS if "status" in cmd else DRUTIL_LIST)
    assert plat.resolve("drive:1") == "/dev/disk4"
    monkeypatch.setattr(plat, "_run", lambda cmd, timeout=20: "  Type: No Media Inserted\n")
    import pytest
    with pytest.raises(OSError):
        plat.resolve("drive:1")


def test_makemkv_drive_index():
    lines = ['DRV:0,2,999,1,"BD-RE PIONEER BD-RW BDR-XD07","DISC","/dev/rdisk4"',
             'DRV:1,256,999,0,"","",""']
    assert mk.parse_drive_index(lines, "/dev/disk4") == 0
    assert mk.parse_drive_index(lines, "/dev/disk9") is None


def test_avfoundation_inputs():
    text = """[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] FaceTime HD Camera
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] MacBook Pro Microphone
[AVFoundation indev @ 0x1] [1] USB AUDIO  CODEC [uid:AppleUSBAudioEngine:BurrBrown:1]
"""
    s = cap.parse_avfoundation(text)
    assert [(x.name, x.description, x.usb) for x in s] == [("avf:1", "USB AUDIO  CODEC", True),
                                                           ("avf:0", "MacBook Pro Microphone", False)]
    rec = cap.Recorder("avf:1", 96000)
    assert rec.command[-4:] == ["s32le", "-acodec", "pcm_s32le", "-"] and ":1" in rec.command
