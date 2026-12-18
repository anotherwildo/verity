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


def test_video_pipeline_needs_review_then_rips(tmp_path, monkeypatch):
    from test_video import FAKE_MAKEMKV, _bd, HAVE_FFMPEG
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg missing")
    import json
    from verity.video import makemkv as mk
    from verity.video import ripper as vr
    from verity.video import workflow
    from verity.video.identify import Identity, TitlePlan
    exe = tmp_path / "makemkvcon"; exe.write_text(FAKE_MAKEMKV); exe.chmod(0o755)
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
