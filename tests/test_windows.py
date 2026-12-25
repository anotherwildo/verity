"""Windows drives: what their answers mean (everywhere), and real calls (on Windows)."""
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from verity import platform as plat, toc as vt, windows as win  # noqa: E402
from verity.vinyl import capture as cap  # noqa: E402

ON_WINDOWS = sys.platform == "win32"


def cdrom_toc(tracks, leadout):
    """CDROM_TOC as IOCTL_CDROM_READ_TOC fills it in: [(number, control, LBA)]"""
    out = b""
    for n, ctl, lba in tracks + [(0xAA, 0, leadout)]:
        m, rem = divmod(lba + 150, 75 * 60)
        out += bytes([0, 0x10 | ctl, n, 0, 0, m, rem // 75, rem % 75])
    head = struct.pack(">H", len(out) + 2) + bytes([tracks[0][0], tracks[-1][0]])
    return head + out + bytes(804 - len(head) - len(out))


def test_audio_toc():
    tracks, leadout = win.parse_toc(cdrom_toc([(1, 0, 0), (2, 1, 15000), (3, 2, 30075)], 45000))
    assert leadout == 45000
    assert tracks == [(1, 0, 15000, 0), (2, 15000, 15075, 1), (3, 30075, 14925, 2)]


def test_enhanced_cd(monkeypatch):
    monkeypatch.setattr(win, "read_toc", lambda d: win.parse_toc(
        cdrom_toc([(1, 1, 32), (2, 0, 20000), (3, 4, 60000)], 80000)))
    monkeypatch.setattr(win, "read_codes", lambda d, t: ("0724384260958", {2: "GBAYE9600001"}))
    monkeypatch.setattr(plat, "IS_WIN", True)
    toc = vt.read_toc("D:")
    assert [t.audio for t in toc.tracks] == [True, True, False]
    assert toc.is_enhanced and toc.audio_leadout == 60000 - 11400
    assert toc.tracks[1].end + 1 == toc.audio_leadout       # the data session's gap isn't audio
    assert toc.has_htoa and toc.htoa_length == 32
    assert toc.tracks[0].pre_emphasis and not toc.tracks[2].pre_emphasis
    assert toc.mcn == "0724384260958" and [t.isrc for t in toc.tracks] == ["", "GBAYE9600001", ""]


def test_not_an_audio_cd(monkeypatch):
    monkeypatch.setattr(win, "read_toc", lambda d: win.parse_toc(cdrom_toc([(1, 4, 0)], 300000)))
    with pytest.raises(vt.TOCError, match="only has data"):
        vt.read_windows_toc("D:")

    def gone(_):
        raise OSError("The device is not ready")
    monkeypatch.setattr(win, "read_toc", gone)
    with pytest.raises(vt.TOCError, match="not ready"):
        vt.read_windows_toc("D:")
    for bad in (b"", bytes(804)):
        with pytest.raises(ValueError):
            win.parse_toc(bad)


def test_device_names():
    strings = b"PIONEER \0BD-RW   BDR-XD07\0 1.00\0"
    desc = struct.pack("<IIBBBBIIIIII", 1, 40, 5, 0, 1, 0, 40, 49, 66, 0, 7, 0)
    desc = desc.ljust(40, b"\0") + strings
    assert win.parse_device(desc) == ("PIONEER", "BD-RW   BDR-XD07", "1.00")
    assert win.parse_device(b"") == ("", "", "")
    assert [win.letter(d) for d in ("D:", "d:\\", "\\\\.\\E:")] == ["D:", "D:", "E:"]


def test_codes():
    head = bytes(4) + bytes([2, 0, 0, 0])
    assert win.parse_q_text(head + b"\x80" + b"0724384260958\0\0", 13) == "0724384260958"
    assert win.parse_q_text(head + b"\x00" + b"0724384260958\0\0", 13) == ""      # not marked valid
    assert win.parse_q_text(head + b"\x80" + b"0000000000000\0\0", 13) == ""
    assert win.parse_q_text(b"", 13) == ""


def test_media_kinds():
    assert win.media_kind_for([0, 0, 4], 8, set()) == "audio"
    assert win.media_kind_for([4], 0x10, {"VIDEO_TS", "AUDIO_TS"}) == "dvd"
    assert win.media_kind_for(None, 0x40, {"BDMV", "CERTIFICATE"}) == "bluray"
    assert win.media_kind_for(None, 0x40, set()) == "bluray"
    assert win.media_kind_for([4], 8, {"setup.exe"}) == "data"


def test_dshow_inputs():
    new = '''[dshow @ 0000] "HD Webcam" (video)
[dshow @ 0000]   Alternative name "@device_pnp_x"
[dshow @ 0000] "Line (USB AUDIO  CODEC)" (audio)
[dshow @ 0000]   Alternative name "@device_cm_{33D9A762}"
[dshow @ 0000] "Microphone Array (Realtek(R) Audio)" (audio)
'''
    old = '''[dshow @ 0000] DirectShow video devices (some may be both video and audio devices)
[dshow @ 0000]  "HD Webcam"
[dshow @ 0000] DirectShow audio devices
[dshow @ 0000]  "Line (USB AUDIO  CODEC)"
[dshow @ 0000]     Alternative name "@device_cm"
[dshow @ 0000]  "Microphone Array (Realtek(R) Audio)"
'''
    for text in (new, old):
        s = cap.parse_dshow(text)
        assert [(x.name, x.usb) for x in s] == [("dshow:Line (USB AUDIO  CODEC)", True),
                                                ("dshow:Microphone Array (Realtek(R) Audio)", False)]
    assert "audio=Line (USB AUDIO  CODEC)" in cap.Recorder("dshow:Line (USB AUDIO  CODEC)").command


@pytest.mark.skipif(not ON_WINDOWS, reason="asks Windows")
def test_windows_itself(monkeypatch):
    import subprocess
    import winreg
    plat.setup_path()
    assert subprocess.Popen._verity_quiet
    assert subprocess.run(["cmd", "/c", "echo hi"], capture_output=True, text=True).stdout.strip() == "hi"
    for d in win.drives():
        assert win.letter(d[0]) == d[0]
    assert win.has_media("B:") is None and win.media_kind("B:") is None
    # MakeMKV's own selection setting comes back afterwards
    monkeypatch.setattr(win, "MAKEMKV_KEY", r"Software\Verity-test\MakeMKV")
    monkeypatch.setattr(win, "OURS", r"Software\Verity-test")
    for mine in ("", "-sel:all,+sel:eng"):
        if mine:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, win.MAKEMKV_KEY) as k:
                winreg.SetValueEx(k, win.SELECT, 0, winreg.REG_SZ, mine)
        with win.select_everything:
            with win.select_everything:
                assert win.makemkv_setting(win.SELECT) == "+sel:all"
            assert win.makemkv_setting(win.SELECT) == "+sel:all"
        assert win.makemkv_setting(win.SELECT) == mine
