"""PyQt6 interface (fits KDE Plasma)."""
from __future__ import annotations

import os
import sys
import traceback
import urllib.parse

from PyQt6.QtCore import QObject, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from . import __version__
from .config import Config
from .support import add_support_actions
from .tutor import add_tutor_action
from .metadata import AlbumMeta, TrackMeta

STATUS_COLORS = {"ok": "#2e9e4f", "suspicious": "#d08a00", "failed": "#c0392b", "skipped": "#888888",
                 "cancelled": "#888888"}


DONATE_URL = "https://www.paypal.com/qrcodes/p2pqrc/K5AKVLJ6QAYEN"
GUIDE_URL = "https://github.com/anotherwildo/verity/blob/main/docs/USER_GUIDE.md"
AUTO_RIP = [("off", "Off"), ("matched", "When the disc is recognised"), ("always", "Always")]


# ============================================================ theme
_SYSTEM_LOOK: dict = {}


def apply_theme(app, name: str) -> None:
    """'system' follows the desktop (KDE's colour scheme); 'light' / 'dark' force one,
    using Qt's Fusion style so every widget follows the palette."""
    from PyQt6.QtGui import QPalette
    from PyQt6.QtWidgets import QStyleFactory
    if not _SYSTEM_LOOK:
        _SYSTEM_LOOK["style"] = app.style().name()
        _SYSTEM_LOOK["palette"] = QPalette(app.palette())
    if name == "system":
        app.setStyle(QStyleFactory.create(_SYSTEM_LOOK["style"]) or app.style())
        app.setPalette(_SYSTEM_LOOK["palette"])
        app.setStyleSheet("")
        return
    app.setStyle(QStyleFactory.create("Fusion"))
    R = QPalette.ColorRole
    G = QPalette.ColorGroup
    if name == "dark":
        colors = {R.Window: "#2b2b2e", R.WindowText: "#e6e6e6", R.Base: "#1f1f22",
                  R.AlternateBase: "#2a2a2d", R.ToolTipBase: "#3a3a3e", R.ToolTipText: "#f0f0f0",
                  R.PlaceholderText: "#8a8a8f", R.Text: "#e6e6e6", R.Button: "#36363a",
                  R.ButtonText: "#e6e6e6", R.BrightText: "#ff6b6b", R.Light: "#4a4a4f",
                  R.Midlight: "#3e3e43", R.Mid: "#303034", R.Dark: "#18181a", R.Shadow: "#000000",
                  R.Highlight: "#3d7fd9", R.HighlightedText: "#ffffff", R.Link: "#6aa9ff",
                  R.LinkVisited: "#b08cff"}
        disabled = "#77777c"
    else:
        colors = {R.Window: "#efefef", R.WindowText: "#1e1e1e", R.Base: "#ffffff",
                  R.AlternateBase: "#f5f5f5", R.ToolTipBase: "#ffffdc", R.ToolTipText: "#1e1e1e",
                  R.PlaceholderText: "#8a8a8a", R.Text: "#1e1e1e", R.Button: "#e8e8e8",
                  R.ButtonText: "#1e1e1e", R.BrightText: "#c0392b", R.Light: "#ffffff",
                  R.Midlight: "#f0f0f0", R.Mid: "#b8b8b8", R.Dark: "#9a9a9a", R.Shadow: "#505050",
                  R.Highlight: "#3d7fd9", R.HighlightedText: "#ffffff", R.Link: "#1f63c6",
                  R.LinkVisited: "#7a3fc6"}
        disabled = "#a0a0a0"
    pal = QPalette()
    for role, c in colors.items():
        pal.setColor(role, QColor(c))
    for role in (R.WindowText, R.Text, R.ButtonText):
        pal.setColor(G.Disabled, role, QColor(disabled))
    app.setPalette(pal)
    app.setStyleSheet(_indicator_css(name))


def _indicator_css(name: str) -> str:
    """Fusion draws unticked boxes with almost no outline on dark backgrounds, so give
    check boxes in lists, tables and forms a clear border and our own tick."""
    import tempfile
    border, fill, on = ("#9a9aa0", "#1f1f22", "#3d7fd9") if name == "dark" else \
                       ("#7a7a7a", "#ffffff", "#3d7fd9")
    from .config import CACHE_DIR as cache
    try:
        os.makedirs(cache, exist_ok=True)
    except OSError:
        cache = tempfile.gettempdir()
    tick = os.path.join(cache, "tick.svg")
    with open(tick, "w", encoding="utf-8") as fh:
        fh.write('<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" '
                 'viewBox="0 0 14 14"><path d="M3 7.5l2.6 2.6L11 4.6" fill="none" '
                 'stroke="#ffffff" stroke-width="2" stroke-linecap="round" '
                 'stroke-linejoin="round"/></svg>')
    url = tick.replace("\\", "/")
    return (f"QCheckBox::indicator, QAbstractItemView::indicator {{ width: 13px; height: 13px;"
            f" border: 1px solid {border}; border-radius: 3px; background: {fill}; }}"
            f"QCheckBox::indicator:checked, QAbstractItemView::indicator:checked {{"
            f" background: {on}; border-color: {on}; image: url({url}); }}"
            f"QCheckBox::indicator:disabled {{ border-color: #606066; }}")


# ============================================================ background work
class Worker(QObject):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)
    rip_event = pyqtSignal(str, dict)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self.fn, self.args, self.kwargs = fn, args, kwargs

    def run(self):
        try:
            self.done.emit(self.fn(*self.args, **self.kwargs))
        except Exception as exc:
            traceback.print_exc()
            self.failed.emit(str(exc) or exc.__class__.__name__)


def start_worker(owner, worker: Worker, on_done, on_fail):
    thread = QThread(owner)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    worker.done.connect(on_done)
    worker.failed.connect(on_fail)
    worker.done.connect(thread.quit)
    worker.failed.connect(thread.quit)
    thread.finished.connect(thread.deleteLater)
    owner._threads.append((thread, worker))
    thread.finished.connect(lambda: owner._threads.remove((thread, worker))
                            if (thread, worker) in owner._threads else None)
    thread.start()
    return thread


# ============================================================ options dialog
class OptionsDialog(QDialog):
    def __init__(self, cfg: Config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Verity options")
        self.cfg = cfg
        # the settings scroll; OK / Cancel stay at the bottom
        from PyQt6.QtWidgets import QFrame, QScrollArea
        outer = QVBoxLayout(self)
        content = QWidget()
        lay = QVBoxLayout(content)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, 1)

        g = QGroupBox("Secure extraction")
        f = QFormLayout(g)
        self.test_copy = QCheckBox("Test && Copy (read every track twice, compare CRCs)")
        self.test_copy.setChecked(cfg.test_and_copy)
        self.attempts = QSpinBox(); self.attempts.setRange(2, 16); self.attempts.setValue(cfg.max_attempts)
        self.skip_copy = QCheckBox("Skip copy pass when the test pass matches AccurateRip")
        self.skip_copy.setChecked(cfg.skip_copy_if_accurate)
        self.retries = QSpinBox(); self.retries.setRange(0, 200); self.retries.setValue(cfg.never_skip_retries)
        self.retries.setSpecialValueText("cdparanoia default")
        self.abort_skip = QCheckBox("Abort a track instead of skipping unreadable data")
        self.abort_skip.setChecked(cfg.abort_on_skip)
        self.speed = QSpinBox(); self.speed.setRange(0, 52); self.speed.setValue(cfg.read_speed)
        self.speed.setSpecialValueText("Drive default"); self.speed.setSuffix("×")
        f.addRow(self.test_copy)
        f.addRow("Max read passes per track", self.attempts)
        f.addRow(self.skip_copy)
        f.addRow("Retries before giving up on a sector", self.retries)
        f.addRow(self.abort_skip)
        f.addRow("Read speed", self.speed)
        lay.addWidget(g)

        g = QGroupBox("Files")
        f = QFormLayout(g)
        self.naming = QLineEdit(cfg.naming)
        self.naming_va = QLineEdit(cfg.naming_various)
        hint = QLabel("%albumartist% %artist% %album% %title% %year% %date% %genre% %label% "
                      "%catalog% %tracknumber% %disc% %discnumber%  —  / makes folders")
        hint.setWordWrap(True); hint.setStyleSheet("color: gray;")
        self.flac_level = QSpinBox(); self.flac_level.setRange(0, 8); self.flac_level.setValue(cfg.flac_level)
        f.addRow("File naming", self.naming)
        f.addRow("Various artists naming", self.naming_va)
        f.addRow(hint)
        f.addRow("FLAC compression level", self.flac_level)
        flac_hint = QLabel("FLAC is lossless at every level: the audio is identical. Higher "
                           "levels only make smaller files and take a little longer to encode. "
                           "8 is the smallest.")
        flac_hint.setWordWrap(True); flac_hint.setStyleSheet("color: gray;")
        f.addRow(flac_hint)
        self.movies_dir = self._folder_row(f, "Movies go to", cfg.video_movies_dir)
        self.shows_dir = self._folder_row(f, "TV shows go to", cfg.video_shows_dir)
        lib_hint = QLabel("For Jellyfin and Plex, which keep films and series in separate "
                          "libraries. Empty: the folder on the DVD / Blu-ray tab. A show that "
                          "already has a folder there (also one tagged like {tvdb-123}) gets "
                          "its new episodes added to it.")
        lib_hint.setWordWrap(True); lib_hint.setStyleSheet("color: gray;")
        f.addRow(lib_hint)
        lay.addWidget(g)

        g = QGroupBox("Automation")
        f = QFormLayout(g)
        self.auto_detect = QCheckBox("Notice inserted discs, open the right tab and read them")
        self.auto_detect.setChecked(cfg.auto_detect_media)
        self.clear_eject = QCheckBox("Clear the window when a disc is ejected "
                                     "(the log and Open folder stay)")
        self.clear_eject.setChecked(cfg.clear_on_eject)
        self.auto_cd = QComboBox(); self.auto_video = QComboBox()
        for combo, cur in ((self.auto_cd, cfg.auto_rip_cd), (self.auto_video, cfg.auto_rip_video)):
            combo.addItems([label for _k, label in AUTO_RIP])
            combo.setCurrentIndex(next((i for i, (k, _l) in enumerate(AUTO_RIP) if k == cur), 0))
        self.auto_cd.setToolTip("Recognised = found on MusicBrainz or GnuDB. CDs are only ripped "
                                "automatically when the drive's read offset is confirmed.")
        self.auto_video.setToolTip("Recognised = found on TheDiscDB, so titles and episodes are "
                                   "already identified.")
        f.addRow(self.auto_detect)
        f.addRow(self.clear_eject)
        self.retry_video = QCheckBox("Re-rip DVD/Blu-ray titles that had read errors and compare "
                                     "(like test & copy)")
        self.retry_video.setChecked(cfg.video_retry_suspicious)
        from .video.player import PLAYER_NAMES, PLAYERS, default_video_app
        self.player_combo = QComboBox()
        app = default_video_app()
        for k in PLAYERS:
            text = PLAYER_NAMES[k] + (f" ({app[0]})" if k == "system" and app else "")
            self.player_combo.addItem(text, k)
        self.player_combo.setCurrentIndex(max(0, PLAYERS.index(cfg.video_player)
                                              if cfg.video_player in PLAYERS else 0))
        self.player_combo.setToolTip("Used by ▶ Play in the DVD / Blu-ray tab")
        self.retry_video.setToolTip("If a second read gives identical data and one read was "
                                    "clean, the title is marked Verified OK.")
        f.addRow(self.retry_video)
        f.addRow("Video player for ▶ Play", self.player_combo)
        f.addRow("Rip audio CDs automatically", self.auto_cd)
        f.addRow("Rip DVDs / Blu-rays automatically", self.auto_video)
        lay.addWidget(g)

        g = QGroupBox("Verity rip database (DVD / Blu-ray)")
        f = QFormLayout(g)
        self.db_url = QLineEdit(cfg.veritydb_url)
        self.db_url.setPlaceholderText("https://verity-db.example.workers.dev  (empty = off)")
        self.db_submit = QCheckBox("Share checksums of my good rips")
        self.db_submit.setChecked(cfg.veritydb_submit)
        db_hint = QLabel("Like AccurateRip for video: each ripped title is checked against "
                         "other people's rips of the same disc, and a match clears read-error "
                         "doubts. Sharing sends only the disc's ID, title numbers and stream "
                         "checksums: no file names or anything about you.")
        db_hint.setWordWrap(True); db_hint.setStyleSheet("color: gray;")
        f.addRow("Server", self.db_url)
        f.addRow(self.db_submit)
        f.addRow(db_hint)
        lay.addWidget(g)

        g = QGroupBox("AI naming (DVD / Blu-ray)")
        f = QFormLayout(g)
        self.ai_on = QCheckBox("Check episode and extra names with a local AI (Ollama)")
        self.ai_on.setChecked(cfg.ai_naming)
        self.ai_url = QLineEdit(cfg.ai_url)
        self.ai_url.setPlaceholderText("http://127.0.0.1:11434  (this computer)")
        self.ai_vision = QComboBox(); self.ai_vision.setEditable(True)
        self.ai_text = QComboBox(); self.ai_text.setEditable(True)
        for box, value, empty in ((self.ai_vision, cfg.ai_vision_model, "best installed (can see pictures)"),
                                  (self.ai_text, cfg.ai_text_model, "the same as the picture model")):
            box.lineEdit().setPlaceholderText(empty)
            box.setEditText(value)
        self.ai_conf = QSpinBox(); self.ai_conf.setRange(30, 100); self.ai_conf.setSuffix(" %")
        self.ai_conf.setValue(int(round(cfg.ai_min_confidence * 100)))
        self.ai_conf.setToolTip("Below this the length-based guess stays, and the log says what the AI thought")
        test_row = QHBoxLayout()
        b_test = QPushButton("Test")
        self.ai_status = QLabel(""); self.ai_status.setWordWrap(True)
        b_test.clicked.connect(self.test_ai)
        test_row.addWidget(b_test); test_row.addWidget(self.ai_status, 1)
        ai_hint = QLabel("Only for discs no database knows. After ripping, Verity shows the AI "
                         "frames and subtitles from each title, matches them with TMDB's episode "
                         "list, then names the files: title cards and plots tell episodes apart, "
                         "and documentaries stop passing for episodes. Nothing leaves your "
                         "network. A picture model is needed, e.g. ollama pull qwen2.5vl:7b")
        ai_hint.setWordWrap(True); ai_hint.setStyleSheet("color: gray;")
        f.addRow(self.ai_on)
        f.addRow("Ollama", self.ai_url)
        f.addRow("Picture model", self.ai_vision)
        f.addRow("Matching model", self.ai_text)
        f.addRow("Use answers from", self.ai_conf)
        f.addRow(test_row)
        f.addRow(ai_hint)
        lay.addWidget(g)

        g = QGroupBox("Extras")
        grid = QGridLayout(g)
        self.checks = {}
        for i, (key, text) in enumerate([
                ("detect_gaps", "Detect pre-gaps (cdrdao)"), ("rip_htoa", "Rip hidden track before 1"),
                ("accuraterip", "Verify with AccurateRip"), ("use_gnudb", "Fall back to GnuDB"),
                ("embed_cover", "Embed cover art"), ("save_cover_file", "Save cover.jpg"),
                ("write_log", "Write .log"), ("write_cue", "Write .cue"),
                ("write_m3u", "Write .m3u"), ("eject_when_done", "Eject when done")]):
            cb = QCheckBox(text); cb.setChecked(getattr(cfg, key))
            self.checks[key] = cb
            grid.addWidget(cb, i // 2, i % 2)
        self.cover_size = QComboBox(); self.cover_size.addItems(["250", "500", "1200", "full"])
        self.cover_size.setCurrentText(cfg.cover_size)
        grid.addWidget(QLabel("Cover size"), 5, 0); grid.addWidget(self.cover_size, 5, 1)
        self.discogs_token = QLineEdit(cfg.discogs_token)
        self.discogs_token.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.discogs_token.setPlaceholderText("optional: lets Search… look in Discogs too")
        self.discogs_token.setToolTip("Free: discogs.com → Settings → Developers → Generate new token")
        grid.addWidget(QLabel("Discogs token"), 6, 0); grid.addWidget(self.discogs_token, 6, 1)
        lay.addWidget(g)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept); bb.rejected.connect(self.reject)
        outer.addWidget(bb)
        hint = content.sizeHint()
        screen = self.screen().availableGeometry() if self.screen() else None
        tall = int(screen.height() * 0.85) if screen else 800
        self.scroll.setMinimumWidth(hint.width() + self.scroll.verticalScrollBar().sizeHint().width())
        self.resize(hint.width() + 40, min(hint.height() + 60, tall))

    def _folder_row(self, form, label, value):
        row = QHBoxLayout()
        edit = QLineEdit(value)
        edit.setPlaceholderText("(the DVD / Blu-ray tab's folder)")
        b = QPushButton("Browse…")

        def pick():
            d = QFileDialog.getExistingDirectory(self, label, edit.text() or os.path.expanduser("~"))
            if d:
                edit.setText(d)
        b.clicked.connect(pick)
        row.addWidget(edit, 1); row.addWidget(b)
        form.addRow(label, row)
        return edit

    def test_ai(self):
        from .video import ai
        probe = Config(ai_url=self.ai_url.text().strip(),
                       ai_vision_model=self.ai_vision.currentText().strip(),
                       ai_text_model=self.ai_text.currentText().strip())
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            found = ai.check(probe)
        finally:
            QApplication.restoreOverrideCursor()
        for box in (self.ai_vision, self.ai_text):
            keep = box.currentText()
            box.clear(); box.addItems(found["models"]); box.setEditText(keep)
        if found["error"]:
            self.ai_status.setText(f"<span style='color:#c0392b'>{found['error']}</span>")
        else:
            self.ai_status.setText(f"Ready: pictures with <b>{found['vision']}</b>, matching with "
                                   f"<b>{found['text']}</b> at {found['url']}")

    def apply(self):
        c = self.cfg
        c.ai_naming = self.ai_on.isChecked()
        c.ai_url = self.ai_url.text().strip()
        c.ai_vision_model = self.ai_vision.currentText().strip()
        c.ai_text_model = self.ai_text.currentText().strip()
        c.ai_min_confidence = self.ai_conf.value() / 100
        c.discogs_token = self.discogs_token.text().strip()
        c.video_movies_dir = self.movies_dir.text().strip()
        c.video_shows_dir = self.shows_dir.text().strip()
        c.test_and_copy = self.test_copy.isChecked()
        c.max_attempts = self.attempts.value()
        c.skip_copy_if_accurate = self.skip_copy.isChecked()
        c.never_skip_retries = self.retries.value()
        c.abort_on_skip = self.abort_skip.isChecked()
        c.read_speed = self.speed.value()
        c.naming = self.naming.text().strip() or c.naming
        c.naming_various = self.naming_va.text().strip() or c.naming_various
        c.flac_level = self.flac_level.value()
        c.cover_size = self.cover_size.currentText()
        c.auto_detect_media = self.auto_detect.isChecked()
        c.video_retry_suspicious = self.retry_video.isChecked()
        c.video_player = self.player_combo.currentData() or "system"
        c.veritydb_url = self.db_url.text().strip()
        c.veritydb_submit = self.db_submit.isChecked()
        c.clear_on_eject = self.clear_eject.isChecked()
        c.auto_rip_cd = AUTO_RIP[self.auto_cd.currentIndex()][0]
        c.auto_rip_video = AUTO_RIP[self.auto_video.currentIndex()][0]
        for k, cb in self.checks.items():
            setattr(c, k, cb.isChecked())


# ============================================================ main window
COL_CHECK, COL_NUM, COL_TITLE, COL_ARTIST, COL_LEN, COL_GAP, COL_STATUS, COL_AR, COL_CRC = range(9)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = Config.load()
        self._threads = []
        self.drives = []
        self.toc = None
        self.candidates: list[AlbumMeta] = []
        self.album: AlbumMeta | None = None
        self.ripper = None
        self.last_result = None
        self.gap_detector = None
        self.image = None                  # album image opened from a cue sheet
        self.auto = False                  # this CD was read automatically
        self.lookup_done = False
        self.showing_result = False        # a finished rip is on screen
        self.watcher = None
        self.rows: list[int] = []          # track number shown on each table row (0 = HTOA)
        self.setWindowTitle("Verity — Secure Disc Ripper")
        self.resize(1100, 760)
        self._build()
        self.refresh_drives()
        # CD view in one tab, DVD / Blu-ray / UHD in the other
        from PyQt6.QtWidgets import QTabWidget
        from .video_gui import VideoTab
        cd_view = self.takeCentralWidget()
        self.tabs = QTabWidget()
        self.tabs.addTab(cd_view, QIcon.fromTheme("media-optical-audio"), "Audio CD")
        self.video_tab = VideoTab(self.cfg, self)
        self.tabs.addTab(self.video_tab, QIcon.fromTheme("media-optical-video",
                                                         QIcon.fromTheme("media-optical")),
                         "DVD / Blu-ray")
        from .vinyl_gui import VinylTab
        self.vinyl_tab = VinylTab(self.cfg, self)
        self.tabs.addTab(self.vinyl_tab, QIcon.fromTheme("media-optical-audio"), "Vinyl && Tape")
        from .queue_gui import QueueTab
        self.queue_tab = QueueTab(self.cfg, self)
        self.tabs.addTab(self.queue_tab, QIcon.fromTheme("view-list-details"), "Queue")
        from .tracks_gui import TracksTab
        self.tracks_tab = TracksTab(self.cfg, self)
        self.tabs.addTab(self.tracks_tab, QIcon.fromTheme("document-edit"), "Tracks")
        self.setCentralWidget(self.tabs)
        # watch the drive for discs going in and out
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(2000)
        self.poll_timer.timeout.connect(self.poll_drive)
        self.poll_timer.start()

    # ------------------------------------------------------------------ layout
    def _build(self):
        central = QWidget(); self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # drive row
        row = QHBoxLayout()
        self.drive_combo = QComboBox(); self.drive_combo.setMinimumWidth(320)
        self.drive_combo.currentIndexChanged.connect(self.on_drive_changed)
        self.btn_refresh = QPushButton(QIcon.fromTheme("view-refresh"), "Read disc")
        self.btn_refresh.clicked.connect(self.read_disc)
        self.btn_eject = QPushButton(QIcon.fromTheme("media-eject"), "Eject")
        self.btn_eject.clicked.connect(lambda: self.eject(clear=True))
        self.btn_cue = QPushButton(QIcon.fromTheme("document-open"), "Split cue sheet…")
        self.btn_cue.setToolTip("Open an album image (FLAC, WAV, APE…) with its .cue file and "
                                "split it into tagged, verified tracks")
        self.btn_cue.clicked.connect(self.open_cue)
        self.offset_spin = QSpinBox(); self.offset_spin.setRange(-3000, 3000)
        self.offset_spin.setPrefix("Read offset ")
        self.offset_spin.valueChanged.connect(self.on_offset_changed)
        self.offset_note = QLabel(""); self.offset_note.setStyleSheet("color: gray;")
        self.btn_detect = QPushButton("Detect offset")
        self.btn_detect.clicked.connect(self.detect_offset)
        for w in (QLabel("Drive"), self.drive_combo, self.btn_refresh, self.btn_eject,
                  self.btn_cue):
            row.addWidget(w)
        row.addSpacing(16)
        for w in (self.offset_spin, self.btn_detect, self.offset_note):
            row.addWidget(w)
        row.addStretch()
        root.addLayout(row)

        # album metadata
        meta_box = QGroupBox("Album")
        self.meta_box = meta_box
        mh = QHBoxLayout(meta_box)
        from .video_gui import ArtLabel
        self.cover_label = ArtLabel("No cover"); self.cover_label.setFixedSize(160, 160)
        self.cover_label.dropped.connect(self.set_cover_data)
        self.cover_label.setToolTip("Drop an image or a picture from your browser here, "
                                    "or click it and press Ctrl+V to paste one")
        self.cover_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_label.setStyleSheet("border: 1px solid palette(mid);")
        cover_col = QVBoxLayout(); cover_col.addWidget(self.cover_label)
        b = QPushButton("Load image…"); b.clicked.connect(self.load_cover); cover_col.addWidget(b)
        from PyQt6.QtWidgets import QMenu, QToolButton
        from PyQt6.QtGui import QKeySequence, QShortcut
        fb = QToolButton(); fb.setText("Find cover")
        fb.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        fm = QMenu(fb)
        fm.addAction("Look again (Cover Art Archive, Discogs, iTunes, Deezer)", self.find_cover_again)
        fm.addAction("Search Google Images in your browser…", self.search_cover_online)
        fm.addAction("Paste copied image", self.paste_cover)
        fb.setMenu(fm); cover_col.addWidget(fb)
        QShortcut(QKeySequence.StandardKey.Paste, self.cover_label, activated=self.paste_cover)
        cover_col.addStretch()
        mh.addLayout(cover_col)

        form = QGridLayout()
        self.release_combo = QComboBox()
        self.release_combo.currentIndexChanged.connect(self.on_release_changed)
        self.btn_lookup = QPushButton(QIcon.fromTheme("edit-find"), "Look up")
        self.btn_lookup.clicked.connect(self.lookup)
        self.f_artist = QLineEdit(); self.f_album = QLineEdit()
        self.f_date = QLineEdit(); self.f_date.setPlaceholderText("YYYY or YYYY-MM-DD")
        self.f_genre = QLineEdit(); self.f_label = QLineEdit(); self.f_catalog = QLineEdit()
        self.f_disc = QSpinBox(); self.f_disc.setRange(1, 99)
        self.f_discs = QSpinBox(); self.f_discs.setRange(1, 99)
        self.f_comp = QCheckBox("Various artists / compilation")
        self.f_comment = QLineEdit()
        self.btn_search = QPushButton(QIcon.fromTheme("search"), "Search…")
        self.btn_search.setToolTip("Find the release by artist and album (MusicBrainz, and "
                                   "Discogs with a token), or paste a Discogs release link")
        self.btn_search.clicked.connect(self.search_by_name)
        rel_row = QHBoxLayout(); rel_row.addWidget(self.release_combo, 1); rel_row.addWidget(self.btn_lookup)
        rel_row.addWidget(self.btn_search)
        form.addWidget(QLabel("Release"), 0, 0); form.addLayout(rel_row, 0, 1, 1, 3)
        form.addWidget(QLabel("Album artist"), 1, 0); form.addWidget(self.f_artist, 1, 1)
        form.addWidget(QLabel("Album"), 1, 2); form.addWidget(self.f_album, 1, 3)
        form.addWidget(QLabel("Date"), 2, 0); form.addWidget(self.f_date, 2, 1)
        form.addWidget(QLabel("Genre"), 2, 2); form.addWidget(self.f_genre, 2, 3)
        form.addWidget(QLabel("Label"), 3, 0); form.addWidget(self.f_label, 3, 1)
        form.addWidget(QLabel("Catalog #"), 3, 2); form.addWidget(self.f_catalog, 3, 3)
        disc_row = QHBoxLayout(); disc_row.addWidget(self.f_disc); disc_row.addWidget(QLabel("of"))
        disc_row.addWidget(self.f_discs); disc_row.addSpacing(12); disc_row.addWidget(self.f_comp)
        disc_row.addStretch()
        form.addWidget(QLabel("Disc"), 4, 0); form.addLayout(disc_row, 4, 1)
        form.addWidget(QLabel("Comment"), 4, 2); form.addWidget(self.f_comment, 4, 3)
        mh.addLayout(form, 1)
        root.addWidget(meta_box)

        # tracks + log
        split = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(["", "#", "Title", "Artist", "Length", "Pre-gap",
                                              "Status", "AccurateRip", "CRC"])
        hh = self.table.horizontalHeader()
        for c, mode in ((COL_CHECK, QHeaderView.ResizeMode.ResizeToContents),
                        (COL_NUM, QHeaderView.ResizeMode.ResizeToContents),
                        (COL_TITLE, QHeaderView.ResizeMode.Stretch),
                        (COL_ARTIST, QHeaderView.ResizeMode.Interactive),
                        (COL_LEN, QHeaderView.ResizeMode.ResizeToContents),
                        (COL_GAP, QHeaderView.ResizeMode.ResizeToContents),
                        (COL_STATUS, QHeaderView.ResizeMode.Interactive),
                        (COL_AR, QHeaderView.ResizeMode.Interactive),
                        (COL_CRC, QHeaderView.ResizeMode.ResizeToContents)):
            hh.setSectionResizeMode(c, mode)
        self.table.setColumnWidth(COL_ARTIST, 200); self.table.setColumnWidth(COL_STATUS, 170)
        self.table.setColumnWidth(COL_AR, 230)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        split.addWidget(self.table)
        self.log = QPlainTextEdit(); self.log.setReadOnly(True)
        mono = QFont("monospace"); mono.setStyleHint(QFont.StyleHint.Monospace)
        self.log.setFont(mono)
        split.addWidget(self.log)
        split.setSizes([480, 160])
        root.addWidget(split, 1)

        # bottom bar
        bottom = QHBoxLayout()
        self.format_combo = QComboBox(); self.format_combo.addItems(["FLAC", "WAV", "FLAC + WAV"])
        self.format_combo.setCurrentIndex({"flac": 0, "wav": 1, "both": 2}[self.cfg.output_format])
        self.out_edit = QLineEdit(self.cfg.output_dir)
        b_out = QPushButton(QIcon.fromTheme("folder-open"), "Browse…")
        b_out.clicked.connect(self.choose_output)
        b_opts = QPushButton(QIcon.fromTheme("configure"), "Options…")
        b_opts.clicked.connect(self.show_options)
        self.progress = QProgressBar(); self.progress.setMinimumWidth(220)
        self.progress.setFormat("%p%")
        self.btn_rip = QPushButton(QIcon.fromTheme("media-record"), "Rip")
        self.btn_rip.setMinimumWidth(110)
        f = self.btn_rip.font(); f.setBold(True); self.btn_rip.setFont(f)
        self.btn_rip.clicked.connect(self.rip_or_cancel)
        self.btn_open = QPushButton(QIcon.fromTheme("folder"), "Open folder")
        self.btn_open.setEnabled(False)
        self.btn_open.clicked.connect(self.open_folder)
        for w in (QLabel("Format"), self.format_combo, QLabel("Save to"), self.out_edit, b_out,
                  b_opts, self.progress, self.btn_open, self.btn_rip):
            bottom.addWidget(w)
        bottom.setStretchFactor(self.out_edit, 1)
        root.addLayout(bottom)

        self._build_options_menu()
        view = self.menuBar().addMenu("&View")
        theme_menu = view.addMenu("Theme")
        from PyQt6.QtGui import QActionGroup
        group = QActionGroup(self)
        for key, label in (("system", "Follow system"), ("light", "Light"), ("dark", "Dark")):
            act = QAction(label, self, checkable=True)
            act.setChecked(self.cfg.theme == key)
            act.triggered.connect(lambda _c, k=key: self.set_theme(k))
            group.addAction(act)
            theme_menu.addAction(act)

        about = QAction("About Verity", self); about.triggered.connect(self.about)
        help_menu = self.menuBar().addMenu("&Help")
        guide = QAction(QIcon.fromTheme("help-contents"), "User guide", self)
        guide.setShortcut("F1")
        guide.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(GUIDE_URL)))
        help_menu.addAction(guide)
        help_menu.addAction(about)
        add_tutor_action(help_menu, self, "Verity", "verity", "verity-ripper")
        add_support_actions(help_menu, self, "Verity")
        self.statusBar().showMessage("Ready")

    # ------------------------------------------------------------------ logging
    def say(self, text: str):
        self.log.appendPlainText(text)
        self.statusBar().showMessage(text, 8000)

    def fail(self, title):
        def handler(msg):
            self.set_busy(False)
            self.say(f"{title}: {msg}")
            QMessageBox.warning(self, title, msg)
        return handler

    def set_busy(self, busy: bool, ripping: bool = False):
        for w in (self.btn_refresh, self.btn_lookup, self.btn_search, self.btn_detect, self.drive_combo,
                  self.btn_eject, self.release_combo, self.btn_cue):
            w.setEnabled(not busy)
        self.btn_rip.setEnabled(not busy or ripping)
        self.btn_rip.setText("Cancel" if ripping else "Rip")
        if busy and not ripping:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 100)

    # ------------------------------------------------------------------ drives & offset
    def drive_key(self):
        d = self.current_drive()
        return f"{d.vendor} {d.model}".strip() if d else ""

    def current_drive(self):
        i = self.drive_combo.currentIndex()
        return self.drives[i] if 0 <= i < len(self.drives) else None

    def refresh_drives(self):
        from .toc import list_drives
        self.drives = list_drives()
        self.drive_combo.blockSignals(True)
        self.drive_combo.clear()
        for d in self.drives:
            self.drive_combo.addItem(d.label)
        self.drive_combo.blockSignals(False)
        if not self.drives:
            self.say("No optical drive found.")
            return
        idx = next((i for i, d in enumerate(self.drives) if d.device == self.cfg.device), 0)
        self.drive_combo.setCurrentIndex(idx)
        self.on_drive_changed(idx)

    def on_drive_changed(self, _i):
        d = self.current_drive()
        if not d:
            return
        self.cfg.device = d.device
        off = self.cfg.offset_for(self.drive_key())
        self.offset_spin.blockSignals(True)
        self.offset_spin.setValue(off or 0)
        self.offset_spin.blockSignals(False)
        if off is None:
            self.offset_note.setText("unknown — detecting…")
            self.detect_offset(quiet=True)
        else:
            self.offset_note.setText("saved")
        self.watcher = None                 # start watching the newly chosen drive
        if not self.cfg.auto_detect_media:  # otherwise the watcher reads whatever disc is in
            self.read_disc()

    def on_offset_changed(self, v):
        if self.drive_key():
            self.cfg.drive_offsets[self.drive_key()] = v
            self.cfg.save()
            self.offset_note.setText("set manually")

    def detect_offset(self, quiet=False):
        from .accuraterip import lookup_drive_offset
        d = self.current_drive()
        if not d:
            return

        def done(hit):
            if hit:
                off, name = hit
                self.offset_spin.setValue(off)
                self.offset_note.setText(f"from AccurateRip ({name})")
                self.say(f"Drive offset {off:+d} ({name}, AccurateRip drive list)")
            else:
                self.offset_note.setText("not in AccurateRip list — set manually")
                if not quiet:
                    QMessageBox.information(self, "Offset", f"{d.vendor} {d.model} is not in the "
                                            "AccurateRip drive list. Enter its read offset manually.")

        def failed(msg):
            self.offset_note.setText("lookup failed — set manually")
            self.say(f"Offset lookup failed: {msg}")

        start_worker(self, Worker(lookup_drive_offset, d.vendor, d.model), done, failed)

    def eject(self, clear: bool = True):
        from .toc import eject
        d = self.current_drive()
        if d:
            self.stop_gap_detection()
            eject(d.device)
            self.toc = None
            if clear:
                self.table.setRowCount(0)

    # ------------------------------------------------------------------ disc & metadata
    def stop_gap_detection(self):
        if self.gap_detector:
            self.gap_detector.cancel()
            self.gap_detector = None

    def read_disc(self, auto: bool = False):
        from .toc import read_toc
        d = self.current_drive()
        if not d:
            return
        self.close_image()
        self.clear_cd()
        self.auto, self.lookup_done = auto, False
        self.stop_gap_detection()
        self.set_busy(True)
        self.say(f"Reading TOC from {d.device}…")
        start_worker(self, Worker(read_toc, d.device), self.on_toc, self.fail("Read disc"))

    def on_toc(self, toc):
        self.set_busy(False)
        self.toc = toc
        n = len(toc.audio_tracks)
        mins, secs = divmod(int(toc.total_seconds), 60)
        self.say(f"{n} audio tracks, {mins}:{secs:02d} — MusicBrainz {toc.musicbrainz_id()}")
        if toc.is_enhanced:
            self.say("Enhanced CD: the data track will be skipped.")
        if toc.has_htoa:
            self.say(f"This disc has {toc.htoa_length / 75:.1f} s of hidden audio before track 1.")
        if toc.extra.get("toc_note"):
            self.say(toc.extra["toc_note"])
        self.candidates = []
        self.release_combo.blockSignals(True); self.release_combo.clear()
        self.release_combo.blockSignals(False)
        self.set_album(AlbumMeta.blank(toc))
        self.lookup()
        self.detect_gaps()

    # ------------------------------------------------------------------ gaps
    def detect_gaps(self):
        from .toc import GapDetector, cdrdao_binary
        if not (self.toc and self.cfg.detect_gaps):
            return
        if not cdrdao_binary():
            from .platform import install_hint
            self.say(f"Gap detection skipped: it needs cdrdao ({install_hint('cdrdao')}).")
            return
        det = GapDetector(self.toc.device or self.current_drive().device)
        self.gap_detector = det
        toc = self.toc
        worker = Worker(lambda: det.run(toc, lambda f, text: worker.rip_event.emit(
            "gap_progress", {"fraction": f, "text": text})))
        worker.rip_event.connect(self.on_gap_progress)
        self.say("Detecting pre-gaps and index marks (cdrdao, takes a few minutes)…")
        start_worker(self, worker, lambda t, d=det: self.on_gaps(t, d),
                     lambda m, d=det: self.on_gaps_failed(m, d))

    def on_gap_progress(self, _kind, kw):
        if self.gap_detector and not self.ripper:
            self.progress.setValue(int(kw["fraction"] * 100))
            self.progress.setFormat("Gaps %p%")
            self.statusBar().showMessage(kw["text"])

    def on_gaps(self, toc, det):
        if det is not self.gap_detector or toc is not self.toc:
            return
        self.gap_detector = None
        self.progress.setFormat("%p%"); self.progress.setValue(0)
        n = sum(1 for t in toc.audio_tracks if t.pregap and t is not toc.audio_tracks[0])
        idx = sum(len(t.indexes) for t in toc.audio_tracks)
        self.say(f"Gap detection finished: {n} track(s) with pre-gaps"
                 + (f", {idx} extra index mark(s)" if idx else "") + ".")
        self.refresh_gap_column()
        self.maybe_auto_rip()

    def on_gaps_failed(self, msg, det):
        if det is not self.gap_detector:
            return
        self.gap_detector = None
        self.progress.setFormat("%p%"); self.progress.setValue(0)
        self.say(f"Gap detection unavailable: {msg}. Ripping still works; the cue sheet "
                 "just won't contain pre-gaps.")
        self.maybe_auto_rip()

    def refresh_gap_column(self):
        from .toc import msf
        if not self.toc:
            return
        for r, num in enumerate(self.rows):
            if num == 0:
                text = "—"
            else:
                t = next(t for t in self.toc.audio_tracks if t.number == num)
                if t is self.toc.audio_tracks[0] and self.toc.has_htoa:
                    text = "HTOA"
                else:
                    text = msf(t.pregap) if self.toc.gaps_detected else "?"
                text = text + \
                       (f" +{len(t.indexes)} idx" if t.indexes else "")
            self.table.item(r, COL_GAP).setText(text)

    # ------------------------------------------------------------------ cue sheet images
    def close_image(self):
        if self.image:
            self.image.close()
            self.image = None

    def open_cue(self):
        from .cuesplit import open_image
        path, _ = QFileDialog.getOpenFileName(self, "Open cue sheet",
                                              os.path.expanduser(self.cfg.output_dir),
                                              "Cue sheets (*.cue)")
        if not path:
            return
        self.stop_gap_detection()
        self.set_busy(True)
        self.say(f"Opening {os.path.basename(path)} and decoding its image…")
        start_worker(self, Worker(open_image, path), self.on_image, self.fail("Open cue sheet"))

    def on_image(self, img):
        self.set_busy(False)
        self.close_image()
        self.image, self.toc = img, img.toc
        toc = img.toc
        mins, secs = divmod(int(toc.total_seconds), 60)
        self.say(f"{os.path.basename(img.image)}: {len(toc.audio_tracks)} tracks, "
                 f"{mins}:{secs:02d}. Tags from the cue sheet; press Look up to search "
                 "MusicBrainz too.")
        if toc.extra.get("toc_note"):
            self.say(toc.extra["toc_note"])
        self.candidates = [img.album]
        self.release_combo.blockSignals(True)
        self.release_combo.clear()
        self.release_combo.addItem(f"cue sheet: {img.album.summary()}")
        self.release_combo.addItem("Manual entry (blank)")
        self.release_combo.blockSignals(False)
        self.set_album(img.album)
        self.offset_note.setText("not used for images")

    # ------------------------------------------------------------------ automation
    def clear_cd(self):
        """Forget the CD that was in the drive (not a cue sheet image, not during a rip)."""
        if self.ripper or self.image:
            return
        self.stop_gap_detection()
        self.toc, self.album, self.candidates = None, None, []
        self.showing_result = False
        self.auto = self.lookup_done = False
        self.table.setRowCount(0); self.rows = []
        self.release_combo.blockSignals(True); self.release_combo.clear()
        self.release_combo.blockSignals(False)
        for w in self.meta_box.findChildren(QLineEdit):
            w.clear()
        self.cover_label.setPixmap(QPixmap()); self.cover_label.setText("No cover")
        self.progress.setFormat("%p%"); self.progress.setValue(0)

    def busy_anywhere(self) -> bool:
        vinyl = getattr(self, "vinyl_tab", None)
        return bool(self.ripper or self.video_tab.ripper or
                    getattr(self.tracks_tab, "busy", False) or
                    (vinyl and vinyl.recorder and vinyl.recorder.recording))

    def poll_drive(self):
        from .discwatch import Watcher
        if not (self.cfg.auto_detect_media or self.cfg.clear_on_eject):
            return
        d = self.current_drive()
        if not d or self.busy_anywhere():
            return
        if not self.watcher or self.watcher.device != d.device:
            self.watcher = Watcher(d.device)
        ev = self.watcher.poll()
        if not ev:
            return
        kind_of, kind = ev
        if kind_of == "removed":
            self.say("Disc ejected.")
            if self.cfg.clear_on_eject:
                # The disc's details go; the log and Open folder stay for the finished rip.
                self.clear_cd()
                self.video_tab.clear()
            return
        if not self.cfg.auto_detect_media:
            return
        if kind == "audio":
            self.say("Audio CD inserted.")
            self.tabs.setCurrentIndex(0)
            self.read_disc(auto=True)
        elif kind in ("dvd", "bluray"):
            self.say(f"{'DVD' if kind == 'dvd' else 'Blu-ray'} inserted.")
            self.tabs.setCurrentIndex(1)
            self.video_tab.select_drive(d.device)
            self.video_tab.read_disc(auto=True)
        else:
            self.say("Data disc inserted: nothing for Verity to rip.")

    def maybe_auto_rip(self):
        """Start a hands-free rip once the lookup and gap detection have both finished."""
        if not self.auto or self.ripper or not self.toc or not self.lookup_done or self.gap_detector:
            return
        self.auto = False
        mode = self.cfg.auto_rip_cd
        if mode == "off":
            return
        if mode == "matched" and not getattr(self, "matched", False):
            self.say("Auto-rip skipped: the disc wasn't found on MusicBrainz or GnuDB. "
                     "Enter the tags and press Rip.")
            return
        if self.offset_note.text().startswith(("unknown", "not in", "lookup failed")):
            self.say("Auto-rip skipped: this drive's read offset isn't confirmed yet "
                     "(press Detect offset once).")
            return
        self.say("Auto-rip: starting.")
        self.start_rip(auto=True)

    def lookup(self):
        from .metadata import lookup_all
        if not self.toc:
            return
        self.set_busy(True)
        self.say("Looking up metadata…")
        start_worker(self, Worker(lookup_all, self.toc, self.cfg.use_gnudb), self.on_lookup,
                     self.fail("Lookup"))

    def on_lookup(self, result):
        self.set_busy(False)
        cands, errors = result
        for e in errors:
            self.say(e)
        if self.image:                              # keep the cue sheet's own tags first
            if self.image.album.cover:
                for c in cands:
                    c.cover = c.cover or self.image.album.cover
            cands = [self.image.album] + cands
        self.candidates = list(cands)
        self.release_combo.blockSignals(True)
        self.release_combo.clear()
        for c in cands:
            self.release_combo.addItem(f"{c.source}: {c.summary()}")
        self.release_combo.addItem("Manual entry (blank)")
        self.release_combo.blockSignals(False)
        self.say(f"{len(cands)} matching release(s) found" if cands
                 else "No match found: press Search… to look it up by artist and album, "
                      "or enter the tags yourself.")
        self.release_combo.setCurrentIndex(0)
        self.on_release_changed(0)
        self.lookup_done = True
        self.matched = bool(cands) and not self.image
        self.maybe_auto_rip()

    def on_release_changed(self, i):
        if not self.toc:
            return
        album = self.candidates[i] if 0 <= i < len(self.candidates) else AlbumMeta.blank(self.toc)
        self.set_album(album)
        if album.cover is None and album.source != "manual" and \
                (self.cfg.embed_cover or self.cfg.save_cover_file):
            self.find_cover(album)

    def find_cover(self, album):
        from .metadata import fetch_cover_anywhere

        def done(source, a=album):
            a.cover_source = source
            if a is self.album:
                self.show_cover(a)
                self.say(f"Cover: {source}" if source else
                         "No cover found online; drag an image onto the cover box or press "
                         "Load cover….")
        start_worker(self, Worker(fetch_cover_anywhere, album, self.cfg.cover_size,
                                  self.cfg.discogs_token), done, lambda m: None)

    def search_by_name(self):
        """Find a release by artist / album when the disc's TOC isn't in any database."""
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        from .metadata import search_by_name
        if not self.toc:
            return
        d = QDialog(self); d.setWindowTitle("Search for this CD"); d.setMinimumWidth(460)
        form = QFormLayout(d)
        artist = QLineEdit("" if self.f_artist.text() == "Unknown Artist" else self.f_artist.text())
        album = QLineEdit("" if self.f_album.text() == "Unknown Album" else self.f_album.text())
        album.setPlaceholderText("Album title, or a Discogs release link")
        form.addRow("Artist", artist); form.addRow("Album", album)
        where = "MusicBrainz and Discogs" if self.cfg.discogs_token else \
            "MusicBrainz (add a Discogs token in Options → Settings to search Discogs too)"
        note = QLabel(f"Searches {where} for a CD with {len(self.toc.audio_tracks)} tracks. "
                      "A Discogs release link (discogs.com/release/…) always works.")
        note.setWordWrap(True); note.setStyleSheet("color: gray;"); form.addRow(note)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject); form.addRow(bb)
        if not d.exec() or not (artist.text().strip() or album.text().strip()):
            return
        self.set_busy(True)
        self.say(f"Searching for {artist.text().strip()} – {album.text().strip()}…")

        def done(result):
            self.set_busy(False)
            found, errors = result
            for e in errors:
                self.say(e)
            if not found:
                self.say("Nothing found with that many tracks. Check the spelling, or paste "
                         "the release's Discogs link into Album.")
                return
            self.say(f"{len(found)} release(s) found by name.")
            manual = self.release_combo.count() - 1        # keep "Manual entry" last
            self.release_combo.blockSignals(True)
            for i, c in enumerate(found):
                self.candidates.insert(len(self.candidates), c)
                self.release_combo.insertItem(manual + i, f"{c.source}: {c.summary()}")
            self.release_combo.setCurrentIndex(manual)
            self.release_combo.blockSignals(False)
            self.on_release_changed(manual)
            self.matched = True
        start_worker(self, Worker(search_by_name, self.toc, artist.text().strip(),
                                  album.text().strip(), self.cfg.discogs_token), done,
                     self.fail("Search"))

    def set_album(self, album: AlbumMeta):
        self.album = album
        self.f_artist.setText(album.album_artist); self.f_album.setText(album.album)
        self.f_date.setText(album.date); self.f_genre.setText(album.genre)
        self.f_label.setText(album.label); self.f_catalog.setText(album.catalog)
        self.f_disc.setValue(album.disc_number); self.f_discs.setValue(album.disc_total)
        self.f_comp.setChecked(album.compilation); self.f_comment.setText(album.comment)
        self.show_cover(album)
        from .toc import Track as _Track
        audio = list(self.toc.audio_tracks)
        entries = [(t, album.tracks[i] if i < len(album.tracks) else TrackMeta(f"Track {t.number:02d}"))
                   for i, t in enumerate(audio)]
        if self.toc.has_htoa:
            album.htoa.artist = album.htoa.artist or album.album_artist
            entries.insert(0, (_Track(0, 0, self.toc.htoa_length), album.htoa))
        self.rows = [t.number for t, _ in entries]
        self.table.setRowCount(len(entries))
        for r, (t, tm) in enumerate(entries):
            chk = QTableWidgetItem()
            chk.setCheckState(Qt.CheckState.Checked if t.number or self.cfg.rip_htoa
                              else Qt.CheckState.Unchecked)
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(r, COL_CHECK, chk)
            for col, text, editable in ((COL_NUM, f"{t.number:02d}" if t.number else "HTOA", False),
                                        (COL_TITLE, tm.title, True),
                                        (COL_ARTIST, tm.artist, True),
                                        (COL_LEN, t.duration_str + (" PRE" if t.pre_emphasis else ""), False),
                                        (COL_GAP, "", False),
                                        (COL_STATUS, "", False), (COL_AR, "", False),
                                        (COL_CRC, "", False)):
                it = QTableWidgetItem(text)
                if not editable:
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(r, col, it)
            if t.number == 0:
                self.table.item(r, COL_NUM).setToolTip("Hidden track one audio: music "
                                                      "hidden before track 1 (rewind to find it)")
        self.refresh_gap_column()

    def show_cover(self, album):
        if album.cover:
            pm = QPixmap(); pm.loadFromData(album.cover)
            if not pm.isNull():
                self.cover_label.setPixmap(pm.scaled(158, 158, Qt.AspectRatioMode.KeepAspectRatio,
                                                     Qt.TransformationMode.SmoothTransformation))
                return
        self.cover_label.setPixmap(QPixmap()); self.cover_label.setText("No cover")

    def find_cover_again(self):
        if not self.album:
            return
        self.collect_album()
        self.album.cover = None
        self.say("Looking for a cover…")
        self.find_cover(self.album)

    def search_cover_online(self):
        q = " ".join(x for x in (self.f_artist.text(), self.f_album.text(), "album cover")
                     if x and not x.startswith("Unknown"))
        QDesktopServices.openUrl(QUrl("https://www.google.com/search?" +
                                      urllib.parse.urlencode({"tbm": "isch", "q": q})))
        self.say("Opened an image search. Right-click a cover → Copy image, then choose "
                 "Find cover → Paste copied image (or drag the picture onto the cover box).")

    def paste_cover(self):
        from PyQt6.QtCore import QBuffer, QIODevice
        from PyQt6.QtWidgets import QApplication
        cb = QApplication.clipboard()
        img, md = cb.image(), cb.mimeData()
        if not img.isNull():
            buf = QBuffer(); buf.open(QIODevice.OpenModeFlag.WriteOnly)
            img.save(buf, "JPG", 92)
            self.set_cover_data(bytes(buf.data()))
        elif md is not None and (md.hasUrls() or md.hasText()):
            self.set_cover_data(md.urls()[0].toString() if md.hasUrls() else md.text().strip())
        else:
            QMessageBox.information(self, "Cover", "There's no image on the clipboard. In the "
                                    "browser, right-click a picture and choose Copy image.")

    def set_cover_data(self, data):
        """Bytes of an image, or a dropped / pasted file path or web address."""
        if not self.album:
            return
        if isinstance(data, str):
            from .metadata import _img
            url = QUrl(data).toLocalFile() if data.startswith("file://") else data
            if os.path.isfile(url):
                with open(url, "rb") as fh:
                    self.set_cover_data(fh.read())
            elif url.startswith(("http://", "https://")):
                start_worker(self, Worker(_img, url),
                             lambda hit: self.set_cover_data(hit[0]) if hit else self.say(
                                 "Couldn't download that image; try Copy image instead of Copy link."),
                             lambda m: None)
            return
        pm = QPixmap(); pm.loadFromData(data)
        if pm.isNull():
            self.say("That isn't an image Verity can use.")
            return
        self.album.cover = data
        self.album.cover_mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
        self.show_cover(self.album)

    def load_cover(self):
        if not self.album:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Cover image", os.path.expanduser("~"),
                                              "Images (*.jpg *.jpeg *.png)")
        if path:
            with open(path, "rb") as fh:
                self.album.cover = fh.read()
            self.album.cover_mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
            self.show_cover(self.album)

    def collect_album(self) -> AlbumMeta:
        a = self.album
        a.album_artist = self.f_artist.text().strip(); a.album = self.f_album.text().strip()
        a.date = self.f_date.text().strip(); a.genre = self.f_genre.text().strip()
        a.label = self.f_label.text().strip(); a.catalog = self.f_catalog.text().strip()
        a.disc_number = self.f_disc.value(); a.disc_total = self.f_discs.value()
        a.compilation = self.f_comp.isChecked(); a.comment = self.f_comment.text().strip()
        tracks = []
        for i, t in enumerate(self.toc.audio_tracks):
            r = self.rows.index(t.number)
            old = a.tracks[i] if i < len(a.tracks) else TrackMeta()
            old.title = self.table.item(r, COL_TITLE).text().strip() or f"Track {t.number:02d}"
            old.artist = self.table.item(r, COL_ARTIST).text().strip() or a.album_artist
            old.isrc = old.isrc or t.isrc
            tracks.append(old)
        a.tracks = tracks
        if 0 in self.rows:
            r = self.rows.index(0)
            a.htoa.title = self.table.item(r, COL_TITLE).text().strip() or "Hidden Track One Audio"
            a.htoa.artist = self.table.item(r, COL_ARTIST).text().strip() or a.album_artist
        return a

    # ------------------------------------------------------------------ ripping
    def rip_or_cancel(self):
        if self.ripper:
            self.ripper.cancel()
            self.say("Cancelling after the current read…")
            return
        self.start_rip()

    def start_rip(self, auto: bool = False):
        from .ripper import Ripper
        if not self.toc:
            QMessageBox.information(self, "Rip", "Insert an audio CD and press Read disc.")
            return
        if not auto and not self.image and \
                self.offset_note.text().startswith(("unknown", "not in", "lookup failed")):
            r = QMessageBox.question(self, "Read offset",
                                     f"The read offset for this drive isn't confirmed "
                                     f"(currently {self.offset_spin.value():+d}). Rips with a wrong "
                                     "offset won't match AccurateRip. Continue anyway?")
            if r != QMessageBox.StandardButton.Yes:
                return
        if self.gap_detector and not auto:
            r = QMessageBox.question(self, "Gap detection running",
                                     "Pre-gap detection hasn't finished yet. Stop it and rip "
                                     "now? (The cue sheet won't include pre-gaps.)")
            if r != QMessageBox.StandardButton.Yes:
                return
            self.stop_gap_detection()
            self.progress.setFormat("%p%")
        self.cfg.output_format = ["flac", "wav", "both"][self.format_combo.currentIndex()]
        self.cfg.output_dir = self.out_edit.text().strip() or self.cfg.output_dir
        self.cfg.save()
        album = self.collect_album()
        selected = [num for r, num in enumerate(self.rows)
                    if self.table.item(r, COL_CHECK).checkState() == Qt.CheckState.Checked]
        if not selected:
            return
        self.selected = selected
        self.done_count = 0
        for r in range(self.table.rowCount()):
            for c in (COL_STATUS, COL_AR, COL_CRC):
                self.table.item(r, c).setText("")
                self.table.item(r, c).setForeground(self.palette().text())
        try:
            worker = Worker(lambda: self.ripper.run())
            if self.image:
                from .cuesplit import split_config
                self.ripper = Ripper(split_config(self.cfg), self.toc, album, self.image.drive, 0,
                                     selected, reader=self.image.reader,
                                     on_event=lambda kind, **kw: worker.rip_event.emit(kind, kw))
            else:
                self.ripper = Ripper(self.cfg, self.toc, album, self.current_drive(),
                                     self.offset_spin.value(), selected,
                                     on_event=lambda kind, **kw: worker.rip_event.emit(kind, kw))
        except Exception as exc:
            self.ripper = None
            QMessageBox.critical(self, "Rip", str(exc))
            return
        worker.rip_event.connect(self.on_rip_event)
        self.set_busy(True, ripping=True)
        self.say(f"Splitting {len(selected)} track(s) from the image…" if self.image else
                 f"Ripping {len(selected)} track(s) with offset {self.offset_spin.value():+d}…")
        self.rip_was_auto = auto
        start_worker(self, worker, self.on_rip_done, self.on_rip_failed)

    def row_for(self, number):
        return self.rows.index(number) if number in self.rows else -1

    def on_rip_event(self, kind, kw):
        if kind == "message":
            self.say(kw["text"])
        elif kind == "track_start":
            r = self.row_for(kw["number"])
            self.table.item(r, COL_STATUS).setText("Reading…")
            self.table.scrollToItem(self.table.item(r, COL_TITLE))
        elif kind == "progress":
            r = self.row_for(kw["number"])
            self.table.item(r, COL_STATUS).setText(f"{kw['phase']} {kw['fraction'] * 100:.0f}%")
            total = len(self.selected)
            self.progress.setValue(int((self.done_count + kw["fraction"] * 0.95) / total * 100))
        elif kind == "track_done":
            res = kw["result"]
            self.done_count += 1
            r = self.row_for(res.track.number)
            st = self.table.item(r, COL_STATUS)
            st.setText({"ok": "Copy OK", "suspicious": "Suspicious", "failed": "Failed",
                        "cancelled": "Cancelled", "skipped": "Skipped"}.get(res.status, res.status))
            st.setForeground(QColor(STATUS_COLORS.get(res.status, "#888")))
            st.setToolTip(res.message)
            arc = self.table.item(r, COL_AR)
            if res.ar.status == "accurate":
                arc.setText(f"✔ Accurate (conf. {res.ar.confidence}, v{res.ar.version})")
                arc.setForeground(QColor(STATUS_COLORS["ok"]))
            elif res.ar.status == "mismatch":
                arc.setText(f"✘ No match ({res.ar.total} submissions)")
                arc.setForeground(QColor(STATUS_COLORS["suspicious"]))
            elif res.ar.status == "not_in_db":
                arc.setText("Not in database")
            elif res.ar.status == "hidden":
                arc.setText("n/a (hidden track)")
            else:
                arc.setText("Not checked")
            if res.copy_crc is not None:
                crc = f"{res.copy_crc:08X}"
                if self.cfg.test_and_copy and res.test_crc is not None and not res.crc_match:
                    crc = f"{res.test_crc:08X}≠{crc}"
                self.table.item(r, COL_CRC).setText(crc)
            self.progress.setValue(int(self.done_count / len(self.selected) * 100))

    def on_rip_done(self, res):
        self.ripper = None
        self.set_busy(False)
        self.last_result = res
        self.showing_result = True
        self.btn_open.setEnabled(bool(res.album_dir))
        main = [t for t in res.tracks if t.track.number != 0]
        ok = sum(t.status == "ok" for t in main)
        acc = sum(t.ar.status == "accurate" for t in main)
        if res.cancelled:
            self.say("Rip cancelled.")
            return
        summary = f"{ok} of {len(main)} tracks copied OK"
        if res.ar_in_db:
            summary += f", {acc} accurately ripped (AccurateRip)"
        elif res.ar_available:
            summary += ". Disc not in AccurateRip — Test & Copy CRCs are your verification"
        self.say(summary)
        self.progress.setValue(100)
        if self.cfg.eject_when_done and not self.image:
            self.eject(clear=False)      # keep the results on screen
        if getattr(self, "rip_was_auto", False):
            return                      # hands-free: no dialog waiting to be dismissed
        box = QMessageBox(QMessageBox.Icon.Information if res.all_ok else QMessageBox.Icon.Warning,
                          "Rip finished", summary + ".", parent=self)
        if res.log_path:
            box.setDetailedText(open(res.log_path, encoding="utf-8").read())
        box.exec()

    def on_rip_failed(self, msg):
        self.ripper = None
        self.set_busy(False)
        self.say(f"Rip failed: {msg}")
        QMessageBox.critical(self, "Rip failed", msg)

    # ------------------------------------------------------------------ misc
    def choose_output(self):
        d = QFileDialog.getExistingDirectory(self, "Save rips to", self.out_edit.text())
        if d:
            self.out_edit.setText(d)

    def show_options(self):
        dlg = OptionsDialog(self.cfg, self)
        if dlg.exec():
            dlg.apply(); self.cfg.save()
            self._sync_options_menu()

    def _build_options_menu(self):
        """Options in the menu bar: everything is in the Settings dialog, and the switches
        people change most are right in the menu."""
        from PyQt6.QtGui import QActionGroup, QKeySequence
        m = self.menuBar().addMenu("&Options")
        settings = QAction(QIcon.fromTheme("configure"), "Settings…", self)
        settings.setShortcut(QKeySequence("Ctrl+,"))
        settings.triggered.connect(self.show_options)
        m.addAction(settings)
        m.addSeparator()
        self.act_detect = QAction("Notice inserted discs and read them", self, checkable=True)
        self.act_detect.toggled.connect(lambda on: self._set_opt("auto_detect_media", on))
        self.act_clear = QAction("Clear the window when a disc is ejected", self, checkable=True)
        self.act_clear.toggled.connect(lambda on: self._set_opt("clear_on_eject", on))
        m.addAction(self.act_detect)
        m.addAction(self.act_clear)
        self.auto_menus = {}
        for key, label in (("auto_rip_cd", "Rip audio CDs automatically"),
                           ("auto_rip_video", "Rip DVDs / Blu-rays automatically")):
            sub = m.addMenu(label)
            group = QActionGroup(self)
            acts = {}
            for mode, text in AUTO_RIP:
                act = QAction(text, self, checkable=True)
                act.triggered.connect(lambda _c, k=key, v=mode: self._set_opt(k, v))
                group.addAction(act); sub.addAction(act)
                acts[mode] = act
            self.auto_menus[key] = acts
        self.act_retry = QAction("Re-rip DVD/Blu-ray titles that had read errors", self,
                                 checkable=True)
        self.act_retry.toggled.connect(lambda on: self._set_opt("video_retry_suspicious", on))
        m.addAction(self.act_retry)
        self._sync_options_menu()

    def _sync_options_menu(self):
        for act, key in ((self.act_detect, "auto_detect_media"), (self.act_clear, "clear_on_eject"),
                         (self.act_retry, "video_retry_suspicious")):
            act.blockSignals(True); act.setChecked(bool(getattr(self.cfg, key))); act.blockSignals(False)
        for key, acts in self.auto_menus.items():
            cur = getattr(self.cfg, key)
            (acts.get(cur) or acts["off"]).setChecked(True)

    def _set_opt(self, key, value):
        setattr(self.cfg, key, value)
        self.cfg.save()

    def open_folder(self):
        if self.last_result and self.last_result.album_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_result.album_dir))

    def about(self):
        QMessageBox.about(self, "About Verity",
                          f"<b>Verity {__version__}</b><br>Secure CD, DVD and Blu-ray ripping for Linux.<br><br>"
                          "CDs: cdparanoia for error-correcting reads, Test &amp; Copy CRC checks, "
                          "AccurateRip verification, MusicBrainz / GnuDB tagging, "
                          "Cover Art Archive artwork, FLAC and WAV output.<br><br>"
                          "DVD / Blu-ray / UHD: MakeMKV or FFmpeg (with the system's libdvdcss / "
                          "libaacs) for lossless MKV, TheDiscDB and TMDB identification, "
                          "Jellyfin naming, AACS hash and duration checks, SHA-256 log."
                          f"<br><br>Verity is free. If it's useful to you, you can "
                          f"<a href='{DONATE_URL}'>support its development</a>.")

    def set_theme(self, name: str):
        self.cfg.theme = name
        self.cfg.save()
        apply_theme(QApplication.instance(), name)

    def closeEvent(self, e):
        self.poll_timer.stop()
        self.stop_gap_detection()
        self.video_tab.shutdown()
        self.vinyl_tab.shutdown()
        self.queue_tab.shutdown()
        self.close_image()
        if self.ripper:
            self.ripper.cancel()
        self.cfg.output_dir = self.out_edit.text().strip() or self.cfg.output_dir
        self.cfg.save()
        for thread, _w in list(self._threads):
            thread.quit(); thread.wait(3000)
        super().closeEvent(e)


def app_icon() -> QIcon:
    icon = QIcon.fromTheme("media-optical-audio", QIcon.fromTheme("media-optical"))
    if icon.isNull():                    # Windows has no icon theme; the app brings its own
        icon = QIcon(os.path.join(os.path.dirname(os.path.abspath(__file__)), "Verity.ico"))
    return icon


def run() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Verity")
    app.setDesktopFileName("io.github.verity.Verity")
    app.setWindowIcon(app_icon())
    cfg_theme = Config.load().theme
    if cfg_theme != "system":
        apply_theme(app, cfg_theme)
    w = MainWindow()
    w.show()
    check_mac_tools(w)
    return app.exec()


_keep: list = []


def check_mac_tools(parent, force: bool = False):
    """On a Mac or Windows, say which tools (and MakeMKV) are still missing."""
    from . import platform as plat
    if not (plat.IS_MAC or plat.IS_WIN or force):
        return None
    missing = plat.missing_tools()
    if not missing:
        return None
    rows = "".join(f"<li><b>{t}</b>: {why}</li>" for t, why, _ in missing)
    brew, winget = plat.brew_command(missing), plat.winget_commands(missing)
    drag = "run its installer" if plat.IS_WIN else "drag it to Applications"
    text = (f"<p>Verity uses these tools, which aren't installed yet:</p><ul>{rows}</ul>"
            + (f"<p>Install them with <a href='https://brew.sh'>Homebrew</a>:</p><pre>{brew}</pre>"
               if brew else "")
            + (f"<p>Install them by pasting this into Terminal:</p><pre>{winget}</pre>" if winget else "")
            + ("<p>For DVDs and Blu-rays, download MakeMKV from "
               f"<a href='https://www.makemkv.com/download/'>makemkv.com</a> and {drag}.</p>" if any(t == "makemkv" for t, _, _ in missing) else "")
            + "<p>Then reopen Verity.</p>")
    box = QMessageBox(QMessageBox.Icon.Information, "Tools to install", text, parent=parent)
    box.setTextFormat(Qt.TextFormat.RichText)
    box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
    box.open()
    _keep.append(box)                    # non-modal: keep it alive until closed
    return box
