"""Help › Ask the Tutor: a local AI that teaches you how to use this app.

It answers from this app's own manual (README) and a map of the window's
menus, tabs and buttons, using a model you run yourself with Ollama
(https://ollama.com). It's optional: the menu item only appears while Ollama
is running, and nothing is sent anywhere except your Ollama server.

Settings (environment):
    OLLAMA_URL       the Ollama server (default http://127.0.0.1:11434)
    TUTOR_MODEL      the model to use (default: a preferred one you have)
    TUTOR_NUM_CTX    context window (default 8192, fits a 6 GB graphics card)

This file is shared by Wildo's apps; it uses only the standard library and
whichever Qt binding the app already uses (PySide6 or PyQt6).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

if "PyQt6" in sys.modules and "PySide6" not in sys.modules:
    from PyQt6.QtCore import QCoreApplication, QSettings, Qt, QThread
    from PyQt6.QtCore import pyqtSignal as Signal
    from PyQt6.QtGui import QAction
    from PyQt6.QtWidgets import (QAbstractButton, QComboBox, QDialog, QGroupBox,
                                 QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu,
                                 QPushButton, QTabWidget, QTextBrowser, QVBoxLayout)
else:
    from PySide6.QtCore import QCoreApplication, QSettings, Qt, QThread, Signal
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import (QAbstractButton, QComboBox, QDialog, QGroupBox,
                                   QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu,
                                   QPushButton, QTabWidget, QTextBrowser, QVBoxLayout)

DEFAULT_URL = "http://127.0.0.1:11434"
PREFERRED = ("qwen3:8b", "qwen3:4b", "qwen3", "llama3.1", "llama3.2", "gemma3", "mistral")
NUM_CTX = int(os.environ.get("TUTOR_NUM_CTX", "8192"))
DOC_BUDGET = 9000          # characters of the manual per question
MAP_BUDGET = 3500          # characters of the window map
HISTORY_TURNS = 6


# ================================================================ Ollama
class OllamaError(RuntimeError):
    pass


class Ollama:
    def __init__(self, url: str | None = None, model: str | None = None, timeout: float = 4):
        self.url = (url or os.environ.get("OLLAMA_URL") or DEFAULT_URL).rstrip("/")
        self.model = model if model is not None else os.environ.get("TUTOR_MODEL", "")
        self.timeout = timeout

    def _open(self, path, body=None, timeout=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout or self.timeout)

    def models(self) -> list[str]:
        try:
            with self._open("/api/tags") as r:
                names = [m["name"] for m in json.load(r).get("models", [])]
        except (OSError, ValueError, KeyError, TypeError):
            return []
        return [n for n in names if "embed" not in n.lower()]

    def pick(self, models: list[str], wanted: str = "") -> str:
        for w in (wanted, self.model):
            if w:
                for m in models:
                    if m == w or m == f"{w}:latest":
                        return m
        for p in PREFERRED:
            for m in models:
                if m == p or m.startswith(p + ":"):
                    return m
        return models[0] if models else ""

    def status(self) -> dict:
        models = self.models()
        model = self.pick(models)
        return {"available": bool(model), "url": self.url, "model": model, "models": models}

    def chat_stream(self, messages, model, temperature=0.3):
        body = {"model": model, "messages": messages, "stream": True, "think": False,
                "options": {"num_ctx": NUM_CTX, "temperature": temperature}}
        try:
            resp = self._open("/api/chat", body, timeout=300)
        except urllib.error.HTTPError as e:
            detail = _error_text(e)
            if "think" not in detail.lower():
                raise OllamaError(detail) from None
            body.pop("think")          # a model that can't switch thinking off
            try:
                resp = self._open("/api/chat", body, timeout=300)
            except urllib.error.HTTPError as e2:
                raise OllamaError(_error_text(e2)) from None
            except OSError as e2:
                raise OllamaError(f"Couldn't reach Ollama at {self.url}: {e2}") from None
        except OSError as e:
            raise OllamaError(f"Couldn't reach Ollama at {self.url}: {e}") from None
        hide = ThinkFilter()
        with resp:
            for line in resp:
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("error"):
                    raise OllamaError(str(msg["error"]))
                text = hide.feed((msg.get("message") or {}).get("content", ""))
                if text:
                    yield text
                if msg.get("done"):
                    break


def _error_text(e) -> str:
    try:
        return json.loads(e.read()).get("error") or f"Ollama said {e.code}"
    except (ValueError, OSError, AttributeError):
        return f"Ollama said {e.code}"


class ThinkFilter:
    """Drops <think>…</think> blocks that some models write into the reply."""

    def __init__(self):
        self.inside = False
        self.buf = ""

    def feed(self, text: str) -> str:
        self.buf += text
        out = []
        while self.buf:
            tag = "</think>" if self.inside else "<think>"
            i = self.buf.find(tag)
            if i >= 0:
                if not self.inside:
                    out.append(self.buf[:i])
                self.buf = self.buf[i + len(tag):]
                self.inside = not self.inside
                continue
            keep = 0
            for k in range(min(len(tag) - 1, len(self.buf)), 0, -1):
                if tag.startswith(self.buf[-k:]):
                    keep = k
                    break
            if not self.inside:
                out.append(self.buf[:len(self.buf) - keep])
            self.buf = self.buf[len(self.buf) - keep:] if keep else ""
            break
        return "".join(out)


# ================================================================ the manual
def find_docs(package: str, dist: str) -> list[Path]:
    """The app's manual: bundled in the package (help/), the repository's
    README when running from a checkout, or the installed doc folder."""
    here = Path(sys.modules[package].__file__).resolve().parent if package in sys.modules \
        else Path(__file__).resolve().parent
    found = sorted((here / "help").glob("*.md"))
    if found:
        return found
    repo = here.parent / "README.md"
    if repo.is_file():
        return [repo]
    for d in (Path("/usr/share/doc"), Path("/usr/local/share/doc")):
        for p in sorted(d.glob(f"{dist}*/README.md")):
            return [p]
    return []


def split_sections(text: str) -> list[tuple[str, str]]:
    """Markdown into (heading path, body) sections; images and HTML dropped."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"<[^>\n]+>", "", text)
    out, path, body = [], [], []
    in_code = False

    def flush():
        b = "\n".join(body).strip()
        if b:
            out.append((" › ".join(path) or "Introduction", b))

    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
        if m:
            flush()
            body = []
            level = len(m.group(1))
            path = path[:level - 1] + [m.group(2)]
        else:
            body.append(line)
    flush()
    return out


_STOP = set("""a an and are as at be but by can do does for from how i if in into is it its
me my of on or so that the then there this to up use using want what when where which
who why will with you your get set make work way just like""".split())


def terms(q: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9][a-z0-9+#.-]*", q.lower())
            if len(w) > 2 and w not in _STOP]


def pick_sections(sections, question: str, budget: int = DOC_BUDGET):
    """The sections that best match the question, in manual order, within
    budget; the introduction always comes first."""
    if not sections:
        return []
    qs = terms(question)
    scored = []
    for i, (title, body) in enumerate(sections):
        t, b = title.lower(), body.lower()
        s = sum(3 * t.count(w) + min(b.count(w), 5) for w in qs)
        scored.append((s, i))
    chosen = {0}
    used = min(len(sections[0][1]), 900)
    for s, i in sorted(scored, key=lambda x: (-x[0], x[1])):
        if s <= 0:
            break
        size = len(sections[i][1]) + len(sections[i][0])
        if i in chosen or used + min(size, 2500) > budget:
            continue
        chosen.add(i)
        used += min(size, 2500)
    out = []
    for i in sorted(chosen):
        title, body = sections[i]
        limit = 900 if i == 0 and len(chosen) > 1 else 2500
        out.append((title, body if len(body) <= limit else body[:limit].rsplit(" ", 1)[0] + " …"))
    return out


# ============================================================ the window map
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("&&", "\0").replace("&", "").replace("\0", "&")).strip()


def ui_map(window, budget: int = MAP_BUDGET) -> str:
    """The window's menus, tabs and controls as short text, so the tutor
    names the real buttons."""
    lines = []

    def menu(m, prefix):
        for a in m.actions():
            if a.isSeparator() or not a.isVisible():
                continue
            name = _clean(a.text())
            if not name:
                continue
            if a.menu() is not None:
                menu(a.menu(), f"{prefix} › {name}")
            else:
                tip = _clean(a.statusTip() or a.toolTip() or "")
                tip = "" if tip == name else tip
                lines.append(f"- {prefix} › {name}" + (f" — {tip}" if tip else ""))

    if isinstance(window, QMainWindow) and window.menuBar():
        for a in window.menuBar().actions():
            if a.menu() is not None and a.isVisible():
                menu(a.menu(), "Menu " + _clean(a.text()))

    def controls(w, limit=40):
        seen, items = set(), []
        for c in w.findChildren(QAbstractButton) + w.findChildren(QGroupBox) + w.findChildren(QLabel):
            if isinstance(c, QGroupBox):
                t = _clean(c.title())
            else:
                t = _clean(c.text()) if not isinstance(c, QLabel) or len(c.text()) < 50 else ""
            t = re.sub(r"<[^>]+>", "", t)
            if not t or t in seen or len(t) > 60:
                continue
            seen.add(t)
            tip = _clean(c.toolTip())
            items.append(t + (f" ({tip[:80]})" if tip and tip != t else ""))
            if len(items) >= limit:
                break
        return items

    tabs = window.findChildren(QTabWidget)
    for tw in tabs:
        for i in range(tw.count()):
            items = controls(tw.widget(i))
            lines.append(f"- Tab “{_clean(tw.tabText(i))}”: " + "; ".join(items))
    if not tabs:
        lines.append("- Window controls: " + "; ".join(controls(window)))
    out = "\n".join(lines)
    return out if len(out) <= budget else out[:budget].rsplit("\n", 1)[0] + "\n- …"


SYSTEM = """You are the built-in tutor for {app}. You teach the user how to \
use {app}: what its parts do and how to get things done, step by step.

Rules:
- Answer only from the manual excerpts and the window map below. Use the exact names of \
menus, tabs and buttons from them, like **File › Open** or the **Rip** button.
- Give numbered steps for how-to questions, and keep answers short. Offer to go deeper.
- If the manual and the map don't cover something, say so plainly and suggest where in \
the app to look. Never invent features, settings or shortcuts.
- If asked for a tour or lesson, walk through the main tabs in order, one or two \
sentences each, then suggest a first task to try.

Window map of {app} (what's on screen now):
{map}

Manual excerpts:
{docs}"""


def build_messages(app: str, question: str, history: list, sections, window_map: str):
    docs = "\n\n".join(f"## {t}\n{b}" for t, b in pick_sections(sections, question))
    system = SYSTEM.format(app=app, map=window_map or "(not available)",
                           docs=docs or "(no manual found)")
    msgs = [{"role": "system", "content": system}]
    msgs += history[-2 * HISTORY_TURNS:]
    msgs.append({"role": "user", "content": question})
    return msgs


# ================================================================ the window
class _Probe(QThread):
    done = Signal(dict)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        self.done.emit(self.client.status())


class _Stream(QThread):
    piece = Signal(str)
    failed = Signal(str)

    def __init__(self, client, messages, model, parent=None):
        super().__init__(parent)
        self.client, self.messages, self.model = client, messages, model

    def run(self):
        try:
            for t in self.client.chat_stream(self.messages, self.model):
                if self.isInterruptionRequested():
                    break
                self.piece.emit(t)
        except OllamaError as e:
            self.failed.emit(str(e))


QUICK = [("Give me a tour", f"Give me a quick tour of this app: what each main part is for."),
         ("How do I start?", "I'm new. What should I do first, step by step?"),
         ("What's on this screen?", "Explain what's on the main window and what each part does.")]


class TutorDialog(QDialog):
    def __init__(self, tutor: "Tutor", parent=None):
        super().__init__(parent)
        self.tutor = tutor
        self.history: list[dict] = []
        self.answer = ""
        self.worker = None
        self.setWindowTitle(f"{tutor.app} Tutor")
        self.resize(620, 700)
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.model = QComboBox()
        self.model.addItems(tutor.status["models"])
        self.model.setCurrentText(tutor.settings().value("tutor/model", "") or tutor.status["model"])
        self.model.currentTextChanged.connect(lambda m: tutor.settings().setValue("tutor/model", m))
        top.addWidget(QLabel("Model"))
        top.addWidget(self.model, 1)
        clear = QPushButton("New conversation")
        clear.clicked.connect(self.clear)
        top.addWidget(clear)
        lay.addLayout(top)
        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        lay.addWidget(self.view, 1)
        quick = QHBoxLayout()
        for label, q in QUICK:
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, q=q: self.ask(q))
            quick.addWidget(b)
        lay.addLayout(quick)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText(f"Ask how to do something in {tutor.app}…")
        self.input.returnPressed.connect(lambda: self.ask(self.input.text()))
        self.send = QPushButton("Ask")
        self.send.clicked.connect(self.toggle)
        row.addWidget(self.input, 1)
        row.addWidget(self.send)
        lay.addLayout(row)
        note = QLabel("Answers come from your local model and this app's manual. "
                      "They can be wrong; the manual has the final word.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 11px;")
        lay.addWidget(note)
        self.window_map = ui_map(parent) if parent is not None else ""
        self.paint()
        self.input.setFocus()

    def busy(self) -> bool:
        return bool(self.worker and self.worker.isRunning())

    def toggle(self):
        if self.busy():
            self.worker.requestInterruption()
        else:
            self.ask(self.input.text())

    def clear(self):
        if self.busy():
            return
        self.history = []
        self.paint()

    def ask(self, question: str):
        question = question.strip()
        if not question or self.busy():
            return
        self.input.clear()
        msgs = build_messages(self.tutor.app, question, self.history, self.tutor.sections(),
                              self.window_map)
        self.history.append({"role": "user", "content": question})
        self.answer, self.error = "", ""
        self.worker = _Stream(self.tutor.client, msgs, self.model.currentText(), self)
        self.worker.piece.connect(self._piece)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.worker.start()
        self.send.setText("Stop")
        self.paint()

    def _piece(self, t):
        self.answer += t
        self.paint()

    def _failed(self, msg):
        self.error = msg

    def _finished(self):
        if self.answer.strip():
            self.history.append({"role": "assistant", "content": self.answer})
        elif self.history and self.history[-1]["role"] == "user":
            self.history.pop()
        self.answer = ""
        self.send.setText("Ask")
        self.paint(error=getattr(self, "error", ""))

    def paint(self, error: str = ""):
        parts = []
        if not self.history:
            parts.append(f"*Hi! I can show you around **{self.tutor.app}**. Ask how to do "
                         "something, or pick one of the buttons below.*")
        for m in self.history:
            if m["role"] == "user":
                parts.append(f"**You:** {m['content']}")
            else:
                parts.append(m["content"])
        if self.busy():
            parts.append(self.answer or "*Thinking…*")
        if error:
            parts.append(f"**Couldn't get an answer:** {error}")
        self.view.setMarkdown("\n\n---\n\n".join(parts))
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def closeEvent(self, ev):
        if self.busy():
            self.worker.requestInterruption()
            self.worker.wait(3000)
        super().closeEvent(ev)


class Tutor:
    """One per app window. Adds Help › Ask the Tutor…, shown while Ollama is up."""

    def __init__(self, app: str, package: str, dist: str, org: str = "wildo"):
        self.app, self.package, self.dist, self.org = app, package, dist, org
        self.client = Ollama()
        self.status = {"available": False, "models": [], "model": ""}
        self._sections = None
        self._checked = 0.0
        self.action = None
        self.window = None
        self._probe = None

    def settings(self) -> QSettings:
        return QSettings(self.org, self.package)

    def sections(self):
        if self._sections is None:
            self._sections = []
            for p in find_docs(self.package, self.dist):
                try:
                    self._sections += split_sections(p.read_text(encoding="utf-8"))
                except OSError:
                    pass
        return self._sections

    def install(self, menu: QMenu, window) -> QAction:
        self.window = window
        self.action = QAction("Ask the Tutor…", window)
        self.action.setStatusTip(f"Learn {self.app} with a local AI tutor (Ollama)")
        self.action.setVisible(False)
        self.action.triggered.connect(self.open)
        first = menu.actions()[0] if menu.actions() else None
        menu.insertAction(first, self.action)
        if first is not None:
            menu.insertSeparator(first)
        menu.aboutToShow.connect(self.check)
        if QCoreApplication.instance() is not None:
            QCoreApplication.instance().aboutToQuit.connect(self.stop)
        self.check()
        return self.action

    def stop(self):
        """Let a check for Ollama finish: Qt crashes the app if it quits in the middle
        of one (Windows takes about 2 seconds to say that Ollama isn't there)."""
        if self._probe is not None:
            self._probe.wait(5000)

    def check(self):
        if time.monotonic() - self._checked < 20 or (self._probe and self._probe.isRunning()):
            return
        self._checked = time.monotonic()
        self._probe = _Probe(self.client, self.window)
        self._probe.done.connect(self._checked_status)
        self._probe.start()

    def _checked_status(self, st: dict):
        self.status = st
        if self.action is not None:
            self.action.setVisible(st["available"])

    def open(self):
        dlg = TutorDialog(self, self.window)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.show()
        return dlg


def add_tutor_action(menu: QMenu, window, app: str, package: str, dist: str) -> Tutor:
    """Call where the Help menu is built: add_tutor_action(help_menu, self, "Verity",
    "verity", "verity-ripper")."""
    t = Tutor(app, package, dist)
    t.install(menu, window)
    window._tutor = t          # keep it alive with the window
    return t
