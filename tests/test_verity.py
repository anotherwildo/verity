import os
import random
import struct
import subprocess
import sys
import tempfile
import wave

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from verity import accuraterip as ar  # noqa: E402
from verity import ripper as rp  # noqa: E402
from verity.config import Config  # noqa: E402
from verity.metadata import AlbumMeta, TrackMeta, parse_xmcd  # noqa: E402
from verity.toc import TOC, Drive, Track, parse_paranoia_query  # noqa: E402


def make_toc(lengths, data_track=None):
    tracks, pos = [], 0
    for i, n in enumerate(lengths, 1):
        tracks.append(Track(i, pos, n))
        pos += n
    leadout = pos
    if data_track:
        pos += 11400
        tracks.append(Track(len(tracks) + 1, pos, data_track, audio=False))
        leadout = pos + data_track
    return TOC(tracks, leadout)


# ---------------------------------------------------------------- disc IDs vs libdiscid
def test_disc_ids_match_libdiscid():
    discid = pytest.importorskip("discid")
    rng = random.Random(1)
    for _ in range(50):
        lengths = [rng.randint(3000, 20000) for _ in range(rng.randint(1, 20))]
        toc = make_toc(lengths)
        d = discid.put(1, len(lengths), toc.leadout + 150, [t.start + 150 for t in toc.tracks])
        assert toc.musicbrainz_id() == d.id
        assert f"{toc.freedb_id():08x}" == d.freedb_id


def test_known_disc_vector():
    # vector from python-discid's own test-suite
    offsets = [150, 17510, 33275, 45910, 57805, 78310, 94650, 109580, 132010, 149160,
               165115, 177710, 203325, 215555, 235590]
    leadout = 258725
    tracks = [Track(i + 1, o - 150, (offsets[i + 1] if i + 1 < len(offsets) else leadout) - o)
              for i, o in enumerate(offsets)]
    toc = TOC(tracks, leadout - 150)
    assert toc.musicbrainz_id() == "TqvKjMu7dMliSfmVEBtrL7sBSno-"
    assert f"{toc.freedb_id():08x}" == "b60d770f"


def test_enhanced_cd_ids():
    toc = make_toc([20000, 20000], data_track=5000)
    assert toc.is_enhanced and len(toc.audio_tracks) == 2
    assert toc.audio_leadout == 40000
    id1, id2, _ = toc.accuraterip_ids()
    assert id1 == 0 + 20000 + 40000
    assert id2 == 1 * 1 + 20000 * 2 + 40000 * 3


# ---------------------------------------------------------------- AccurateRip CRCs
@pytest.mark.parametrize("first,last", [(False, False), (True, False), (False, True), (True, True)])
def test_ar_checksum_matches_reference(first, last):
    rng = np.random.default_rng(7)
    pcm = rng.integers(0, 2**32, size=588 * 12, dtype=np.uint32).astype("<u4").tobytes()
    assert ar.checksums(pcm, first, last) == ar.checksums_reference(pcm, first, last)


def test_ar_checksum_large_values_no_overflow():
    pcm = np.full(588 * 75 * 60 * 10, 0xFFFFFFFF, dtype="<u4").tobytes()   # 10 minutes
    v1, v2 = ar.checksums(pcm, False, False)
    n = len(pcm) // 4
    exact = sum(range(1, n + 1)) * 0xFFFFFFFF
    assert v1 == exact & 0xFFFFFFFF


def build_ar_response(toc, crcs, confidence=12, extra_pressing=True):
    id1, id2, cddb = toc.accuraterip_ids()
    out = b""
    pressings = [crcs] + ([[c ^ 0x5A5A for c in crcs]] if extra_pressing else [])
    for p in pressings:
        out += struct.pack("<BIII", len(p), id1, id2, cddb)
        for c in p:
            out += struct.pack("<BII", confidence, c, 0)
    return out


def test_ar_parse_and_verify():
    toc = make_toc([1000, 2000, 3000])
    raw = build_ar_response(toc, [1, 2, 3])
    resp = ar.parse_response(raw, 3)
    assert len(resp.pressings) == 2
    r = ar.verify_track(resp, 1, v1=0, v2=2)
    assert r.status == "accurate" and r.version == 2 and r.confidence == 12
    assert ar.verify_track(resp, 2, 9, 9).status == "mismatch"
    assert ar.verify_track(None, 0, 1, 1).status == "not_in_db"


def test_ar_url_format():
    toc = make_toc([10000, 12000])
    url = toc.accuraterip_url()
    assert url.startswith("http://www.accuraterip.com/accuraterip/")
    assert "/dBAR-002-" in url and url.endswith(".bin")


def test_drive_offset_matching():
    html = """<table><tr><td>HL-DT-ST - DVDRAM GH24NSD1</td><td>+6</td><td>12</td></tr>
              <tr><td>PIONEER - BD-RW   BDR-209D</td><td>+667</td><td>5</td></tr>
              <tr><td>ASUS - DRW-24D5MT</td><td>+6</td></tr></table>"""
    table = ar.parse_offset_table(html)
    assert table["PIONEER - BD-RW   BDR-209D"] == 667
    assert ar.match_drive_offset(table, "HL-DT-ST", "DVDRAM GH24NSD1")[0] == 6
    assert ar.match_drive_offset(table, "PIONEER ", "BD-RW   BDR-209D")[0] == 667
    assert ar.match_drive_offset(table, "Nobody", "XYZ") is None


# ---------------------------------------------------------------- parsers
def test_parse_paranoia_query():
    out = """
Table of contents (audio tracks only):
track        length               begin        copy pre ch
===========================================================
  1.    16503 [03:40.03]        0 [00:00.00]    no   no  2
  2.    17925 [03:59.00]    16503 [03:40.03]    no  yes  2
TOTAL   34428 [07:39.03]    (audio only)
"""
    t = parse_paranoia_query(out)
    assert [(x.number, x.start, x.length, x.pre_emphasis) for x in t] == \
           [(1, 0, 16503, False), (2, 16503, 17925, True)]


def test_parse_xmcd():
    lines = ["# xmcd", "DTITLE=Various / Hits", "DYEAR=1999", "DGENRE=Pop",
             "TTITLE0=Alpha / One", "TTITLE1=Beta / Two"]
    m = parse_xmcd(lines, 2)
    assert m.compilation and m.tracks[1].artist == "Beta" and m.tracks[1].title == "Two"


def test_expand_pattern():
    a = AlbumMeta(album="Live: At/Home?", album_artist="AC/DC", date="1991-04-01",
                  disc_number=2, disc_total=2)
    p = rp.expand_pattern("%albumartist%/%year% - %album%/%disc%%tracknumber% - %title%",
                          a, 3, "Song", "AC/DC")
    assert p == os.path.join("AC_DC", "1991 - Live_ At_Home_", "2-03 - Song")


# ---------------------------------------------------------------- full pipeline (fake drive)
class FakeReader:
    """Emulates cdparanoia reading a disc. `flaky` maps track -> number of bad reads."""

    def __init__(self, toc, flaky=None, skips=None):
        rng = np.random.default_rng(3)
        total = toc.leadout * 588
        self.disc = (rng.integers(-12000, 12000, size=total * 2, dtype=np.int16)).astype("<i2")
        self.flaky = dict(flaky or {})
        self.skips = set(skips or [])

    def describe(self):
        return "fake-paranoia"

    def read(self, track, out_wav, progress, cancel):
        a = track.start * 588 * 2
        b = (track.start + track.length) * 588 * 2
        data = self.disc[a:b].copy()
        stats = rp.ReadStats()
        if self.flaky.get(track.number, 0) > 0:
            self.flaky[track.number] -= 1
            data[random.randrange(len(data))] ^= 0x10          # one flipped bit
            stats.events["correction"] += 3
        if track.number in self.skips:
            stats.events["skip"] += 1
        with wave.open(out_wav, "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
            w.writeframes(data.tobytes())
        progress(0.5); progress(1.0)
        return stats

    def true_pcm(self, track):
        a = track.start * 588 * 2
        return self.disc[a:(track.start + track.length) * 588 * 2].tobytes()


def album_for(toc):
    return AlbumMeta(album="Test Album", album_artist="Test Artist", date="2001",
                     genre="Rock", mb_release_id="abc",
                     tracks=[TrackMeta(f"Song {t.number}", "Test Artist", "USABC0100001")
                             for t in toc.audio_tracks],
                     cover=b"\xff\xd8\xff\xe0fakejpeg", source="test")


@pytest.mark.parametrize("fmt", ["flac", "wav", "both"])
def test_full_rip(monkeypatch, fmt):
    toc = make_toc([300, 450, 200])
    reader = FakeReader(toc, flaky={2: 1})                    # track 2: first read is bad
    true_crcs = [ar.checksums(reader.true_pcm(t), i == 0, i == 2)[1]
                 for i, t in enumerate(toc.audio_tracks)]
    raw = build_ar_response(toc, true_crcs)
    monkeypatch.setattr(ar, "fetch", lambda t: ar.parse_response(raw, 3))

    with tempfile.TemporaryDirectory() as out:
        cfg = Config(output_dir=out, output_format=fmt)
        events = []
        res = rp.Ripper(cfg, toc, album_for(toc), Drive("/dev/fake", "VEND", "MODEL"), 6,
                        on_event=lambda k, **kw: events.append(k), reader=reader).run()
        assert res.all_ok, [(t.status, t.message) for t in res.tracks]
        for t in res.tracks:
            assert t.ar.status == "accurate"
            assert t.copy_crc == rp.crc32(reader.true_pcm(t.track))
        t2 = res.tracks[1]
        assert len(t2.crcs) == 3                              # bad test, good copy, good re-read
        files = os.listdir(res.album_dir)
        assert any(f.endswith(".log") for f in files) and any(f.endswith(".cue") for f in files)
        assert "cover.jpg" in files
        log = open(res.log_path).read()
        assert "3 of 3 tracks accurately ripped" in log and "No errors occurred" in log
        if fmt in ("flac", "both"):
            from mutagen.flac import FLAC
            f = FLAC(os.path.join(res.album_dir, "01 - Song 1.flac"))
            assert f["TITLE"] == ["Song 1"] and f["TRACKTOTAL"] == ["3"]
            assert f["ISRC"] == ["USABC0100001"] and len(f.pictures) == 1
            assert all(t.file_verified for t in res.tracks)
            dec = subprocess.run(["flac", "-d", "-c", "--silent", "--force-raw-format",
                                  "--endian=little", "--sign=signed",
                                  os.path.join(res.album_dir, "02 - Song 2.flac")],
                                 capture_output=True).stdout
            assert dec == reader.true_pcm(toc.tracks[1])
        if fmt in ("wav", "both"):
            from mutagen.wave import WAVE
            w = WAVE(os.path.join(res.album_dir, "03 - Song 3.wav"))
            assert str(w.tags["TIT2"]) == "Song 3"
            assert rp.read_pcm(os.path.join(res.album_dir, "03 - Song 3.wav")) == \
                reader.true_pcm(toc.tracks[2])


def test_unrecoverable_track_flagged(monkeypatch):
    toc = make_toc([300, 300])
    reader = FakeReader(toc, flaky={1: 99}, skips={1})       # never reads the same twice
    monkeypatch.setattr(ar, "fetch", lambda t: None)         # not in database
    with tempfile.TemporaryDirectory() as out:
        cfg = Config(output_dir=out, output_format="flac", max_attempts=3)
        res = rp.Ripper(cfg, toc, album_for(toc), Drive("/dev/fake"), 0, reader=reader).run()
        t1, t2 = res.tracks
        assert t1.status == "suspicious" and len(t1.crcs) == 3
        assert "test and copy CRCs differ" in t1.message
        assert t2.status == "ok" and t2.ar.status == "not_in_db"
        assert "There were errors" in open(res.log_path).read()


def test_skip_copy_when_accurate(monkeypatch):
    toc = make_toc([300, 300])
    reader = FakeReader(toc)
    crcs = [ar.checksums(reader.true_pcm(t), i == 0, i == 1)[1] for i, t in enumerate(toc.tracks)]
    raw = build_ar_response(toc, crcs, extra_pressing=False)
    monkeypatch.setattr(ar, "fetch", lambda t: ar.parse_response(raw, 2))
    with tempfile.TemporaryDirectory() as out:
        cfg = Config(output_dir=out, output_format="flac", skip_copy_if_accurate=True)
        res = rp.Ripper(cfg, toc, album_for(toc), Drive("/dev/fake"), 0, reader=reader).run()
        assert all(len(t.crcs) == 1 and t.status == "ok" for t in res.tracks)


def test_offline_accuraterip(monkeypatch):
    toc = make_toc([300])
    def boom(t):
        raise ar.ARLookupError("offline")
    monkeypatch.setattr(ar, "fetch", boom)
    with tempfile.TemporaryDirectory() as out:
        res = rp.Ripper(Config(output_dir=out, output_format="wav"), toc, album_for(toc),
                        Drive("/dev/fake"), 0, reader=FakeReader(toc)).run()
        assert res.all_ok and res.tracks[0].ar.status == "unavailable"


# ================================================================ gaps & hidden track
from verity.toc import apply_gaps, parse_cdrdao_toc  # noqa: E402

CDRDAO_TOC = """CD_DA

CATALOG "0724384260958"

// Track 1
TRACK AUDIO
NO COPY
NO PRE_EMPHASIS
TWO_CHANNEL_AUDIO
ISRC "GBAYE0000001"
FILE "data.wav" 0 00:10:00
START 00:04:00

// Track 2
TRACK AUDIO
NO COPY
NO PRE_EMPHASIS
TWO_CHANNEL_AUDIO
FILE "data.wav" 00:10:00 00:08:00
START 00:02:00
INDEX 00:03:00

// Track 3
TRACK AUDIO
TWO_CHANNEL_AUDIO
FILE "data.wav" 00:18:00 00:06:00
"""


def gap_toc():
    # track 1 has 4 s of hidden audio, track 2 a 2 s pre-gap and an index 02
    toc = TOC([Track(1, 300, 600), Track(2, 900, 450), Track(3, 1350, 450)], 1800)
    return apply_gaps(toc, CDRDAO_TOC)


def test_parse_cdrdao():
    infos, cat = parse_cdrdao_toc(CDRDAO_TOC)
    assert cat == "0724384260958"
    assert [(g.section_start, g.index01) for g in infos] == [(0, 300), (750, 900), (1350, 1350)]
    assert infos[1].indexes == [900 + 225] and infos[0].isrc == "GBAYE0000001"


def test_apply_gaps():
    toc = gap_toc()
    assert toc.gaps_detected and toc.has_htoa and toc.htoa_length == 300
    assert [t.pregap for t in toc.tracks] == [300, 150, 0]
    assert toc.tracks[1].indexes == [1125]
    assert toc.mcn == "0724384260958" and toc.tracks[0].isrc == "GBAYE0000001"


def test_apply_gaps_mismatched_track_count():
    toc = TOC([Track(1, 0, 1000)], 1000)
    with pytest.raises(Exception):
        apply_gaps(toc, CDRDAO_TOC)


def _cue_tracks(cue):
    return [ln.strip() for ln in cue.splitlines() if ln.strip().startswith(("FILE", "TRACK", "INDEX", "PREGAP"))]


def test_rip_with_htoa_and_gaps(monkeypatch):
    toc = gap_toc()
    reader = FakeReader(toc)
    crcs = [ar.checksums(reader.true_pcm(t), i == 0, i == 2)[1] for i, t in enumerate(toc.tracks)]
    raw = build_ar_response(toc, crcs)
    monkeypatch.setattr(ar, "fetch", lambda t: ar.parse_response(raw, 3))
    with tempfile.TemporaryDirectory() as out:
        cfg = Config(output_dir=out, output_format="flac")
        res = rp.Ripper(cfg, toc, album_for(toc), Drive("/dev/fake"), 0, reader=reader).run()
        assert res.all_ok
        h = res.tracks[0]
        assert h.track.number == 0 and h.files and h.ar.status == "hidden"
        assert os.path.basename(h.files[0]) == "00 - Hidden Track One Audio.flac"
        assert all(t.ar.status == "accurate" for t in res.tracks[1:])
        cue = open(os.path.join(res.album_dir, "Test Artist - Test Album.cue")).read()
        assert _cue_tracks(cue) == [
            'FILE "00 - Hidden Track One Audio.flac" WAVE', "TRACK 01 AUDIO", "INDEX 00 00:00:00",
            'FILE "01 - Song 1.flac" WAVE', "INDEX 01 00:00:00",
            "TRACK 02 AUDIO", "INDEX 00 00:06:00",          # last 2 s of the 8 s track-1 file
            'FILE "02 - Song 2.flac" WAVE', "INDEX 01 00:00:00", "INDEX 02 00:03:00",
            'FILE "03 - Song 3.flac" WAVE', "TRACK 03 AUDIO", "INDEX 01 00:00:00"]
        assert "CATALOG 0724384260958" in cue
        log = open(res.log_path).read()
        assert "Hidden track (HTOA) : 00:04.00 before track 1 — extracted" in log
        assert "Pre-gap length    00:02.00" in log
        from mutagen.flac import FLAC
        assert FLAC(h.files[0])["TRACKNUMBER"] == ["0"]


def test_silent_htoa_not_saved(monkeypatch):
    toc = gap_toc()
    reader = FakeReader(toc)
    reader.disc[:300 * 588 * 2] = 0                       # hidden area is digital silence
    monkeypatch.setattr(ar, "fetch", lambda t: None)
    with tempfile.TemporaryDirectory() as out:
        res = rp.Ripper(Config(output_dir=out, output_format="wav"), toc, album_for(toc),
                        Drive("/dev/fake"), 0, reader=reader).run()
        assert res.tracks[0].status == "skipped" and not res.tracks[0].files
        assert res.all_ok
        cue = open(os.path.join(res.album_dir, "Test Artist - Test Album.cue")).read()
        assert "PREGAP 00:04:00" in cue and "00 - Hidden" not in cue


def test_unreadable_htoa_does_not_fail_disc(monkeypatch):
    toc = gap_toc()
    reader = FakeReader(toc)
    orig = reader.read

    def read(track, *a):
        if track.number == 0:
            raise rp.RipError("drive refused to read before track 1")
        return orig(track, *a)
    reader.read = read
    monkeypatch.setattr(ar, "fetch", lambda t: None)
    with tempfile.TemporaryDirectory() as out:
        res = rp.Ripper(Config(output_dir=out, output_format="wav"), toc, album_for(toc),
                        Drive("/dev/fake"), 0, reader=reader).run()
        assert res.tracks[0].status == "skipped" and res.all_ok
        assert "could not read" in open(res.log_path).read()


FAKE_PARANOIA = r'''#!/usr/bin/env python3
import json, os, re, sys, wave
args = sys.argv[1:]
open(os.environ["FAKE_ARGS"], "a").write(json.dumps(args) + "\n")
span, out = args[-2], args[-1]
disc = open(os.environ["FAKE_DISC"], "rb").read()
starts = json.loads(os.environ["FAKE_STARTS"])          # track number -> [start, length]
def pos(tok):
    m = re.fullmatch(r"(\d+)(?:\[(\d+):(\d+):(\d+)\.(\d+)\])?", tok)
    trk, h, mi, s, f = m.groups()
    base = starts[trk][0] if trk != "0" else 0
    if h is None:
        return base, int(trk)
    return base + ((int(h) * 60 + int(mi)) * 60 + int(s)) * 75 + int(f), None
a, b = span.split("-")
start, ta = pos(a)
end, tb = pos(b)
if tb is not None:                       # plain "N-N": whole track
    end = starts[b][0] + starts[b][1] - 1
for sec in range(start, end + 1, 50):
    sys.stderr.write("##: 0 [read] @ %d\n" % (sec * 1176))
sys.stderr.write("##: 4 [correction] @ %d\n" % (start * 1176))
with wave.open(out, "wb") as w:
    w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
    w.writeframes(disc[start * 2352:(end + 1) * 2352])
sys.stderr.write("##: -1 [finished] @ %d\n" % (end * 1176))
'''


def test_paranoia_reader_command_lines(monkeypatch, tmp_path, as_tool):
    import json
    toc = gap_toc()
    fake = FakeReader(toc)
    bindir = tmp_path / "bin"; bindir.mkdir()
    script = bindir / "cdparanoia"
    script.write_text(FAKE_PARANOIA); script.chmod(0o755); as_tool(script)
    (tmp_path / "disc.raw").write_bytes(fake.disc.tobytes())
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DISC", str(tmp_path / "disc.raw"))
    monkeypatch.setenv("FAKE_ARGS", str(tmp_path / "args.log"))
    monkeypatch.setenv("FAKE_STARTS", json.dumps({str(t.number): [t.start, t.length]
                                                  for t in toc.tracks}))
    monkeypatch.setattr(ar, "fetch", lambda t: None)
    cfg = Config(output_dir=str(tmp_path / "out"), output_format="flac", never_skip_retries=20)
    progress = []
    res = rp.Ripper(cfg, toc, album_for(toc), Drive("/dev/sr9"), 6,
                    on_event=lambda k, **kw: progress.append(kw.get("fraction"))
                    if k == "progress" else None).run()
    assert res.all_ok, [(t.status, t.message) for t in res.tracks]
    calls = [json.loads(x) for x in open(tmp_path / "args.log")]
    assert calls[0][:6] == ["-d", "/dev/sr9", "-O", "6", "-e", "-w"]
    assert "--never-skip=20" in calls[0]
    assert calls[0][-2] == "0[00:00:00.00]-0[00:00:03.74]"   # sectors 0..299
    assert calls[2][-2] == "1-1"
    assert any(f and 0 < f < 1 for f in progress)
    assert res.tracks[0].files and res.tracks[1].stats[0].events["correction"] == 1
    for t in res.tracks:
        assert t.copy_crc == rp.crc32(fake.true_pcm(t.track))


# ---------------------------------------------------------------- finding CDs by name, covers
from verity import metadata as md  # noqa: E402


def _mb_release(rid, n):
    return {"id": rid, "title": "Kind of Blue", "date": "1997", "country": "US",
            "artist-credit": [{"name": "Miles Davis", "artist": {"id": "a1"}}],
            "label-info": [{"label": {"name": "Columbia"}, "catalog-number": "CK 64935"}],
            "release-group": {"id": "rg1"},
            "media": [{"position": 1, "discs": [], "tracks": [
                {"id": f"t{i}", "title": f"Song {i}", "recording": {"id": f"r{i}"}} for i in range(n)]}]}


def test_musicbrainz_search_by_name():
    toc = make_toc([20000] * 5)
    urls = []

    def fetch(url, headers=None):
        urls.append(url)
        if "/release?" in url:
            return {"releases": [{"id": "good"}, {"id": "wrong-count"}]}
        return _mb_release(url.split("/release/")[1].split("?")[0], 5 if "good" in url else 9)
    found = md.musicbrainz_search(toc, "Miles Davis", "Kind of Blue", fetch, pause=0)
    assert [m.mb_release_id for m in found] == ["good"]
    assert found[0].album == "Kind of Blue" and found[0].tracks[4].title == "Song 4"
    assert "tracks%3A5" in urls[0] and "Miles+Davis" in urls[0]


DISCOGS = {"id": 249504, "title": "Kind Of Blue", "year": 1997, "released": "1997-00-00",
           "country": "US", "styles": ["Modal"], "genres": ["Jazz"],
           "artists": [{"name": "Miles Davis (2)", "join": ""}],
           "labels": [{"name": "Columbia", "catno": "CK 64935"}],
           "identifiers": [{"type": "Barcode", "value": "0 7464-64935-2 3"}],
           "images": [{"type": "secondary", "uri": "https://i.discogs.com/back.jpg"},
                      {"type": "primary", "uri": "https://i.discogs.com/front.jpg"}],
           "tracklist": [{"position": "1", "title": "So What", "type_": "track"},
                         {"position": "", "title": "Bonus", "type_": "heading"},
                         {"position": "2", "title": "Freddie Freeloader", "type_": "track",
                          "artists": [{"name": "Miles Davis Sextet"}]}]}


def test_discogs_release_and_links():
    toc = make_toc([20000] * 2)
    assert md.discogs_release_id("https://www.discogs.com/release/249504-Miles-Davis-Kind-Of-Blue") == 249504
    assert md.discogs_release_id("[r249504]") == 249504 and md.discogs_release_id("249504") == 249504
    seen = {}

    def fetch(url, headers=None):
        seen["url"], seen["headers"] = url, headers
        return DISCOGS
    m = md.discogs_release(249504, toc, "", fetch)
    assert (m.album, m.album_artist, m.date, m.genre, m.label, m.catalog, m.barcode) == (
        "Kind Of Blue", "Miles Davis", "1997", "Modal", "Columbia", "CK 64935", "074646493523")
    assert [t.title for t in m.tracks] == ["So What", "Freddie Freeloader"]
    assert m.tracks[1].artist == "Miles Davis Sextet" and m.extra_cover_url.endswith("front.jpg")
    assert seen["headers"] == {}
    found, errors = md.search_by_name(toc, "", "https://www.discogs.com/release/249504", "", fetch)
    assert found[0].source == "Discogs" and not errors


def test_discogs_multi_disc_picks_matching_disc():
    rel = dict(DISCOGS, tracklist=[{"position": f"1-{i}", "title": f"A{i}"} for i in range(1, 4)]
               + [{"position": f"2-{i}", "title": f"B{i}"} for i in range(1, 6)])
    m = md.discogs_release(1, make_toc([20000] * 5), "", lambda u, h=None: rel)
    assert m.disc_number == 2 and m.disc_total == 2 and m.tracks[0].title == "B1"


def test_discogs_search_needs_token():
    toc = make_toc([20000] * 2)
    with pytest.raises(md.LookupError_):
        md.discogs_search(toc, "Miles Davis", "Kind of Blue", "")

    def fetch(url, headers=None):
        assert headers == {"Authorization": "Discogs token=tok"}
        if "database/search" in url:
            assert "release_title=Kind+of+Blue" in url and "format=CD" in url
            return {"results": [{"id": 249504}]}
        return DISCOGS
    assert [m.album for m in md.discogs_search(toc, "Miles Davis", "Kind of Blue", "tok", fetch)] == ["Kind Of Blue"]


def test_cover_fallbacks():
    meta = AlbumMeta(album="Kind of Blue", album_artist="Miles Davis", source="GnuDB")
    jpeg = (b"\xff\xd8\xff" + b"x" * 10, "image/jpeg")

    def fetch(url, headers=None):
        if "itunes" in url:
            return {"results": [{"collectionName": "Something Else", "artistName": "X"},
                                {"collectionName": "Kind of Blue (Legacy Edition)", "artistName": "Miles Davis",
                                 "artworkUrl100": "https://is1.mzstatic.com/a/100x100bb.jpg"}]}
        return {"data": []}
    got = []
    src = md.fetch_cover_anywhere(meta, fetch=fetch, get_image=lambda u: got.append(u) or jpeg)
    assert src == "iTunes" and got == ["https://is1.mzstatic.com/a/1200x1200bb.jpg"] and meta.cover == jpeg[0]
    meta2 = AlbumMeta(album="Kind of Blue", album_artist="Miles Davis", extra_cover_url="https://i.discogs.com/f.jpg")
    assert md.fetch_cover_anywhere(meta2, fetch=fetch, get_image=lambda u: jpeg) == "Discogs"
    deez = AlbumMeta(album="Kind of Blue", album_artist="Miles Davis")
    assert md.fetch_cover_anywhere(deez, fetch=lambda u, h=None: {"results": []} if "itunes" in u else
                                   {"data": [{"title": "Kind of Blue", "cover_xl": "https://d/x.jpg"}]},
                                   get_image=lambda u: jpeg) == "Deezer"
    assert md.fetch_cover_anywhere(AlbumMeta.blank(make_toc([20000])), fetch=fetch, get_image=lambda u: jpeg) == ""


_QAPP = None


def test_gui_fills_tags_from_lookup(monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HOME", str(tmp_path))
    from PyQt6.QtWidgets import QApplication
    global _QAPP
    _QAPP = QApplication.instance() or QApplication([])
    from verity import gui
    w = gui.MainWindow()
    w.toc = make_toc([20000] * 2)
    album = AlbumMeta(album="Kind Of Blue", album_artist="Miles Davis", source="MusicBrainz",
                      tracks=[TrackMeta("So What", "Miles Davis"), TrackMeta("Freddie Freeloader", "Miles Davis")])
    monkeypatch.setattr(w, "find_cover", lambda a: None)
    monkeypatch.setattr(w, "maybe_auto_rip", lambda: None)
    w.on_lookup(([album], []))
    assert w.f_album.text() == "Kind Of Blue" and w.f_artist.text() == "Miles Davis"
    assert w.table.item(0, gui.COL_TITLE).text() == "So What"
    w.close()


def test_old_rip_database_address_is_moved(tmp_path, monkeypatch):
    import json
    from verity import config
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"veritydb_url": "https://verity-db.wildos-world.workers.dev/"}))
    monkeypatch.setattr(config, "CONFIG_FILE", str(f))
    assert config.Config.load().veritydb_url == "https://verity-db.williammaitland.net"
    f.write_text(json.dumps({"veritydb_url": "https://my-own.example.org"}))
    assert config.Config.load().veritydb_url == "https://my-own.example.org"
