import os
import sys
import time
import wave

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from verity.config import Config  # noqa: E402
from verity.metadata import AlbumMeta, TrackMeta  # noqa: E402
from verity.vinyl import analyze as an  # noqa: E402
from verity.vinyl import capture as cap  # noqa: E402
from verity.vinyl import export as ex  # noqa: E402
from verity.vinyl import meta as vm  # noqa: E402

RATE = 48000


def write_side(path, parts, rate=RATE, dropout_at=None, clip_at=None, width=3):
    """parts: list of ("noise"|"music", seconds).  Surface noise ≈ -62 dBFS, music ≈ -14."""
    rng = np.random.default_rng(1)
    chunks = []
    for kind, secs in parts:
        n = int(secs * rate)
        noise = rng.normal(0, 10 ** (-62 / 20) * 0.7, (n, 2))
        if kind == "music":
            t = np.arange(n) / rate
            tone = 0.2 * np.sin(2 * np.pi * 440 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.5 * t))
            noise += np.stack([tone, tone * 0.9], axis=1)
        chunks.append(noise)
    x = np.concatenate(chunks)
    if dropout_at is not None:
        a = int(dropout_at * rate)
        x[a:a + int(0.005 * rate)] = 0
    if clip_at is not None:
        a = int(clip_at * rate)
        x[a:a + 10] = 1.0
    full = 2 ** 23 - 1 if width == 3 else 2 ** 15 - 1
    s = np.clip(np.round(x * full), -full - 1, full).astype(np.int32)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2); w.setsampwidth(width); w.setframerate(rate)
        if width == 3:
            b = s.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3]
            w.writeframes(b.tobytes())
        else:
            w.writeframes(s.astype("<i2").tobytes())
    return str(path)


SIDE = [("noise", 2), ("music", 30), ("noise", 3), ("music", 25), ("noise", 2.5),
        ("music", 28), ("noise", 4)]


def test_analyze_and_detect(tmp_path):
    p = write_side(tmp_path / "a.wav", SIDE, dropout_at=40.0, clip_at=70.0)
    r = an.analyze(p)
    assert r.rate == RATE and r.bits == 24 and abs(r.seconds - 94.5) < 0.01
    assert r.clipped >= 20 and abs(r.clip_times[0] - 70.0) < 0.01
    assert len(r.dropouts) == 1 and abs(r.dropouts[0][0] - 40.0) < 0.01 and 4 < r.dropouts[0][1] < 6
    assert -70 < r.noise_db < -58 and r.ok is False
    assert any("clipped" in p for p in r.problems) and any("dropout" in p for p in r.problems)
    tracks = an.detect_tracks(r)
    assert len(tracks) == 3, tracks
    starts = [a for a, _ in tracks]
    assert abs(starts[0] - 1.5) < 0.6 and abs(starts[1] - 35) < 0.6 and abs(starts[2] - 62.5) < 0.6
    assert abs(tracks[-1][1] - 92) < 0.6                     # lead-out trimmed
    assert all(a[1] == b[0] for a, b in zip(tracks, tracks[1:]))   # contiguous: nothing lost
    assert len(an.detect_tracks(r, count=2)) == 2
    clean = an.analyze(write_side(tmp_path / "b.wav", SIDE, width=2))
    assert clean.ok and clean.bits == 16 and not clean.dropouts


def test_detect_keeps_quiet_passage_inside_a_song(tmp_path):
    p = write_side(tmp_path / "a.wav", [("noise", 2), ("music", 30), ("noise", 1.2),
                                        ("music", 8), ("noise", 3), ("music", 30), ("noise", 3)])
    tracks = an.detect_tracks(an.analyze(p))
    assert len(tracks) == 2, tracks          # the 8 s bit is merged, not its own track


def test_export_verified_flac24(tmp_path):
    pytest.importorskip("mutagen")
    import shutil
    if not shutil.which("flac"):
        pytest.skip("flac not installed")
    a = write_side(tmp_path / "side-A.wav", SIDE)
    b = write_side(tmp_path / "side-B.wav", [("noise", 1), ("music", 25), ("noise", 2)])
    sides = []
    for letter, path in (("A", a), ("B", b)):
        r = an.analyze(path)
        sides.append(ex.Side(letter, path, r, an.detect_tracks(r)))
    album = AlbumMeta(album="Test LP", album_artist="Band", date="1975",
                      tracks=[TrackMeta("One", position="A1"), TrackMeta("Two", position="A2"),
                              TrackMeta("Three", position="A3"), TrackMeta("Four", position="B1")],
                      cover=b"\xff\xd8\xffjpeg", source="Discogs")
    cfg = Config(output_dir=str(tmp_path / "out"), vinyl_format="both")
    sess = ex.Session("vinyl", "USB Turntable", RATE, sides, album)
    res = ex.export(sess, cfg)
    assert res.ok, [t.message for t in res.tracks]
    assert [t.position for t in res.tracks] == ["A1", "A2", "A3", "B1"]
    from mutagen.flac import FLAC
    f = FLAC(res.tracks[3].files[0])
    assert f.info.bits_per_sample == 24 and f.info.sample_rate == RATE
    assert f["TITLE"] == ["Four"] and f["SIDE"] == ["B"] and f["MEDIA"] == ["Vinyl"]
    assert f["TRACKNUMBER"] == ["4"] and f["POSITION"] == ["B1"]
    assert res.tracks[0].files[0].endswith("Band/1975 - Test LP/01 - One.flac")
    # the cuts add up to the sides' music exactly, at the original resolution
    with wave.open(res.tracks[1].files[1]) as w:
        assert w.getsampwidth() == 3 and abs(w.getnframes() / RATE - (sides[0].tracks[1][1] - sides[0].tracks[1][0])) < 0.001
    log = open(res.log_path).read()
    assert "Side A" in log and "verified" in log and "USB Turntable" in log and "SHA-256" in log
    assert "all tracks saved and verified" in log
    assert os.path.exists(os.path.join(res.folder, "cover.jpg"))


def test_sources_from_pw_dump():
    dump = [
        {"type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Audio/Source", "node.name": "alsa_input.usb-AT_LP120XUSB",
            "node.description": "AT-LP120XUSB Analog Stereo", "device.bus": "usb"},
            "params": {"EnumFormat": [{"format": "S16LE", "rate": {"default": 48000, "alt1": 44100, "alt2": 48000}}]}}},
        {"type": "PipeWire:Interface:Node", "info": {"props": {
            "media.class": "Audio/Source", "node.name": "alsa_input.usb-Focusrite",
            "node.description": "Scarlett 2i2"},
            "params": {"EnumFormat": [{"format": "S32LE", "rate": {"default": 48000, "min": 44100, "max": 192000}}]}}},
        {"type": "PipeWire:Interface:Node", "info": {"props": {"media.class": "Audio/Sink", "node.name": "out"}}},
    ]
    s = cap.parse_sources(dump)
    assert [x.description for x in s] == ["AT-LP120XUSB Analog Stereo", "Scarlett 2i2"]
    assert s[0].usb and s[0].rates == [44100, 48000] and s[0].bits == 16 and s[0].best_rate == 48000
    assert s[1].rates == [44100, 48000, 88200, 96000, 176400, 192000] and s[1].bits == 32
    assert "16-bit" in s[0].label()


def test_recorder_writes_24bit_and_meters(tmp_path):
    fake = tmp_path / "pw-record"
    fake.write_text(f"""#!{sys.executable}
import sys, numpy as np, time
rate = 48000
t = np.arange(rate // 10) / rate
for k in range(30):
    x = (0.5 * np.sin(2 * np.pi * 1000 * t) * (2**31 - 1)).astype('<i4')
    if k == 5:
        x[:50] = 2**31 - 1
    sys.stdout.buffer.write(np.stack([x, x], axis=1).tobytes()); sys.stdout.flush()
    time.sleep(0.02)
time.sleep(5)
""")
    fake.chmod(0o755)
    rec = cap.Recorder("x", 48000, command=[str(fake)])
    out = tmp_path / "side.wav"
    rec.record(str(out))
    time.sleep(0.4)
    lv = rec.read_levels()
    assert 0.45 < max(lv.peak) <= 1.0
    for _ in range(100):
        if rec.read_levels().seconds >= 2.9:
            break
        time.sleep(0.05)
    path = rec.stop()
    assert path == str(out)
    r = an.analyze(path)
    assert r.bits == 24 and abs(r.seconds - 3.0) < 0.01 and r.clipped == 100
    assert -6.5 < max(r.peak_db) <= 0.01


def test_vinyl_search_sides():
    rel = {"id": 1234567, "title": "Rumours", "year": 1977, "artists": [{"name": "Fleetwood Mac"}],
           "labels": [{"name": "Warner Bros. Records", "catno": "BSK 3010"}],
           "formats": [{"name": "Vinyl"}],
           "tracklist": [{"position": "A1", "title": "Second Hand News"},
                         {"position": "A2", "title": "Dreams"},
                         {"position": "B1", "title": "Go Your Own Way"}]}
    m = vm.discogs_record(1234567, "", lambda u, h=None: rel)
    assert vm.sides(m) == {"A": [0, 1], "B": [2]} and m.tracks[2].position == "B1"
    found, err = vm.search("", "https://www.discogs.com/release/1234567-Rumours", "vinyl", "", lambda u, h=None: rel)
    assert found[0].album == "Rumours" and not err
    # MusicBrainz: only the vinyl medium, positions from its track numbers
    mb = {"id": "r1", "title": "Rumours", "artist-credit": [{"name": "Fleetwood Mac", "artist": {"id": "x"}}],
          "media": [{"format": "CD", "tracks": [{"number": "1", "title": "cd"}]},
                    {"format": "12\" Vinyl", "tracks": [{"number": "A1", "title": "Second Hand News"},
                                                         {"number": "B1", "title": "Go Your Own Way"}]}]}
    res = vm.musicbrainz_search("Fleetwood Mac", "Rumours", "vinyl",
                                lambda u, h=None: {"releases": [{"id": "r1"}]} if "/release?" in u else mb, pause=0)
    assert [t.position for t in res[0].tracks] == ["A1", "B1"]
    assert vm.side_of("B12") == "B" and vm.side_of("3") == "" and vm.side_of("CD1-2") == ""
    halves = AlbumMeta(tracks=[TrackMeta(str(i)) for i in range(5)])
    assert vm.sides(halves) == {"A": [0, 1, 2], "B": [3, 4]}


def test_cli_check_and_split(tmp_path, capsys, monkeypatch):
    import shutil
    if not shutil.which("flac"):
        pytest.skip("flac not installed")
    from verity import cli
    a = write_side(tmp_path / "A.wav", SIDE)
    assert cli.main(["vinyl", "check", a]) == 0
    assert "3 tracks" in capsys.readouterr().out
    monkeypatch.setenv("HOME", str(tmp_path))
    rc = cli.main(["vinyl", "split", a, "--artist", "Band", "--album", "Demo", "--tracks", "2",
                   "--out", str(tmp_path / "out")])
    out = capsys.readouterr().out
    assert rc == 0 and out.count("verified") == 2, out
    assert os.path.exists(tmp_path / "out" / "Band" / "0000 - Demo" / "02 - Track A2.flac")
