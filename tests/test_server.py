import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from verity.config import Config  # noqa: E402
from verity.server import pipelines as pl  # noqa: E402
from verity.server.api import Api  # noqa: E402
from verity.server.client import Client, ClientError  # noqa: E402
from verity.server.jobs import JobStore  # noqa: E402
from verity.server.service import Service  # noqa: E402
from verity.toc import Drive  # noqa: E402


def wait(cond, secs=10):
    t = time.time()
    while time.time() - t < secs:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


class FakeWatcher:
    def __init__(self, device, script):
        self.device, self.script = device, script

    def poll(self):
        return self.script[self.device].pop(0) if self.script.get(self.device) else None


@pytest.fixture
def svc(tmp_path):
    made = []

    def make(pipelines, drives=("/dev/sr0", "/dev/sr1"), watch=False, script=None, kind_of=None,
             cfg=None):
        store = JobStore(str(tmp_path / "q.db"))
        s = Service(store, lambda: cfg or Config(), pipelines,
                    drives=lambda: [Drive(d, "PIONEER", f"BD {i}") for i, d in enumerate(drives)],
                    watch=watch, kind_of=kind_of or (lambda d: "cd"),
                    watcher_factory=(lambda d: FakeWatcher(d, script)) if script is not None else (lambda d: FakeWatcher(d, {})),
                    poll=0.02, grace=0.1)
        s.start()
        made.append(s)
        return s
    yield make
    for s in made:
        s.stop()
        s.store.close()


def test_drives_rip_in_parallel_and_queue_in_order(svc):
    started, gate, order = {}, threading.Event(), []

    def slow(cfg, job, ctx):
        started[job.id] = time.monotonic()
        order.append(job.id)
        ctx.set_title(f"Album {job.id}")
        for i in range(10):
            ctx.progress(i / 10, f"track {i}")
            gate.wait(0.02)
        return {"ok": True, "summary": "fine"}
    s = svc({"cd": slow})
    a = s.add("cd", "/dev/sr0")
    b = s.add("cd", "/dev/sr1")
    c = s.add("cd", "/dev/sr0")                    # waits for a
    wait(lambda: all(s.store.get(j.id).state == "done" for j in (a, b, c)))
    assert abs(started[a.id] - started[b.id]) < 0.15         # two drives at once
    assert started[c.id] >= started[a.id] + 0.15              # same drive: one after another
    j = s.store.get(c.id)
    assert j.title == f"Album {c.id}" and j.progress == 1.0 and j.result["summary"] == "fine"
    assert [e["text"] for e in s.store.events(a.id)][:2] == ["queued (user)", "running"]


def test_cancel_failure_and_review(svc):
    def run(cfg, job, ctx):
        if job.params.get("mode") == "fail":
            raise RuntimeError("drive on fire")
        if job.params.get("mode") == "review" and job.params.get("require_match", True):
            raise pl.NeedsReview("not recognised", {"guess": "Something"})
        if job.params.get("mode") == "long":
            ctx.on_cancel(lambda: ctx.say("stopping reader"))
            while not ctx.cancel_event.is_set():
                time.sleep(0.01)
            raise pl.JobError("cancelled")
        return {"ok": True}
    s = svc({"cd": run})
    long = s.add("cd", "/dev/sr0", {"mode": "long"})
    queued = s.add("cd", "/dev/sr0", {"mode": "ok"})
    wait(lambda: s.store.get(long.id).state == "running")
    assert s.cancel(queued.id) and s.store.get(queued.id).state == "cancelled"
    assert s.cancel(long.id)
    wait(lambda: s.store.get(long.id).state == "cancelled")
    assert any("stopping reader" in e["text"] for e in s.store.events(long.id))
    bad = s.add("cd", "/dev/sr1", {"mode": "fail"})
    wait(lambda: s.store.get(bad.id).state == "failed")
    assert s.store.get(bad.id).error == "drive on fire"
    rev = s.add("cd", "/dev/sr1", {"mode": "review"})
    wait(lambda: s.store.get(rev.id).state == "needs_review")
    assert s.store.get(rev.id).result == {"review": {"guess": "Something"}}
    assert s.retry(rev.id, {"require_match": False})
    wait(lambda: s.store.get(rev.id).state == "done")
    with pytest.raises(ValueError):
        s.add("cd", "/dev/sr9")
    with pytest.raises(ValueError):
        s.add("dvd-audio", "/dev/sr0")


def test_interrupted_jobs_restart(tmp_path):
    store = JobStore(str(tmp_path / "q.db"))
    j = store.add("cd", "/dev/sr0")
    store.set_state(j.id, "running")
    store.close()
    store = JobStore(str(tmp_path / "q.db"))
    ran = []
    s = Service(store, Config, {"cd": lambda c, job, ctx: ran.append(job.id) or {}},
                drives=lambda: [Drive("/dev/sr0")], watch=False,
                watcher_factory=lambda d: FakeWatcher(d, {}), poll=0.02)
    assert s.start() == [j.id]
    wait(lambda: store.get(j.id).state == "done")
    assert ran == [j.id]
    assert any("Verity stopped" in e["text"] for e in store.events(j.id))
    s.stop(); store.close()


def test_inserting_a_disc_queues_it(svc):
    ran = []
    script = {"/dev/sr0": [("inserted", "audio")] + [None] * 20 + [("removed", None), ("inserted", "audio")],
              "/dev/sr1": [None] * 10 + [("inserted", "bluray")]}
    cfg = Config(server_auto_cd="always", server_auto_video="off")
    s = svc({"cd": lambda c, job, ctx: ran.append((job.drive, job.params, job.source)) or {},
             "video": lambda c, job, ctx: ran.append("video") or {}},
            watch=True, script=script, kind_of=lambda d: "cd" if d == "/dev/sr0" else "video", cfg=cfg)
    wait(lambda: ran)
    time.sleep(0.4)
    # the disc that was in the drive at start-up isn't ripped; the next one is; video is off
    assert ran == [("/dev/sr0", {"require_match": False}, "auto")]
    assert s.drives["/dev/sr1"]["disc"] == "bluray"


def test_api_and_client(svc, tmp_path):
    def run(cfg, job, ctx):
        ctx.say("hello")
        log = tmp_path / f"{job.id}.log"
        log.write_text("rip log text")
        return {"ok": True, "log": str(log), "summary": "done"}
    s = svc({"cd": run})
    api = Api(s, "secret-token", "127.0.0.1", 0)
    api.serve_in_background()
    base = f"http://127.0.0.1:{api.server_address[1]}"
    try:
        with pytest.raises(ClientError, match="token"):
            Client(base, "wrong").status()
        c = Client(base, "secret-token")
        st = c.status()
        assert [d["device"] for d in st["drives"]] == ["/dev/sr0", "/dev/sr1"] and st["version"]
        j = c.add("cd", "/dev/sr1", {"require_match": True})
        wait(lambda: c.job(j["id"])["state"] == "done")
        assert "hello" in [e["text"] for e in c.events(j["id"])]
        assert c.log(j["id"]) == "rip log text"
        assert [x["id"] for x in c.jobs("done")] == [j["id"]]
        with pytest.raises(ClientError, match="no drive"):
            c.add("cd", "/dev/sr7")
        c.remove(j["id"])
        assert c.jobs() == []
        import urllib.request
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "<title>Verity</title>" in page and "secret-token" not in page
    finally:
        api.shutdown()


def test_cli_queue(svc, capsys):
    from verity import cli
    s = svc({"cd": lambda c, job, ctx: {"ok": True, "summary": "All tracks accurate"}})
    api = Api(s, "tok", "127.0.0.1", 0)
    api.serve_in_background()
    url = f"http://127.0.0.1:{api.server_address[1]}"
    try:
        assert cli.main(["queue", "--server", url, "--token", "tok", "add", "cd", "/dev/sr0"]) == 0
        assert "Queued job 1" in capsys.readouterr().out
        assert cli.main(["queue", "--server", url, "--token", "tok", "follow", "1"]) == 0
        out = capsys.readouterr().out
        assert "done" in out and "All tracks accurate" in out
        assert cli.main(["queue", "--server", url, "--token", "tok"]) == 0
        assert "/dev/sr1" in capsys.readouterr().out
    finally:
        api.shutdown()


def test_video_pipeline_needs_review_then_rips(tmp_path, monkeypatch, as_tool):
    from test_video import FAKE_MAKEMKV, _bd, HAVE_FFMPEG
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    import json
    from verity.video import makemkv as mk
    from verity.video import ripper as vr
    from verity.video import workflow
    from verity.video.identify import Identity, TitlePlan
    exe = tmp_path / "makemkvcon"; exe.write_text(FAKE_MAKEMKV); exe.chmod(0o755)
    exe = as_tool(exe)
    conf = tmp_path / "fake.json"
    conf.write_text(json.dumps({"titles": [
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3}],
        "argv_log": str(tmp_path / "argv.log")}))
    monkeypatch.setenv("FAKE_MKV", str(conf))
    monkeypatch.setattr(vr, "pick_backend", lambda cfg, kind, require=True: mk.MakeMKV(min_length=0, binary=str(exe)))
    known = {"yes": False}

    def ident(cfg, disc, titles, q="", y=0):
        i = Identity("Test Show", 2008, is_series=True, source="TheDiscDB" if known["yes"] else "manual")
        i.plans = {0: TitlePlan("episode", "Pilot", 1, 1, 1)}
        return [i], []
    monkeypatch.setattr(workflow, "identify_disc", ident)
    disc = _bd(tmp_path)
    store = JobStore(str(tmp_path / "q.db"))
    cfg = Config(video_output_dir=str(tmp_path / "out"), video_box_art=False, veritydb_url="",
                 eject_when_done=False)
    s = Service(store, lambda: cfg, drives=lambda: [], watch=False,
                watcher_factory=lambda d: FakeWatcher(d, {}), poll=0.02)
    s.start()
    try:
        j = s.add("video", "", {"path": disc.root, "require_match": True})
        wait(lambda: store.get(j.id).state == "needs_review", 30)
        known["yes"] = True
        s.retry(j.id)
        wait(lambda: store.get(j.id).state in ("done", "failed"), 60)
        job = store.get(j.id)
        assert job.state == "done", (job.error, store.events(j.id)[-5:])
        assert job.result["ok"] and job.title.startswith("TheDiscDB: Test Show")
        assert os.path.exists(job.result["tracks"][0]["file"]) and job.result["log"]
        assert "Pilot" in job.result["tracks"][0]["name"]
    finally:
        s.stop(); store.close()


def test_serialize_round_trips():
    from verity.metadata import AlbumMeta, TrackMeta
    from verity.server import serialize as sz
    from verity.toc import TOC, Track
    from verity.video.disc import StreamInfo, VideoTitle
    from verity.video.identify import Identity, TitlePlan
    t = VideoTitle(3, 1500.5, 10, 12, "00800.mpls", "262", streams="H.264 · 2 audio",
                   tracks=[StreamInfo(0, "audio", "eng", "TrueHD", 8)])
    assert sz.title_from_dict(sz.title_to_dict(t)) == t
    i = Identity("Show", 2008, True, 2, source="TheDiscDB", cover=b"x",
                 plans={3: TitlePlan("episode", "Pilot", 2, 1, 1)})
    back = sz.ident_from_dict(__import__("json").loads(__import__("json").dumps(sz.ident_to_dict(i))))
    assert back.plans == i.plans and back.title == "Show" and back.cover is None
    toc = TOC([Track(1, 0, 20000), Track(2, 20000, 15000)], 35000)
    assert sz.toc_from_dict(sz.toc_to_dict(toc)).musicbrainz_id() == toc.musicbrainz_id()
    a = AlbumMeta(album="A", album_artist="B", tracks=[TrackMeta("x", "y")], cover=b"z")
    assert sz.album_from_dict(sz.album_to_dict(a)).tracks[0].title == "x"


def test_video_review_names_from_the_app(tmp_path, monkeypatch, as_tool):
    """An unknown disc is held with its titles; names sent back are used for the rip."""
    from test_video import FAKE_MAKEMKV, _bd, HAVE_FFMPEG
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    import json
    from verity.video import makemkv as mk
    from verity.video import ripper as vr
    from verity.video import workflow
    from verity.video.identify import Identity, TitlePlan
    exe = tmp_path / "makemkvcon"; exe.write_text(FAKE_MAKEMKV); exe.chmod(0o755)
    exe = as_tool(exe)
    conf = tmp_path / "fake.json"
    conf.write_text(json.dumps({"titles": [
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3},
        {"index": 1, "source": "00764.mpls", "segments": "274", "disc_seconds": 4, "file_seconds": 4}],
        "argv_log": str(tmp_path / "argv.log")}))
    monkeypatch.setenv("FAKE_MKV", str(conf))
    monkeypatch.setattr(vr, "pick_backend", lambda cfg, kind, require=True: mk.MakeMKV(min_length=0, binary=str(exe)))
    monkeypatch.setattr(workflow, "identify_disc", lambda *a, **k: (
        [Identity("TESTSHOW", source="manual", plans={0: TitlePlan("extra"), 1: TitlePlan("extra")})], []))
    disc = _bd(tmp_path)
    store = JobStore(str(tmp_path / "q.db"))
    cfg = Config(video_output_dir=str(tmp_path / "out"), video_box_art=False, veritydb_url="")
    s = Service(store, lambda: cfg, drives=lambda: [], watch=False,
                watcher_factory=lambda d: FakeWatcher(d, {}), poll=0.02)
    s.start()
    try:
        j = s.add("video", "", {"path": disc.root, "require_match": True})
        wait(lambda: store.get(j.id).state == "needs_review", 30)
        rev = store.get(j.id).result["review"]
        assert rev["type"] == "video" and [t["source_file"] for t in rev["titles"]] == ["00763.mpls", "00764.mpls"]
        assert rev["candidates"][0]["title"] == "TESTSHOW" and rev["content_hash"] == disc.content_hash
        ident = dict(rev["candidates"][0], title="Test Show", year=2008, is_series=True, season=1,
                     plans={"0": {"kind": "episode", "name": "Pilot", "season": 1, "episode": 1},
                            "1": {"kind": "skip"}})
        # wrong disc: held again
        s.retry(j.id, {"ident": ident, "require_match": False, "content_hash": "0" * 32})
        wait(lambda: store.get(j.id).state == "needs_review" and store.get(j.id).started, 30)
        assert "different disc" in store.get(j.id).error
        s.retry(j.id, {"content_hash": disc.content_hash})
        wait(lambda: store.get(j.id).state in ("done", "failed"), 60)
        job = store.get(j.id)
        assert job.state == "done", (job.error, store.events(j.id)[-5:])
        files = [t["file"] for t in job.result["tracks"] if t["file"]]
        assert len(files) == 1 and files[0].replace(os.sep, "/").endswith("Test Show (2008)/Season 01/Test Show S01E01 - Pilot.mkv"), files
    finally:
        s.stop(); store.close()


_QAPP = None


def test_queue_tab_names_a_cd_for_the_service(svc, monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("HOME", str(tmp_path))
    from PyQt6.QtWidgets import QApplication
    global _QAPP
    _QAPP = QApplication.instance() or QApplication([])
    from verity.server.serialize import toc_to_dict
    from verity.toc import TOC, Track
    toc = TOC([Track(1, 0, 20000), Track(2, 20000, 15000)], 35000)
    got = {}

    def run(cfg, job, ctx):
        if not job.params.get("album"):
            raise pl.NeedsReview("not recognised", {"type": "cd", "toc": toc_to_dict(toc)})
        got.update(job.params)
        return {"ok": True, "summary": "All tracks accurate"}
    s = svc({"cd": run})
    api = Api(s, "tok", "127.0.0.1", 0)
    api.serve_in_background()
    from verity import gui, queue_gui
    w = gui.MainWindow()
    try:
        q = w.queue_tab
        q.f_server.setText(f"http://127.0.0.1:{api.server_address[1]}"); q.f_token.setText("tok")
        q.connect_server()
        j = s.add("cd", "/dev/sr0")

        def spin(cond, secs=10):
            t = time.time()
            while time.time() - t < secs:
                _QAPP.processEvents()
                if cond():
                    return True
                time.sleep(0.02)
            raise AssertionError("timed out")
        w.tabs.setCurrentWidget(q); w.show()
        spin(lambda: s.store.get(j.id).state == "needs_review")
        q.poll(); spin(lambda: any(x["state"] == "needs_review" for x in q.jobs))
        assert q.drives.topLevelItemCount() == 2
        q.tree.setCurrentItem(q.tree.topLevelItem(0))
        assert q.b_review.isEnabled() and q.b_anyway.isEnabled()
        dlg = queue_gui.CDReviewDialog(q.current_job()["result"]["review"], q.cfg, w, q)
        assert dlg.tree.topLevelItemCount() == 2
        dlg.f_artist.setText("Band"); dlg.f_album.setText("Record")
        dlg.tree.topLevelItem(0).setText(2, "Opener")
        album = dlg.album()
        q._call(q.client.retry, j.id, {"album": album, "require_match": False, "musicbrainz_id": dlg.mb_id})
        spin(lambda: s.store.get(j.id).state == "done")
        assert got["album"]["album"] == "Record" and got["album"]["tracks"][0]["title"] == "Opener"
        assert got["album"]["tracks"][1]["title"] == "Track 02" and got["musicbrainz_id"] == toc.musicbrainz_id()
        q.poll(); spin(lambda: any(x["state"] == "done" for x in q.jobs))
        assert "accurate" in q.tree.topLevelItem(0).text(5)
    finally:
        w.close(); api.shutdown()


# ---------------------------------------------------------------- one disk, several rips
def test_publish_merges_and_rewrites(tmp_path, monkeypatch):
    from verity.server import staging as sg
    stage, final = tmp_path / "stage", tmp_path / "lib"
    (stage / "Band" / "1999 - LP").mkdir(parents=True)
    (final / "Band" / "1999 - LP").mkdir(parents=True)
    (final / "Band" / "1999 - LP" / "01 - One.flac").write_bytes(b"old")
    (stage / "Band" / "1999 - LP" / "01 - One.flac").write_bytes(b"new" * 1000)
    (stage / "Band" / "1999 - LP" / "LP.log").write_text(f"Output {stage}/Band/1999 - LP\n")
    # pretend they're different disks, so files are copied
    monkeypatch.setattr(sg, "device_of", lambda p: 1 if str(p).startswith(str(stage)) else 2)
    prog = []
    moved = sg.publish(str(stage), str(final), prog.append)
    new = final / "Band" / "1999 - LP" / "01 - One (2).flac"
    assert new.read_bytes() == b"new" * 1000 and (final / "Band" / "1999 - LP" / "01 - One.flac").read_bytes() == b"old"
    assert str(final) in (final / "Band" / "1999 - LP" / "LP.log").read_text()
    assert not stage.exists() and prog[-1] == 1.0
    r = sg.rebase({"folder": f"{stage}/Band/1999 - LP", "files": [str(stage / "Band" / "1999 - LP" / "01 - One.flac")]},
                  str(stage), str(final), moved)
    assert r["folder"] == f"{final}/Band/1999 - LP" and r["files"] == [str(new)]


def _disk_pipeline(log, rip_secs=0.3, move_secs=0.3):
    from verity.server import staging as sg

    def run(cfg, job, ctx):
        def rip():
            log.append(("rip", job.id, time.monotonic()))
            os.makedirs(cfg.output_dir, exist_ok=True)
            with open(os.path.join(cfg.output_dir, f"{job.id}.flac"), "wb") as fh:
                fh.write(b"x" * 1000)
            time.sleep(rip_secs)
            log.append(("ripped", job.id, time.monotonic()))
            return {"ok": True, "folder": cfg.output_dir}
        return pl._with_disk(cfg, ctx, job, "output_dir", 1000, rip)
    real = sg.publish

    def slow_publish(stage, final, progress=lambda f: None, cancel=None):
        log.append(("move", int(stage.rsplit("-", 1)[1]), time.monotonic()))
        time.sleep(move_secs)
        r = real(stage, final, progress, cancel)
        log.append(("moved", int(stage.rsplit("-", 1)[1]), time.monotonic()))
        return r
    return run, slow_publish


def _spans(log, start, end):
    s = {j: t for k, j, t in log if k == start}
    return {j: (s[j], t) for k, j, t in log if k == end}


def test_staged_rips_run_together_and_move_one_at_a_time(svc, tmp_path, monkeypatch):
    from verity.server import staging as sg
    log = []
    run, slow_publish = _disk_pipeline(log)
    monkeypatch.setattr(sg, "publish", slow_publish)
    lib, stage_root = tmp_path / "lib", tmp_path / "staging"
    monkeypatch.setattr(sg, "device_of", lambda p: 1 if str(p).startswith(str(stage_root)) else 2)
    cfg = Config(output_dir=str(lib), server_staging_dir=str(stage_root))
    s = svc({"cd": run}, cfg=cfg)
    a, b, c = s.add("cd", "/dev/sr0"), s.add("cd", "/dev/sr1"), s.add("cd", "/dev/sr0")
    wait(lambda: all(s.store.get(j.id).state == "done" for j in (a, b, c)), 20)
    rips, moves = _spans(log, "rip", "ripped"), _spans(log, "move", "moved")
    assert rips[a.id][0] < rips[b.id][1] and rips[b.id][0] < rips[a.id][1]        # ripped side by side
    spans = sorted(moves.values())
    assert all(x[1] <= y[0] + 0.01 for x, y in zip(spans, spans[1:]))          # moved one at a time
    assert rips[c.id][0] < moves[a.id][1]                  # the drive was free while job a moved
    assert sorted(os.listdir(lib)) == [f"{a.id}.flac", f"{b.id}.flac", f"{c.id}.flac"]
    assert s.store.get(a.id).result["folder"] == str(lib)
    assert any("Moving into" in e["text"] for e in s.store.events(a.id))


def test_serial_mode_takes_turns(svc, tmp_path):
    log = []
    run, _ = _disk_pipeline(log, rip_secs=1.5)     # long enough that the lanes always meet
    cfg = Config(output_dir=str(tmp_path / "lib"), server_disk_writes="serial")
    s = svc({"cd": run}, cfg=cfg)
    a, b = s.add("cd", "/dev/sr0"), s.add("cd", "/dev/sr1")
    wait(lambda: all(s.store.get(j.id).state == "done" for j in (a, b)), 20)
    r = sorted(_spans(log, "rip", "ripped").values())
    assert r[0][1] <= r[1][0] + 0.01
    assert any("Waiting for another rip" in e["text"] for j in (a, b) for e in s.store.events(j.id))


def test_series_go_to_the_shows_library_and_existing_folders(tmp_path, monkeypatch, as_tool):
    from test_video import FAKE_MAKEMKV, _bd, HAVE_FFMPEG
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    import json
    from verity.video import makemkv as mk
    from verity.video import naming
    from verity.video import ripper as vr
    from verity.video import workflow
    from verity.video.identify import Identity, TitlePlan
    shows, movies = tmp_path / "TV Shows", tmp_path / "Movies"
    (shows / "Test Show (2008) {tvdb-761481}" / "Season 01").mkdir(parents=True)
    movies.mkdir()
    assert naming.existing_folder(str(shows), "Test Show (2008)") == "Test Show (2008) {tvdb-761481}"
    assert naming.existing_folder(str(shows), "test show (2008)") == "Test Show (2008) {tvdb-761481}"
    assert naming.existing_folder(str(shows), "Other (2001)") == "Other (2001)"
    cfg = Config(video_output_dir=str(tmp_path / "Videos"), video_movies_dir=str(movies),
                 video_shows_dir=str(shows), video_box_art=False, veritydb_url="")
    assert naming.library_dir(cfg, Identity("X", is_series=True)) == str(shows)
    assert naming.library_dir(cfg, Identity("X")) == str(movies)
    exe = tmp_path / "makemkvcon"; exe.write_text(FAKE_MAKEMKV); exe.chmod(0o755)
    exe = as_tool(exe)
    conf = tmp_path / "fake.json"
    conf.write_text(json.dumps({"titles": [
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3}],
        "argv_log": str(tmp_path / "argv.log")}))
    monkeypatch.setenv("FAKE_MKV", str(conf))
    monkeypatch.setattr(vr, "pick_backend", lambda cfg, kind, require=True: mk.MakeMKV(min_length=0, binary=str(exe)))
    monkeypatch.setattr(workflow, "identify_disc", lambda *a, **k: (
        [Identity("Test Show", 2008, is_series=True, source="TheDiscDB",
                  plans={0: TitlePlan("episode", "Pilot", 1, 1, 1)})], []))
    disc = _bd(tmp_path)
    store = JobStore(str(tmp_path / "q.db"))
    s = Service(store, lambda: cfg, drives=lambda: [], watch=False,
                watcher_factory=lambda d: FakeWatcher(d, {}), poll=0.02)
    s.start()
    try:
        j = s.add("video", "", {"path": disc.root})
        wait(lambda: store.get(j.id).state in ("done", "failed"), 60)
        job = store.get(j.id)
        assert job.state == "done", job.error
        f = job.result["tracks"][0]["file"]
        assert f == str(shows / "Test Show (2008) {tvdb-761481}" / "Season 01" / "Test Show S01E01 - Pilot.mkv"), f
        assert os.path.exists(f) and not os.path.exists(tmp_path / "Videos" / "Test Show (2008)")
    finally:
        s.stop(); store.close()


def test_auto_rip_settings_from_the_app(tmp_path):
    cfg = Config(server_auto_cd="matched", server_auto_video="matched")
    saved = []
    store = JobStore(str(tmp_path / "q.db"))
    s = Service(store, lambda: cfg, {"cd": lambda c, job, ctx: {}}, drives=lambda: [Drive("/dev/sr0", "P", "BD")],
                watch=True, kind_of=lambda d: "cd", watcher_factory=lambda d: FakeWatcher(d, {}),
                poll=0.02, grace=0.0, save_cfg=saved.append)
    s.start()
    api = Api(s, "tok", "127.0.0.1", 0)
    api.serve_in_background()
    try:
        c = Client(f"http://127.0.0.1:{api.server_address[1]}", "tok")
        assert c.status()["settings"] == {"auto_cd": "matched", "auto_video": "matched",
                                          "ai_naming": False}
        assert c.set_settings(auto_cd="off") == {"auto_cd": "off", "auto_video": "matched",
                                                 "ai_naming": False}
        assert c.set_settings(ai_naming=True)["ai_naming"] is True and cfg.ai_naming
        assert cfg.server_auto_cd == "off" and saved == [cfg, cfg]
        s._auto_queue("/dev/sr0")                     # a disc goes in: nothing is queued now
        assert store.list() == []
        c.set_settings(auto_cd="always", auto_video="off")
        s._auto_queue("/dev/sr0")
        assert [(j.kind, j.params["require_match"]) for j in store.list()] == [("cd", False)]
        with pytest.raises(ClientError, match="must be one of"):
            c.set_settings(auto_cd="sometimes")
    finally:
        api.shutdown()
        s.stop()
        store.close()
