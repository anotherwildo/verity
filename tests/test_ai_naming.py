"""AI naming with a stand-in Ollama server: no real model needed."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from verity.config import Config  # noqa: E402
from verity.video import ai  # noqa: E402
from verity.video import identify as vi  # noqa: E402
from verity.video.identify import Identity, TitlePlan  # noqa: E402
from verity.video.ripper import VideoRipper  # noqa: E402
from test_video import HAVE_FFMPEG, _bd, fake_makemkv  # noqa: E402,F401


class FakeOllama:
    """Answers /api/tags and /api/chat like Ollama; records what it was asked."""
    def __init__(self, models=("qwen2.5vl:7b",), match=None, describe=None):
        self.asked = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj):
                b = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                self._json({"models": [{"name": m} for m in models]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                msg = body["messages"][-1]
                outer.asked.append(body)
                if msg.get("images"):
                    self._json({"message": {"content": json.dumps(describe or {
                        "kind": "episode", "screen_title": "THE TEST", "screen_part": "",
                        "summary": "people talk"})}})
                else:
                    self._json({"message": {"content": json.dumps(match or {"titles": []})}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()


@pytest.fixture
def ollama():
    made = []

    def make(**kw):
        f = FakeOllama(**kw)
        made.append(f)
        return f
    yield make
    for f in made:
        f.close()


def test_pick_and_check(ollama):
    assert ai.pick(["llama3.1:8b", "gemma3:4b", "qwen2.5vl:7b"], "", ai.VISION) == "qwen2.5vl:7b"
    assert ai.pick(["gemma3:4b"], "qwen2.5vl:7b", ai.VISION) == "gemma3:4b"
    assert ai.pick(["mine:latest"], "mine", ai.VISION) == "mine:latest"
    f = ollama(models=("llama3.1:8b",))
    found = ai.check(Config(ai_url=f.url))
    assert found["text"] == "llama3.1:8b" and "qwen2.5vl" in found["error"]
    assert "isn't answering" in ai.check(Config(ai_url="http://127.0.0.1:9"))["error"]


def test_apply_only_takes_confident_answers_that_fit():
    eps = {n: {"name": f"Ep {n}"} for n in range(1, 9)}
    plans = {1: TitlePlan("episode", "Episode 5", 1, 5, 5, source="guess"),
             2: TitlePlan("episode", "Episode 6", 1, 6, 6, source="guess"),
             3: TitlePlan("episode", "Episode 7", 1, 7, 7, source="guess"),
             4: TitlePlan("episode", "Pilot", 1, 1, 1, source="TheDiscDB"),
             5: TitlePlan("extra", "Extra 1", 1, source="guess")}
    answers = [
        {"title": 1, "kind": "episode", "episode": 5, "confidence": 0.9},
        {"title": 2, "kind": "extra", "extra_type": "documentary", "name": "Making It",
         "confidence": 0.85},
        {"title": 3, "kind": "episode", "episode": 6, "confidence": 0.4},      # unsure: kept
        {"title": 4, "kind": "extra", "confidence": 1.0},                      # database: untouched
        {"title": 5, "kind": "episode", "episode": 5, "confidence": 0.8},      # 5 is taken
    ]
    notes = ai.apply(plans, answers, eps, 1, 0.7, True)
    assert plans[1].describe() == "S01E05 Ep 5" and plans[1].source == "AI"
    assert plans[2].kind == "extra" and plans[2].extra_folder == "behind the scenes"
    assert plans[3].describe() == "S01E07 Episode 7" and plans[4].source == "TheDiscDB"
    assert plans[5].kind == "extra"
    assert any("unsure" in n for n in notes) and any("doesn't fit" in n for n in notes)
    plans[3] = TitlePlan("episode", "", 1, 5, 5, source="guess")
    assert ai.clashes(plans) == ["check: titles 1 and 3 are both episode 5"]


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
def test_contact_sheet_is_one_jpeg(tmp_path):
    import subprocess
    f = tmp_path / "t.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10",
                    "-t", "20", "-c:v", "mpeg2video", str(f)], check=True)
    sheet = ai.contact_sheet(str(f), [1, 5, 9, 12, 15, 18], width=160)
    assert sheet[:2] == b"\xff\xd8"
    w = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of",
                        "csv=p=0", "-"], input=sheet, capture_output=True).stdout.decode().strip()
    assert w == "480,180"                                     # 3 across, 2 rows of 90


def test_rip_renames_titles_after_the_ai_looks(tmp_path, fake_makemkv, ollama, monkeypatch):
    backend = fake_makemkv([
        {"index": 0, "source": "00763.mpls", "segments": "262", "disc_seconds": 3, "file_seconds": 3},
        {"index": 1, "source": "00764.mpls", "segments": "274", "disc_seconds": 3, "file_seconds": 3},
        {"index": 2, "source": "00765.mpls", "segments": "275", "disc_seconds": 3, "file_seconds": 3,
         "streams": [{"type": "Video"}, {"type": "Audio", "lang": "eng", "ch": 2},
                     {"type": "Subtitles", "lang": "eng"}]},
    ])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    f = ollama(match={"titles": [
        {"title": 0, "kind": "episode", "episode": 5, "confidence": 0.95, "why": "title card"},
        {"title": 1, "kind": "extra", "extra_type": "documentary", "name": "The Making of the Test",
         "confidence": 0.9, "why": "interviews"},
        {"title": 2, "kind": "episode", "episode": 6, "confidence": 0.9, "why": "plot"}]})
    monkeypatch.setattr(vi, "tmdb_season", lambda *a, **k: {
        5: {"name": "The Five", "overview": "five", "runtime": 25},
        6: {"name": "The Six", "overview": "six", "runtime": 25},
        7: {"name": "The Seven", "overview": "seven", "runtime": 25}})
    ident = Identity("Test Show", 2008, is_series=True, tmdb_id="42", source="TMDB")
    # what the length-based guess gives three same-length titles, starting at episode 5
    ident.plans = {i: TitlePlan("episode", f"Episode {5 + i}", 1, 5 + i, 5 + i, source="guess")
                   for i in range(3)}
    cfg = Config(ai_naming=True, ai_url=f.url, tmdb_api_key="k" * 32, write_log=True,
                 video_write_nfo=False, video_box_art=False, veritydb_url="")
    out = tmp_path / "TV"
    events = []
    res = VideoRipper(cfg, disc, backend, titles, ident, str(out),
                      on_event=lambda k, **kw: events.append((k, kw))).run()
    season = out / "Test Show (2008)" / "Season 01"
    assert sorted(os.listdir(season)) == ["Test Show S01E05 - The Five.mkv",
                                          "Test Show S01E06 - The Six.mkv", "behind the scenes"]
    assert os.listdir(season / "behind the scenes") == ["The Making of the Test.mkv"]
    # three vision calls with two contact sheets each, then one matching call
    pics = [len(b["messages"][-1].get("images") or []) for b in f.asked]
    assert pics == [2, 2, 2, 0]
    match_prompt = f.asked[-1]["messages"][-1]["content"]
    assert "E6: The Six (25 min) — six" in match_prompt and "THE TEST" in match_prompt
    assert '"Hi' in f.asked[2]["messages"][-1]["content"] or "Hi" in f.asked[2]["messages"][-1]["content"]
    log = open(res.log_path).read()
    assert "AI naming with qwen2.5vl:7b" in log and "S01E06 Episode 6 → Extra: The Making" in log and "S01E07 Episode 7 → S01E06 The Six" in log
    assert "[AI]" in log
    assert [kw["result"].title.index for k, kw in events if k == "title_done"] == [0, 1, 2]
    assert any(k == "progress" and "AI" in kw["phase"] for k, kw in events)


def test_ai_off_or_unreachable_never_loses_a_rip(tmp_path, fake_makemkv):
    backend = fake_makemkv([{"index": 0, "source": "00763.mpls", "segments": "262",
                             "disc_seconds": 3, "file_seconds": 3}])
    disc = _bd(tmp_path)
    titles = backend.scan(disc).titles
    ident = Identity("Test Show", 2008, is_series=True)
    ident.plans = {0: TitlePlan("episode", "Episode 1", 1, 1, 1, source="guess")}
    cfg = Config(ai_naming=True, ai_url="http://127.0.0.1:9", write_log=True,
                 video_write_nfo=False, video_box_art=False, veritydb_url="")
    res = VideoRipper(cfg, disc, backend, titles, ident, str(tmp_path / "TV")).run()
    assert res.titles[0].status == "ok" and os.path.exists(res.titles[0].path)
    assert "AI naming skipped: Ollama isn't answering" in open(res.log_path).read()
