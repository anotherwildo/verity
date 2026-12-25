"""Video disc support: disc structures, TheDiscDB hash, MakeMKV parsing, identification,
naming/tagging, and full rips through a stand-in `makemkvcon`."""
import json
import os
import shutil
import struct
import subprocess
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from verity.config import Config  # noqa: E402
from verity.video import disc as vd  # noqa: E402
from verity.video import identify as vi  # noqa: E402
from verity.video import makemkv as mk  # noqa: E402
from verity.video import naming as vn  # noqa: E402
from verity.video.ffmpeg import FFmpegBackend, chapters_text  # noqa: E402
from verity.video.identify import Identity, TitlePlan  # noqa: E402
from verity.video.ripper import VideoRipper, duration_ok  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


# ---------------------------------------------------------------- builders
def bcd(n):
    return (n // 10) << 4 | (n % 10)


def dvd_time_bytes(seconds, frames=0, ntsc=True):
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return bytes([bcd(h), bcd(m), bcd(s), (0xC0 if ntsc else 0x40) | bcd(frames)])


def make_dvd(root, titles):
    """titles: list of (vts_number, [pgc seconds…], n_ptts).  Writes minimal IFO files."""
    vts_dir = os.path.join(root, "VIDEO_TS")
    os.makedirs(vts_dir)
    # VMG: TT_SRPT in sector 1
    vmg = bytearray(4096)
    vmg[0:12] = b"DVDVIDEO-VMG"
    struct.pack_into(">I", vmg, 0xC4, 1)
    struct.pack_into(">H", vmg, 2048, len(titles))
    by_vts = {}
    for i, (vtsn, pgcs, nptt) in enumerate(titles):
        by_vts.setdefault(vtsn, []).append((pgcs, nptt))
        ttn = len(by_vts[vtsn])
        e = 2048 + 8 + i * 12
        vmg[e + 1] = 1
        struct.pack_into(">H", vmg, e + 2, nptt)
        vmg[e + 6], vmg[e + 7] = vtsn, ttn
    open(os.path.join(vts_dir, "VIDEO_TS.IFO"), "wb").write(vmg)
    open(os.path.join(vts_dir, "VIDEO_TS.BUP"), "wb").write(vmg)
    for vtsn, tlist in by_vts.items():
        vts = bytearray(3 * 2048)
        vts[0:12] = b"DVDVIDEO-VTS"
        struct.pack_into(">I", vts, 0xC8, 1)      # PTT_SRPT sector 1
        struct.pack_into(">I", vts, 0xCC, 2)      # PGCI sector 2
        ptt, pgci = 2048, 4096
        struct.pack_into(">H", vts, ptt, len(tlist))
        # PTT tables after the offset table
        off = 8 + 4 * len(tlist)
        all_pgcs, pgc_no = [], 0
        for k, (pgcs, nptt) in enumerate(tlist):
            struct.pack_into(">I", vts, ptt + 8 + 4 * k, off)
            numbers = []
            for sec in pgcs:
                pgc_no += 1
                numbers.append(pgc_no)
                all_pgcs.append(sec)
            for c in range(nptt):
                struct.pack_into(">HH", vts, ptt + off, numbers[min(c, len(numbers) - 1)], c + 1)
                off += 4
        struct.pack_into(">H", vts, pgci, len(all_pgcs))
        body = 8 + 8 * len(all_pgcs)
        for n, sec in enumerate(all_pgcs):
            struct.pack_into(">I", vts, pgci + 8 + n * 8 + 4, body)
            vts[pgci + body + 3] = 5              # cells
            vts[pgci + body + 4:pgci + body + 8] = dvd_time_bytes(sec)
            body += 16
        open(os.path.join(vts_dir, f"VTS_{vtsn:02d}_0.IFO"), "wb").write(vts)
    return root


def mpls_bytes(clips, marks=()):
    """clips: [(name, in_sec, out_sec)], marks: [(item, sec)]"""
    items = b""
    for name, a, b in clips:
        body = name.encode() + b"M2TS" + b"\x00\x01" + b"\x00" + struct.pack(">II", int(a * 45000), int(b * 45000))
        body += b"\x00" * 12
        items += struct.pack(">H", len(body)) + body
    playlist = struct.pack(">IHHH", 6 + len(items), 0, len(clips), 0) + items
    mk_ = struct.pack(">IH", 2 + 14 * len(marks), len(marks))
    for item, sec in marks:
        a = clips[item][1]
        mk_ += struct.pack(">BBHIHI", 0, 1, item, int((a + sec) * 45000), 0x1011, 0)
    pl_start = 40
    mark_start = pl_start + len(playlist)
    head = b"MPLS0200" + struct.pack(">III", pl_start, mark_start, 0)
    head += b"\x00" * (pl_start - len(head))
    return head + playlist + mk_


def make_bluray(root, playlists, stream_sizes, uhd=False):
    bd = os.path.join(root, "BDMV")
    for d in ("PLAYLIST", "STREAM", "META/DL"):
        os.makedirs(os.path.join(bd, d))
    open(os.path.join(bd, "index.bdmv"), "wb").write(b"INDX0300" if uhd else b"INDX0200")
    for number, data in playlists.items():
        open(os.path.join(bd, "PLAYLIST", f"{number:05d}.mpls"), "wb").write(data)
    for name, size in stream_sizes.items():
        with open(os.path.join(bd, "STREAM", name), "wb") as fh:
            fh.truncate(size)
    open(os.path.join(bd, "META/DL/bdmt_eng.xml"), "w").write(
        '<disclib><di:discInfo><di:title><di:name>Test Show &amp; Co: Season 1</di:name>'
        '</di:title></di:discInfo></disclib>')
    return root


# ---------------------------------------------------------------- disc structures
def test_detect_kind_and_title(tmp_path):
    root = make_bluray(str(tmp_path / "bd"), {1: mpls_bytes([("00001", 0, 60)])},
                       {"00001.m2ts": 10})
    assert vd.detect_kind(root) == "bluray"
    assert vd.bluray_title(root) == "Test Show & Co: Season 1"
    uhd = make_bluray(str(tmp_path / "uhd"), {1: mpls_bytes([("00001", 0, 60)])},
                      {"00001.m2ts": 10}, uhd=True)
    assert vd.detect_kind(uhd) == "uhd"
    dvd = make_dvd(str(tmp_path / "dvd"), [(1, [600], 3)])
    assert vd.detect_kind(dvd) == "dvd"
    os.makedirs(tmp_path / "data")
    assert vd.detect_kind(str(tmp_path / "data")) is None


def test_dvd_ifo_titles(tmp_path):
    root = make_dvd(str(tmp_path / "dvd"), [(1, [5849], 30), (2, [196], 2), (2, [247, 60], 2)])
    titles = vd.read_dvd_titles(root)
    assert [t.index for t in titles] == [1, 2, 3]
    assert [t.source_file for t in titles] == ["01", "02", "03"]
    assert titles[0].duration == pytest.approx(5849, abs=0.01)
    assert titles[0].chapters == 30 and titles[0].duration_str == "1:37:29"
    assert titles[2].duration == pytest.approx(307, abs=0.01)   # two PGCs summed


def test_dvd_time_pal_frames():
    assert vd.dvd_time(dvd_time_bytes(61, 12, ntsc=False), 0) == pytest.approx(61.48)


def test_mpls_parsing_and_chapters():
    p = vd.parse_mpls(mpls_bytes([("00010", 10, 70), ("00011", 0, 30)],
                                 marks=[(0, 0), (0, 25), (1, 0), (1, 10)]), 5)
    assert p.clips == ["00010", "00011"]
    assert p.duration == pytest.approx(90)
    assert p.chapter_times == [0, 25, 60, 70]
    text = chapters_text(p.chapter_times)
    assert "CHAPTER03=00:01:00.000" in text and "CHAPTER04NAME=Chapter 04" in text


def test_bluray_titles_dedupe_and_sizes(tmp_path):
    pls = {
        800: mpls_bytes([("00100", 0, 2700)]),
        801: mpls_bytes([("00101", 0, 2650)]),
        802: mpls_bytes([("00100", 0, 2700), ("00101", 0, 2650)]),   # play all
        900: mpls_bytes([("00100", 0, 2700)]),                       # duplicate of 800
        3: mpls_bytes([("00005", 0, 30)]),                           # too short
    }
    root = make_bluray(str(tmp_path / "bd"), pls,
                       {"00100.m2ts": 5000, "00101.m2ts": 7000, "00005.m2ts": 1})
    titles = vd.read_bluray_titles(root, min_length=120)
    assert [t.source_file for t in titles] == ["00800.mpls", "00801.mpls", "00802.mpls"]
    assert titles[2].segment_map == "100,101" and titles[2].size == 12000
    assert vi.is_play_all(titles[2], titles) and not vi.is_play_all(titles[0], titles)


# TheDiscDB's own value for a real DVD ("13 Going on 30", 2004 special edition): the MD5 of
# the VIDEO_TS file sizes in name order.  Sizes come from TheDiscDB's scan log for that disc.
# The files are created sparse, so the test costs no disk space.
DVD_FILES = (
    "VIDEO_TS.IFO=38912 VIDEO_TS.VOB=10436608 VIDEO_TS.BUP=38912 VTS_01_0.IFO=18432 "
    "VTS_01_0.VOB=34816 VTS_01_1.VOB=104185856 VTS_01_0.BUP=18432 VTS_02_0.IFO=24576 "
    "VTS_02_0.VOB=34816 VTS_02_1.VOB=361576448 VTS_02_0.BUP=24576 VTS_03_0.IFO=20480 "
    "VTS_03_0.VOB=34816 VTS_03_1.VOB=148250624 VTS_03_0.BUP=20480 VTS_04_0.IFO=20480 "
    "VTS_04_0.VOB=34816 VTS_04_1.VOB=200007680 VTS_04_0.BUP=20480 VTS_05_0.IFO=20480 "
    "VTS_05_0.VOB=34816 VTS_05_1.VOB=156704768 VTS_05_0.BUP=20480 VTS_06_0.IFO=73728 "
    "VTS_06_0.VOB=96851968 VTS_06_1.VOB=1073739776 VTS_06_2.VOB=1073739776 "
    "VTS_06_3.VOB=1073739776 VTS_06_4.VOB=729681920 VTS_06_0.BUP=73728 VTS_07_0.IFO=20480 "
    "VTS_07_0.VOB=34816 VTS_07_1.VOB=245868544 VTS_07_0.BUP=20480 VTS_08_0.IFO=30720 "
    "VTS_08_0.VOB=34816 VTS_08_1.VOB=600647680 VTS_08_0.BUP=30720 VTS_09_0.IFO=20480 "
    "VTS_09_0.VOB=34816 VTS_09_1.VOB=171755520 VTS_09_0.BUP=20480 VTS_10_0.IFO=18432 "
    "VTS_10_0.VOB=34816 VTS_10_1.VOB=105592832 VTS_10_0.BUP=18432 VTS_11_0.IFO=18432 "
    "VTS_11_0.VOB=34816 VTS_11_1.VOB=31983616 VTS_11_0.BUP=18432 VTS_12_0.IFO=26624 "
    "VTS_12_0.VOB=180080640 VTS_12_1.VOB=397312 VTS_12_0.BUP=26624 VTS_13_0.IFO=18432 "
    "VTS_13_0.VOB=34816 VTS_13_1.VOB=20627456 VTS_13_0.BUP=18432 VTS_14_0.IFO=18432 "
    "VTS_14_0.VOB=34816 VTS_14_1.VOB=15335424 VTS_14_0.BUP=18432 VTS_15_0.IFO=18432 "
    "VTS_15_0.VOB=78458880 VTS_15_1.VOB=274432 VTS_15_0.BUP=18432 VTS_16_0.IFO=18432 "
    "VTS_16_0.VOB=34816 VTS_16_1.VOB=13053952 VTS_16_0.BUP=18432 VTS_17_0.IFO=18432 "
    "VTS_17_0.VOB=34816 VTS_17_1.VOB=59748352 VTS_17_0.BUP=18432 VTS_18_0.IFO=18432 "
    "VTS_18_0.VOB=34816 VTS_18_1.VOB=103139328 VTS_18_0.BUP=18432 VTS_19_0.IFO=18432 "
    "VTS_19_0.VOB=34816 VTS_19_1.VOB=94709760 VTS_19_0.BUP=18432 VTS_20_0.IFO=18432 "
    "VTS_20_0.VOB=34816 VTS_20_1.VOB=57440256 VTS_20_0.BUP=18432 VTS_21_0.IFO=18432 "
    "VTS_21_0.VOB=34816 VTS_21_1.VOB=101607424 VTS_21_0.BUP=18432 VTS_22_0.IFO=18432 "
    "VTS_22_0.VOB=34816 VTS_22_1.VOB=89413632 VTS_22_0.BUP=18432 VTS_23_0.IFO=18432 "
    "VTS_23_0.VOB=34816 VTS_23_1.VOB=67780608 VTS_23_0.BUP=18432 VTS_24_0.IFO=18432 "
    "VTS_24_0.VOB=34816 VTS_24_1.VOB=64081920 VTS_24_0.BUP=18432 VTS_25_0.IFO=18432 "
    "VTS_25_0.VOB=34816 VTS_25_1.VOB=103208960 VTS_25_0.BUP=18432 VTS_26_0.IFO=18432 "
    "VTS_26_0.VOB=34816 VTS_26_1.VOB=9658368 VTS_26_0.BUP=18432 VTS_27_0.IFO=18432 "
    "VTS_27_0.VOB=34816 VTS_27_1.VOB=376832 VTS_27_0.BUP=18432 "
)


def test_content_hash_algorithm(tmp_path):
    sizes = [503808, 761856, 522240]
    want = __import__("hashlib").md5(b"".join(struct.pack("<q", s) for s in sizes)).hexdigest().upper()
    assert vd.content_hash_of(sizes) == want
    bd = make_bluray(str(tmp_path / "bd"), {1: mpls_bytes([("00057", 0, 9)])},
                     {"00060.m2ts": 522240, "00057.m2ts": 503808, "00058.m2ts": 761856})
    open(os.path.join(bd, "BDMV/STREAM/readme.txt"), "w").write("not a stream")
    assert vd.content_hash(bd, "bluray") == want      # sorted by name, .m2ts only


def test_content_hash_matches_thediscdb_dvd(tmp_path):
    d = tmp_path / "VIDEO_TS"
    d.mkdir()
    for item in DVD_FILES.split():
        name, size = item.split("=")
        with open(d / name, "wb") as fh:
            fh.truncate(int(size))
    assert vd.content_hash(str(tmp_path), "dvd") == "18C000EBB037DE09A28A22ACD22EB6FC"


# ---------------------------------------------------------------- MakeMKV output
ROBOT = textwrap.dedent('''\
    MSG:1005,0,1,"MakeMKV v1.18.1 linux(x64-release) started","%1 started","MakeMKV v1.18.1 linux(x64-release)"
    TCOUNT:3
    CINFO:1,6209,"Blu-ray disc"
    CINFO:2,0,"Test Show: Season 1: Disc 1"
    CINFO:32,0,"TESTSHOW_S1D1"
    TINFO:0,2,0,"Test Show: Season 1: Disc 1"
    TINFO:0,8,0,"7"
    TINFO:0,9,0,"0:58:06"
    TINFO:0,11,0,"12947939328"
    TINFO:0,16,0,"00763.mpls"
    TINFO:0,26,0,"262"
    SINFO:0,1,1,6202,"Audio"
    SINFO:0,1,30,0,"DTS-HD MA Surround 5.1 English"
    SINFO:0,2,1,6203,"Subtitles"
    SINFO:0,2,30,0,"PGS English"
    TINFO:1,9,0,"0:48:12"
    TINFO:1,11,0,"10456940544"
    TINFO:1,16,0,"00764.mpls"
    TINFO:1,26,0,"274"
    TINFO:2,9,0,"1:46:18"
    TINFO:2,16,0,"00800.mpls"
    TINFO:2,26,0,"262,274"
    ''')


def test_parse_makemkv_info():
    info = mk.parse_info(ROBOT.splitlines())
    assert info.name == "Test Show: Season 1: Disc 1" and info.volume == "TESTSHOW_S1D1"
    assert [t.index for t in info.titles] == [0, 1, 2]
    t = info.titles[0]
    assert t.duration == 3486 and t.size == 12947939328 and t.chapters == 7
    assert t.source_file == "00763.mpls" and t.segment_map == "262"
    assert "DTS-HD MA" in t.streams and "PGS English" in t.streams
    assert vi.is_play_all(info.titles[2], info.titles)


def test_split_robot_handles_commas_in_quotes():
    kind, f = mk.split_robot('MSG:3307,0,2,"File 00001.mpls, again","x"')
    assert kind == "MSG" and f[3] == "File 00001.mpls, again"


def test_classify_messages():
    r = mk.RipReport()
    mk.classify_messages([
        "Loaded content hash table, will verify integrity of M2TS files.",
        "Error 'Scsi error - MEDIUM ERROR:L-EC UNCORRECTABLE ERROR' occurred while reading "
        "'/BDMV/STREAM/00262.m2ts' at offset '1234'",
        "1 titles saved",
    ], r)
    assert r.hash_checked and len(r.errors) == 1 and r.saved == 1 and r.failed == 0
    r2 = mk.RipReport()
    mk.classify_messages(["Hash check failed for file 00262.m2ts at offset 6144",
                          "Copy complete. 0 titles saved, 1 failed."], r2)
    assert r2.hash_failures == 1 and r2.failed == 1 and not r2.ok


# ---------------------------------------------------------------- identification
def _discdb_response(hash_):
    return {"data": {"mediaItems": {"nodes": [{
        "title": "Test Show", "year": 2008, "type": "Series", "externalids": {"tmdb": "1396"},
        "releases": [{"title": "The Complete Series (Blu-ray)", "discs": [
            {"index": 2, "name": "Season 1 Disc 2", "format": "Blu-ray",
             "contentHash": "OTHER", "titles": []},
            {"index": 1, "name": "Season 1 Disc 1", "format": "Blu-ray", "contentHash": hash_,
             "titles": [
                 {"index": 0, "duration": "0:58:06", "sourceFile": "00763.mpls", "segmentMap": "262",
                  "item": {"title": "Pilot", "season": "1", "episode": "1", "type": "Episode"}},
                 {"index": 1, "duration": "0:48:12", "sourceFile": "00764.mpls", "segmentMap": "274",
                  "item": {"title": "Cat's in the Bag...", "season": "1", "episode": "2",
                           "type": "Episode"}},
                 {"index": 2, "duration": "0:04:10", "sourceFile": "00900.mpls", "segmentMap": "300",
                  "item": {"title": "Gag Reel", "type": "DeletedScene"}},
                 {"index": 3, "duration": "1:46:18", "sourceFile": "00800.mpls",
                  "segmentMap": "262,274"},
             ]}]}]}]}}}


def test_discdb_lookup_and_mapping():
    calls = []

    def fake(url, body=None, headers=None, timeout=20):
        calls.append((url, body))
        return _discdb_response(body["variables"]["hash"])

    idents = vi.discdb_lookup("ABC123", fetch=fake)
    assert calls[0][0] == vi.DISCDB_URL and len(idents) == 1
    ident = idents[0]
    assert ident.is_series and ident.tmdb_id == "1396" and ident.disc_name == "Season 1 Disc 1"
    # MakeMKV numbered the titles differently (it hid a short one): match on source file
    titles = mk.parse_info(ROBOT.splitlines()).titles
    titles.append(vd.VideoTitle(7, 250, source_file="00900.mpls", segment_map="300"))
    vi.apply_discdb(ident, titles)
    assert ident.plans[0].describe() == "S01E01 Pilot"
    assert ident.plans[1].episode == 2 and ident.plans[1].name == "Cat's in the Bag..."
    assert ident.plans[2].kind == "skip"                      # play all
    assert ident.plans[7].kind == "extra" and ident.plans[7].extra_folder == "deleted scenes"
    assert ident.season == 1


def test_discdb_errors_raise():
    with pytest.raises(RuntimeError):
        vi.discdb_lookup("X", fetch=lambda *a, **k: {"errors": [{"message": "boom"}]})


def test_tmdb_search_and_episodes():
    seen = []

    def fake(url, body=None, headers=None, timeout=20):
        seen.append((url, headers))
        if "/search/movie" in url:
            return {"results": [{"id": 1, "title": "Heat", "release_date": "1995-12-15",
                                 "popularity": 20}]}
        if "/search/tv" in url:
            return {"results": [{"id": 2, "name": "Heat (TV)", "first_air_date": "2001-01-01",
                                 "popularity": 50}]}
        return {"episodes": [{"episode_number": 1, "name": "One"},
                             {"episode_number": 2, "name": "Two"}]}

    res = vi.tmdb_search("heat", "k" * 32, fetch=fake)
    assert [r.title for r in res] == ["Heat (TV)", "Heat"]       # by popularity
    assert "api_key=" in seen[0][0] and not seen[0][1]
    vi.tmdb_search("heat", "j" * 200, fetch=fake)
    assert seen[-1][1]["Authorization"].startswith("Bearer ")     # v4 token
    names = vi.tmdb_episodes("2", 1, "k" * 32, fetch=fake)
    plans = {1: TitlePlan("episode", "", 1, 1, 1), 2: TitlePlan("episode", "", 1, 2, 3)}
    names[3] = "Three"
    vi.apply_episode_names(plans, names)
    assert plans[1].name == "One" and plans[2].name == "Two / Three"


def test_guess_plans():
    t = [vd.VideoTitle(1, 2700, segment_map="10"), vd.VideoTitle(2, 2650, segment_map="11"),
         vd.VideoTitle(3, 2720, segment_map="12"), vd.VideoTitle(4, 8070, segment_map="10,11,12"),
         vd.VideoTitle(5, 600, segment_map="13")]
    plans = vi.guess_plans(t, is_series=True, season=2, first_episode=5)
    assert [plans[i].describe() for i in (1, 2, 3)] == ["S02E05 Episode 5", "S02E06 Episode 6",
                                                         "S02E07 Episode 7"]
    assert plans[4].kind == "skip"                                 # "play all"
    assert plans[5].kind == "extra" and plans[5].name == "Extra 1"  # kept, not dropped
    assert vi.guess_plans(t, True, 2, 5, extras=False)[5].kind == "skip"
    movie = vi.guess_plans([vd.VideoTitle(1, 6000), vd.VideoTitle(2, 7000), vd.VideoTitle(3, 300)],
                           is_series=False)
    assert movie[2].kind == "main" and movie[1].kind == "extra" and movie[3].kind == "extra"


def test_guess_plans_doctor_who_style_disc():
    """Four 25-minute parts, a 50-minute double episode, a copy of part 1, a 25-minute
    documentary (looks like an episode: the AI step sorts that out) and short extras."""
    T = vd.VideoTitle
    t = [T(1, 1490, 1_000_000_000), T(2, 1475, 990_000_000), T(3, 1502, 1_010_000_000),
         T(4, 1488, 1_000_500_000), T(5, 2990, 2_000_000_000), T(6, 1490, 1_000_000_000),
         T(7, 420, 200_000_000), T(8, 95 * 60 + 1, 3_000_000_000)]
    p = vi.guess_plans(t, is_series=True, season=1, first_episode=9)
    assert [p[i].describe() for i in (1, 2, 3, 4, 5)] == [
        "S01E09 Episode 9", "S01E10 Episode 10", "S01E11 Episode 11", "S01E12 Episode 12",
        "S01E13-E14 Episodes 13-14"]
    assert p[6].kind == "skip"                                       # the same as title 1
    assert p[7].kind == "extra" and p[8].kind == "extra"
    # short-form shows: 11-minute episodes are found too
    cartoons = [T(i, 660 + i * 5) for i in range(1, 7)]
    assert all(v.kind == "episode" for v in vi.guess_plans(cartoons, True).values())


def test_next_episode_carries_on_from_the_library(tmp_path):
    from verity.config import Config
    from verity.video.workflow import next_episode
    shows = tmp_path / "TV Shows"
    sdir = shows / "Doctor Who (1963) {tvdb-761481}" / "Season 01"
    sdir.mkdir(parents=True)
    for n in ("Doctor Who S01E01 - An Unearthly Child.mkv", "Doctor Who S01E07-E08 - Two.mkv",
              "Doctor Who S01E05.nfo"):
        (sdir / n).write_text("")
    cfg = Config(video_shows_dir=str(shows))
    who = vi.Identity(title="Doctor Who", year=1963, is_series=True, season=1)
    assert next_episode(cfg, who) == 9
    assert next_episode(cfg, vi.Identity(title="Doctor Who", year=1963, is_series=True,
                                         season=2)) == 1


# ---------------------------------------------------------------- naming
def _rel(*args):
    return vn.relative_path(*args).replace(os.sep, "/")


def test_jellyfin_paths():
    show = Identity("Breaking Bad", 2008, is_series=True, season=1)
    assert _rel(show, TitlePlan("episode", "Pilot", 1, 1, 1), 0) == \
        "Breaking Bad (2008)/Season 01/Breaking Bad S01E01 - Pilot.mkv"
    assert _rel(show, TitlePlan("episode", "A / B", 1, 2, 3), 0) == \
        "Breaking Bad (2008)/Season 01/Breaking Bad S01E02-E03 - A B.mkv"
    assert _rel(show, TitlePlan("extra", "Gag Reel", extra_folder="deleted scenes"), 5) \
        == "Breaking Bad (2008)/Season 01/deleted scenes/Gag Reel.mkv"
    movie = Identity("Mission: Impossible", 1996)
    assert _rel(movie, TitlePlan("main"), 0) == \
        "Mission - Impossible (1996)/Mission - Impossible (1996).mkv"
    assert vn.safe('a/b\\c?"d') == "abcd"


def test_tags_xml_is_valid():
    import xml.etree.ElementTree as ET
    show = Identity("Tom & Jerry", 1940, is_series=True, tmdb_id="7")
    root = ET.fromstring(vn.tags_xml(show, TitlePlan("episode", "<Pilot>", 1, 1, 1), {"X": "y"}))
    targets = [t.findtext("Targets/TargetTypeValue") for t in root]
    assert targets == ["70", "60", "50"]
    assert root[0].find("Simple/String").text == "Tom & Jerry"
    assert root[2].find("Simple/String").text == "<Pilot>"


def test_nfo_files(tmp_path):
    show = Identity("Show", 2020, is_series=True, tmdb_id="99")
    ep = tmp_path / "Show (2020)/Season 01/Show S01E01 - A.mkv"
    ep.parent.mkdir(parents=True)
    ep.write_bytes(b"")
    written = vn.write_nfos(str(tmp_path), show, TitlePlan("episode", "A", 1, 1, 1), str(ep))
    assert len(written) == 2
    assert '<uniqueid type="tmdb" default="true">99</uniqueid>' in \
        (tmp_path / "Show (2020)/tvshow.nfo").read_text()
    assert "<episode>1</episode>" in ep.with_suffix(".nfo").read_text()


def test_duration_tolerance():
    assert duration_ok(3486, 3485.2) and not duration_ok(3486, 3400)
    assert duration_ok(0, 1) and not duration_ok(0, 0)


def test_ffmpeg_commands(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    b = FFmpegBackend()
    dvd = vd.VideoDisc("/dev/sr0", "/run/media/x/DVD", "dvd")
    cmd = b.command(dvd, vd.VideoTitle(3, 100), "/tmp/o.mkv")
    assert cmd[cmd.index("-f") + 1] == "dvdvideo" and cmd[cmd.index("-title") + 1] == "3"
    assert cmd[cmd.index("-i") + 1] == "/dev/sr0"
    bd = vd.VideoDisc("/dev/sr0", "/run/media/x/BD", "bluray")
    cmd = b.command(bd, vd.VideoTitle(800, 100), "/tmp/o.mkv")
    assert cmd[cmd.index("-playlist") + 1] == "800" and "bluray:/run/media/x/BD" in cmd
    assert cmd[cmd.index("-c") + 1] == "copy"


# ---------------------------------------------------------------- full rip, fake MakeMKV
FAKE_MAKEMKV = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
cfg = json.load(open(os.environ["FAKE_MKV"]))
args = [a for a in sys.argv[1:] if not a.startswith("-")]
with open(cfg["argv_log"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
conf = os.path.join(os.environ.get("HOME", ""), ".MakeMKV", "settings.conf")
if os.path.exists(conf):
    with open(cfg["argv_log"] + ".settings", "w") as fh:
        fh.write(open(conf).read())
if os.name == "nt":                       # there the settings are in the registry
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\MakeMKV") as k, \
            open(cfg["argv_log"] + ".settings", "w") as fh:
        name = "app_DefaultSelectionString"
        fh.write(f'{name} = "{winreg.QueryValueEx(k, name)[0]}"\n')
print('MSG:1005,0,1,"MakeMKV v1.18.1 linux(x64-release) started","%1 started","x"')
if args[0] == "info":
    for t in cfg["titles"]:
        i = t["index"]
        print(f'TINFO:{i},9,0,"0:00:{t["disc_seconds"]:02d}"')
        print(f'TINFO:{i},16,0,"{t["source"]}"')
        print(f'TINFO:{i},26,0,"{t["segments"]}"')
        for k, s in enumerate(t.get("streams", [])):
            print(f'SINFO:{i},{k},1,0,"{s["type"]}"')
            print(f'SINFO:{i},{k},3,0,"{s.get("lang", "und")}"')
            print(f'SINFO:{i},{k},14,0,"{s.get("ch", 0)}"')
            print(f'SINFO:{i},{k},30,0,"{s.get("desc", "")}"')
    sys.exit(0)
idx, out = int(args[2]), args[3]
t = next(t for t in cfg["titles"] if t["index"] == idx)
counter = cfg["argv_log"] + f".runs{idx}"
run = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
open(counter, "w").write(str(run))
if "error_runs" in t:
    t["messages"] = t["messages"] if run in t["error_runs"] else []
print('MSG:5085,0,0,"Loaded content hash table, will verify integrity of M2TS files.","x"')
for k in range(0, 65537, 32768):
    print(f"PRGV:{k},{k},65536")
for m in t.get("messages", []):
    print(f'MSG:2003,0,0,"{m}","x"')
if t.get("fail"):
    print('MSG:5004,0,0,"0 titles saved, 1 failed.","x"')
    sys.exit(1)
streams = t.get("streams") or [{"type": "Video"}, {"type": "Audio", "lang": "und", "ch": 2}]
cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10"]
maps, meta, n_in, a_n, s_n = ["-map", "0"], [], 1, 0, 0
srt = os.path.join(out, "s.srt")
open(srt, "w").write("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
for s in streams:
    if s["type"] == "Audio":
        freq = 300 + 100 * a_n + (7 * run if t.get("vary") else 0)
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={freq}"]
        maps += ["-map", str(n_in)]
        meta += [f"-metadata:s:a:{a_n}", f"language={s.get('lang', 'und')}"]
        meta += [f"-ac:a:{a_n}", str(s.get("ch") or 2)]
        n_in += 1; a_n += 1
    elif s["type"] == "Subtitles":
        cmd += ["-i", srt]
        maps += ["-map", str(n_in)]
        meta += [f"-metadata:s:s:{s_n}", f"language={s.get('lang', 'und')}"]
        n_in += 1; s_n += 1
cmd += maps + meta + ["-t", str(t["file_seconds"]), "-c:v", "mpeg2video", "-c:a", "mp2",
                      "-c:s", "srt", os.path.join(out, f"title_t{idx:02d}.mkv")]
subprocess.run(cmd, check=True)
os.remove(srt)
print('MSG:5005,0,0,"1 titles saved","x"')
'''


@pytest.fixture
def fake_makemkv(tmp_path, monkeypatch, as_tool):
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg/ffprobe not installed")
    exe = tmp_path / "makemkvcon"
    exe.write_text(FAKE_MAKEMKV)
    exe.chmod(0o755)
    exe = as_tool(exe)
    conf = tmp_path / "fake.json"

    def setup(titles):
        conf.write_text(json.dumps({"titles": titles, "argv_log": str(tmp_path / "argv.log")}))
        monkeypatch.setenv("FAKE_MKV", str(conf))
        return mk.MakeMKV(min_length=0, binary=str(exe))
    return setup


def _bd(tmp_path):
    return vd.open_disc(path=make_bluray(
        str(tmp_path / "TESTSHOW_S1D1"),
        {763: mpls_bytes([("00262", 0, 3)]), 764: mpls_bytes([("00274", 0, 4)])},
        {"00262.m2ts": 100, "00274.m2ts": 200}))


def test_full_rip_series(tmp_path, fake_makemkv):
    backend = fake_makemkv([
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3},
        {"index": 1, "source": "00764.mpls", "segments": "274", "disc_seconds": 4, "file_seconds": 4,
         "messages": ["Error 'Scsi error - MEDIUM ERROR' occurred while reading '00274.m2ts' at offset 1"]},
        {"index": 2, "source": "00900.mpls", "segments": "300", "disc_seconds": 9, "file_seconds": 3},
        {"index": 3, "source": "00901.mpls", "segments": "301", "disc_seconds": 2, "fail": True},
    ])
    disc = _bd(tmp_path)
    assert disc.kind == "bluray" and disc.best_name == "Test Show & Co: Season 1"
    titles = backend.scan(disc).titles
    assert [t.duration for t in titles] == [3, 4, 9, 2]
    ident = Identity("Test Show", 2008, is_series=True, tmdb_id="42", source="TheDiscDB",
                     disc_name="Season 1 Disc 1")
    ident.plans = {0: TitlePlan("episode", "Pilot", 1, 1, 1, source="TheDiscDB"),
                   1: TitlePlan("episode", "Two", 1, 2, 2), 2: TitlePlan("extra", "Short"),
                   3: TitlePlan("extra", "Broken")}
    cfg = Config(write_log=True, video_write_nfo=True)
    events = []
    out = tmp_path / "Videos"
    res = VideoRipper(cfg, disc, backend, titles, ident, str(out), "TEST DRIVE",
                      on_event=lambda k, **kw: events.append((k, kw))).run()

    status = {r.title.index: r.status for r in res.titles}
    assert status == {0: "ok", 1: "suspicious", 2: "suspicious", 3: "failed"}
    ep1 = out / "Test Show (2008)/Season 01/Test Show S01E01 - Pilot.mkv"
    assert ep1.exists() and (out / "Test Show (2008)/Season 01/extras/Short.mkv").exists()
    assert (out / "Test Show (2008)/tvshow.nfo").exists()
    assert "duration" in res.titles[2].message
    # the checksum file verifies with sha256sum
    assert subprocess.run(["sha256sum", "-c", os.path.basename(res.checksum_path)],
                          cwd=res.base_dir, capture_output=True).returncode == 0
    log = open(res.log_path).read()
    assert "MakeMKV v1.18.1 linux(x64-release)" in log
    assert "AACS hash check       Passed" in log and "MEDIUM ERROR" in log
    assert "1 of 4 titles ripped without problems" in log
    assert "same damaged spot" in res.titles[1].notes[0]      # identical errors on every read
    assert any(k == "progress" and kw["phase"] == "ripping" for k, kw in events)
    assert not any(n.startswith(".verity-tmp") for n in os.listdir(out))
    if shutil.which("mkvpropedit"):
        info = subprocess.run(["mkvinfo", str(ep1)], capture_output=True, text=True).stdout \
            if shutil.which("mkvinfo") else ""
        assert not info or "Pilot" in info
    argv = [json.loads(l) for l in open(tmp_path / "argv.log")]
    assert argv[1][-3:] == ["file:" + disc.root, "0", argv[1][-1]]


def test_rip_cancel(tmp_path, fake_makemkv):
    backend = fake_makemkv([{"index": 0, "source": "00763.mpls", "segments": "262",
                             "disc_seconds": 3, "file_seconds": 3}])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    ident = Identity("Film", 2000, plans={0: TitlePlan("main")})
    rip = VideoRipper(Config(), disc, backend, titles, ident, str(tmp_path / "out"))
    rip.cancel()
    res = rip.run()
    assert res.cancelled and res.titles[0].status == "cancelled"


def test_workflow_falls_back_to_guess(tmp_path, monkeypatch):
    from verity.video import workflow
    monkeypatch.setattr(workflow, "discdb_lookup", lambda h: [])
    disc = vd.VideoDisc("", str(tmp_path), "bluray", label="SOME_SHOW_S2D1")
    titles = [vd.VideoTitle(i, 2700 + i, segment_map=str(i)) for i in range(1, 4)]
    cands, errs = workflow.identify_disc(Config(), disc, titles)
    assert errs == [] and cands[-1].source == "manual" and cands[-1].is_series
    ident = cands[-1]
    ident.season = 2
    workflow.replan(Config(), ident, titles, first_episode=4)
    assert ident.plans[1].describe() == "S02E04 Episode 4"


# ---------------------------------------------------------------- track editing
needs_mkvmerge = pytest.mark.skipif(not (shutil.which("mkvmerge") and HAVE_FFMPEG),
                                    reason="mkvmerge/ffmpeg not installed")


def _mkv_with_tracks(path):
    srt = os.path.join(os.path.dirname(path), "s.srt")
    open(srt, "w").write("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10",
         "-f", "lavfi", "-i", "sine", "-f", "lavfi", "-i", "sine=frequency=880",
         "-f", "lavfi", "-i", "sine=frequency=220", "-i", srt, "-i", srt, "-t", "2",
         "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-map", "4", "-map", "5",
         "-c:v", "mpeg2video", "-c:a", "mp2", "-c:s", "srt",
         "-metadata:s:a:0", "language=fre", "-metadata:s:a:1", "language=eng",
         "-metadata:s:a:2", "language=eng", "-metadata:s:a:2", "title=Director's Commentary",
         "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=spa",
         "-disposition:a:0", "default", path], check=True)
    return path


def test_lang_keys():
    from verity.mkvedit import lang_key, lang_name
    assert lang_key("fre") == lang_key("fra") == lang_key("fr-CA")
    assert lang_name("ger") == "German" and lang_name("xx") == "xx"


@needs_mkvmerge
def test_remove_tracks_and_update_records(tmp_path):
    from verity import mkvedit
    show = tmp_path / "Show (2020)"
    (show / "Season 01").mkdir(parents=True)
    mkv = _mkv_with_tracks(str(show / "Season 01/Show S01E01.mkv"))
    (show / "Disc 1.sha256").write_text(f"{'0' * 64}  Season 01/Show S01E01.mkv\n"
                                         f"{'1' * 64}  Season 01/Other.mkv\n")
    (show / "Disc 1.log").write_text("log\n==== End of log ====\n")

    f = mkvedit.read_file(mkv)
    assert [t.type for t in f.tracks] == ["video", "audio", "audio", "audio",
                                          "subtitles", "subtitles"]
    mkvedit.keep_languages(f, {"en"}, {"eng"})
    kept = [(t.type, mkvedit.lang_key(t.language), t.keep) for t in f.removable]
    assert kept == [("audio", "fr", False), ("audio", "en", True), ("audio", "en", False),
                    ("subtitles", "en", True), ("subtitles", "es", False)]
    digest = mkvedit.remux(f, backup=True)

    g = mkvedit.read_file(mkv)
    assert [(t.type, mkvedit.lang_key(t.language)) for t in g.tracks] == \
        [("video", "und"), ("audio", "en"), ("subtitles", "en")]
    assert g.tracks[1].default                    # the removed default moved to the kept one
    assert (show / "Season 01/Show S01E01.mkv.orig").exists()
    sums = (show / "Disc 1.sha256").read_text()
    assert f"{digest}  Season 01/Show S01E01.mkv" in sums and "1" * 64 in sums
    assert subprocess.run(["sha256sum", "-c", "--ignore-missing", "Disc 1.sha256"],
                          cwd=show, capture_output=True).stdout.count(b"OK") == 1
    assert "Removed" in (show / "Disc 1.log").read_text()


@needs_mkvmerge
def test_remux_refuses_to_remove_everything(tmp_path):
    from verity import mkvedit
    f = mkvedit.read_file(_mkv_with_tracks(str(tmp_path / "a.mkv")))
    with pytest.raises(mkvedit.EditError):
        mkvedit.remux(f)                           # nothing unticked
    mkvedit.keep_languages(f, {"jpn"}, set())     # no match: first audio track stays
    assert [t.keep for t in f.tracks if t.type == "audio"] == [True, False, False]


# ---------------------------------------------------------------- audio-only rips
def _concert_mkv(path):
    meta = os.path.join(os.path.dirname(path), "chapters.txt")
    with open(meta, "w") as fh:
        fh.write(";FFMETADATA1\n")
        for i, (a, b) in enumerate([(0, 3000), (3000, 7500), (7500, 9000)], 1):
            fh.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={a}\nEND={b}\ntitle=Chapter {i:02d}\n")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-f", "lavfi", "-i",
         "aevalsrc=0.2*sin(2*PI*300*t)|0.2*sin(2*PI*500*t)|0.1*sin(2*PI*90*t)|0|0.1*sin(2*PI*700*t)|0:s=96000:c=5.1",
         "-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*220*t)|0.3*sin(2*PI*330*t):s=48000",
         "-i", meta, "-t", "9", "-map", "0", "-map", "1", "-map", "2", "-map", "3",
         "-map_chapters", "4", "-c:v", "mpeg2video", "-c:a:0", "ac3", "-c:a:1", "truehd",
         "-c:a:2", "pcm_s16le", "-strict", "-2",
         "-metadata:s:a:1", "language=eng", path], check=True)
    return path


def test_pick_stream():
    from verity.video.audio import AudioStream, pick_stream
    s = [AudioStream(0, "ac3", channels=6), AudioStream(1, "truehd", channels=8, bits=24),
         AudioStream(2, "pcm_bluray", channels=2, sample_rate=96000, bits=24),
         AudioStream(3, "dts", "DTS-HD MA", channels=6, bits=24)]
    assert pick_stream(s).index == 1
    assert pick_stream(s, "stereo").index == 2
    assert pick_stream(s, "surround").index == 1
    assert s[3].lossless and not s[0].lossless and "lossy" in s[0].describe()
    assert pick_stream([AudioStream(0, "ac3"), AudioStream(1, "dts")]).index == 0


@pytest.mark.skipif(not HAVE_FFMPEG or not shutil.which("flac"), reason="ffmpeg/flac missing")
@pytest.mark.parametrize("prefer,expect", [("best", ("truehd", 6, 24, 96000)),
                                           ("stereo", ("pcm_s16le", 2, 16, 48000))])
def test_audio_rip_by_chapter(tmp_path, prefer, expect):
    from mutagen.flac import FLAC
    from verity.metadata import AlbumMeta, TrackMeta
    from verity.video.audio import AudioRipper, probe_audio
    mkv = _concert_mkv(str(tmp_path / "concert.mkv"))
    streams, chapters, _ = probe_audio(mkv)
    assert [s.codec for s in streams] == ["ac3", "truehd", "pcm_s16le"] and len(chapters) == 3
    album = AlbumMeta(album="Live in Atlanta", album_artist="The Band", date="2024",
                      tracks=[TrackMeta("Opener", "The Band"), TrackMeta("Ballad", "The Band")])
    disc = vd.VideoDisc("", str(tmp_path), "bluray", label="LIVE")
    cfg = Config(output_dir=str(tmp_path / "Music"))
    res = AudioRipper(cfg, disc, None, vd.VideoTitle(0, 9), album, prefer,
                      skip={3}, source_mkv=mkv).run()
    assert res.stream.codec == expect[0]
    assert [t.status for t in res.tracks] == ["ok", "ok"], [t.message for t in res.tracks]
    assert res.album_dir.replace(os.sep, "/").endswith("The Band/2024 - Live in Atlanta")
    f = FLAC(os.path.join(res.album_dir, "02 - Ballad.flac"))
    assert (f.info.channels, f.info.bits_per_sample, f.info.sample_rate) == expect[1:]
    assert f.info.length == pytest.approx(4.5, abs=0.02)
    assert f["TITLE"] == ["Ballad"] and f["TRACKTOTAL"] == ["2"]
    assert "Track 03" not in str(os.listdir(res.album_dir))       # chapter 3 skipped
    log = open(res.log_path, encoding="utf-8").read()
    assert "2 of 2 tracks extracted and verified" in log


def test_mb_search_parses_media():
    from verity.video.audio import mb_search
    calls = []

    def fake(url):
        calls.append(url)
        if "/release/?query=" in url:
            return {"releases": [{"id": "r1"}]}
        return {"id": "r1", "title": "Live", "date": "2020", "country": "US",
                "artist-credit": [{"name": "A", "joinphrase": " & "}, {"name": "B"}],
                "label-info": [{"label": {"name": "Lbl"}, "catalog-number": "C1"}],
                "media": [{"format": "Blu-ray", "tracks": [{"title": "One"}, {"title": "Two"}]},
                          {"format": "CD", "tracks": []}]}
    res = mb_search("Live", "A", fetch=fake)
    assert "format%3A%22Blu-ray%22" in calls[0]
    assert len(res) == 1 and res[0].album_artist == "A & B"
    assert [t.title for t in res[0].tracks] == ["One", "Two"] and res[0].tracks[0].artist == "A & B"
    assert res[0].label == "Lbl" and res[0].source == "MusicBrainz (Blu-ray)"


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg missing")
@pytest.mark.parametrize("keep", ["auto", "original"])
def test_audio_keeps_lossy_original(tmp_path, keep):
    from verity.metadata import AlbumMeta, TrackMeta
    from verity.video.audio import AudioRipper, probe_audio
    mkv = _concert_mkv(str(tmp_path / "concert.mkv"))
    album = AlbumMeta(album="Live", album_artist="The Band", date="2024", cover=b"\x89PNGfake",
                      cover_mime="image/png", tracks=[TrackMeta("One"), TrackMeta("Two"),
                                                       TrackMeta("Three")])
    disc = vd.VideoDisc("", str(tmp_path), "dvd", label="LIVE")
    stream = 0 if keep == "auto" else 1          # auto + AC-3, or forced on TrueHD
    res = AudioRipper(Config(output_dir=str(tmp_path / "Music")), disc, None,
                      vd.VideoTitle(0, 9), album, stream_index=stream, source_mkv=mkv,
                      output=keep).run()
    assert res.original_format and res.joined_check == "OK"
    assert [t.status for t in res.tracks] == ["ok"] * 3, [t.message for t in res.tracks]
    files = sorted(n for n in os.listdir(res.album_dir) if n.endswith(".mka"))
    assert files == ["01 - One.mka", "02 - Two.mka", "03 - Three.mka"]
    streams, _ch, dur = probe_audio(os.path.join(res.album_dir, files[1]))
    assert streams[0].codec == ("ac3" if keep == "auto" else "truehd")
    assert dur == pytest.approx(4.5, abs=0.1)        # within a frame of the chapter
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags",
                           "-of", "json", os.path.join(res.album_dir, files[1])],
                          capture_output=True, text=True).stdout.lower()
    assert '"title": "two"' in info and '"album": "live"' in info
    log = open(res.log_path, encoding="utf-8").read()
    assert "Pieces match disc   : OK" in log
    assert "original data untouched" in log


def test_lossless_auto_still_flac(tmp_path):
    from verity.video.audio import AudioStream, wants_original
    assert not wants_original("auto", AudioStream(0, "truehd"))
    assert wants_original("auto", AudioStream(0, "ac3"))
    assert not wants_original("flac", AudioStream(0, "ac3"))


# ---------------------------------------------------------------- box art
def test_folder_names_match_thediscdb():
    from verity.video.artwork import folder_names
    assert "Mission Impossible (1996)" in folder_names("Mission: Impossible", 1996)
    assert "Mission Impossible - Fallout (2018)" in folder_names("Mission: Impossible – Fallout", 2018)
    assert folder_names("'Round Midnight", 1986)[0] == "'Round Midnight (1986)"


def test_find_box_art_order():
    from verity.video.artwork import find_box_art
    tried = []
    jpeg = b"\xff\xd8\xff\xe0" + b"x" * 10

    def get(url):
        tried.append(url)
        return (jpeg, "image/jpeg") if url.replace(os.sep, "/").endswith("/cover.jpg") else None

    ident = Identity("Breaking Bad", 2008, is_series=True, source="TheDiscDB",
                     release="The Complete Series (Blu-ray)", release_slug="the-complete-series-blu-ray")
    data, mime, label = find_box_art(ident, get=get)
    assert tried[0].replace(os.sep, "/").endswith("/series/Breaking%20Bad%20%282008%29/the-complete-series-blu-ray/front.jpg")
    assert label == "TheDiscDB poster" and mime == "image/jpeg"
    # TMDB fallback for discs TheDiscDB doesn't know
    tmdb = Identity("Heat", 1995, tmdb_id="949", source="TMDB")
    hit = find_box_art(tmdb, "k" * 32, get=lambda u: (jpeg, "image/jpeg") if "image.tmdb.org" in u else None,
                       fetch=lambda url, body=None, headers=None: {"poster_path": "/abc.jpg"})
    assert hit[2] == "TMDB poster"
    # nothing found anywhere -> None (stubbed so the test never touches the network)
    assert find_box_art(Identity("X", source="manual"), get=lambda u: None,
                        fetch=lambda url, body=None, headers=None: {}) is None


def test_box_art_saved_and_embedded(tmp_path, fake_makemkv):
    backend = fake_makemkv([{"index": 0, "source": "00763.mpls", "segments": "262",
                             "disc_seconds": 3, "file_seconds": 3}])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    ident = Identity("Heat", 1995, plans={0: TitlePlan("main")}, cover=b"\xff\xd8\xff\xe0art",
                     cover_source="test")
    res = VideoRipper(Config(), disc, backend, titles, ident, str(tmp_path / "out")).run()
    assert res.titles[0].status == "ok"
    assert (tmp_path / "out/Heat (1995)/poster.jpg").read_bytes() == b"\xff\xd8\xff\xe0art"
    assert "Box art" in open(res.log_path).read()
    if shutil.which("mkvmerge"):
        info = json.loads(subprocess.run(["mkvmerge", "-J", res.titles[0].path],
                                         capture_output=True, text=True).stdout)
        assert [a["file_name"] for a in info.get("attachments", [])] == ["cover.jpg"]
        # the checksum covers the file with its cover attached
        assert subprocess.run(["sha256sum", "-c", os.path.basename(res.checksum_path)],
                              cwd=res.base_dir, capture_output=True).returncode == 0


# ---------------------------------------------------------------- choosing tracks per title
STREAMS = [{"type": "Video"},
           {"type": "Audio", "lang": "eng", "ch": 2, "desc": "TrueHD Surround 7.1 English"},
           {"type": "Audio", "lang": "fre", "ch": 2, "desc": "DD Surround 5.1 French"},
           {"type": "Audio", "lang": "eng", "ch": 1, "desc": "DD Mono English Commentary"},
           {"type": "Subtitles", "lang": "eng", "desc": "PGS English"},
           {"type": "Subtitles", "lang": "spa", "desc": "PGS Spanish"}]


def test_parse_makemkv_streams():
    lines = ROBOT.splitlines() + ['SINFO:0,0,1,6201,"Video"', 'SINFO:0,3,1,6203,"Subtitles"',
                                  'SINFO:0,3,3,0,"eng"', 'SINFO:0,3,30,0,"PGS English (forced only)"',
                                  'SINFO:0,1,3,0,"eng"', 'SINFO:0,1,14,0,"6"',
                                  'SINFO:0,1,6,0,"DTS-HD MA"']
    t = mk.parse_info(lines).titles[0]
    assert [(s.index, s.type) for s in t.tracks] == [(0, "video"), (1, "audio"), (2, "subtitles"),
                                                     (3, "subtitles")]
    assert t.tracks[1].channels == 6 and t.tracks[1].codec == "DTS-HD MA"
    assert t.tracks[3].forced and not t.tracks[2].forced


def test_default_drops_rule():
    from verity.video.ripper import default_drops
    t = vd.VideoTitle(1, 100, tracks=[vd.StreamInfo(0, "video"), vd.StreamInfo(1, "audio", "fre"),
                                      vd.StreamInfo(2, "audio", "eng"), vd.StreamInfo(3, "subtitles", "en"),
                                      vd.StreamInfo(4, "subtitles", "spa")])
    assert default_drops(Config(keep_audio_langs="en", keep_sub_langs="eng"), [t]) == {1: {1, 4}}
    # nothing in the wanted language: the first audio stream stays
    assert default_drops(Config(keep_audio_langs="jpn"), [t]) == {1: {2}}
    assert default_drops(Config(), [t]) == {}


@pytest.mark.skipif(sys.platform == "win32", reason="in the registry there: test_windows")
def test_select_all_settings(tmp_path, monkeypatch):
    from verity.video.makemkv import select_all_env
    real = tmp_path / ".MakeMKV"
    real.mkdir()
    (real / "settings.conf").write_text('app_Key = "T-abc"\napp_DefaultSelectionString = "-sel:all"\n')
    (real / "sdf.bin").write_bytes(b"x")
    monkeypatch.setenv("HOME", str(tmp_path))
    env, home = select_all_env()
    try:
        conf = open(os.path.join(home, ".MakeMKV/settings.conf")).read()
        assert 'app_Key = "T-abc"' in conf and '"+sel:all"' in conf and "-sel:all" not in conf
        assert os.path.islink(os.path.join(home, ".MakeMKV/sdf.bin"))
        assert env["HOME"] == home
    finally:
        shutil.rmtree(home)


@pytest.mark.skipif(not shutil.which("mkvmerge"), reason="mkvmerge missing")
def test_rip_removes_unticked_tracks(tmp_path, fake_makemkv):
    from verity import mkvedit
    backend = fake_makemkv([{"index": 0, "source": "00763.mpls", "segments": "262",
                             "disc_seconds": 3, "file_seconds": 3, "streams": STREAMS}])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    assert [s.type for s in titles[0].tracks] == ["video", "audio", "audio", "audio",
                                                  "subtitles", "subtitles"]
    ident = Identity("Heat", 1995, plans={0: TitlePlan("main")})
    # untick French audio, the commentary and Spanish subtitles
    res = VideoRipper(Config(), disc, backend, titles, ident, str(tmp_path / "out"),
                      drops={0: {2, 3, 5}}).run()
    r = res.titles[0]
    assert r.status == "ok", r.problems
    left = [(t.type, mkvedit.lang_key(t.language)) for t in mkvedit.read_file(r.path).tracks]
    assert left == [("video", "und"), ("audio", "en"), ("subtitles", "en")]
    assert "removed 2 audio and 1 subtitle track(s)" in r.notes
    assert "removed 2 audio and 1 subtitle" in open(res.log_path).read()
    # MakeMKV was asked for every stream
    settings = open(str(tmp_path / "argv.log") + ".settings").read()
    assert 'app_DefaultSelectionString = "+sel:all"' in settings


@pytest.mark.skipif(not shutil.which("mkvmerge"), reason="mkvmerge missing")
def test_rip_language_rule_without_track_list(tmp_path, fake_makemkv):
    from verity import mkvedit
    backend = fake_makemkv([{"index": 0, "source": "00763.mpls", "segments": "262",
                             "disc_seconds": 3, "file_seconds": 3, "streams": STREAMS}])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    titles[0].tracks = []              # as with the FFmpeg backend: list known only after ripping
    cfg = Config(keep_audio_langs="eng", keep_sub_langs="eng")
    res = VideoRipper(cfg, disc, backend, titles, Identity("Heat", 1995, plans={0: TitlePlan("main")}),
                      str(tmp_path / "out")).run()
    left = [mkvedit.lang_key(t.language) for t in mkvedit.read_file(res.titles[0].path).removable]
    assert left == ["en", "en", "en"]   # both English audio tracks and English subtitles


def test_match_tracks_order_and_gaps():
    from verity.mkvedit import MkvTrack, match_tracks
    streams = [vd.StreamInfo(0, "video"), vd.StreamInfo(1, "audio", "eng", channels=8),
               vd.StreamInfo(2, "audio", "eng", channels=6), vd.StreamInfo(3, "audio", "fre", channels=6),
               vd.StreamInfo(4, "subtitles", "eng")]
    tracks = [MkvTrack(0, "video", "V"), MkvTrack(1, "audio", "A", "en", channels=8),
              MkvTrack(2, "audio", "A", "fr", channels=6), MkvTrack(3, "subtitles", "S", "eng")]
    # stream 2 wasn't written by MakeMKV; the French track still pairs with stream 3
    assert match_tracks(streams, tracks) == {0: 0, 1: 1, 2: 3, 3: 4}


# ---------------------------------------------------------------- disc watching
def test_classify_media():
    from verity.discwatch import classify
    assert classify({}) is None
    assert classify({"ID_CDROM_MEDIA": "1", "ID_CDROM_MEDIA_CD": "1",
                     "ID_CDROM_MEDIA_TRACK_COUNT_AUDIO": "12"}) == "audio"
    assert classify({"ID_CDROM_MEDIA": "1", "ID_CDROM_MEDIA_CD": "1",
                     "ID_CDROM_MEDIA_TRACK_COUNT_DATA": "1"}) == "data"
    assert classify({"ID_CDROM_MEDIA": "1", "ID_CDROM_MEDIA_DVD": "1"}) == "dvd"
    assert classify({"ID_CDROM_MEDIA": "1", "ID_CDROM_MEDIA_BD": "1"}) == "bluray"


def test_watcher_events():
    from verity import discwatch as dw
    states = iter([dw.NO_DISC, dw.NOT_READY, dw.DISC_OK, dw.DISC_OK, dw.DISC_OK,
                   dw.TRAY_OPEN, dw.TRAY_OPEN])
    kinds = iter([None, "dvd"])           # udev needs a moment to classify the disc
    w = dw.Watcher("/dev/sr0", status=lambda d: next(states), kind=lambda d: next(kinds))
    events = [w.poll() for _ in range(7)]
    assert events == [None, None, None, ("inserted", "dvd"), None, ("removed", None), None]


def test_watcher_falls_back_to_udev():
    from verity import discwatch as dw
    media = iter([False, True, True, False])
    w = dw.Watcher("/dev/sr0", status=lambda d: dw.NO_INFO, kind=lambda d: "bluray",
                   media=lambda d: next(media))
    assert [w.poll() for _ in range(4)] == [None, ("inserted", "bluray"), None, ("removed", None)]


# ---------------------------------------------------------------- WAV for disc audio
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg missing")
def test_audio_rip_wav(tmp_path):
    import wave
    from verity.metadata import AlbumMeta, TrackMeta
    from verity.video.audio import AudioRipper
    mkv = _concert_mkv(str(tmp_path / "concert.mkv"))
    album = AlbumMeta(album="Live", album_artist="The Band", tracks=[TrackMeta("One"),
                                                                     TrackMeta("Two"), TrackMeta("Three")])
    res = AudioRipper(Config(output_dir=str(tmp_path / "Music")),
                      vd.VideoDisc("", str(tmp_path), "bluray", label="L"), None,
                      vd.VideoTitle(0, 9), album, stream_index=2, source_mkv=mkv, output="wav").run()
    assert [t.status for t in res.tracks] == ["ok"] * 3, [t.message for t in res.tracks]
    with wave.open(os.path.join(res.album_dir, "02 - Two.wav")) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 48000)
    assert "WAV (uncompressed PCM)" in open(res.log_path).read()


# ---------------------------------------------------------------- previews
def test_preview_commands(monkeypatch):
    from verity.video import player as pl
    dvd = vd.VideoDisc("/dev/sr0", "/run/media/u/DVD", "dvd")
    bd = vd.VideoDisc("/dev/sr0", "/run/media/u/BD", "bluray")
    # MakeMKV numbers titles its own way; previews use the DVD title / Blu-ray playlist
    assert pl.title_number(vd.VideoTitle(0, 100, source_file="03"), "dvd") == 3
    assert pl.title_number(vd.VideoTitle(2, 100, source_file="00800.mpls"), "bluray") == 800
    assert pl.title_number(vd.VideoTitle(801, 100), "bluray") == 801
    cmd = pl.reader_command(dvd, vd.VideoTitle(0, 100, source_file="03"), start=60)
    assert cmd[cmd.index("-ss") + 1] == "60.0" and cmd[cmd.index("-title") + 1] == "3"
    assert cmd[cmd.index("-ss") + 1] and cmd.index("-ss") < cmd.index("-i")
    cmd = pl.reader_command(bd, vd.VideoTitle(2, 100, source_file="00800.mpls"))
    assert cmd[cmd.index("-playlist") + 1] == "800" and "bluray:/run/media/u/BD" in cmd
    assert cmd[-3:] == ["-f", "matroska", "-"]
    m = pl.mpv_command(dvd, vd.VideoTitle(0, 100, source_file="03"), 30, "T")
    assert m[-1] == "dvd://2" and "--dvd-device=/dev/sr0" in m and "--start=30.0" in m
    m = pl.mpv_command(bd, vd.VideoTitle(2, 100, source_file="00800.mpls"), 0, "T")
    assert m[-1] == "bd://mpls/800" and "--bluray-device=/run/media/u/BD" in m
    assert "--force-window=immediate" in m
    monkeypatch.setattr(pl, "mmbd_path", lambda: "/usr/lib/libmmbd.so.0")
    monkeypatch.delenv("LIBAACS_PATH", raising=False)
    env = pl.reader_env("bluray")
    assert env["LIBAACS_PATH"] == env["LIBBDPLUS_PATH"] == "/usr/lib/libmmbd.so.0"
    assert "LIBAACS_PATH" not in pl.reader_env("dvd")


def test_default_player_from_desktop_file(tmp_path, monkeypatch):
    from verity.video import player as pl
    apps = tmp_path / "share" / "applications"
    apps.mkdir(parents=True)
    (apps / "org.kde.dragonplayer.desktop").write_text(
        "[Desktop Entry]\nName=Dragon Player\nExec=dragon %U\nType=Application\n")
    (apps / "mpv.desktop").write_text("[Desktop Entry]\nName=mpv Media Player\nExec=mpv --player-operation-mode=pseudo-gui -- %U\n")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    app = pl.default_video_app(lambda mime: "org.kde.dragonplayer.desktop")
    assert app == ("Dragon Player", ["dragon", "%U"])
    assert pl.exec_with_url(app[1], "http://x/t.mkv") == ["dragon", "http://x/t.mkv"]
    assert pl.exec_with_url(["vlc", "--started-from-file", "%F", "%i"], "u") == ["vlc", "--started-from-file", "u"]
    assert pl.resolve_player("system", lambda: app)[0] == "app"
    mpv = pl.default_video_app(lambda mime: "mpv.desktop")
    assert pl.resolve_player("system", lambda: mpv)[0] == "mpv"


def test_preview_streams_to_default_player(tmp_path, monkeypatch):
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    import time
    from verity.video import player as pl
    out = tmp_path / "got.bin"
    fake = tmp_path / "dragon"
    fake.write_text(f"import sys, urllib.request\n"
                    f"open({str(out)!r}, 'wb').write(urllib.request.urlopen(sys.argv[1]).read())\n")
    mkv = _concert_mkv(str(tmp_path / "c.mkv"))
    monkeypatch.setattr(pl, "cannot_read", lambda kind: "")
    monkeypatch.setattr(pl, "reader_command", lambda d, t, s=0: ["ffmpeg", "-v", "error", "-i", mkv,
                                                                 "-map", "0", "-c", "copy",
                                                                 "-f", "matroska", "-"])
    p = pl.Preview(vd.VideoDisc("", str(tmp_path), "dvd"), vd.VideoTitle(1, 9),
                   default_app=lambda: ("Dragon Player", [sys.executable, str(fake), "%U"]))
    assert p.player_name == "Dragon Player"
    for _ in range(200):
        if not p.running:
            break
        time.sleep(0.05)
    p.stop()
    assert out.stat().st_size > 10000 and out.read_bytes()[:4] == b"\x1a\x45\xdf\xa3"   # Matroska
    assert p.streamed == 1 and not p.errors


def test_preview_reports_reader_errors(tmp_path, monkeypatch):
    import time
    import urllib.error
    import urllib.request
    from verity.video import player as pl
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    monkeypatch.setattr(pl, "cannot_read", lambda kind: "")
    monkeypatch.setattr(pl, "reader_command", lambda d, t, s=0: [
        "ffmpeg", "-v", "error", "-i", str(tmp_path / "missing.mkv"), "-f", "matroska", "-"])
    fake = tmp_path / "player"
    fake.write_text("import time; time.sleep(5)\n")
    p = pl.Preview(vd.VideoDisc("", str(tmp_path), "dvd"), vd.VideoTitle(1, 9),
                   default_app=lambda: ("Player", [sys.executable, str(fake), "%U"]))
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(p.server.url)
    for _ in range(50):
        if p.errors:
            break
        time.sleep(0.05)
    p.stop()
    assert "missing.mkv" in p.errors


# ---------------------------------------------------------------- names and re-rips
@pytest.mark.parametrize("raw,clean", [
    ("Doctor Who - The Celestial Toymaker - Disc 1", "Doctor Who - The Celestial Toymaker"),
    ("Breaking Bad S1 D2", "Breaking Bad S1"), ("The Wire: Season 3 (Disc Two)", "The Wire: Season 3"),
    ("Lost Season 1 Disc 3 of 7", "Lost Season 1"), ("Discovery", "Discovery"), ("Heat", "Heat")])
def test_strip_disc_number(raw, clean):
    assert vd.strip_disc_number(raw) == clean
    assert vd.VideoDisc("", "/x", "bluray", label="L", disc_title=raw).best_name == clean


READ_ERR = "Error 'Scsi error - MEDIUM ERROR:L-EC UNCORRECTABLE ERROR' occurred while reading '/BDMV/STREAM/00178.m2ts' at offset '61440'"


def _one_title(fake_makemkv, **extra):
    t = {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3,
         "file_seconds": 3, "messages": [READ_ERR]}
    t.update(extra)
    return fake_makemkv([t])


def test_reread_recovers_errors(tmp_path, fake_makemkv):
    backend = _one_title(fake_makemkv, error_runs=[1])        # only the first read fails
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    res = VideoRipper(Config(), disc, backend, titles, Identity("Heat", 1995, plans={0: TitlePlan("main")}),
                      str(tmp_path / "out")).run()
    r = res.titles[0]
    assert r.status == "ok", r.problems
    assert r.recovered == [READ_ERR] and len(r.attempts) == 2
    assert "rips 1 and 2 are identical and one read was clean" in r.notes[0]
    log = open(res.log_path).read()
    assert "recovered (a re-rip gave identical data)" in log and "offset '61440'" in log
    assert os.path.exists(os.path.join(res.base_dir, "LIVE.makemkv.txt")) or \
        any(n.endswith(".makemkv.txt") for n in os.listdir(res.base_dir))
    assert len([n for n in os.listdir(res.base_dir) if n.endswith(".mkv")]) == 1


def test_reread_without_match_stays_suspicious(tmp_path, fake_makemkv):
    backend = _one_title(fake_makemkv, vary=True, error_runs=[1, 2, 3])   # every read differs
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    res = VideoRipper(Config(), disc, backend, titles, Identity("Heat", 1995, plans={0: TitlePlan("main")}),
                      str(tmp_path / "out")).run()
    r = res.titles[0]
    assert r.status == "suspicious" and len(r.attempts) == 3
    assert "no two rips matched" in r.notes[0]
    assert len([n for n in os.listdir(res.base_dir) if n.endswith(".mkv")]) == 1


def test_reread_can_be_turned_off(tmp_path, fake_makemkv):
    backend = _one_title(fake_makemkv)
    disc = _bd(tmp_path)
    res = VideoRipper(Config(video_retry_suspicious=False), disc, backend, backend.scan(disc).titles,
                      Identity("Heat", 1995, plans={0: TitlePlan("main")}), str(tmp_path / "out")).run()
    assert res.titles[0].status == "suspicious" and len(res.titles[0].attempts) == 1


# ------------------------------------------------------------ Verity rip database
from verity.video import contribute as tdbc
from verity.video import veritydb as vdb


class FakeDB:
    """In-process stand-in for the Worker: same request / response shapes."""
    def __init__(self):
        self.votes = {}            # (disc, key, hash) -> {install: stream}
        self.requests = []

    def __call__(self, url, body=None):
        self.requests.append((url, body))
        if body is None:
            path, _, q = url.partition("?")
            disc, me = path.rsplit("/", 1)[1], q.partition("me=")[2]
            titles = {}
            for (d, key, h), who in self.votes.items():
                n = len([w for w in who if w != me])
                if d == disc and n:
                    titles.setdefault(key, {"streams": {}})["streams"][h] = {
                        "type": who[next(iter(who))]["type"], "count": n}
            return {"disc_hash": disc, "titles": titles}
        for t in body["titles"]:
            for s in t["streams"]:
                self.votes.setdefault((body["disc_hash"], t["key"], s["hash"]), {})[body["install"]] = s
        return {"ok": True}


def test_veritydb_compare_and_keys():
    t = vd.VideoTitle(index=3, duration=10, source_file="00800.mpls", segment_map="262")
    assert vdb.title_key(t) == "00800.mpls|262"
    v, a1, a2 = (vdb.Stream(0, "video", "v" * 64), vdb.Stream(1, "audio", "a" * 64),
                 vdb.Stream(2, "audio", "b" * 64))
    known = {"streams": {"v" * 64: {"count": 2}, "a" * 64: {"count": 1}}}
    m = vdb.compare(known, [v, a1, a2])
    assert m.verified and m.video == 2 and m.audio == [1, 0]
    assert "video matches 2 other rips; audio 1 of 2" in m.describe()
    assert not vdb.compare(known, [vdb.Stream(0, "video", "x" * 64)]).verified
    assert vdb.compare({}, [v]).describe() == "not in the database yet"


def test_stream_hashes_ignore_tags(tmp_path):
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg/ffprobe not installed")
    a, b = str(tmp_path / "a.mkv"), str(tmp_path / "b.mkv")
    base = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=1",
            "-f", "lavfi", "-i", "sine=duration=1", "-map", "0", "-map", "1",
            "-c:v", "mpeg2video", "-c:a", "mp2", "-metadata:s:a:0", "language=eng"]
    subprocess.run(base + [a], check=True)
    subprocess.run(base + ["-metadata", "title=Something else", b], check=True)
    ha, hb = vdb.stream_hashes(a), vdb.stream_hashes(b)
    assert [s.type for s in ha] == ["video", "audio"] and ha[1].lang == "eng"
    assert [s.hash for s in ha] == [s.hash for s in hb]


def test_database_match_clears_read_errors(tmp_path, fake_makemkv):
    server = FakeDB()
    orig = vdb.VerityDB.__init__

    def init(self, url, install, fetch=None):
        orig(self, url, install, server)
    vdb.VerityDB.__init__ = init
    try:
        # someone else rips the disc cleanly and shares it
        backend = _one_title(fake_makemkv, error_runs=[])
        disc = _bd(tmp_path)
        cfg1 = Config(veritydb_url="https://db.test", veritydb_submit=True, veritydb_install="other-install")
        cfg1.save = lambda: None
        res = VideoRipper(cfg1, disc, backend, backend.scan(disc).titles,
                          Identity("Heat", 1995, plans={0: TitlePlan("main")}), str(tmp_path / "o1")).run()
        assert res.titles[0].status == "ok"
        assert res.titles[0].db == "not in the database yet"
        sent = server.requests[-1][1]
        assert sent["disc_hash"] == disc.content_hash and sent["titles"][0]["key"] == "00763.mpls|262"
        assert {s["type"] for s in sent["titles"][0]["streams"]} == {"video", "audio"}
        assert "other-install" not in json.dumps(sent["titles"])

        # my copy gives read errors on every read, but the data matches theirs
        backend = _one_title(fake_makemkv, error_runs=[1, 2, 3])
        cfg2 = Config(veritydb_url="https://db.test", video_retry_suspicious=False,
                      veritydb_install="my-install-123")
        cfg2.save = lambda: None
        n = len(server.requests)
        res = VideoRipper(cfg2, disc, backend, backend.scan(disc).titles,
                          Identity("Heat", 1995, plans={0: TitlePlan("main")}), str(tmp_path / "o2")).run()
        r = res.titles[0]
        assert r.status == "ok", (r.problems, r.db)
        assert r.db.startswith("video matches 1 other rip")
        assert any("Verity database" in note for note in r.notes)
        assert all(body is None for _u, body in server.requests[n:])      # sharing is opt-in
        log = open(res.log_path).read()
        assert "Verity database" in log and "1 title(s) of this disc known" in log
    finally:
        vdb.VerityDB.__init__ = orig


def test_database_down_doesnt_stop_rip(tmp_path, fake_makemkv):
    def down(url, body=None):
        raise OSError("connection refused")
    orig = vdb.VerityDB.__init__
    vdb.VerityDB.__init__ = lambda self, url, install, fetch=None: orig(self, url, install, down)
    try:
        backend = _one_title(fake_makemkv, error_runs=[])
        disc = _bd(tmp_path)
        cfg = Config(veritydb_url="https://db.test", veritydb_submit=True, veritydb_install="x" * 12)
        cfg.save = lambda: None
        res = VideoRipper(cfg, disc, backend, backend.scan(disc).titles,
                          Identity("Heat", 1995, plans={0: TitlePlan("main")}), str(tmp_path / "o")).run()
        assert res.titles[0].status == "ok"
        log = open(res.log_path).read()
        assert "unavailable (connection refused)" in log and "sharing failed" in log
    finally:
        vdb.VerityDB.__init__ = orig


# ------------------------------------------------------------ TheDiscDB contribution
def test_contribution_pack(tmp_path, fake_makemkv):
    backend = fake_makemkv([
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3},
        {"index": 1, "source": "00764.mpls", "segments": "274", "disc_seconds": 4, "file_seconds": 4},
        {"index": 2, "source": "00002.mpls", "segments": "260", "disc_seconds": 1, "file_seconds": 1},
    ])
    disc = _bd(tmp_path)
    info = backend.scan(disc)
    assert info.log and info.log[0].startswith("MSG:1005") and not any(l.startswith("PRGV") for l in info.log)
    ident = Identity("Test Show", 2008, is_series=True, plans={
        0: TitlePlan("episode", "Pilot", 1, 1), 1: TitlePlan("episode", "Cat's in the Bag...", 1, 2),
        2: TitlePlan("skip")})
    files = tdbc.write_pack(str(tmp_path / "pack"), disc, ident, info.titles,
                            info.log + ['DRV:0,2,999,12,"BD-RE PIONEER BDR-XD07","SERIAL123","/dev/sr0"'])
    names = sorted(os.path.basename(f) for f in files)
    assert names == ["README.txt", "disc01-summary.txt", "disc01.json", "disc01.txt"]
    summary = open(tmp_path / "pack" / "disc01-summary.txt").read()
    assert summary.startswith("Name: Pilot\nSource file name: 00763.mpls\nDuration: 0:00:03\n")
    assert "Segment Map: 274\nSeason: 1\nEpisode: 2\nType: Episode\n" \
           "File name: S01.E02.Cat's in the Bag....mkv" in summary
    assert "00002.mpls" not in summary
    data = json.load(open(tmp_path / "pack" / "disc01.json"))
    assert data["ContentHash"] == disc.content_hash and data["Format"] == "Blu-ray"
    assert data["Titles"][0]["Item"] == {"Title": "Pilot", "Type": "Episode", "Season": "1", "Episode": "1"}
    assert "Item" not in data["Titles"][2]
    log = open(tmp_path / "pack" / "disc01.txt").read()
    assert "SERIAL123" not in log and "PIONEER" not in log and '"***"' in log
    assert disc.content_hash in open(tmp_path / "pack" / "README.txt").read()


def test_contribution_movie_names():
    ident = Identity("Heat", 1995)
    assert tdbc.file_name(ident, TitlePlan("main")) == "Heat (1995).mkv"
    assert tdbc.item(ident, TitlePlan("main")) == {"Title": "Heat", "Type": "MainMovie"}
    assert tdbc.item(ident, TitlePlan("extra", "Trailer"))["Type"] == "Extra"
    assert tdbc.hms(3725.4) == "1:02:05" and tdbc.human_size(12947939328) == "12.1 GB"


# ---------------------------------------------------------------- 1.6.1
def test_wikipedia_poster_fallback():
    from verity.video import artwork as aw
    calls = []

    def fetch(url, *a, **k):
        calls.append(url)
        return {"query": {"pages": {
            "1": {"index": 2, "title": "Heat (1995 film)",
                  "original": {"source": "https://upload.wikimedia.org/heat_poster.jpg"}},
            "2": {"index": 1, "title": "Heat (disambiguation)"},
            "3": {"index": 3, "title": "Heat wave", "original": {"source": "https://x/wave.jpg"}}}}}
    ident = Identity("Heat", 1995, source="manual")
    assert aw.wikipedia_poster_url(ident, fetch) == ("https://upload.wikimedia.org/heat_poster.jpg",
                                                     "Heat (1995 film)")
    assert "pilicense=any" in calls[0] and "Heat+1995+film" in calls[0]
    hit = aw.find_box_art(ident, "", get=lambda u: (b"\xff\xd8\xffimg", "image/jpeg") if "heat_poster" in u else None,
                          fetch=fetch)
    assert hit[2] == "Wikipedia (Heat (1995 film))"
    none = aw.wikipedia_poster_url(Identity("Doctor Who", is_series=True), fetch)
    assert none == ("", "")
    assert "tbm=isch" in aw.image_search_url(ident) and "Heat" in aw.image_search_url(ident)


def test_rename_ripped_file(tmp_path):
    from verity.video import naming
    out = str(tmp_path)
    ident = Identity("Doctor Who", 1963, is_series=True, season=1)
    old_plan = TitlePlan("episode", "", 1, 3)
    old = os.path.join(out, naming.relative_path(ident, old_plan, 2))
    os.makedirs(os.path.dirname(old)); open(old, "wb").write(b"x")
    new, warn = naming.rename_ripped(out, ident, TitlePlan("episode", "The Hall of Dolls", 1, 3), 2, old,
                                     retag=False, nfo=True)
    assert new.replace(os.sep, "/").endswith("Season 01/Doctor Who S01E03 - The Hall of Dolls.mkv")
    assert os.path.exists(new) and not os.path.exists(old)
    assert os.path.exists(new[:-4] + ".nfo")
    extra, _ = naming.rename_ripped(out, ident, TitlePlan("extra", "Trailer", 1), 2, new, retag=False)
    assert extra.replace(os.sep, "/").endswith("extras/Trailer.mkv") and not os.path.exists(new)


# ---------------------------------------------------------------- Tracks tab: MP4 / AVI
@pytest.mark.parametrize("ext,acodec", [(".mp4", "aac"), (".avi", "mp3")])
def test_remove_tracks_from_other_formats(tmp_path, ext, acodec):
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    from verity import mkvedit as me
    src = str(tmp_path / f"film{ext}")
    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=2",
           "-f", "lavfi", "-i", "sine=f=440:duration=2", "-f", "lavfi", "-i", "sine=f=880:duration=2",
           "-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-c:a", acodec,
           "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=fre"]
    if ext == ".mp4":
        cmd += ["-disposition:a:0", "0", "-disposition:a:1", "default"]
    try:
        subprocess.run(cmd + [src], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        pytest.skip(f"this ffmpeg can't write {acodec}")
    f = me.read_file(src)
    assert not f.is_matroska and [t.type for t in f.tracks] == ["video", "audio", "audio"]
    if ext == ".mp4":
        assert [t.language for t in f.tracks[1:]] == ["eng", "fre"]
        me.keep_languages(f, {"eng"}, set())
    else:
        f.tracks[2].keep = False
    new = me.remux_other(f, backup=True)
    assert new == src and os.path.exists(src + ".orig")
    g = me.read_file(new)
    assert [t.type for t in g.tracks] == ["video", "audio"]
    if ext == ".mp4":
        assert g.tracks[1].language == "eng" and g.tracks[1].default     # became the default
    # convert to MKV
    h = me.read_file(new)
    h.tracks[1].keep = True
    mkv = me.remux_other(h, to_mkv=True)
    assert mkv.endswith(".mkv") and not os.path.exists(src) and os.path.exists(mkv)
    if me.mkvmerge_binary():
        assert me.read_file(mkv).is_matroska


def test_streamhash_formats():
    v1 = "0,v,SHA256=" + "a" * 64 + "\n1,a,SHA256=" + "b" * 64 + "\n"
    v2 = ("#format: stream checksums\n#version: 2\n#hash: SHA256\n"
          "#extradata 0,                              22, " + "f" * 64 + "\n"
          "#tb 0: 1/1000\n#media_type 0: video\n#codec_id 0: mpeg2video\n"
          "#tb 1: 1/1000\n#media_type 1: audio\n#codec_id 1: mp2\n#stream#, size, hash\n"
          "0,        4333, " + "a" * 64 + ", S=1,       40, " + "c" * 64 + "\n"
          "1,       48901, " + "b" * 64 + "\n")
    for text in (v1, v2):
        s = vdb.parse_streamhash(text, {1: ("mp2", "eng")})
        assert [(x.index, x.type, x.hash) for x in s] == [(0, "video", "a" * 64), (1, "audio", "b" * 64)]
        assert s[1].lang == "eng"
