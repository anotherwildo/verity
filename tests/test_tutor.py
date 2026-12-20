"""Help › Ask the Tutor: manual sections, the window map, and a session
against a small fake Ollama server."""
import importlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

BINDING = "PyQt6"     # the app's Qt binding
PACKAGE = "verity"
APP = "Verity"
DIST = "verity-ripper"

pytest.importorskip(BINDING)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
importlib.import_module(BINDING + ".QtWidgets")
tutor = importlib.import_module(PACKAGE + ".tutor")


class FakeOllama(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, json.dumps({"models": [{"name": "nomic-embed-text:latest"},
                                               {"name": "qwen3:8b"}]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOllama.seen.append(body)
        pieces = ["1. Open ", "<think>hmm</think>", "**Help**."]
        lines = [json.dumps({"message": {"content": p}, "done": False}) for p in pieces]
        lines.append(json.dumps({"message": {"content": ""}, "done": True}))
        self._send(200, ("\n".join(lines) + "\n").encode(), "application/x-ndjson")


@pytest.fixture
def ollama(monkeypatch):
    FakeOllama.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("TUTOR_MODEL", "")
    yield
    srv.shutdown()


MANUAL = """# Demo

A demo app for testing.

## Installing

Run the installer.

## Exporting presets

Use **File › Export** to save a preset as a file. Presets export as JSON.

```
# not a heading inside code
```

## Troubleshooting

If the device isn't found, check the cable.
"""


def test_sections_and_picking():
    secs = tutor.split_sections(MANUAL)
    titles = [t for t, _ in secs]
    assert titles == ["Demo", "Demo › Installing", "Demo › Exporting presets",
                      "Demo › Troubleshooting"]
    assert "# not a heading" in secs[2][1]
    picked = [t for t, _ in tutor.pick_sections(secs, "How do I export a preset?")]
    assert picked[0] == "Demo" and "Demo › Exporting presets" in picked
    assert "Demo › Troubleshooting" not in picked


def test_the_manual_is_found():
    docs = tutor.find_docs(PACKAGE, DIST)
    assert docs and docs[0].read_text(encoding="utf-8").strip()


def test_client_status_and_stream(ollama):
    c = tutor.Ollama()
    st = c.status()
    assert st["available"] and st["model"] == "qwen3:8b" and st["models"] == ["qwen3:8b"]
    assert "".join(c.chat_stream([], "qwen3:8b")) == "1. Open **Help**."
    assert FakeOllama.seen[-1]["think"] is False


def test_no_ollama_hides_nothing_breaks():
    assert tutor.Ollama("http://127.0.0.1:9").status()["available"] is False


def test_menu_action_and_a_session(ollama, qtbot=None):
    W = importlib.import_module(BINDING + ".QtWidgets")
    app = W.QApplication.instance() or W.QApplication([])
    win = W.QMainWindow()
    tabs = W.QTabWidget()
    page = W.QWidget()
    lay = W.QVBoxLayout(page)
    b = W.QPushButton("Export preset")
    b.setToolTip("Save the preset to a file")
    lay.addWidget(b)
    tabs.addTab(page, "Presets")
    win.setCentralWidget(tabs)
    help_menu = win.menuBar().addMenu("&Help")
    help_menu.addAction("About")
    t = tutor.add_tutor_action(help_menu, win, APP, PACKAGE, DIST)

    def spin(sec):
        end = time.time() + sec
        while time.time() < end:
            app.processEvents()
            time.sleep(0.02)

    spin(1.0)
    assert t.action.isVisible() and help_menu.actions()[0] is t.action
    m = tutor.ui_map(win)
    assert "Menu Help › About" in m and "Tab “Presets”: Export preset (Save the preset" in m
    dlg = t.open()
    dlg.ask("How do I export a preset?")
    spin(1.5)
    assert [h["role"] for h in dlg.history] == ["user", "assistant"]
    assert dlg.history[1]["content"] == "1. Open **Help**."
    sent = FakeOllama.seen[-1]["messages"]
    assert sent[0]["role"] == "system" and APP in sent[0]["content"]
    assert "Export preset" in sent[0]["content"]          # the window map
    assert sent[-1] == {"role": "user", "content": "How do I export a preset?"}
    dlg.ask("And then?")
    spin(1.5)
    assert len(FakeOllama.seen[-1]["messages"]) == 4      # system + first exchange + new
    dlg.close()
    spin(0.2)
