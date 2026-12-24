"""The "Queue" tab: control a Verity service (`verity serve` here, or the container on
another computer) from the app: drives, jobs, progress and logs, and naming discs the
service is holding for review with the app's own tools."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QSpinBox, QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .gui import Worker, start_worker
from .server.client import Client

STATE_COLORS = {"done": QColor(42, 157, 75), "failed": QColor(211, 51, 51),
                "cancelled": QColor(211, 51, 51), "needs_review": QColor(204, 136, 0)}
DISC_NAMES = {"audio": "Audio CD", "dvd": "DVD", "bluray": "Blu-ray", "data": "Data disc"}


def hms(s: float) -> str:
    s = int(round(s or 0))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def _int(s: str) -> int:
    try:
        return int(str(s).strip())
    except ValueError:
        return 0


# ============================================================ naming a DVD / Blu-ray
AS_KINDS = ["main", "episode", "extra"]
AS_LABELS = ["Main feature", "Episode", "Extra"]


class VideoReviewDialog(QDialog):
    """Name the titles of a disc the service couldn't identify."""

    def __init__(self, details: dict, parent=None):
        super().__init__(parent)
        self.details = details
        self.titles = details.get("titles") or []
        self.cands = details.get("candidates") or []
        self.setWindowTitle(f"Name this disc: {details.get('name') or details.get('label') or ''}")
        self.resize(980, 620)
        lay = QVBoxLayout(self)
        intro = QLabel("The service couldn't find this disc in TheDiscDB. Tick the titles to rip "
                       "and name them; Verity on the server rips them with these names.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        g = QGridLayout()
        self.guess = QComboBox()
        for c in self.cands:
            self.guess.addItem(f"{c.get('source', '')}: {c.get('title', '')}"
                               + (f" ({c['year']})" if c.get("year") else ""))
        self.guess.currentIndexChanged.connect(self.load_guess)
        self.f_title = QLineEdit(); self.f_year = QSpinBox(); self.f_year.setRange(0, 2100)
        self.f_type = QComboBox(); self.f_type.addItems(["Movie", "TV series"])
        self.f_season = QSpinBox(); self.f_season.setRange(0, 99)
        g.addWidget(QLabel("Start from"), 0, 0); g.addWidget(self.guess, 0, 1, 1, 5)
        g.addWidget(QLabel("Title"), 1, 0); g.addWidget(self.f_title, 1, 1)
        g.addWidget(QLabel("Year"), 1, 2); g.addWidget(self.f_year, 1, 3)
        g.addWidget(self.f_type, 1, 4)
        g.addWidget(QLabel("Season"), 1, 5); g.addWidget(self.f_season, 1, 6)
        g.setColumnStretch(1, 1)
        lay.addLayout(g)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Title", "Length", "Size", "Source", "Rip as", "Ep.", "Name", "Tracks"])
        self.tree.setRootIsDecorated(False)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                  QAbstractItemView.EditTrigger.EditKeyPressed |
                                  QAbstractItemView.EditTrigger.SelectedClicked)
        self.tree.header().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        for t in self.titles:
            it = QTreeWidgetItem([str(t["index"]), hms(t.get("duration")),
                                  f"{(t.get('size') or 0) / 1e9:.1f} GB" if t.get("size") else "",
                                  t.get("source_file", ""), "", "", "", t.get("streams", "")])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEditable)
            it.setCheckState(0, Qt.CheckState.Unchecked)
            it.setData(0, Qt.ItemDataRole.UserRole, t["index"])
            self.tree.addTopLevelItem(it)
            combo = QComboBox(); combo.addItems(AS_LABELS)
            self.tree.setItemWidget(it, 4, combo)
        lay.addWidget(self.tree, 1)
        row = QHBoxLayout()
        self.first_ep = QSpinBox(); self.first_ep.setRange(1, 999)
        b_num = QPushButton("Number ticked episodes from")
        b_num.setToolTip("Episodes in the order they're listed: tick them, set the first number")
        b_num.clicked.connect(self.number)
        b_long = QPushButton("Tick only titles over 20 min")
        b_long.clicked.connect(lambda: self.tick_longer(20 * 60))
        for w in (b_long, b_num, self.first_ep):
            row.addWidget(w)
        row.addStretch()
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Rip with these names")
        bb.accepted.connect(self.check_accept); bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        if self.cands:
            self.load_guess(0)
        else:
            self.f_title.setText(details.get("name") or details.get("label") or "")

    def _row(self, index: int):
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.data(0, Qt.ItemDataRole.UserRole) == index:
                return it
        return None

    def load_guess(self, i: int):
        if i < 0 or i >= len(self.cands):
            return
        c = self.cands[i]
        self.f_title.setText(c.get("title", "")); self.f_year.setValue(int(c.get("year") or 0))
        self.f_type.setCurrentIndex(1 if c.get("is_series") else 0)
        self.f_season.setValue(int(c.get("season") or 1))
        plans = c.get("plans") or {}
        for n in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(n)
            p = plans.get(str(it.data(0, Qt.ItemDataRole.UserRole))) or {}
            kind = p.get("kind", "skip")
            it.setCheckState(0, Qt.CheckState.Checked if kind != "skip" else Qt.CheckState.Unchecked)
            self.tree.itemWidget(it, 4).setCurrentIndex(AS_KINDS.index(kind) if kind in AS_KINDS else 2)
            ep = ""
            if kind == "episode" and p.get("episode"):
                ep = str(p["episode"]) + (f"-{p['last_episode']}" if p.get("last_episode", 0) > p["episode"] else "")
            it.setText(5, ep); it.setText(6, p.get("name", ""))

    def tick_longer(self, secs: float):
        for n, t in enumerate(self.titles):
            self.tree.topLevelItem(n).setCheckState(
                0, Qt.CheckState.Checked if (t.get("duration") or 0) >= secs else Qt.CheckState.Unchecked)

    def number(self):
        k = self.first_ep.value()
        self.f_type.setCurrentIndex(1)
        for n in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(n)
            if it.checkState(0) == Qt.CheckState.Checked:
                self.tree.itemWidget(it, 4).setCurrentIndex(1)
                it.setText(5, str(k)); k += 1

    def ident(self) -> dict:
        series = self.f_type.currentIndex() == 1
        base = dict(self.cands[self.guess.currentIndex()]) if self.cands else {}
        plans = {}
        for n in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(n)
            idx = it.data(0, Qt.ItemDataRole.UserRole)
            if it.checkState(0) != Qt.CheckState.Checked:
                plans[str(idx)] = {"kind": "skip"}
                continue
            kind = AS_KINDS[self.tree.itemWidget(it, 4).currentIndex()]
            first, _, last = it.text(5).strip().partition("-")
            plans[str(idx)] = {"kind": kind, "name": it.text(6).strip(), "season": self.f_season.value(),
                               "episode": _int(first), "last_episode": _int(last) or _int(first),
                               "source": "manual"}
        base.update(title=self.f_title.text().strip(), year=self.f_year.value(), is_series=series,
                    season=self.f_season.value(), source=base.get("source") if base.get("source") not in
                    ("", "manual", None) else "manual", plans=plans)
        return base

    def check_accept(self):
        ident = self.ident()
        if not ident["title"]:
            QMessageBox.warning(self, "Name", "Give the title of the film or show.")
            return
        picked = [p for p in ident["plans"].values() if p["kind"] != "skip"]
        if not picked:
            QMessageBox.warning(self, "Name", "Tick at least one title to rip.")
            return
        if any(p["kind"] == "episode" and not p["episode"] for p in picked):
            QMessageBox.warning(self, "Name", "Every episode needs an episode number.")
            return
        self.accept()


# ============================================================ naming an audio CD
class CDReviewDialog(QDialog):
    def __init__(self, details: dict, cfg, owner, parent=None):
        super().__init__(parent)
        from .server.serialize import toc_from_dict
        self.cfg, self.owner = cfg, owner
        self.toc = toc_from_dict(details.get("toc") or {})
        self.mb_id = (details.get("toc") or {}).get("musicbrainz_id", "")
        self.found = []
        self.setWindowTitle("Name this CD")
        self.resize(760, 600)
        lay = QVBoxLayout(self)
        intro = QLabel("This CD isn't in MusicBrainz or GnuDB. Search by artist and album (or "
                       "paste a Discogs release link), or type the names; Verity on the server "
                       "rips it with them.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        f = QFormLayout()
        self.f_artist, self.f_album = QLineEdit(), QLineEdit()
        self.f_album.setPlaceholderText("Album title, or a Discogs release link")
        self.f_year, self.f_genre = QLineEdit(), QLineEdit()
        row = QHBoxLayout()
        b = QPushButton(QIcon.fromTheme("search"), "Search"); b.clicked.connect(self.search)
        self.results = QComboBox(); self.results.setVisible(False)
        self.results.currentIndexChanged.connect(self.use_result)
        row.addWidget(self.f_album, 1); row.addWidget(b)
        f.addRow("Artist", self.f_artist); f.addRow("Album", row)
        f.addRow("", self.results)
        f.addRow("Year", self.f_year); f.addRow("Genre", self.f_genre)
        lay.addLayout(f)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["#", "Length", "Title", "Artist"])
        self.tree.setRootIsDecorated(False)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                  QAbstractItemView.EditTrigger.EditKeyPressed |
                                  QAbstractItemView.EditTrigger.SelectedClicked)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for t in self.toc.audio_tracks:
            it = QTreeWidgetItem([f"{t.number:02d}", hms(t.length / 75), "", ""])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
            self.tree.addTopLevelItem(it)
        lay.addWidget(self.tree, 1)
        self.status = QLabel(); self.status.setStyleSheet("color: gray;")
        lay.addWidget(self.status)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Rip with these names")
        bb.accepted.connect(self.check_accept); bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def search(self):
        from .metadata import search_by_name
        self.status.setText("Searching…")

        def done(res):
            found, errors = res
            self.found = found
            self.status.setText("; ".join(errors) if errors else
                                (f"{len(found)} release(s) with {len(self.toc.audio_tracks)} tracks"
                                 if found else "Nothing found with this many tracks."))
            self.results.blockSignals(True); self.results.clear()
            for a in found:
                self.results.addItem(f"{a.source}: {a.summary()}")
            self.results.blockSignals(False)
            self.results.setVisible(bool(found))
            if found:
                self.use_result(0)
        start_worker(self.owner, Worker(search_by_name, self.toc, self.f_artist.text().strip(),
                                        self.f_album.text().strip(), self.cfg.discogs_token),
                     done, lambda m: self.status.setText(f"Search failed: {m}"))

    def use_result(self, i: int):
        if i < 0 or i >= len(self.found):
            return
        a = self.found[i]
        self.f_artist.setText(a.album_artist); self.f_album.setText(a.album)
        self.f_year.setText(a.date[:4] if a.date else ""); self.f_genre.setText(a.genre)
        for n, tm in enumerate(a.tracks):
            it = self.tree.topLevelItem(n)
            if it:
                it.setText(2, tm.title)
                it.setText(3, tm.artist if tm.artist != a.album_artist else "")

    def album(self) -> dict:
        from .metadata import AlbumMeta, TrackMeta
        from .server.serialize import album_to_dict
        i = self.results.currentIndex()
        a = self.found[i] if self.found and 0 <= i < len(self.found) else AlbumMeta(source="manual")
        a.album_artist, a.album = self.f_artist.text().strip(), self.f_album.text().strip()
        a.date, a.genre = self.f_year.text().strip(), self.f_genre.text().strip()
        tracks = []
        for n in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(n)
            old = a.tracks[n] if n < len(a.tracks) else TrackMeta()
            old.title = it.text(2).strip() or f"Track {n + 1:02d}"
            old.artist = it.text(3).strip() or a.album_artist
            tracks.append(old)
        a.tracks = tracks
        return album_to_dict(a)

    def check_accept(self):
        if not (self.f_artist.text().strip() and self.f_album.text().strip()):
            QMessageBox.warning(self, "Name", "Fill in the artist and album.")
            return
        self.accept()


AUTO_TEXT = (("off", "Off (rip only when I say)"),
             ("matched", "Recognised discs only"),
             ("always", "Every disc"))


# ============================================================ the tab
class QueueTab(QWidget):
    def __init__(self, cfg, owner):
        super().__init__()
        self.cfg, self.owner = cfg, owner
        self.client: Client | None = None
        self.jobs: list[dict] = []
        self.status_data: dict = {}
        self.selected: int | None = None
        self.last_event = 0
        self._polling = False
        self._build()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        QTimer.singleShot(300, self.connect_server)

    # ---------------------------------------------------------------- layout
    def _build(self):
        root = QVBoxLayout(self)
        row = QHBoxLayout()
        self.f_server = QLineEdit(self.cfg.queue_server)
        self.f_server.setPlaceholderText(f"http://localhost:{self.cfg.server_port}  (this computer)")
        self.f_token = QLineEdit(self.cfg.queue_token)
        self.f_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.f_token.setPlaceholderText("token (this computer's is filled in for you)")
        b = QPushButton("Connect"); b.clicked.connect(self.connect_server)
        self.b_start = QPushButton("Start the service here")
        self.b_start.setToolTip("Runs `verity serve` on this computer (systemctl --user start "
                                "verity when it's installed as a service)")
        self.b_start.clicked.connect(self.start_local)
        self.b_start.setVisible(False)
        for w in (QLabel("Service"), self.f_server, QLabel("Token"), self.f_token, b, self.b_start):
            row.addWidget(w)
        row.setStretch(1, 2); row.setStretch(3, 1)
        root.addLayout(row)
        self.conn = QLabel("Not connected")
        self.conn.setWordWrap(True)
        root.addWidget(self.conn)

        # auto-rip: what the service does when a disc goes in (kept by the service, also in a container)
        arow = QHBoxLayout()
        self.auto = {}
        for key, label in (("auto_cd", "CDs"), ("auto_video", "DVD / Blu-ray")):
            box = QComboBox()
            for value, text in AUTO_TEXT:
                box.addItem(text, value)
            box.setEnabled(False)
            box.currentIndexChanged.connect(lambda _i, k=key: self.set_auto(k))
            self.auto[key] = box
            arow.addWidget(QLabel(label)); arow.addWidget(box)
        arow.insertWidget(0, QLabel("<b>Auto-rip when a disc goes in:</b>"))
        self.ai_box = QCheckBox("AI names episodes and extras")
        self.ai_box.setToolTip("After ripping a disc no database knows, the service's local AI "
                               "(Ollama) checks which title is which episode or extra")
        self.ai_box.setEnabled(False)
        self.ai_box.toggled.connect(self.set_ai)
        arow.addSpacing(12); arow.addWidget(self.ai_box)
        arow.addStretch()
        root.addLayout(arow)

        split = QSplitter(Qt.Orientation.Vertical)
        top = QWidget(); tl = QVBoxLayout(top); tl.setContentsMargins(0, 0, 0, 0)
        self.drives = QTreeWidget()
        self.drives.setHeaderLabels(["Drive", "Device", "Disc", "Doing"])
        self.drives.setRootIsDecorated(False)
        self.drives.setMaximumHeight(130)
        tl.addWidget(self.drives)
        drow = QHBoxLayout()
        self.b_rip = QPushButton(QIcon.fromTheme("media-record"), "Rip the disc in this drive")
        self.b_rip.clicked.connect(self.rip_selected_drive)
        self.chk_unknown = QCheckBox("even if it isn't recognised")
        self.b_eject = QPushButton(QIcon.fromTheme("media-eject"), "Eject")
        self.b_eject.clicked.connect(self.eject_selected_drive)
        for w in (self.b_rip, self.chk_unknown, self.b_eject):
            drow.addWidget(w)
        drow.addStretch()
        tl.addLayout(drow)
        split.addWidget(top)

        mid = QWidget(); ml = QVBoxLayout(mid); ml.setContentsMargins(0, 0, 0, 0)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["#", "Disc", "Drive", "State", "Progress", "Note"])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.tree.currentItemChanged.connect(self.on_select)
        self.tree.itemDoubleClicked.connect(lambda *_: self.review())
        ml.addWidget(self.tree, 1)
        jrow = QHBoxLayout()
        self.b_review = QPushButton(QIcon.fromTheme("document-edit"), "Name it…")
        self.b_review.setToolTip("Name a disc the service is holding for review, then rip it")
        self.b_review.clicked.connect(self.review)
        self.b_anyway = QPushButton("Rip anyway"); self.b_anyway.clicked.connect(
            lambda: self.retry({"require_match": False}))
        self.b_cancel = QPushButton("Cancel"); self.b_cancel.clicked.connect(self.cancel)
        self.b_retry = QPushButton("Retry"); self.b_retry.clicked.connect(lambda: self.retry(None))
        self.b_remove = QPushButton("Remove"); self.b_remove.clicked.connect(self.remove)
        self.b_log = QPushButton("Log"); self.b_log.clicked.connect(self.show_log)
        self.b_folder = QPushButton(QIcon.fromTheme("folder-open"), "Open folder")
        self.b_folder.clicked.connect(self.open_folder)
        for w in (self.b_review, self.b_anyway, self.b_cancel, self.b_retry, self.b_remove,
                  self.b_log, self.b_folder):
            jrow.addWidget(w)
        jrow.addStretch()
        ml.addLayout(jrow)
        split.addWidget(mid)
        self.events = QPlainTextEdit(); self.events.setReadOnly(True)
        split.addWidget(self.events)
        split.setSizes([170, 330, 160])
        root.addWidget(split, 1)
        self.update_buttons()

    # ---------------------------------------------------------------- connection
    def connect_server(self):
        url = self.f_server.text().strip()
        token = self.f_token.text().strip()
        self.cfg.queue_server, self.cfg.queue_token = url, token
        try:
            self.cfg.save()
        except OSError:
            pass
        self.client = Client.from_config(self.cfg, url, token)
        self.conn.setText(f"Connecting to {self.client.base}…")
        self.timer.start(2000)
        self.poll()

    def start_local(self):
        started = False
        if shutil.which("systemctl"):
            p = subprocess.run(["systemctl", "--user", "start", "verity"], capture_output=True)
            started = p.returncode == 0
        if not started:
            frozen = getattr(sys, "frozen", False)      # inside Verity.app
            cmd = [sys.executable, "serve"] if frozen else [sys.executable, "-m", "verity", "serve"]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        self.conn.setText("Starting the service…")
        QTimer.singleShot(2500, self.connect_server)

    # ---------------------------------------------------------------- polling
    def poll(self):
        if self._polling or not self.client:
            return
        if not self.isVisible() and self.status_data:
            return                       # only the first check runs while the tab is hidden
        self._polling = True
        client, sel, after = self.client, self.selected, self.last_event

        def fetch():
            st = client.status()
            jobs = client.jobs()
            ev = client.events(sel, after) if sel else []
            return st, jobs, ev, sel

        def done(res):
            self._polling = False
            st, jobs, ev, sel = res
            self.status_data, self.jobs = st, jobs
            self.b_start.setVisible(False)
            n = len(st.get("drives", []))
            self.conn.setText(f"Connected to Verity {st.get('version', '')} at {self.client.base} · "
                              f"{n} drive{'s' if n != 1 else ''} · "
                              + ("queuing discs when inserted" if st.get("watching") else "not watching drives"))
            self.conn.setStyleSheet("color: palette(text);")
            self.show_auto(st.get("settings") or {})
            self.fill_drives(); self.fill_jobs()
            if sel == self.selected:
                for e in ev:
                    self.last_event = e["id"]
                    self.events.appendPlainText(f"{_t(e['ts'])}  {e['text']}")

        def failed(msg):
            self._polling = False
            self.conn.setText(msg)
            self.conn.setStyleSheet("color: #c0392b; font-weight: bold;")
            for box in self.auto.values():
                box.setEnabled(False)
            self.ai_box.setEnabled(False)
            local = not self.f_server.text().strip() or "localhost" in self.f_server.text() \
                or "127.0.0.1" in self.f_server.text()
            self.b_start.setVisible(local and "isn't running" in msg)
        start_worker(self.owner, Worker(fetch), done, failed)

    def show_auto(self, settings: dict):
        if "ai_naming" in settings and not self.ai_box.property("sending"):
            self.ai_box.blockSignals(True)
            self.ai_box.setChecked(bool(settings["ai_naming"]))
            self.ai_box.blockSignals(False)
        self.ai_box.setEnabled("ai_naming" in settings)
        for key, box in self.auto.items():
            value = settings.get(key)
            box.setEnabled(value is not None)
            i = box.findData(value)
            if i >= 0 and i != box.currentIndex() and not box.property("sending"):
                box.blockSignals(True); box.setCurrentIndex(i); box.blockSignals(False)

    def set_ai(self, on: bool):
        if not self.client:
            return
        box, client = self.ai_box, self.client
        box.setProperty("sending", True)

        def done(res):
            box.setProperty("sending", False)
            self.show_auto(res or {})
        start_worker(self.owner, Worker(lambda: client.set_settings(ai_naming=on)), done,
                     lambda msg: (box.setProperty("sending", False),
                                  QMessageBox.warning(self, "AI naming", msg)))

    def set_auto(self, key: str):
        box = self.auto[key]
        if not self.client or not box.isEnabled():
            return
        box.setProperty("sending", True)
        value = box.currentData()

        def sent(res):
            box.setProperty("sending", False)
            self.show_auto(res or {})
            self.owner.statusBar().showMessage(
                f"{'CDs' if key == 'auto_cd' else 'DVDs and Blu-rays'}: "
                f"{dict(AUTO_TEXT)[value]}", 5000)
        def failed(msg):
            box.setProperty("sending", False)
            QMessageBox.warning(self, "Auto-rip", msg)
        client = self.client
        start_worker(self.owner, Worker(lambda: client.set_settings(**{key: value})), sent, failed)

    def fill_drives(self):
        cur = self.current_drive()
        self.drives.clear()
        for d in self.status_data.get("drives", []):
            doing = f"Ripping (job {d['job']})" if d.get("job") else (
                f"Job {d['queued']} waiting" if d.get("queued") else "Idle")
            it = QTreeWidgetItem([d["label"].replace(f" ({d['device']})", ""), d["device"],
                                  DISC_NAMES.get(d.get("disc") or "", d.get("disc") or "Empty"), doing])
            it.setData(0, Qt.ItemDataRole.UserRole, d)
            self.drives.addTopLevelItem(it)
            if cur and cur["device"] == d["device"]:
                self.drives.setCurrentItem(it)
        if not self.drives.currentItem() and self.drives.topLevelItemCount():
            self.drives.setCurrentItem(self.drives.topLevelItem(0))
        for c in range(4):
            self.drives.resizeColumnToContents(c)

    def fill_jobs(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        for j in self.jobs:
            note = j.get("error") or (j.get("result") or {}).get("summary") or j.get("phase") or ""
            prog = f"{j['progress'] * 100:.0f}%" if j["state"] == "running" else ""
            it = QTreeWidgetItem([str(j["id"]), j.get("title") or ("Audio CD" if j["kind"] == "cd" else "Disc"),
                                  j.get("drive") or (j.get("params") or {}).get("path", ""),
                                  j["state"].replace("_", " "), prog, note])
            it.setData(0, Qt.ItemDataRole.UserRole, j["id"])
            if j["state"] in STATE_COLORS:
                it.setForeground(3, STATE_COLORS[j["state"]])
            it.setToolTip(5, note)
            self.tree.addTopLevelItem(it)
            if j["id"] == self.selected:
                self.tree.setCurrentItem(it)
        self.tree.blockSignals(False)
        for c in (0, 2, 3, 4):
            self.tree.resizeColumnToContents(c)
        self.update_buttons()

    def current_drive(self) -> dict | None:
        it = self.drives.currentItem()
        return it.data(0, Qt.ItemDataRole.UserRole) if it else None

    def current_job(self) -> dict | None:
        return next((j for j in self.jobs if j["id"] == self.selected), None)

    def on_select(self, item, _prev):
        self.selected = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        self.last_event = 0
        self.events.clear()
        self.update_buttons()
        self.poll()

    def update_buttons(self):
        j = self.current_job()
        st = j["state"] if j else ""
        review = st == "needs_review" and ((j.get("result") or {}).get("review") or {}).get("type") in ("cd", "video")
        self.b_review.setEnabled(bool(review))
        self.b_anyway.setEnabled(st == "needs_review")
        self.b_cancel.setEnabled(st in ("queued", "running"))
        self.b_retry.setEnabled(st in ("done", "failed", "cancelled", "needs_review"))
        self.b_remove.setEnabled(st in ("done", "failed", "cancelled", "needs_review"))
        self.b_log.setEnabled(bool(j and (j.get("result") or {}).get("log")))
        folder = (j.get("result") or {}).get("folder") if j else ""
        self.b_folder.setEnabled(bool(folder and os.path.isdir(folder)))

    # ---------------------------------------------------------------- actions
    def _call(self, fn, *args, then=None):
        def failed(msg):
            QMessageBox.warning(self, "Queue", msg)
        start_worker(self.owner, Worker(fn, *args),
                     lambda r: (then(r) if then else None, self.poll()), failed)

    def rip_selected_drive(self):
        d = self.current_drive()
        if not d or not self.client:
            return
        kind = "cd" if d.get("disc") == "audio" else "video" if d.get("disc") in ("dvd", "bluray") else None
        if not kind:
            QMessageBox.information(self, "Rip", "There's no audio CD, DVD or Blu-ray in this drive.")
            return
        self._call(self.client.add, kind, d["device"], {"require_match": not self.chk_unknown.isChecked()})

    def eject_selected_drive(self):
        d = self.current_drive()
        if d and self.client:
            self._call(self.client.call, "POST", "/api/drives/eject", {"drive": d["device"]})

    def cancel(self):
        if self.selected and self.client:
            self._call(self.client.cancel, self.selected)

    def retry(self, params):
        if self.selected and self.client:
            self._call(self.client.retry, self.selected, params)

    def remove(self):
        if self.selected and self.client:
            sel, self.selected = self.selected, None
            self._call(self.client.remove, sel)

    def show_log(self):
        if not (self.selected and self.client):
            return

        def show(text):
            d = QDialog(self); d.setWindowTitle(f"Log of job {self.selected}"); d.resize(820, 620)
            lay = QVBoxLayout(d)
            t = QPlainTextEdit(text); t.setReadOnly(True)
            f = t.font(); f.setFamily("monospace"); t.setFont(f)
            lay.addWidget(t)
            d.exec()
        self._call(self.client.log, self.selected, then=show)

    def open_folder(self):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        j = self.current_job()
        folder = (j.get("result") or {}).get("folder") if j else ""
        if folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def review(self):
        j = self.current_job()
        if not j or j["state"] != "needs_review" or not self.client:
            return
        details = (j.get("result") or {}).get("review") or {}
        if details.get("type") == "video":
            dlg = VideoReviewDialog(details, self)
            if dlg.exec():
                self._call(self.client.retry, j["id"], {"ident": dlg.ident(), "require_match": False,
                                                        "content_hash": details.get("content_hash", "")})
        elif details.get("type") == "cd":
            dlg = CDReviewDialog(details, self.cfg, self.owner, self)
            if dlg.exec():
                self._call(self.client.retry, j["id"], {"album": dlg.album(), "require_match": False,
                                                        "musicbrainz_id": dlg.mb_id})
        else:
            QMessageBox.information(self, "Review", j.get("error") or "Nothing to name for this job.")

    def shutdown(self):
        self.timer.stop()


def _t(ts: float) -> str:
    import time
    return time.strftime("%H:%M:%S", time.localtime(ts))
