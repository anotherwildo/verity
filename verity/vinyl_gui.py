"""The "Vinyl & Tape" tab: record each side, check it, find the tracks, tag and save them.

Works with a USB turntable, a phono preamp into an audio interface, a tape deck or a DAT
machine's digital output: anything PipeWire shows as an input."""
from __future__ import annotations

import datetime
import os
import shutil
import subprocess

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .gui import Worker, start_worker
from .metadata import AlbumMeta, TrackMeta
from .vinyl import analyze as an
from .vinyl import capture as cap
from .vinyl.export import KINDS, Session, Side

KIND_ORDER = ["vinyl", "cassette", "reel", "dat"]
KIND_LABELS = {"vinyl": "Vinyl record", "cassette": "Cassette", "reel": "Reel-to-reel",
               "dat": "DAT (digital input)"}
LETTERS = "ABCDEFGHIJKLMNOP"


def default_recordings_dir(cfg) -> str:
    return cfg.vinyl_dir or os.path.join(cfg.output_dir, "Verity recordings")


def hms(t: float) -> str:
    t = max(t, 0)
    return f"{int(t // 60)}:{int(t % 60):02d}"


def parse_time(text: str) -> float | None:
    try:
        parts = [float(p) for p in text.strip().split(":")]
    except ValueError:
        return None
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


# ============================================================ level meter
class Meter(QWidget):
    """Two horizontal bars in dBFS (-60…0) with a peak hold and a clip lamp."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(38)
        self.levels = [0.0, 0.0]
        self.holds = [0.0, 0.0]
        self.clip = False

    @staticmethod
    def frac(x: float) -> float:
        d = an.db(x)
        return min(max((d + 60) / 60, 0.0), 1.0)

    def update_levels(self, peaks: list[float], clipped: bool):
        decay = 0.85
        for i in range(2):
            p = peaks[i] if i < len(peaks) else (peaks[0] if peaks else 0.0)
            self.levels[i] = max(p, self.levels[i] * decay)
            self.holds[i] = max(p, self.holds[i] * 0.995)
        self.clip = self.clip or clipped
        self.update()

    def reset(self):
        self.levels, self.holds, self.clip = [0.0, 0.0], [0.0, 0.0], False
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        w, h = self.width() - 40, self.height()
        bar = (h - 6) / 2
        for i in range(2):
            y = 2 + i * (bar + 2)
            p.fillRect(QRectF(0, y, w, bar), QColor(40, 40, 40))
            f = self.frac(self.levels[i])
            for lo, hi, col in ((0, 48 / 60, QColor(60, 180, 75)), (48 / 60, 57 / 60, QColor(230, 190, 40)),
                                (57 / 60, 1.0, QColor(220, 50, 47))):
                if f > lo:
                    p.fillRect(QRectF(w * lo, y, w * (min(f, hi) - lo), bar), col)
            hx = w * self.frac(self.holds[i])
            p.fillRect(QRectF(hx - 1, y, 2, bar), QColor(255, 255, 255))
        p.setPen(QColor(150, 150, 150))
        for d in (-48, -24, -12, -6, -3):
            x = w * (d + 60) / 60
            p.drawLine(QPointF(x, h - 3), QPointF(x, h))
        p.fillRect(QRectF(w + 6, 2, 32, h - 4), QColor(220, 50, 47) if self.clip else QColor(70, 70, 70))
        p.setPen(QColor(255, 255, 255))
        p.drawText(QRectF(w + 6, 2, 32, h - 4), Qt.AlignmentFlag.AlignCenter, "CLIP")


# ============================================================ side overview
class Waveform(QWidget):
    """A side's loudness over time with the track boundaries.  Double-click adds a split,
    drag a line to move it, right-click a line to remove it."""
    changed = pyqtSignal()
    play_at = pyqtSignal(float)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(110)
        self.side: Side | None = None
        self._drag = None
        self.setMouseTracking(True)
        self.setToolTip("Double-click to split a track here · drag a line to move it · "
                        "right-click a line to remove it")

    def set_side(self, side: Side | None):
        self.side = side
        self.update()

    def _total(self) -> float:
        return self.side.report.seconds if self.side and self.side.report else 0.0

    def _x(self, t: float) -> float:
        tot = self._total()
        return t / tot * self.width() if tot else 0

    def _t(self, x: float) -> float:
        return max(0.0, min(x / max(self.width(), 1) * self._total(), self._total()))

    def _bounds(self) -> list[float]:
        s = self.side
        return [a for a, _ in s.tracks[1:]] if s else []

    def _near(self, x: float) -> int | None:
        for i, b in enumerate(self._bounds()):
            if abs(self._x(b) - x) <= 5:
                return i + 1
        return None

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(30, 30, 30))
        s = self.side
        if not s or not s.report or s.report.envelope is None or not len(s.report.envelope):
            p.setPen(QColor(160, 160, 160))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Record or import a side")
            return
        h, w = self.height(), self.width()
        for i, (a, b) in enumerate(s.tracks):
            p.fillRect(QRectF(self._x(a), 0, self._x(b) - self._x(a), h),
                       QColor(45, 60, 80) if i % 2 == 0 else QColor(55, 70, 95))
        env = s.report.envelope
        n = len(env)
        col = QColor(120, 190, 255)
        p.setPen(QPen(col, 1))
        for x in range(w):
            lo, hi = int(x * n / w), max(int((x + 1) * n / w), int(x * n / w) + 1)
            v = float(env[lo:hi].max())
            f = min(max((v + 70) / 70, 0), 1)
            p.drawLine(QPointF(x, h / 2 - f * h / 2), QPointF(x, h / 2 + f * h / 2))
        p.setPen(QPen(QColor(255, 200, 60), 2))
        for b in self._bounds():
            p.drawLine(QPointF(self._x(b), 0), QPointF(self._x(b), h))
        p.setPen(QColor(230, 230, 230))
        for i, (a, _b) in enumerate(s.tracks):
            p.drawText(QPointF(self._x(a) + 3, 13), f"{s.letter}{i + 1}")
        r = s.report
        p.setPen(QPen(QColor(220, 50, 47), 1))
        for t in r.clip_times[:50]:
            p.drawLine(QPointF(self._x(t), h - 8), QPointF(self._x(t), h))
        for t, _ms in r.dropouts[:50]:
            p.drawLine(QPointF(self._x(t), 0), QPointF(self._x(t), 8))

    def mousePressEvent(self, e):
        if not self.side:
            return
        x = e.position().x()
        i = self._near(x)
        if e.button() == Qt.MouseButton.RightButton:
            m = QMenu(self)
            if i is not None:
                m.addAction("Remove this split", lambda: self._remove(i))
            m.addAction("Split here", lambda: self._add(self._t(x)))
            m.addAction(f"▶ Play from {hms(self._t(x))}", lambda: self.play_at.emit(self._t(x)))
            m.exec(e.globalPosition().toPoint())
        elif i is not None:
            self._drag = i

    def mouseMoveEvent(self, e):
        x = e.position().x()
        self.setCursor(Qt.CursorShape.SizeHorCursor if self._near(x) is not None or self._drag
                       else Qt.CursorShape.ArrowCursor)
        if self._drag is None or not self.side:
            return
        i, tr = self._drag, self.side.tracks
        t = min(max(self._t(x), tr[i - 1][0] + 1.0), tr[i][1] - 1.0)
        tr[i - 1] = (tr[i - 1][0], t)
        tr[i] = (t, tr[i][1])
        self.update()

    def mouseReleaseEvent(self, _e):
        if self._drag is not None:
            self._drag = None
            self.changed.emit()

    def mouseDoubleClickEvent(self, e):
        if self.side:
            self._add(self._t(e.position().x()))

    def _add(self, t: float):
        tr = self.side.tracks
        for i, (a, b) in enumerate(tr):
            if a + 1 < t < b - 1:
                tr[i:i + 1] = [(a, t), (t, b)]
                if i < len(self.side.meta):
                    self.side.meta.insert(i + 1, TrackMeta())
                break
        self.update(); self.changed.emit()

    def _remove(self, i: int):
        tr = self.side.tracks
        tr[i - 1:i + 1] = [(tr[i - 1][0], tr[i][1])]
        if i < len(self.side.meta):
            del self.side.meta[i]
        self.update(); self.changed.emit()


# ============================================================ the tab
class VinylTab(QWidget):
    def __init__(self, cfg, owner):
        super().__init__()
        self.cfg, self.owner = cfg, owner
        self._threads = owner._threads
        self.sources: list[cap.Source] = []
        self.recorder: cap.Recorder | None = None
        self.session = Session(cfg.vinyl_kind, rate=cfg.vinyl_rate,
                               album=AlbumMeta(album="", album_artist="", source="manual"))
        self.session_dir = ""
        self.busy = False
        self.cands: list[AlbumMeta] = []
        self._build()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        QTimer.singleShot(0, self.refresh_inputs)

    # ---------------------------------------------------------------- layout
    def _build(self):
        root = QVBoxLayout(self)
        g = QGridLayout()
        self.kind = QComboBox()
        for k in KIND_ORDER:
            self.kind.addItem(KIND_LABELS[k], k)
        self.kind.setCurrentIndex(KIND_ORDER.index(self.cfg.vinyl_kind)
                                  if self.cfg.vinyl_kind in KIND_ORDER else 0)
        self.kind.currentIndexChanged.connect(self.on_kind)
        self.input = QComboBox(); self.input.setMinimumWidth(320)
        self.input.currentIndexChanged.connect(self.on_input)
        b_ref = QToolButton(); b_ref.setIcon(QIcon.fromTheme("view-refresh")); b_ref.setToolTip("Look for inputs again")
        b_ref.clicked.connect(self.refresh_inputs)
        self.rate = QComboBox()
        for r in cap.RATES:
            self.rate.addItem(f"{r / 1000:g} kHz", r)
        self.rate.setCurrentIndex(max(self.rate.findData(self.cfg.vinyl_rate), 0))
        self.rate.currentIndexChanged.connect(self.on_rate)
        self.rate_note = QLabel(); self.rate_note.setStyleSheet("color: #c80;")
        g.addWidget(QLabel("Source"), 0, 0); g.addWidget(self.kind, 0, 1)
        g.addWidget(QLabel("Input"), 0, 2); g.addWidget(self.input, 0, 3); g.addWidget(b_ref, 0, 4)
        g.addWidget(QLabel("Sample rate"), 0, 5); g.addWidget(self.rate, 0, 6)
        g.addWidget(QLabel("24-bit"), 0, 7)
        g.addWidget(self.rate_note, 1, 3, 1, 5)
        g.setColumnStretch(3, 1)
        root.addLayout(g)

        row = QHBoxLayout()
        self.meter = Meter()
        self.btn_levels = QPushButton(QIcon.fromTheme("audio-input-microphone"), "Check levels")
        self.btn_levels.setCheckable(True)
        self.btn_levels.setToolTip("Play the loudest part of the record and set the input gain so the "
                                   "meter peaks around -6 dB without lighting CLIP")
        self.btn_levels.toggled.connect(self.toggle_monitor)
        self.side_letter = QComboBox()
        for c in LETTERS:
            self.side_letter.addItem(f"Side {c}", c)
        self.btn_rec = QPushButton(QIcon.fromTheme("media-record"), "Record")
        self.btn_rec.clicked.connect(self.record)
        self.btn_pause = QPushButton(QIcon.fromTheme("media-playback-pause"), "Pause")
        self.btn_pause.setCheckable(True); self.btn_pause.setEnabled(False)
        self.btn_pause.toggled.connect(self.pause)
        self.btn_stop = QPushButton(QIcon.fromTheme("media-playback-stop"), "Stop")
        self.btn_stop.setEnabled(False); self.btn_stop.clicked.connect(self.stop)
        self.clock = QLabel("0:00"); self.clock.setMinimumWidth(60)
        f = self.clock.font(); f.setPointSize(f.pointSize() + 4); f.setBold(True); self.clock.setFont(f)
        row.addWidget(self.meter, 1)
        for w in (self.btn_levels, self.side_letter, self.btn_rec, self.btn_pause, self.btn_stop, self.clock):
            row.addWidget(w)
        root.addLayout(row)
        self.rec_status = QLabel(" "); self.rec_status.setStyleSheet("color: gray;")
        root.addWidget(self.rec_status)

        split = QSplitter(Qt.Orientation.Vertical)
        top = QWidget(); tl = QHBoxLayout(top); tl.setContentsMargins(0, 0, 0, 0)
        left = QVBoxLayout()
        self.sides = QTreeWidget()
        self.sides.setHeaderLabels(["Side", "Length", "Peak", "Clipped", "Dropouts", "Tracks"])
        self.sides.setRootIsDecorated(False)
        self.sides.currentItemChanged.connect(lambda *_: self.show_side())
        self.sides.setMaximumWidth(430)
        left.addWidget(self.sides)
        brow = QHBoxLayout()
        b_imp = QPushButton("Import…"); b_imp.setToolTip("Use an existing recording (WAV or FLAC) as a side")
        b_imp.clicked.connect(self.import_side)
        self.b_del = QPushButton("Remove"); self.b_del.clicked.connect(self.remove_side)
        self.b_play = QPushButton("▶ Play"); self.b_play.clicked.connect(lambda: self.play_side(0))
        for w in (b_imp, self.b_del, self.b_play):
            brow.addWidget(w)
        left.addLayout(brow)
        tl.addLayout(left)
        right = QVBoxLayout()
        self.wave = Waveform()
        self.wave.changed.connect(self.on_splits_changed)
        self.wave.play_at.connect(self.play_side)
        right.addWidget(self.wave, 1)
        drow = QHBoxLayout()
        self.b_detect = QPushButton("Find tracks"); self.b_detect.clicked.connect(lambda: self.detect(None))
        self.count = QSpinBox(); self.count.setRange(1, 40); self.count.setValue(5)
        self.b_fit = QPushButton("Split into"); self.b_fit.setToolTip(
            "Use the N clearest gaps: the reliable way when you know how many tracks the side has")
        self.b_fit.clicked.connect(lambda: self.detect(self.count.value()))
        self.problems = QLabel(); self.problems.setWordWrap(True); self.problems.setStyleSheet("color: #d33;")
        for w in (self.b_detect, self.b_fit, self.count, QLabel("tracks")):
            drow.addWidget(w)
        drow.addStretch()
        right.addLayout(drow)
        right.addWidget(self.problems)
        tl.addLayout(right, 1)
        split.addWidget(top)

        mid = QWidget(); ml = QHBoxLayout(mid); ml.setContentsMargins(0, 0, 0, 0)
        self.tracks = QTreeWidget()
        self.tracks.setHeaderLabels(["#", "Position", "Start", "Length", "Title", "Artist"])
        self.tracks.setRootIsDecorated(False)
        self.tracks.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                    QAbstractItemView.EditTrigger.EditKeyPressed |
                                    QAbstractItemView.EditTrigger.SelectedClicked)
        self.tracks.header().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.tracks.itemChanged.connect(self.on_track_edited)
        ml.addWidget(self.tracks, 1)
        box = QGroupBox("Album"); fl = QGridLayout(box)
        self.f_artist, self.f_album = QLineEdit(), QLineEdit()
        self.f_year, self.f_genre = QLineEdit(), QLineEdit()
        self.f_label, self.f_cat = QLineEdit(), QLineEdit()
        self.f_year.setMaximumWidth(80)
        fl.addWidget(QLabel("Artist"), 0, 0); fl.addWidget(self.f_artist, 0, 1, 1, 3)
        fl.addWidget(QLabel("Album"), 1, 0); fl.addWidget(self.f_album, 1, 1, 1, 3)
        fl.addWidget(QLabel("Year"), 2, 0); fl.addWidget(self.f_year, 2, 1)
        fl.addWidget(QLabel("Genre"), 2, 2); fl.addWidget(self.f_genre, 2, 3)
        fl.addWidget(QLabel("Label"), 3, 0); fl.addWidget(self.f_label, 3, 1)
        fl.addWidget(QLabel("Cat. no."), 3, 2); fl.addWidget(self.f_cat, 3, 3)
        self.release = QComboBox(); self.release.addItem("Manual entry")
        self.release.currentIndexChanged.connect(self.on_release)
        b_search = QPushButton(QIcon.fromTheme("search"), "Search…")
        b_search.setToolTip("Find the record on MusicBrainz and Discogs by artist and album, or "
                            "paste a Discogs release link")
        b_search.clicked.connect(self.search)
        fl.addWidget(self.release, 4, 0, 1, 3); fl.addWidget(b_search, 4, 3)
        from .video_gui import ArtLabel
        self.cover = ArtLabel("No cover"); self.cover.setFixedSize(120, 120)
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter); self.cover.setStyleSheet("border: 1px solid gray;")
        self.cover.dropped.connect(self.set_cover)
        fb = QToolButton(); fb.setText("Cover")
        fb.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        fm = QMenu(fb)
        fm.addAction("Look again (Cover Art Archive, Discogs, iTunes, Deezer)", self.find_cover)
        fm.addAction("Search Google Images in your browser…", self.search_cover)
        fm.addAction("Paste copied image", self.paste_cover)
        fm.addAction("Load image…", self.load_cover)
        fb.setMenu(fm)
        cv = QVBoxLayout(); cv.addWidget(self.cover); cv.addWidget(fb); cv.addStretch()
        fl.addLayout(cv, 0, 4, 5, 1)
        ml.addWidget(box)
        split.addWidget(mid)
        self.log = QPlainTextEdit(); self.log.setReadOnly(True)
        split.addWidget(self.log)
        split.setSizes([260, 260, 120])
        root.addWidget(split, 1)

        row = QHBoxLayout()
        self.fmt = QComboBox()
        for k, t in (("flac", "FLAC (24-bit, as recorded)"), ("wav", "WAV (24-bit)"), ("both", "FLAC + WAV")):
            self.fmt.addItem(t, k)
        self.fmt.setCurrentIndex(["flac", "wav", "both"].index(self.cfg.vinyl_format)
                                 if self.cfg.vinyl_format in ("flac", "wav", "both") else 0)
        self.declick = QCheckBox("Remove clicks")
        self.declick.setToolTip("FFmpeg's adeclick on each track. Off keeps the recording exactly as "
                                "it was captured.")
        self.declick.setChecked(self.cfg.vinyl_declick)
        self.progress = QProgressBar(); self.progress.setVisible(False)
        self.b_save = QPushButton(QIcon.fromTheme("document-save"), "Save tracks")
        self.b_save.clicked.connect(self.save)
        self.b_open = QPushButton(QIcon.fromTheme("folder-open"), "Open folder")
        self.b_open.setEnabled(False)
        self.b_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_folder)))
        b_new = QPushButton("New record"); b_new.setToolTip("Clear everything for the next record")
        b_new.clicked.connect(self.new_record)
        for w in (QLabel("Save as"), self.fmt, self.declick):
            row.addWidget(w)
        row.addStretch(1)
        self.progress.setMinimumWidth(320)
        row.addWidget(self.progress)
        for w in (b_new, self.b_open, self.b_save):
            row.addWidget(w)
        root.addLayout(row)
        self.last_folder = ""
        self.on_kind()

    def say(self, text: str):
        self.log.appendPlainText(text)

    # ---------------------------------------------------------------- inputs
    def refresh_inputs(self):
        try:
            self.sources = cap.list_sources()
        except cap.CaptureError as exc:
            self.sources = []
            self.rec_status.setText(str(exc))
        self.input.blockSignals(True)
        self.input.clear()
        for s in self.sources:
            self.input.addItem(("USB · " if s.usb else "") + s.label(), s.name)
        if not self.sources:
            self.input.addItem("No audio inputs found", "")
        idx = self.input.findData(self.cfg.vinyl_input)
        self.input.setCurrentIndex(max(idx, 0))
        self.input.blockSignals(False)
        self.on_input()

    def current_source(self) -> cap.Source | None:
        name = self.input.currentData()
        return next((s for s in self.sources if s.name == name), None)

    def on_kind(self, *_):
        k = self.kind.currentData()
        self.cfg.vinyl_kind = k
        self.session.kind = k
        if k == "dat":
            self.rec_status.setText("DAT: connect the deck's digital output (S/PDIF) and record at "
                                    "the tape's own rate (48 or 44.1 kHz) for a bit-exact copy.")

    def on_input(self, *_):
        s = self.current_source()
        if not s:
            self.rate.setCurrentIndex(max(self.rate.findData(self.cfg.vinyl_rate), 0))
        if s:
            self.cfg.vinyl_input = s.name
            want = self.cfg.vinyl_rate if not s.rates or self.cfg.vinyl_rate in s.rates else s.best_rate
            i = self.rate.findData(want)
            self.rate.setCurrentIndex(i if i >= 0 else self.rate.findData(96000))
        self.on_rate()

    def on_rate(self, *_):
        r = self.rate.currentData()
        self.cfg.vinyl_rate = r
        s = self.current_source()
        note = ""
        if s and s.rates and r > max(s.rates):
            note = (f"This input records at most {max(s.rates) / 1000:g} kHz"
                    + (f" / {s.bits}-bit" if s.bits else "") +
                    f": {r / 1000:g} kHz would only be upsampled, with no extra detail.")
        elif s and s.bits and s.bits < 24:
            note = (f"This input is {s.bits}-bit: files are saved as 24-bit, but the detail is "
                    f"{s.bits}-bit.")
        self.rate_note.setText(note)

    # ---------------------------------------------------------------- recording
    def _recorder(self) -> cap.Recorder | None:
        s = self.current_source()
        if not s:
            QMessageBox.warning(self, "Record", "Choose an input first (plug in the turntable or "
                                "interface and press the refresh button).")
            return None
        if not self.recorder:
            self.recorder = cap.Recorder(s.name, self.rate.currentData(), min(s.channels, 2) or 2)
        return self.recorder

    def toggle_monitor(self, on: bool):
        if self.recorder and self.recorder.recording:
            return
        if on:
            rec = self._recorder()
            if not rec:
                self.btn_levels.setChecked(False)
                return
            try:
                rec.monitor()
            except cap.CaptureError as exc:
                QMessageBox.warning(self, "Levels", str(exc)); self.btn_levels.setChecked(False)
                return
            self.meter.reset(); self.timer.start(50)
            self.rec_status.setText("Checking levels: nothing is being recorded.")
        else:
            self._close_recorder()
            self.rec_status.setText(" ")

    def record(self):
        letter = self.side_letter.currentData()
        if any(s.letter == letter for s in self.session.sides):
            if QMessageBox.question(self, "Record", f"Side {letter} is already recorded. "
                                    "Record it again?") != QMessageBox.StandardButton.Yes:
                return
        rec = self._recorder()
        if not rec:
            return
        if not self.session_dir:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H.%M")
            self.session_dir = os.path.join(default_recordings_dir(self.cfg), stamp)
        path = os.path.join(self.session_dir, f"Side {letter}.wav")
        try:
            rec.record(path)
        except (cap.CaptureError, OSError) as exc:
            QMessageBox.warning(self, "Record", str(exc))
            return
        self.session.source = self.input.currentText().replace("USB · ", "")
        self.session.rate = rec.rate
        self.meter.reset(); self.timer.start(50)
        self.btn_levels.blockSignals(True); self.btn_levels.setChecked(False); self.btn_levels.blockSignals(False)
        self._set_recording(True)
        self.rec_status.setText(f"Recording side {letter}. Lower the needle; press Stop after the "
                                "run-out groove.")
        self.say(f"Recording side {letter} to {path}")

    def pause(self, on: bool):
        if not self.recorder:
            return
        (self.recorder.pause if on else self.recorder.resume)()
        self.rec_status.setText("Paused: nothing is written until you resume." if on else "Recording…")

    def stop(self):
        rec = self.recorder
        if not rec:
            return
        lv = rec.read_levels()
        path = rec.stop()
        self.recorder = None
        self.timer.stop()
        self._set_recording(False)
        if rec.error:
            self.say(f"Input error: {rec.error}")
        if not path or lv.seconds < 1:
            self.rec_status.setText("Nothing was recorded.")
            return
        lost = lv.lost
        self.rec_status.setText(f"Side {os.path.splitext(os.path.basename(path))[0][-1]} recorded "
                                f"({hms(lv.seconds)}). Checking it…")
        if lost > 0.5:
            self.say(f"Warning: about {lost:.1f} s of audio never arrived from the input "
                     "(the computer was too busy). Record this side again.")
        self.add_side(path, self.side_letter.currentData(), lost)
        nxt = self.side_letter.currentIndex() + 1
        if nxt < self.side_letter.count():
            self.side_letter.setCurrentIndex(nxt)

    def _set_recording(self, on: bool):
        self.btn_rec.setEnabled(not on)
        self.btn_pause.setEnabled(on); self.btn_stop.setEnabled(on)
        if not on:
            self.btn_pause.blockSignals(True); self.btn_pause.setChecked(False); self.btn_pause.blockSignals(False)
        for w in (self.input, self.rate, self.kind, self.side_letter, self.btn_levels, self.b_save):
            w.setEnabled(not on)

    def _close_recorder(self):
        self.timer.stop()
        if self.recorder:
            self.recorder.close()
            self.recorder = None
        self.meter.reset()

    def tick(self):
        rec = self.recorder
        if not rec:
            return
        lv = rec.read_levels()
        self.meter.update_levels(lv.peak, lv.clipped > 0)
        if rec.recording:
            self.clock.setText(hms(lv.seconds))
            if lv.clipped:
                self.rec_status.setText(f"Recording… {lv.clipped} clipped samples so far: the "
                                        "input gain is too high.")
        if rec.error:
            self.rec_status.setText(f"Input error: {rec.error}")

    # ---------------------------------------------------------------- sides
    def add_side(self, path: str, letter: str, lost: float = 0.0):
        self.busy = True

        def done(rep):
            self.busy = False
            self.session.sides = [s for s in self.session.sides if s.letter != letter]
            side = Side(letter, path, rep)
            if lost > 0.5:
                rep.dropouts.insert(0, (0.0, lost * 1000))
            want = self._release_count(letter)
            side.tracks = an.detect_tracks(rep, want)
            self.session.sides.append(side)
            self.session.sides.sort(key=lambda s: s.letter)
            self.refresh_sides(select=letter)
            found = f"{len(side.tracks)} tracks" + (" (as on the release)" if want else "")
            self.rec_status.setText(f"Side {letter}: {hms(rep.seconds)}, {found}." +
                                    ("" if rep.ok else " Problems found: see below."))
            self.say(f"Side {letter}: {hms(rep.seconds)}, peak {max(rep.peak_db):.1f} dBFS, "
                     f"{rep.clipped} clipped, {len(rep.dropouts)} dropouts, {found}")
            for p in rep.problems:
                self.say("  ! " + p)

        def failed(msg):
            self.busy = False
            QMessageBox.warning(self, "Side", f"Couldn't read {path}:\n{msg}")
        start_worker(self.owner, Worker(an.analyze, path), done, failed)

    def import_side(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import a recorded side", default_recordings_dir(self.cfg),
                                              "Audio (*.wav *.flac)")
        if not path:
            return
        letter = next((c for c in LETTERS if all(s.letter != c for s in self.session.sides)), "A")
        if path.lower().endswith(".flac"):
            if not shutil.which("flac"):
                QMessageBox.warning(self, "Import", "Install flac to import FLAC files.")
                return
            if not self.session_dir:
                self.session_dir = os.path.join(default_recordings_dir(self.cfg),
                                                datetime.datetime.now().strftime("%Y-%m-%d %H.%M"))
            os.makedirs(self.session_dir, exist_ok=True)
            wav = os.path.join(self.session_dir, f"Side {letter}.wav")
            p = subprocess.run(["flac", "-d", "-f", "--silent", "-o", wav, path], capture_output=True, text=True)
            if p.returncode:
                QMessageBox.warning(self, "Import", p.stderr.strip() or "flac couldn't decode it")
                return
            path = wav
        self.say(f"Imported {path} as side {letter}")
        self.add_side(path, letter)

    def current_side(self) -> Side | None:
        it = self.sides.currentItem()
        if not it:
            return None
        letter = it.data(0, Qt.ItemDataRole.UserRole)
        return next((s for s in self.session.sides if s.letter == letter), None)

    def remove_side(self):
        s = self.current_side()
        if s and QMessageBox.question(self, "Remove", f"Remove side {s.letter} from this record? "
                                      "(The recording file stays on disk.)") == QMessageBox.StandardButton.Yes:
            self.session.sides.remove(s)
            self.refresh_sides()

    def refresh_sides(self, select: str | None = None):
        cur = select or (self.current_side().letter if self.current_side() else None)
        self.sides.blockSignals(True)
        self.sides.clear()
        for s in self.session.sides:
            r = s.report
            it = QTreeWidgetItem([f"Side {s.letter}", hms(r.seconds), f"{max(r.peak_db):.1f} dB",
                                  str(r.clipped), str(len(r.dropouts)), str(len(s.tracks))])
            it.setData(0, Qt.ItemDataRole.UserRole, s.letter)
            if not r.ok:
                for c in (3, 4):
                    it.setForeground(c, QColor(220, 50, 47))
            self.sides.addTopLevelItem(it)
            if s.letter == cur:
                self.sides.setCurrentItem(it)
        if not self.sides.currentItem() and self.sides.topLevelItemCount():
            self.sides.setCurrentItem(self.sides.topLevelItem(0))
        self.sides.blockSignals(False)
        for c in range(6):
            self.sides.resizeColumnToContents(c)
        self.show_side()
        self.fill_tracks()

    def show_side(self):
        s = self.current_side()
        self.wave.set_side(s)
        self.problems.setText("\n".join("⚠ " + p for p in s.report.problems) if s and s.report else "")
        if s:
            self.count.setValue(self._release_count(s.letter) or max(len(s.tracks), 1))

    def detect(self, count):
        s = self.current_side()
        if not s:
            return
        s.tracks = an.detect_tracks(s.report, count)
        s.meta = []
        self.wave.update()
        self.refresh_sides()

    def on_splits_changed(self):
        self.refresh_sides()

    def play_side(self, at: float = 0.0):
        s = self.current_side()
        if not s:
            return
        mpv = shutil.which("mpv")
        if mpv:
            subprocess.Popen([mpv, "--force-window=immediate", f"--start={at:.1f}", s.path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(s.path))
            if at:
                self.say(f"Your player starts at the beginning: skip to {hms(at)}.")

    # ---------------------------------------------------------------- tracks
    def fill_tracks(self):
        self.tracks.blockSignals(True)
        self.tracks.clear()
        metas = self.session.track_meta()
        for n, ((side, i, a, b), tm) in enumerate(zip(self.session.track_list(), metas), 1):
            it = QTreeWidgetItem([str(n), tm.position, f"{side.letter} {hms(a)}", hms(b - a),
                                  tm.title, tm.artist])
            it.setData(0, Qt.ItemDataRole.UserRole, (side.letter, i))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
            self.tracks.addTopLevelItem(it)
        self.tracks.blockSignals(False)
        for c in range(4):
            self.tracks.resizeColumnToContents(c)

    def on_track_edited(self, item, col):
        if col not in (1, 4, 5):
            return
        letter, i = item.data(0, Qt.ItemDataRole.UserRole)
        side = next(s for s in self.session.sides if s.letter == letter)
        metas = self.session.track_meta()
        k = [j for j, (s, ii, _a, _b) in enumerate(self.session.track_list()) if s is side and ii == i][0]
        while len(side.meta) <= i:
            side.meta.append(TrackMeta())
        base = metas[k]
        pos = item.text(1).strip()
        side.meta[i] = TrackMeta(item.text(4).strip() or base.title, item.text(5).strip(),
                                 position=pos if pos != base.position else "")

    def _release_count(self, letter: str) -> int | None:
        from .vinyl.meta import sides
        per = sides(self.session.album) if self.session.album.tracks else {}
        return len(per[letter]) if per.get(letter) else None

    # ---------------------------------------------------------------- album
    def read_album(self) -> AlbumMeta:
        a = self.session.album
        a.album_artist = self.f_artist.text().strip()
        a.album = self.f_album.text().strip()
        a.date, a.genre = self.f_year.text().strip(), self.f_genre.text().strip()
        a.label, a.catalog = self.f_label.text().strip(), self.f_cat.text().strip()
        return a

    def search(self):
        from .vinyl.meta import search, sides
        d = QDialog(self); d.setWindowTitle("Find this record"); d.setMinimumWidth(460)
        form = QFormLayout(d)
        artist, album = QLineEdit(self.f_artist.text()), QLineEdit(self.f_album.text())
        album.setPlaceholderText("Album title, or a Discogs release link")
        form.addRow("Artist", artist); form.addRow("Album", album)
        kind = KINDS.get(self.session.kind, "record").lower()
        note = QLabel(f"Searches MusicBrainz{' and Discogs' if self.cfg.discogs_token else ''} for "
                      f"{kind} releases. A Discogs link (discogs.com/release/…) picks the exact "
                      "pressing." + ("" if self.cfg.discogs_token else
                                     " Add a Discogs token in Options → Settings to search Discogs by name."))
        note.setWordWrap(True); note.setStyleSheet("color: gray;"); form.addRow(note)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject); form.addRow(bb)
        if not d.exec() or not (artist.text().strip() or album.text().strip()):
            return
        self.say(f"Searching for {artist.text().strip()} – {album.text().strip()}…")

        def done(result):
            found, errors = result
            for e in errors:
                self.say(e)
            if not found:
                self.say("Nothing found. Check the spelling, or paste the release's Discogs link.")
                return
            self.cands = found
            self.release.blockSignals(True)
            self.release.clear()
            for c in found:
                per = {k: len(v) for k, v in sides(c).items()}
                layout = " ".join(f"{k}:{v}" for k, v in per.items())
                self.release.addItem(f"{c.source}: {c.album_artist} – {c.album}"
                                     + (f" ({c.date[:4]})" if c.date else "")
                                     + (f" [{c.catalog}]" if c.catalog else "") + f"  {layout}")
            self.release.addItem("Manual entry")
            self.release.blockSignals(False)
            self.release.setCurrentIndex(0)
            self.on_release(0)
            self.say(f"{len(found)} release(s) found.")
        start_worker(self.owner, Worker(search, artist.text().strip(), album.text().strip(),
                                        self.session.kind, self.cfg.discogs_token), done,
                     lambda m: self.say(f"Search failed: {m}"))

    def on_release(self, idx: int):
        if idx < 0 or idx >= len(self.cands):
            return
        a = self.cands[idx]
        cover = self.session.album.cover if self.session.album.cover and not a.cover else a.cover
        self.session.album = a
        if cover and not a.cover:
            a.cover = cover
        self.f_artist.setText(a.album_artist); self.f_album.setText(a.album)
        self.f_year.setText(a.date[:4] if a.date else ""); self.f_genre.setText(a.genre)
        self.f_label.setText(a.label); self.f_cat.setText(a.catalog)
        for s in self.session.sides:
            s.meta = []
            want = self._release_count(s.letter)
            if want and len(s.tracks) != want and s.report:
                s.tracks = an.detect_tracks(s.report, want)
                self.say(f"Side {s.letter}: split into {want} tracks to match the release.")
        self.refresh_sides()
        self.show_cover()
        if not a.cover:
            self.find_cover()

    def show_cover(self):
        from PyQt6.QtGui import QPixmap
        a = self.session.album
        if a.cover:
            pm = QPixmap(); pm.loadFromData(a.cover)
            self.cover.setPixmap(pm.scaled(self.cover.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation))
        else:
            self.cover.clear()
            self.cover.setText("No cover")

    def find_cover(self):
        from .metadata import fetch_cover_anywhere
        a = self.read_album()
        if not a.album:
            return
        a.cover = None

        def done(src):
            if a is self.session.album:
                self.show_cover()
                self.say(f"Cover: {src}" if src else "No cover found: use Cover → Search Google "
                         "Images, then paste or drag a picture onto the cover box.")
        start_worker(self.owner, Worker(fetch_cover_anywhere, a, self.cfg.cover_size,
                                        self.cfg.discogs_token), done, lambda m: None)

    def search_cover(self):
        import urllib.parse
        q = " ".join(x for x in (self.f_artist.text(), self.f_album.text(), "vinyl cover") if x.strip())
        QDesktopServices.openUrl(QUrl("https://www.google.com/search?" +
                                      urllib.parse.urlencode({"tbm": "isch", "q": q})))
        self.say("Right-click a cover → Copy image, then Cover → Paste copied image (or drag it here).")

    def paste_cover(self):
        from PyQt6.QtCore import QBuffer, QIODevice
        from PyQt6.QtWidgets import QApplication
        cb = QApplication.clipboard()
        img, md = cb.image(), cb.mimeData()
        if not img.isNull():
            buf = QBuffer(); buf.open(QIODevice.OpenModeFlag.WriteOnly); img.save(buf, "JPG", 92)
            self.set_cover(bytes(buf.data()))
        elif md is not None and (md.hasUrls() or md.hasText()):
            self.set_cover(md.urls()[0].toString() if md.hasUrls() else md.text().strip())

    def load_cover(self):
        path, _ = QFileDialog.getOpenFileName(self, "Cover image", "", "Images (*.jpg *.jpeg *.png)")
        if path:
            self.set_cover(path)

    def set_cover(self, data):
        from PyQt6.QtGui import QPixmap
        if isinstance(data, str):
            url = QUrl(data).toLocalFile() if data.startswith("file://") else data
            if os.path.isfile(url):
                with open(url, "rb") as fh:
                    self.set_cover(fh.read())
            elif url.startswith(("http://", "https://")):
                from .metadata import _img
                start_worker(self.owner, Worker(_img, url),
                             lambda hit: self.set_cover(hit[0]) if hit else self.say("Couldn't download that image."),
                             lambda m: None)
            return
        pm = QPixmap(); pm.loadFromData(data)
        if pm.isNull():
            self.say("That isn't an image Verity can use.")
            return
        self.session.album.cover = data
        self.session.album.cover_mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
        self.show_cover()

    # ---------------------------------------------------------------- saving
    def save(self):
        from .vinyl.export import export
        if not self.session.sides:
            QMessageBox.information(self, "Save", "Record or import a side first.")
            return
        a = self.read_album()
        if not a.album or not a.album_artist:
            QMessageBox.information(self, "Save", "Fill in the artist and album (or use Search…) first.")
            return
        bad = [s.letter for s in self.session.sides if s.report and not s.report.ok]
        if bad and QMessageBox.question(
                self, "Save", f"Side {', '.join(bad)} has clipping or dropouts (see the log). "
                "Save anyway?") != QMessageBox.StandardButton.Yes:
            return
        self.cfg.vinyl_format = self.fmt.currentData()
        self.cfg.vinyl_declick = self.declick.isChecked()
        self.session.declick = self.declick.isChecked()
        self.cfg.save()
        self.progress.setVisible(True); self.progress.setValue(0)
        self.b_save.setEnabled(False)
        total = len(self.session.track_list())
        self.progress.setMaximum(total)

        def progress(i, n, title):
            QTimer.singleShot(0, lambda: (self.progress.setValue(i),
                                          self.progress.setFormat(f"{i}/{n} {title}")))

        def done(res):
            self.b_save.setEnabled(True); self.progress.setVisible(False)
            self.last_folder = res.folder
            self.b_open.setEnabled(bool(res.folder))
            for t in res.tracks:
                state = {True: "verified", False: "NOT VERIFIED", None: ""}[t.verified]
                self.say(f"{t.number:2d}. {t.position:<4} {t.title}  {state}" + (f"  ! {t.message}" if t.message else ""))
            self.say(("All tracks saved and verified" if res.ok else "Saved, with problems (see above)")
                     + f": {res.folder}")
            if res.log_path:
                self.say(f"Log: {res.log_path}")

        def failed(msg):
            self.b_save.setEnabled(True); self.progress.setVisible(False)
            QMessageBox.warning(self, "Save", msg)
        start_worker(self.owner, Worker(export, self.session, self.cfg, progress), done, failed)

    def new_record(self):
        if self.recorder and self.recorder.recording:
            return
        self._close_recorder()
        self.session = Session(self.kind.currentData(), rate=self.rate.currentData(),
                               album=AlbumMeta(source="manual"))
        self.session_dir = ""
        self.cands = []
        self.release.blockSignals(True); self.release.clear(); self.release.addItem("Manual entry")
        self.release.blockSignals(False)
        for f in (self.f_artist, self.f_album, self.f_year, self.f_genre, self.f_label, self.f_cat):
            f.clear()
        self.cover.clear(); self.cover.setText("No cover")
        self.side_letter.setCurrentIndex(0)
        self.clock.setText("0:00")
        self.refresh_sides()
        self.log.clear()

    def shutdown(self):
        if self.recorder:
            if self.recorder.recording:
                self.recorder.stop()
            self.recorder.close()

