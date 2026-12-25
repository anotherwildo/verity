"""Checks Verity's disc reading on a real Windows (the build runs this; GitHub's machines
have no disc drive).

    disc-check.py image           a made-up CD image, ripped with the cd-paranoia in the package
    disc-check.py drive X: dvd    what Verity makes of the disc in a (virtual) drive
    disc-check.py cd X:           read and rip the audio CD made by `image` from a drive
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

import numpy as np  # noqa: E402

from verity import accuraterip, platform, ripper, toc as vt, windows  # noqa: E402
from verity.config import Config  # noqa: E402
from verity.metadata import AlbumMeta, TrackMeta  # noqa: E402

STARTS, LEADOUT = [0, 700, 1525], 2300        # sectors


def audio() -> bytes:
    rng = np.random.default_rng(93)
    n = LEADOUT * 588
    t = np.arange(n) / 44100
    x = np.stack([np.sin(2 * np.pi * 440 * t), np.sin(2 * np.pi * 554 * t)], 1) * 9000
    return (x + rng.normal(0, 900, (n, 2))).astype("<i2").tobytes()


def make_image(folder: str) -> str:
    with open(os.path.join(folder, "disc.bin"), "wb") as fh:
        fh.write(audio())
    cue = os.path.join(folder, "disc.cue")
    with open(cue, "w", encoding="ascii") as fh:
        fh.write('FILE "disc.bin" BINARY\n')
        for i, s in enumerate(STARTS, 1):
            fh.write(f"  TRACK {i:02d} AUDIO\n    INDEX 01 {vt.msf_cue(s)}\n")
    return cue


class ImageReader(ripper.ParanoiaReader):
    """libcdio on Windows looks for an image's .bin in the current folder, so put it there."""

    def read(self, track, out_wav, progress, cancel):
        here = os.path.join(os.path.dirname(out_wav), "disc.bin")
        if not os.path.exists(here):
            os.link(self.device[:-3] + "bin", here)
        return super().read(track, out_wav, progress, cancel)


def rip(device: str, toc: vt.TOC, offset: int, folder: str) -> None:
    accuraterip.fetch = lambda _toc: None         # a made-up disc: nobody has ripped it
    cfg = Config(output_dir=os.path.join(folder, "音楽"), output_format="both")
    album = AlbumMeta(album="Ænima / 東京", album_artist="Test: Ünïcode?",
                      tracks=[TrackMeta(f"Con {t.number}", "") for t in toc.audio_tracks])
    reader = ImageReader(device, offset, cfg) if device.endswith(".cue") else None
    res = ripper.Ripper(cfg, toc, album, vt.Drive(device, "Test"), offset, reader=reader).run()
    disc = np.frombuffer(audio(), "<i2").reshape(-1, 2)
    for r in res.tracks:
        a = r.track.start * 588 + offset
        want = np.zeros((r.track.length * 588, 2), "<i2")
        got = disc[max(a, 0):a + len(want)]
        want[max(-a, 0):max(-a, 0) + len(got)] = got
        assert r.copy_crc is not None, r.message
        same = r.copy_crc == ripper.crc32(want.tobytes())
        print(f"  track {r.track.number}: {r.status} ({r.message}), CRC {r.copy_crc:08X}, "
              f"{'the same audio' if same else 'DIFFERENT audio'}, {[os.path.basename(f) for f in r.files]}")
        assert r.status == "ok" and same and r.file_verified
    print(open(res.log_path, encoding="utf-8").read()[:900])


def main() -> None:
    import tempfile
    platform.setup_path()
    cmd = sys.argv[1]
    if cmd == "image":
        folder = sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp()
        os.makedirs(folder, exist_ok=True)
        cue = make_image(folder)
        print("reader:", vt.paranoia_binary())
        os.chdir(folder)
        toc = vt.read_toc(cue)
        print([(t.number, t.start, t.length) for t in toc.tracks], toc.leadout)
        assert [t.start for t in toc.tracks] == STARTS and toc.leadout == LEADOUT
        for offset in (0, 6, 103):          # an image has nothing before its first sector
            print(f"offset {offset:+d}")
            rip(cue, toc, offset, folder)
        return
    device = sys.argv[2]
    print("drives:", windows.drives())
    assert device in [d[0] for d in windows.drives()]
    assert windows.has_media(device) is True
    kind = windows.media_kind(device)
    print("kind:", kind, "label:", repr(platform.volume_label(device)), "at", platform.mount_point(device))
    if cmd == "drive":
        print("contents:", windows.read_toc(device), windows.read_codes(device, [1]))
        assert kind == sys.argv[3] and platform.mount_point(device) == device + "\\"
        from verity.video.disc import detect_kind
        assert detect_kind(platform.mount_point(device)) == sys.argv[3]
        # there's no audio on it, but cd-paranoia has to get as far as finding that out
        import subprocess
        p = subprocess.run([vt.paranoia_binary(), "-v", "-d", device, "-Q"], capture_output=True, text=True)
        text = p.stdout + p.stderr
        print("cd-paranoia on the drive:", text.strip())
        assert "Unable to open cdrom drive" not in text
    else:
        assert kind == "audio"
        toc = vt.read_toc(device)
        print([(t.number, t.start, t.length, t.audio) for t in toc.tracks], toc.leadout)
        assert [t.start for t in toc.tracks] == STARTS and toc.leadout == LEADOUT
        rip(device, toc, 0, tempfile.mkdtemp())


main()
