"""The "Video disc" tab: DVD, Blu-ray and UHD Blu-ray."""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFileDialog, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QMenu, QProgressBar, QPushButton, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .config import Config
from .gui import STATUS_COLORS, Worker, start_worker

# The disc contents are a tree, as in MakeMKV: one row per title, with its video, audio
# and subtitle tracks underneath.  Ticking decides what is ripped and kept.
(C_TITLE, C_PLAY, C_LEN, C_SIZE, C_SRC, C_AS, C_SEASON, C_EP, C_NAME, C_FILE, C_STATUS,
 C_SHA) = range(12)
C_RIP = C_TITLE
HEADERS = ["Title", "", "Length", "Size", "Source", "Rip as", "Season", "Ep.", "Name",
           "File name", "Status", "SHA-256"]
EDITABLE = (C_SEASON, C_EP, C_NAME)
TRACK_ICONS = {"video": "🎞", "audio": "🔊", "subtitles": "💬"}
ROLE_STREAM = Qt.ItemDataRole.UserRole + 1
AS_KINDS = ["main", "episode", "extra", "skip"]
AS_LABELS = ["Main feature", "Episode", "Extra", "Skip"]
BACKENDS = ["auto", "makemkv", "ffmpeg"]


class ArtLabel(QLabel):
    """The box art preview: drop an image file, a picture dragged from a browser, or a
    link onto it."""
    dropped = pyqtSignal(object)

    def __init__(self, text=""):
        super().__init__(text)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def dragEnterEvent(self, e):
        md = e.mimeData()
        if md.hasImage() or md.hasUrls() or md.hasText():
            e.acceptProposedAction()

    def dropEvent(self, e):
        from PyQt6.QtCore import QBuffer, QIODevice
        md = e.mimeData()
        if md.hasImage():
            img = md.imageData()
            buf = QBuffer(); buf.open(QIODevice.OpenModeFlag.WriteOnly)
            img.save(buf, "JPG", 92)
            self.dropped.emit(bytes(buf.data()))
        elif md.hasUrls():
            self.dropped.emit(md.urls()[0].toString())
        elif md.hasText():
            self.dropped.emit(md.text().strip())
        e.acceptProposedAction()


class VideoTab(QWidget):
    def __init__(self, cfg: Config, owner):
        super().__init__()
        self.cfg, self.owner = cfg, owner          # owner holds _threads for workers
        self.drives = []
        self.disc = None
        self.backend = None
        self.titles = []
        self.candidates = []
        self.ident = None
        self.scan_log: list[str] = []
        self.ripper = None
        self.last_result = None
        self.drops: dict[int, set[int]] = {}     # unticked streams, by title
        self.auto = False                        # this disc was read automatically
        self.showing_result = False
        self._build()
        self.refresh_drives()
        self.show_capabilities()

    # ------------------------------------------------------------------ layout
    def _build(self):
        root = QVBoxLayout(self)
        row = QHBoxLayout()
        self.drive_combo = QComboBox(); self.drive_combo.setMinimumWidth(300)
        self.btn_read = QPushButton(QIcon.fromTheme("view-refresh"), "Read disc")
        self.btn_read.clicked.connect(self.read_disc)
        self.btn_folder = QPushButton(QIcon.fromTheme("folder-open"), "Open backup…")
        self.btn_folder.setToolTip("A folder containing VIDEO_TS or BDMV")
        self.btn_folder.clicked.connect(self.open_folder_backup)
        self.btn_eject = QPushButton(QIcon.fromTheme("media-eject"), "Eject")
        self.btn_eject.clicked.connect(self.eject)
        self.backend_combo = QComboBox()
        self.backend_combo.addItems(["Backend: automatic", "Backend: MakeMKV", "Backend: FFmpeg"])
        self.backend_combo.setCurrentIndex(BACKENDS.index(self.cfg.video_backend)
                                           if self.cfg.video_backend in BACKENDS else 0)
        self.backend_combo.currentIndexChanged.connect(
            lambda i: setattr(self.cfg, "video_backend", BACKENDS[i]))
        for w in (QLabel("Drive"), self.drive_combo, self.btn_read, self.btn_folder,
                  self.btn_eject, self.backend_combo):
            row.addWidget(w)
        row.addStretch()
        root.addLayout(row)
        self.caps_label = QLabel(); self.caps_label.setStyleSheet("color: gray;")
        self.caps_label.setWordWrap(True)
        root.addWidget(self.caps_label)

        box = QGroupBox("Disc")
        outer = QHBoxLayout(box)
        g = QGridLayout()
        outer.addLayout(g, 1)
        art_col = QVBoxLayout()
        self.art_label = ArtLabel("No box art"); self.art_label.setFixedSize(96, 128)
        self.art_label.dropped.connect(self.set_art_data)
        self.art_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.art_label.setStyleSheet("border: 1px solid palette(mid); color: gray;")
        self.art_label.setWordWrap(True)
        b_art = QPushButton("Load image…"); b_art.clicked.connect(self.load_art)
        b_art.setToolTip("Use your own scan or picture as the box art")
        b_find = QToolButton(); b_find.setText("Find art"); b_find.setToolTip(
            "Look for box art again, search for it online, or paste an image you copied")
        b_find.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        fm = QMenu(b_find)
        fm.addAction("Look again (TheDiscDB, TMDB, Wikipedia)", self.find_art_again)
        fm.addAction("Search Google Images in your browser…", self.search_art_online)
        fm.addAction("Paste copied image", self.paste_art)
        b_find.setMenu(fm)
        b_find.setSizePolicy(b_art.sizePolicy())
        from PyQt6.QtGui import QKeySequence, QShortcut
        QShortcut(QKeySequence.StandardKey.Paste, self.art_label, activated=self.paste_art)
        art_col.addWidget(self.art_label); art_col.addWidget(b_art); art_col.addWidget(b_find)
        art_col.addStretch()
        outer.addLayout(art_col)
        self.disc_label = QLabel("No disc read yet."); self.disc_label.setWordWrap(True)
        self.disc_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        g.addWidget(self.disc_label, 0, 0, 1, 8)
        self.match_combo = QComboBox()
        self.match_combo.currentIndexChanged.connect(self.on_match_changed)
        g.addWidget(QLabel("Match"), 1, 0); g.addWidget(self.match_combo, 1, 1, 1, 7)
        self.f_title = QLineEdit(); self.f_year = QSpinBox(); self.f_year.setRange(0, 2100)
        self.f_year.setSpecialValueText("—")
        self.f_type = QComboBox(); self.f_type.addItems(["Movie", "Series"])
        self.f_season = QSpinBox(); self.f_season.setRange(0, 99); self.f_season.setValue(1)
        self.f_first = QSpinBox(); self.f_first.setRange(1, 999)
        self.f_first.setToolTip("Episode number of the first episode on this disc")
        self.btn_search = QPushButton(QIcon.fromTheme("edit-find"), "Search TMDB")
        self.btn_search.clicked.connect(self.search_tmdb)
        self.btn_replan = QPushButton("Re-number")
        self.btn_replan.setToolTip("Guess main feature / episodes again with these settings")
        self.btn_replan.clicked.connect(self.replan)
        g.addWidget(QLabel("Title"), 2, 0); g.addWidget(self.f_title, 2, 1, 1, 3)
        g.addWidget(QLabel("Year"), 2, 4); g.addWidget(self.f_year, 2, 5)
        g.addWidget(self.btn_search, 2, 6)
        g.addWidget(QLabel("Type"), 3, 0); g.addWidget(self.f_type, 3, 1)
        g.addWidget(QLabel("Season"), 3, 2); g.addWidget(self.f_season, 3, 3)
        g.addWidget(QLabel("First episode"), 3, 4); g.addWidget(self.f_first, 3, 5)
        g.addWidget(self.btn_replan, 3, 6)
        self.f_title.textChanged.connect(self.refresh_file_names)
        self.f_year.valueChanged.connect(self.refresh_file_names)
        self.f_type.currentIndexChanged.connect(self.refresh_file_names)
        self.btn_tdb = QPushButton("Add to TheDiscDB…")
        self.btn_tdb.setToolTip("Write the files TheDiscDB's contribution form needs, so this "
                                "disc is recognised next time (for you and everyone else)")
        self.btn_tdb.clicked.connect(self.contribute)
        g.addWidget(self.btn_tdb, 3, 7)
        g.setColumnStretch(1, 1)
        root.addWidget(box)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(HEADERS))
        self.tree.setHeaderLabels(HEADERS)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setUniformRowHeights(False)
        self.tree.itemDoubleClicked.connect(self.on_tree_double_click)
        self.tree.itemClicked.connect(self.on_tree_click)
        from PyQt6.QtGui import QKeySequence, QShortcut
        QShortcut(QKeySequence("F2"), self.tree, activated=self.rename_current)
        self.tree.headerItem().setToolTip(C_NAME, "Click a selected row's name, double-click "
                                                  "it or press F2 to edit it; right-click → "
                                                  "Rename… for everything at once")
        self.tree.headerItem().setToolTip(C_FILE, "The file this title will be saved as")
        self.tree.itemChanged.connect(self.on_tree_item_changed)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.on_tree_menu)
        hh = self.tree.header()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(C_NAME, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(C_FILE, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(C_FILE, 260)
        hh.setSectionResizeMode(C_TITLE, QHeaderView.ResizeMode.Interactive)
        hh.setStretchLastSection(False)
        self.tree.setColumnWidth(C_TITLE, 140)
        self.preview = None
        self.log = QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(2000)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.tree); split.addWidget(self.log)
        split.setStretchFactor(0, 3); split.setStretchFactor(1, 1)
        root.addWidget(split, 1)

        row = QHBoxLayout()
        self.out_edit = QLineEdit(self.cfg.video_output_dir)
        b = QPushButton(QIcon.fromTheme("folder"), "Browse…")
        b.setToolTip("Choose where ripped movies and shows are saved")
        b.clicked.connect(self.choose_output)
        self.chk_deep = QCheckBox("Decode check")
        self.chk_deep.setToolTip("Decode every file with FFmpeg afterwards to look for stream "
                                 "errors. Thorough but slow (UHD especially).")
        self.chk_deep.setChecked(self.cfg.video_deep_check)
        self.chk_nfo = QCheckBox(".nfo files"); self.chk_nfo.setChecked(self.cfg.video_write_nfo)
        self.btn_key = QPushButton("TMDB key…"); self.btn_key.clicked.connect(self.set_tmdb_key)
        self.btn_open = QPushButton(QIcon.fromTheme("folder-open"), "Open folder")
        self.btn_open.setEnabled(False); self.btn_open.clicked.connect(self.open_result)
        self.btn_rip = QPushButton(QIcon.fromTheme("media-record"), "Rip")
        self.btn_rip.clicked.connect(self.rip_or_cancel)
        self.btn_langs = QPushButton("Languages…")
        self.btn_langs.setToolTip("Which audio and subtitle languages to keep, for every title")
        self.btn_langs.clicked.connect(self.edit_languages)
        self.btn_audio = QPushButton(QIcon.fromTheme("audio-x-generic"), "Rip audio…")
        self.btn_audio.setToolTip("Save a concert or music title's audio as FLAC tracks, "
                                  "one per chapter")
        self.btn_audio.clicked.connect(self.rip_audio)
        for w in (QLabel("Save to"), self.out_edit, b, self.chk_deep, self.chk_nfo, self.btn_langs,
                  self.btn_key,
                  self.btn_open, self.btn_audio, self.btn_rip):
            row.addWidget(w)
        root.addLayout(row)
        self.progress = QProgressBar(); self.progress.setRange(0, 100)
        root.addWidget(self.progress)

    # ------------------------------------------------------------------ helpers
    def say(self, text):
        self.log.appendPlainText(text)

    def fail(self, title):
        def handler(msg):
            self.set_busy(False)
            self.say(f"{title} failed: {msg}")
            QMessageBox.warning(self, title, msg)
        return handler

    def set_busy(self, busy, ripping=False):
        for w in (self.btn_read, self.btn_folder, self.btn_eject, self.drive_combo,
                  self.backend_combo, self.match_combo, self.btn_search, self.btn_replan,
                  self.btn_audio):
            w.setEnabled(not busy)
        self.btn_rip.setEnabled(not busy or ripping)
        self.btn_rip.setText("Cancel" if ripping else "Rip")
        self.progress.setRange(0, 0 if busy and not ripping else 100)

    def show_capabilities(self):
        from .video.ffmpeg import capabilities
        from .video.makemkv import license_status, makemkv_binary
        c = capabilities()
        yes = lambda b: "✔" if b else "✘"         # noqa: E731
        mk = makemkv_binary()
        parts = [f"MakeMKV {yes(mk)}", f"libdvdcss {yes(c['libdvdcss'])}",
                 f"libaacs {yes(c['libaacs'])}" + ("" if c["keydb"] or not c["libaacs"] else " (no KEYDB.cfg)"),
                 f"FFmpeg DVD {yes(c['dvdvideo'])}", f"FFmpeg Blu-ray {yes(c['bluray'])}",
                 f"mkvpropedit {yes(c['mkvpropedit'])}"]
        text = "  ·  ".join(parts)
        if mk and license_status():
            text += "\n" + license_status()
        if not mk:
            text += ("\nWithout MakeMKV: DVDs rip through FFmpeg + libdvdcss, Blu-rays through "
                     "libaacs where keys allow, UHD not at all.")
        self.caps_label.setText(text)

    def refresh_drives(self):
        from .toc import list_drives
        self.drives = list_drives()
        self.drive_combo.clear()
        for d in self.drives:
            self.drive_combo.addItem(d.label)
        idx = next((i for i, d in enumerate(self.drives) if d.device == self.cfg.device), 0)
        if self.drives:
            self.drive_combo.setCurrentIndex(idx)

    def current_drive(self):
        i = self.drive_combo.currentIndex()
        return self.drives[i] if 0 <= i < len(self.drives) else None

    # ------------------------------------------------------------------ reading
    def read_disc(self, auto: bool = False):
        d = self.current_drive()
        if not d:
            QMessageBox.information(self, "Read disc", "No optical drive found.")
            return
        self.clear()
        self.auto = auto
        self._scan(d.device, "")

    def open_folder_backup(self):
        path = QFileDialog.getExistingDirectory(self, "Folder with VIDEO_TS or BDMV")
        if path:
            self._scan("", path)

    def _scan(self, device, path):
        from .video.disc import open_disc
        from .video.ripper import pick_backend
        from .video.workflow import identify_disc
        cfg = self.cfg

        def work():
            disc = open_disc(device, path)
            backend = pick_backend(cfg, disc.kind, require=False)
            info = backend.scan(disc)
            cands, errs = identify_disc(cfg, disc, info.titles)
            self.scan_log = getattr(info, "log", [])
            return disc, backend, info.titles, cands, errs

        self.set_busy(True)
        self.say(f"Reading {device or path}… (MakeMKV can take a minute to scan a Blu-ray)")
        start_worker(self.owner, Worker(work), self.on_scanned, self.fail("Read disc"))

    def on_scanned(self, result):
        self.set_busy(False)
        self.disc, self.backend, self.titles, self.candidates, errs = result
        for e in errs:
            self.say("warning: " + e)
        d = self.disc
        self.disc_label.setText(
            f"<b>{d.kind_name}</b> — {d.best_name or d.label} &nbsp; "
            f"<span style='color:gray'>label {d.label} · TheDiscDB hash {d.content_hash or '—'} · "
            f"{len(self.titles)} titles via {self.backend.name}</span>")
        self.say(f"{d.kind_name} '{d.label}': {len(self.titles)} titles.")
        if getattr(self.backend, "blocked", ""):
            self.say("Titles can be listed and named, but not ripped: " + self.backend.blocked)
        self.match_combo.blockSignals(True)
        self.match_combo.clear()
        for c in self.candidates:
            self.match_combo.addItem(c.summary() if c.source != "manual" else "Manual / guessed")
        self.match_combo.blockSignals(False)
        from .video.ripper import default_drops
        self.drops = default_drops(self.cfg, self.titles)
        self.on_match_changed(0)
        if self.auto:
            self.maybe_auto_rip()

    def on_match_changed(self, i):
        if not (0 <= i < len(self.candidates)):
            return
        self.ident = self.candidates[i]
        if self.ident.source == "TMDB" and self.ident.is_series:
            from .video.workflow import next_episode, replan
            errs = []
            self.f_first.setValue(next_episode(self.cfg, self.ident))   # carry on from the library
            replan(self.cfg, self.ident, self.titles, self.f_first.value(), errs)
            for e in errs:
                self.say(e)
        self.f_title.setText(self.ident.title)
        self.f_year.setValue(self.ident.year or 0)
        self.show_art()
        if not self.ident.cover and self.cfg.video_box_art and self.ident.title:
            self.fetch_art(self.ident)
        self.f_type.setCurrentIndex(1 if self.ident.is_series else 0)
        self.f_season.setValue(self.ident.season or 1)
        self.fill_table()

    # ------------------------------------------------------------------ box art
    def fetch_art(self, ident):
        from .video.workflow import fetch_art

        def done(found):
            if found is self.ident:
                self.show_art()
                if found.cover:
                    self.say(f"Box art: {found.cover_source}")
        start_worker(self.owner, Worker(fetch_art, self.cfg, ident), done, lambda m: None)

    def show_art(self):
        from PyQt6.QtGui import QPixmap
        i = self.ident
        if i and i.cover:
            pm = QPixmap(); pm.loadFromData(i.cover)
            if not pm.isNull():
                self.art_label.setPixmap(pm.scaled(94, 126, Qt.AspectRatioMode.KeepAspectRatio,
                                                   Qt.TransformationMode.SmoothTransformation))
                self.art_label.setToolTip(i.cover_source)
                return
        self.art_label.setPixmap(QPixmap())
        self.art_label.setText("No box art")
        self.art_label.setToolTip("")

    def find_art_again(self):
        if not self.ident:
            return
        self.read_fields()
        self.ident.cover = None
        self.say("Looking for box art…")

        def done(found):
            if found is self.ident:
                self.show_art()
                self.say(f"Box art: {found.cover_source}" if found.cover else
                         "No box art found. Try Find art → Search Google Images, then copy an "
                         "image and choose Paste copied image (or drag it onto the box).")
        from .video.workflow import fetch_art
        start_worker(self.owner, Worker(fetch_art, self.cfg, self.ident), done, lambda m: None)

    def search_art_online(self):
        from .video.artwork import image_search_url
        if not self.ident:
            return
        self.read_fields()
        QDesktopServices.openUrl(QUrl(image_search_url(self.ident)))
        self.say("Opened an image search. Right-click a cover → Copy image, then come back and "
                 "choose Find art → Paste copied image (or drag the picture onto the box art).")

    def paste_art(self):
        from PyQt6.QtCore import QBuffer, QIODevice
        from PyQt6.QtWidgets import QApplication
        if not self.ident:
            return
        md = QApplication.clipboard().mimeData()
        img = QApplication.clipboard().image()
        if not img.isNull():
            buf = QBuffer(); buf.open(QIODevice.OpenModeFlag.WriteOnly)
            img.save(buf, "JPG", 92)
            self.set_art_data(bytes(buf.data()), "image/jpeg", "pasted image")
        elif md is not None and (md.hasUrls() or md.hasText()):
            url = md.urls()[0].toString() if md.hasUrls() else md.text().strip()
            self.art_from_url(url)
        else:
            QMessageBox.information(self, "Box art", "There's no image on the clipboard. In the "
                                    "browser, right-click a picture and choose Copy image.")

    def art_from_url(self, url: str):
        from .video.artwork import _get_image
        if url.startswith("file://"):
            url = QUrl(url).toLocalFile()
        if os.path.isfile(url):
            with open(url, "rb") as fh:
                data = fh.read()
            self.set_art_data(data, "image/png" if url.lower().endswith(".png") else "image/jpeg",
                              f"your image ({os.path.basename(url)})")
            return
        if not url.startswith(("http://", "https://")):
            return

        def got(hit):
            if hit:
                self.set_art_data(hit[0], hit[1], "image from the web")
            else:
                self.say("Couldn't download that image; try Copy image instead of Copy link.")
        start_worker(self.owner, Worker(_get_image, url), got, lambda m: None)

    def set_art_data(self, data, mime="image/jpeg", source="your image"):
        if not self.ident:
            return
        if isinstance(data, str):            # a dropped URL or path
            self.art_from_url(data)
            return
        from PyQt6.QtGui import QPixmap
        pm = QPixmap(); pm.loadFromData(data)
        if pm.isNull():
            self.say("That isn't an image Verity can use.")
            return
        self.ident.cover, self.ident.cover_mime, self.ident.cover_source = data, mime, source
        self.show_art()
        self.say(f"Box art: {source}")

    def load_art(self):
        if not self.ident:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Box art image", os.path.expanduser("~"),
                                              "Images (*.jpg *.jpeg *.png)")
        if path:
            with open(path, "rb") as fh:
                self.ident.cover = fh.read()
            self.ident.cover_mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
            self.ident.cover_source = f"your image ({os.path.basename(path)})"
            self.show_art()

    def top(self, r):
        return self.tree.topLevelItem(r)

    def fill_table(self):
        from .mkvedit import lang_name
        from .video.identify import TitlePlan
        self.tree.blockSignals(True)
        self.tree.clear()
        for t in self.titles:
            plan = self.ident.plans.get(t.index) or TitlePlan()
            it = QTreeWidgetItem(self.tree)
            it.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled |
                        Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable)
            it.setCheckState(C_TITLE, Qt.CheckState.Unchecked if plan.kind == "skip"
                             else Qt.CheckState.Checked)
            it.setText(C_TITLE, f"Title {t.index}")
            it.setText(C_LEN, t.duration_str)
            it.setText(C_SIZE, t.size_str)
            it.setText(C_SRC, t.source_file)
            it.setToolTip(C_SRC, f"segments {t.segment_map}" if t.segment_map else "")
            it.setText(C_SEASON, str(plan.season or ""))
            ep = str(plan.episode or "")
            if plan.last_episode > plan.episode:
                ep += f"-{plan.last_episode}"
            it.setText(C_EP, ep)
            it.setText(C_NAME, plan.name)
            it.setToolTip(C_NAME, (f"from {plan.source}. " if plan.source else "")
                          + "Double-click to edit.")
            it.setData(C_TITLE, Qt.ItemDataRole.UserRole, t.index)
            drop = self.drops.get(t.index, set())
            if t.tracks:
                for st in t.tracks:
                    ch = QTreeWidgetItem(it)
                    label = f"{TRACK_ICONS.get(st.type, '')}  {st.type.capitalize()}"
                    if st.type == "subtitles":
                        label = f"{TRACK_ICONS['subtitles']}  Subtitles"
                    parts = [label]
                    if st.type != "video" or st.language not in ("", "und"):
                        parts.append(lang_name(st.language))
                    if st.describe():
                        parts.append(st.describe())
                    ch.setText(C_TITLE, " · ".join(parts))
                    ch.setFirstColumnSpanned(True)
                    ch.setData(C_TITLE, ROLE_STREAM, st.index)
                    if st.type == "video":
                        ch.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    else:
                        ch.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                        ch.setCheckState(C_TITLE, Qt.CheckState.Unchecked if st.index in drop
                                         else Qt.CheckState.Checked)
            else:
                ch = QTreeWidgetItem(it)
                ch.setFirstColumnSpanned(True)
                ch.setFlags(Qt.ItemFlag.ItemIsEnabled)
                ch.setText(C_TITLE, "Tracks are listed after ripping with the FFmpeg backend: "
                                    + self.after_rip_rule())
            combo = self._kind_combo(plan.kind)
            combo.currentIndexChanged.connect(lambda _i, item=it: self.update_file_name(item))
            self.tree.setItemWidget(it, C_AS, combo)
            play = QToolButton(); play.setText("▶"); play.setAutoRaise(True)
            play.setToolTip("Play this title from the disc")
            play.clicked.connect(lambda _c=False, title=t: self.play_title(title))
            self.tree.setItemWidget(it, C_PLAY, play)
        self.tree.blockSignals(False)
        for r in range(self.tree.topLevelItemCount()):
            self.update_file_name(self.top(r))
        self.tree.collapseAll()

    def _kind_combo(self, kind):
        combo = QComboBox(); combo.addItems(AS_LABELS)
        combo.setCurrentIndex(AS_KINDS.index(kind))
        return combo

    def on_tree_double_click(self, item, col):
        if item.parent() is None and col in EDITABLE and not self.ripper:
            self.tree.editItem(item, col)
        elif item.parent() is None and col == C_FILE and not self.ripper:
            self.rename_dialog(item)

    def on_tree_click(self, item, col):
        """A click on the name of the row that's already selected edits it, as in a file manager."""
        prev = getattr(self, "_last_clicked", None)
        self._last_clicked = (item, col)
        if prev == (item, col) and item.parent() is None and col in EDITABLE and not self.ripper:
            self.tree.editItem(item, col)

    def rename_current(self):
        item = self.tree.currentItem()
        if item is None or self.ripper:
            return
        if item.parent() is not None:
            item = item.parent()
        self.tree.setCurrentItem(item)
        self.tree.editItem(item, C_NAME)

    def _row_plan(self, item):
        """The plan the row's cells describe right now (without saving it)."""
        from .video.identify import TitlePlan
        tidx = item.data(C_TITLE, Qt.ItemDataRole.UserRole)
        old = (self.ident.plans.get(tidx) if self.ident else None) or TitlePlan()
        combo = self.tree.itemWidget(item, C_AS)
        kind = AS_KINDS[combo.currentIndex()] if combo else old.kind
        if item.checkState(C_TITLE) != Qt.CheckState.Checked:
            kind = "skip"
        first, _, last = item.text(C_EP).strip().partition("-")
        season = _int(item.text(C_SEASON)) or (self.ident.season if self.ident else 1)
        return tidx, TitlePlan(kind, item.text(C_NAME).strip(), season, _int(first),
                               _int(last) or _int(first), old.extra_folder, old.source)

    def update_file_name(self, item):
        from .video.naming import relative_path
        if not self.ident or item is None or item.parent() is not None:
            return
        tidx, plan = self._row_plan(item)
        if plan.kind == "skip":
            item.setText(C_FILE, "")
            item.setToolTip(C_FILE, "Not ripped")
            return
        ident = self.ident
        saved = (ident.title, ident.year, ident.is_series)
        try:
            ident.title = self.f_title.text().strip() or ident.title
            ident.year = self.f_year.value()
            ident.is_series = self.f_type.currentIndex() == 1
            rel = relative_path(ident, plan, tidx)
        finally:
            ident.title, ident.year, ident.is_series = saved
        item.setText(C_FILE, os.path.basename(rel))
        item.setToolTip(C_FILE, rel + "\nDouble-click to rename.")

    def rename_dialog(self, item):
        """Rip as / season / episode / name for one title, with the file name it gives."""
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        from .video.naming import relative_path
        if item.parent() is not None:
            item = item.parent()
        tidx, plan = self._row_plan(item)
        d = QDialog(self); d.setWindowTitle(f"Rename title {tidx}")
        d.setMinimumWidth(520)
        form = QFormLayout(d)
        kind = QComboBox(); kind.addItems(AS_LABELS[:3])
        kind.setCurrentIndex(AS_KINDS.index(plan.kind) if plan.kind != "skip" else 0)
        season = QSpinBox(); season.setRange(0, 99); season.setValue(plan.season or 1)
        ep = QLineEdit(item.text(C_EP)); ep.setPlaceholderText("e.g. 3, or 3-4 for a double episode")
        name = QLineEdit(plan.name)
        name.setPlaceholderText("Episode title or extra name")
        preview = QLabel(); preview.setStyleSheet("color: gray;"); preview.setWordWrap(True)
        done = next((t for t in (self.last_result.titles if self.showing_result and self.last_result
                                 else []) if t.title.index == tidx and t.path and os.path.exists(t.path)),
                    None)
        form.addRow("Rip as", kind); form.addRow("Season", season)
        form.addRow("Episode", ep); form.addRow("Name", name)
        form.addRow("File", preview)
        if done:
            note = QLabel("This title is already ripped: the file will be renamed and retagged.")
            note.setWordWrap(True); form.addRow(note)

        def current():
            from .video.identify import TitlePlan
            first, _, last = ep.text().strip().partition("-")
            return TitlePlan(AS_KINDS[kind.currentIndex()], name.text().strip(), season.value(),
                             _int(first), _int(last) or _int(first), plan.extra_folder, "manual")

        def refresh():
            self.read_fields()
            p = current()
            season.setEnabled(self.ident.is_series)
            ep.setEnabled(p.kind == "episode")
            preview.setText(relative_path(self.ident, p, tidx))
        for w in (name, ep):
            w.textChanged.connect(refresh)
        kind.currentIndexChanged.connect(refresh)
        season.valueChanged.connect(refresh)
        refresh()
        name.setFocus(); name.selectAll()
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject)
        form.addRow(bb)
        if not d.exec():
            return
        p = current()
        if p.kind == "episode" and not p.episode:
            QMessageBox.warning(self, "Rename", "An episode needs an episode number.")
            return
        self.tree.blockSignals(True)
        item.setCheckState(C_TITLE, Qt.CheckState.Checked)
        self.tree.itemWidget(item, C_AS).setCurrentIndex(AS_KINDS.index(p.kind))
        item.setText(C_SEASON, str(p.season) if self.ident.is_series else item.text(C_SEASON))
        item.setText(C_EP, ep.text().strip() if p.kind == "episode" else "")
        item.setText(C_NAME, p.name)
        self.tree.blockSignals(False)
        self.ident.plans[tidx] = p
        self.update_file_name(item)
        if done:
            self.rename_ripped(done, p)

    def _rename_done_title(self, item):
        """Editing a name in the tree after the rip renames the ripped file too."""
        if not (self.showing_result and self.last_result and self.ident):
            return
        tidx, plan = self._row_plan(item)
        tr = next((t for t in self.last_result.titles
                   if t.title.index == tidx and t.path and os.path.exists(t.path)), None)
        if tr and plan.kind != "skip" and (plan.name, plan.season, plan.episode, plan.last_episode) != \
                (tr.plan.name, tr.plan.season, tr.plan.episode, tr.plan.last_episode):
            plan.kind = tr.plan.kind if plan.kind == "skip" else plan.kind
            self.ident.plans[tidx] = plan
            self.rename_ripped(tr, plan)

    def refresh_file_names(self, *_):
        for r in range(self.tree.topLevelItemCount()):
            self.update_file_name(self.top(r))

    def rename_ripped(self, tr, plan):
        from .video.naming import rename_ripped
        try:
            new, warn = rename_ripped(self.rip_out_dir, self.ident, plan, tr.title.index, tr.path,
                                      nfo=self.cfg.video_write_nfo)
        except OSError as exc:
            QMessageBox.warning(self, "Rename", f"Couldn't rename {tr.path}:\n{exc}")
            return
        if new != tr.path:
            self.say(f"Renamed {os.path.basename(tr.path)} → {new}")
        tr.path, tr.plan = new, plan
        if warn:
            self.say("note: " + warn)

    def on_tree_item_changed(self, item, col):
        """Keep self.drops in step with the track checkboxes, and the file name with the name."""
        parent = item.parent()
        if parent is None:
            if col in (C_TITLE, C_SEASON, C_EP, C_NAME):
                self.update_file_name(item)
            if col in (C_SEASON, C_EP, C_NAME) and not self.ripper:
                self._rename_done_title(item)
            return
        if col != C_TITLE:
            return
        sidx = item.data(C_TITLE, ROLE_STREAM)
        if sidx is None or not (item.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return
        tidx = parent.data(C_TITLE, Qt.ItemDataRole.UserRole)
        drop = self.drops.setdefault(tidx, set())
        if item.checkState(C_TITLE) == Qt.CheckState.Checked:
            drop.discard(sidx)
        else:
            drop.add(sidx)
        title = next((t for t in self.titles if t.index == tidx), None)
        audio = [st.index for st in title.tracks if st.type == "audio"] if title else []
        if audio and all(a in drop for a in audio):
            self.say(f"Title {tidx} needs at least one audio track; keeping the first one.")
            QTimer.singleShot(0, lambda: self._set_track(parent, audio[0], True))

    def _set_track(self, parent, sidx, keep):
        for k in range(parent.childCount()):
            ch = parent.child(k)
            if ch.data(C_TITLE, ROLE_STREAM) == sidx:
                ch.setCheckState(C_TITLE, Qt.CheckState.Checked if keep else Qt.CheckState.Unchecked)

    def on_tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        if item.parent() is not None:
            item = item.parent()
        tidx = item.data(C_TITLE, Qt.ItemDataRole.UserRole)
        title = next((t for t in self.titles if t.index == tidx), None)
        if not title:
            return
        m = QMenu(self)
        if not self.ripper:
            m.addAction("Rename…", lambda: self.rename_dialog(item))
            m.addSeparator()
        m.addAction("▶ Play from the start", lambda: self.play_title(title))
        for frac, label in ((0.25, "a quarter of the way in"), (0.5, "the middle"),
                            (0.9, "near the end (credits)")):
            m.addAction(f"▶ Play from {label}",
                        lambda f=frac: self.play_title(title, title.duration * f))
        if title.tracks:
            m.addSeparator()
            m.addAction("Keep every track", lambda: self._set_all_tracks(item, title, None))
            m.addAction("Remove all subtitles", lambda: self._set_all_tracks(item, title, "subtitles"))
        m.addSeparator()
        m.addAction("Expand all titles", self.tree.expandAll)
        m.addAction("Collapse all titles", self.tree.collapseAll)
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _set_all_tracks(self, item, title, remove_type):
        for st in title.tracks:
            if st.type == "video":
                continue
            self._set_track(item, st.index, remove_type is None or st.type != remove_type)

    def after_rip_rule(self) -> str:
        from .video.ripper import langs
        rule = sorted(langs(self.cfg.keep_audio_langs) | langs(self.cfg.keep_sub_langs))
        return f"keeping {', '.join(rule)}" if rule else "every track is kept"

    # ------------------------------------------------------------------ preview
    def play_title(self, title, start: float = 0):
        from .video.player import PlayError, Preview
        if self.ripper:
            QMessageBox.information(self, "Play", "Wait for the rip to finish: the drive is busy.")
            return
        if not self.disc:
            return
        self.stop_preview()
        plan = self.ident.plans.get(title.index) if self.ident else None
        label = f"Title {title.index} ({title.duration_str})" + (f" – {plan.name}" if plan and plan.name else "")
        try:
            self.preview = Preview(self.disc, title, start, player=self.cfg.video_player, label=label)
        except (PlayError, OSError) as exc:
            QMessageBox.warning(self, "Play", str(exc))
            return
        self.say(f"Playing title {title.index} in {self.preview.player_name} ({self.preview.how})"
                 + (f" from {int(start // 60)}:{int(start % 60):02d}" if start else "")
                 + ". It can take up to a minute to start while the disc spins up.")
        self._preview_checks = 0
        self._preview_reported = False
        QTimer.singleShot(2000, self._check_preview)

    def stop_preview(self):
        if self.preview:
            self.preview.stop()
            self.preview = None

    def _check_preview(self):
        """Watch a new preview for a minute and say what went wrong, if anything."""
        p = self.preview
        if not p or self._preview_reported:
            return
        self._preview_checks += 1
        err = p.errors
        if err:
            self._preview_reported = True
            last = [ln for ln in err.splitlines() if ln.strip()][-3:]
            self.say("Playback failed: " + " | ".join(last))
            hint = ""
            low = err.lower()
            if any(w in low for w in ("aacs", "bd+", "encrypt", "css", "libmmbd", "key")):
                hint = ("\n\nThe disc is encrypted and the player couldn't decrypt it. For "
                        "Blu-ray, MakeMKV's libmmbd is used when it's installed; for DVD, "
                        "install libdvdcss (RPM Fusion tainted repository).")
            QMessageBox.warning(self, "Play", "The title couldn't be played:\n\n"
                                + "\n".join(last) + hint)
            return
        if self._preview_checks >= 30:
            if p.server and not p.streamed and not p.running:
                self.say(f"{p.player_name} didn't open the stream. Try another player in "
                         "Options → Settings → Video player.")
            return
        QTimer.singleShot(2000, self._check_preview)

    # ------------------------------------------------------------------ audio / subtitle tracks
    def edit_languages(self):
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout
        from .video.ripper import default_drops
        d = QDialog(self); d.setWindowTitle("Languages to keep")
        lay = QVBoxLayout(d)
        note = QLabel("Every audio and subtitle track is kept unless you untick it. To untick "
                      "other languages in every title at once, enter the languages to keep, "
                      "as ISO codes such as eng, jpn, fre, spa. Leave both boxes empty to keep "
                      "everything (the default). Each title always keeps at least one audio track.")
        note.setWordWrap(True); lay.addWidget(note)
        form = QFormLayout()
        fa = QLineEdit(self.cfg.keep_audio_langs); fa.setPlaceholderText("e.g. eng, jpn")
        fs = QLineEdit(self.cfg.keep_sub_langs); fs.setPlaceholderText("e.g. eng")
        form.addRow("Audio", fa); form.addRow("Subtitles", fs)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        keep_all = bb.addButton("Keep everything", QDialogButtonBox.ButtonRole.ResetRole)
        keep_all.clicked.connect(lambda: (fa.clear(), fs.clear()))
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject); lay.addWidget(bb)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        self.cfg.keep_audio_langs, self.cfg.keep_sub_langs = fa.text().strip(), fs.text().strip()
        self.cfg.save()
        self.drops = default_drops(self.cfg, self.titles)
        if self.ident:
            self.fill_table()

    # ------------------------------------------------------------------ clearing / automation
    def clear(self):
        """Forget the disc that was in the drive."""
        if self.ripper:
            return
        self.disc = self.backend = self.ident = None
        self.titles, self.candidates, self.drops = [], [], {}
        self.scan_log = []
        self.auto = self.showing_result = False
        self.stop_preview()
        self.tree.clear()
        self.match_combo.blockSignals(True); self.match_combo.clear()
        self.match_combo.blockSignals(False)
        self.f_title.clear(); self.f_year.setValue(0); self.f_season.setValue(1)
        self.f_first.setValue(1)
        self.disc_label.setText("No disc read yet.")
        self.show_art()
        self.progress.setRange(0, 100); self.progress.setValue(0)

    def last_result_shown(self) -> bool:
        """A finished rip is on screen (kept until the next disc is read)."""
        return self.showing_result

    def select_drive(self, device: str):
        for i, d in enumerate(self.drives):
            if d.device == device:
                self.drive_combo.setCurrentIndex(i)
                return

    def maybe_auto_rip(self):
        mode = self.cfg.auto_rip_video
        self.auto = False
        if mode == "off" or not self.ident or self.ripper:
            return
        if getattr(self.backend, "blocked", ""):
            self.say("Auto-rip skipped: " + self.backend.blocked)
            return
        if mode == "matched" and self.ident.source != "TheDiscDB":
            self.say("Auto-rip skipped: TheDiscDB doesn't know this disc. Check the titles "
                     "and press Rip.")
            return
        self.say("Auto-rip: starting.")
        self.start_rip(auto=True)

    def search_tmdb(self):
        from .video.identify import tmdb_search
        if not self.cfg.tmdb_api_key:
            self.set_tmdb_key()
            if not self.cfg.tmdb_api_key:
                return
        q, year, key = self.f_title.text().strip(), self.f_year.value(), self.cfg.tmdb_api_key

        def done(res):
            self.set_busy(False)
            if not res:
                self.say(f"TMDB: nothing found for '{q}'.")
                return
            self.say(f"TMDB: {len(res)} result(s) for '{q}'.")
            from .video.identify import guess_plans
            for c in res:
                c.plans = guess_plans(self.titles, c.is_series, c.season, 1, self.cfg.video_rip_extras)
            manual = [c for c in self.candidates if c.source != "TMDB"]
            self.candidates = manual[:-1] + res + manual[-1:]
            self.match_combo.blockSignals(True)
            self.match_combo.clear()
            for c in self.candidates:
                self.match_combo.addItem(c.summary() if c.source != "manual" else "Manual / guessed")
            self.match_combo.blockSignals(False)
            first = self.candidates.index(res[0])
            self.match_combo.setCurrentIndex(first)
            self.on_match_changed(first)

        self.set_busy(True)
        start_worker(self.owner, Worker(tmdb_search, q, key, year), done, self.fail("TMDB"))

    def replan(self):
        from .video.workflow import replan
        if not self.ident:
            return
        self.read_fields()
        if self.ident.source == "TheDiscDB":
            self.ident.source = "manual"        # the user is overriding the database layout
        errs = []
        replan(self.cfg, self.ident, self.titles, self.f_first.value(), errs)
        for e in errs:
            self.say(e)
        self.fill_table()

    def read_fields(self):
        i = self.ident
        i.title = self.f_title.text().strip() or i.title
        i.year = self.f_year.value()
        i.is_series = self.f_type.currentIndex() == 1
        i.season = self.f_season.value() or 1

    def collect_plans(self):
        from .video.identify import TitlePlan
        for r, t in enumerate(self.titles):
            old = self.ident.plans.get(t.index) or TitlePlan()
            kind = AS_KINDS[self.tree.itemWidget(self.top(r), C_AS).currentIndex()]
            if self.top(r).checkState(C_TITLE) != Qt.CheckState.Checked:
                kind = "skip"
            ep_text = self.top(r).text(C_EP).strip()
            first, _, last = ep_text.partition("-")
            p = TitlePlan(kind, self.top(r).text(C_NAME).strip(),
                          _int(self.top(r).text(C_SEASON)) or self.ident.season,
                          _int(first), _int(last) or _int(first),
                          old.extra_folder, old.source if kind == old.kind else "manual")
            if kind == "episode" and not p.episode:
                raise ValueError(f"Title {t.index} is marked as an episode but has no episode number.")
            self.ident.plans[t.index] = p

    # ------------------------------------------------------------------ ripping
    def contribute(self):
        """Write TheDiscDB contribution files for this disc and open the form."""
        from .video.contribute import CONTRIBUTE_URL, write_pack
        if not self.disc or not self.ident:
            QMessageBox.information(self, "TheDiscDB", "Read a disc first.")
            return
        self.read_fields()
        try:
            self.collect_plans()
        except ValueError as exc:
            QMessageBox.warning(self, "TheDiscDB", str(exc))
            return
        if not any(p.kind != "skip" for p in self.ident.plans.values()):
            QMessageBox.information(self, "TheDiscDB",
                                    "Name at least the main feature or the episodes first.")
            return
        base = self.out_edit.text() or os.path.expanduser("~")
        name = (self.ident.title or self.disc.label or "disc").replace("/", "-")
        folder = QFileDialog.getExistingDirectory(self, "Save TheDiscDB files in", base)
        if not folder:
            return
        folder = os.path.join(folder, f"TheDiscDB - {name} - {self.disc.label}")
        try:
            files = write_pack(folder, self.disc, self.ident, self.titles, self.scan_log)
        except OSError as exc:
            QMessageBox.warning(self, "TheDiscDB", str(exc))
            return
        self.say(f"TheDiscDB contribution files written to {folder}")
        note = "" if self.scan_log else ("\n\nThere's no MakeMKV scan log because this disc "
                                          "was read with FFmpeg. TheDiscDB's form needs one, "
                                          "so install MakeMKV and read the disc again.")
        if QMessageBox.question(
                self, "TheDiscDB",
                f"Wrote {len(files)} files to:\n{folder}\n\nREADME.txt there explains the steps. "
                f"Open TheDiscDB's contribution page now?{note}") == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl(CONTRIBUTE_URL))
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def rip_or_cancel(self):
        if self.ripper:
            self.ripper.cancel()
            self.say("Cancelling…")
        else:
            self.start_rip()

    def start_rip(self, auto: bool = False):
        from .video.ripper import VideoRipper

        def warn(msg, info=False):
            if auto:
                self.say("Auto-rip skipped: " + msg)
            elif info:
                QMessageBox.information(self, "Rip", msg)
            else:
                QMessageBox.warning(self, "Rip", msg)
        if not self.disc or not self.ident:
            warn("Insert a DVD or Blu-ray and press Read disc.", True)
            return
        self.read_fields()
        try:
            self.collect_plans()
        except ValueError as exc:
            warn(str(exc))
            return
        if getattr(self.backend, "blocked", ""):
            warn(self.backend.blocked)
            return
        self.stop_preview()                  # the rip needs the drive
        chosen = [t for t in self.titles if self.ident.plans[t.index].kind != "skip"]
        if not chosen:
            warn("Tick at least one title.", True)
            return
        if not self.ident.title and auto and self.disc:
            self.ident.title = self.disc.best_name
        if not self.ident.title:
            warn("Enter the movie or show title first.")
            return
        self.cfg.video_output_dir = self.out_edit.text().strip() or self.cfg.video_output_dir
        self.cfg.video_deep_check = self.chk_deep.isChecked()
        self.cfg.video_write_nfo = self.chk_nfo.isChecked()
        self.cfg.save()
        self.total_bytes = sum(t.size or t.duration for t in chosen)
        self.done_bytes = 0
        for r in range(self.tree.topLevelItemCount()):
            for c in (C_STATUS, C_SHA):
                self.top(r).setText(c, "")
        d = self.current_drive()
        from .video.naming import library_dir
        self.rip_out_dir = library_dir(self.cfg, self.ident)
        worker = Worker(lambda: self.ripper.run())
        self.ripper = VideoRipper(self.cfg, self.disc, self.backend, self.titles, self.ident,
                                  self.rip_out_dir, d.label if d and self.disc.device else "",
                                  on_event=lambda kind, **kw: worker.rip_event.emit(kind, kw),
                                  drops=self.drops)
        self.rip_was_auto = auto
        worker.rip_event.connect(self.on_rip_event)
        self.set_busy(True, ripping=True)
        self.say(f"Ripping {len(chosen)} title(s) with {self.backend.name}…")
        start_worker(self.owner, worker, self.on_rip_done, self.on_rip_failed)

    # ------------------------------------------------------------------ audio only
    def rip_audio(self):
        from .video.audio import AudioRipper
        if not self.disc or not self.titles:
            QMessageBox.information(self, "Rip audio", "Read a DVD or Blu-ray first.")
            return
        if getattr(self.backend, "blocked", ""):
            QMessageBox.warning(self, "Rip audio", self.backend.blocked)
            return
        choice = AudioDialog(self).exec()
        if not choice:
            return
        title, album, pref, skip, out, keep = choice
        import dataclasses
        cfg = dataclasses.replace(self.cfg, output_dir=out or self.cfg.output_dir)
        worker = Worker(lambda: self.ripper.run())
        try:
            self.ripper = AudioRipper(cfg, self.disc, self.backend, title, album, pref, None,
                                      skip, on_event=lambda kind, **kw: worker.rip_event.emit(kind, kw),
                                      output=keep)
        except Exception as exc:
            self.ripper = None
            QMessageBox.critical(self, "Rip audio", str(exc))
            return
        worker.rip_event.connect(self.on_audio_event)
        self.set_busy(True, ripping=True)
        self.say(f"Ripping the audio of title {title.index} as '{album.album_artist} – {album.album}'…")
        start_worker(self.owner, worker, self.on_audio_done, self.on_rip_failed)

    def on_audio_event(self, kind, kw):
        if kind == "message":
            self.say(kw["text"])
        elif kind == "progress":
            if kw["phase"] == "ripping":
                self.progress.setValue(int(kw["fraction"] * 80))
            else:
                self.progress.setValue(80 + int(kw["fraction"] * 20))
        elif kind == "track_done":
            r = kw["result"]
            self.say(f"Track {r.number:02d} {r.title}: {r.status} ({r.message})")

    def on_audio_done(self, res):
        self.ripper = None
        self.set_busy(False)
        self.showing_result = True
        if res.cancelled:
            self.say("Cancelled.")
            return
        ok = sum(t.status == "ok" for t in res.tracks)
        summary = f"{ok} of {len(res.tracks)} audio tracks saved and verified"
        self.say(summary + (f" → {res.album_dir}" if res.album_dir else ""))
        self.progress.setValue(100)
        box = QMessageBox(QMessageBox.Icon.Information if res.all_ok else QMessageBox.Icon.Warning,
                          "Audio rip finished", summary + ".", parent=self)
        if res.log_path:
            with open(res.log_path, encoding="utf-8") as fh:
                box.setDetailedText(fh.read())
        box.exec()

    def row_of(self, index):
        return next((r for r, t in enumerate(self.titles) if t.index == index), -1)

    def on_rip_event(self, kind, kw):
        if kind == "progress":
            r = self.row_of(kw["index"])
            self.top(r).setText(C_STATUS, f"{kw['phase']} {kw['fraction'] * 100:.0f}%")
            t = self.titles[r]
            weight = (t.size or t.duration) / (self.total_bytes or 1)
            phase_share = {"ripping": 0.85, "checking": 0.1, "hashing": 0.05}.get(kw["phase"], 0)
            base = {"ripping": 0, "checking": 0.85, "hashing": 0.95}.get(kw["phase"], 0)
            if kw["phase"] == "hashing" and not self.cfg.video_deep_check:
                base, phase_share = 0.85, 0.15
            self.progress.setValue(int((self.done_bytes + weight * (base + phase_share * kw["fraction"])) * 100))
        elif kind == "title_done":
            res = kw["result"]
            r = self.row_of(res.title.index)
            t = self.titles[r]
            self.done_bytes += (t.size or t.duration) / (self.total_bytes or 1)
            it = self.top(r)
            it.setText(C_STATUS, {"ok": "Verified OK", "suspicious": "Suspicious", "failed": "Failed",
                                  "cancelled": "Cancelled"}.get(res.status, res.status))
            it.setForeground(C_STATUS, QColor(STATUS_COLORS.get(res.status, "#888")))
            it.setToolTip(C_STATUS, res.message)
            it.setText(C_SHA, res.sha256[:16] + "…" if res.sha256 else "")
            it.setToolTip(C_SHA, res.sha256)
            self.say(f"Title {t.index}: {res.status}" + (f" — {res.message}" if res.problems else "")
                     + (f" ({'; '.join(res.notes)})" if res.notes else "")
                     + (f" → {res.path}" if res.path else ""))

    def on_rip_done(self, res):
        self.ripper = None
        self.set_busy(False)
        self.last_result = res
        self.showing_result = True
        self.btn_open.setEnabled(bool(res.base_dir and os.path.isdir(res.base_dir)))
        if res.cancelled:
            self.say("Rip cancelled.")
            return
        ok = sum(t.status == "ok" for t in res.titles)
        summary = f"{ok} of {len(res.titles)} titles ripped and verified without problems"
        self.say(summary)
        self.progress.setValue(100)
        if self.cfg.eject_when_done and self.disc and self.disc.device:
            self.eject()
        if getattr(self, "rip_was_auto", False):
            return                      # no dialog to dismiss when ripping hands-free
        box = QMessageBox(QMessageBox.Icon.Information if res.all_ok else QMessageBox.Icon.Warning,
                          "Rip finished", summary + ".", parent=self)
        if res.log_path:
            with open(res.log_path, encoding="utf-8") as fh:
                box.setDetailedText(fh.read())
        box.exec()

    def on_rip_failed(self, msg):
        self.ripper = None
        self.set_busy(False)
        self.say(f"Rip failed: {msg}")
        QMessageBox.critical(self, "Rip failed", msg)

    # ------------------------------------------------------------------ misc
    def eject(self):
        from .toc import eject
        d = self.current_drive()
        if d:
            import shutil
            if self.disc and self.disc.device == d.device and shutil.which("udisksctl"):
                import subprocess
                subprocess.run(["udisksctl", "unmount", "-b", d.device, "--no-user-interaction"],
                               capture_output=True)
            eject(d.device)

    def choose_output(self):
        d = QFileDialog.getExistingDirectory(self, "Save rips to", self.out_edit.text())
        if d:
            self.out_edit.setText(d)

    def set_tmdb_key(self):
        key, ok = QInputDialog.getText(
            self, "TMDB API key",
            "Used only when TheDiscDB doesn't know a disc. Get a free key at "
            "themoviedb.org → Settings → API.\nPaste the API key or the read access token:",
            QLineEdit.EchoMode.Normal, self.cfg.tmdb_api_key)
        if ok:
            self.cfg.tmdb_api_key = key.strip()
            self.cfg.save()

    def open_result(self):
        if self.last_result and self.last_result.base_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_result.base_dir))

    def shutdown(self):
        self.stop_preview()
        if self.ripper:
            self.ripper.cancel()
        self.cfg.video_output_dir = self.out_edit.text().strip() or self.cfg.video_output_dir


def _int(text) -> int:
    try:
        return int(str(text).strip() or 0)
    except ValueError:
        return 0


# ============================================================ audio-only rips
class AudioDialog:
    """Builds and shows the 'Rip audio' dialog; returns the chosen settings or None."""

    PREFS = [("best", "Best quality (lossless, most channels)"), ("stereo", "Prefer stereo"),
             ("surround", "Prefer surround")]
    KEEP = [("auto", "FLAC for lossless audio, original format for lossy audio"),
            ("flac", "Always FLAC"),
            ("original", "Always the original format (.mka)"),
            ("wav", "Always WAV (uncompressed)")]

    def __init__(self, tab: "VideoTab"):
        from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout)
        self.tab = tab
        self.dlg = d = QDialog(tab)
        d.setWindowTitle("Rip audio")
        d.resize(640, 560)
        lay = QVBoxLayout(d)
        note = QLabel("Saves one title's audio as separate tracks, one per chapter: for "
                      "concert discs, Blu-ray Pure Audio and music DVDs. Lossless audio (LPCM, "
                      "TrueHD, DTS-HD MA) becomes FLAC at full resolution; lossy audio can stay "
                      "in its original format. Each file is checked against the disc's audio.")
        note.setWordWrap(True)
        lay.addWidget(note)
        form = QFormLayout()
        self.title_combo = QComboBox()
        titles = tab.titles
        default = max(range(len(titles)), key=lambda i: (titles[i].duration, titles[i].size))
        cur = tab.tree.currentItem()
        if cur is not None and cur.parent() is not None:
            cur = cur.parent()
        sel = tab.tree.indexOfTopLevelItem(cur) if cur is not None else -1
        if 0 <= sel < len(titles):
            default = sel
        for t in titles:
            self.title_combo.addItem(f"Title {t.index} — {t.duration_str}, {t.chapters} chapters"
                                     + (f"  [{t.streams}]" if t.streams else ""))
        self.title_combo.setCurrentIndex(default)
        self.title_combo.currentIndexChanged.connect(self.fill_tracks)
        self.f_artist = QLineEdit()
        self.f_album = QLineEdit(tab.f_title.text())
        self.f_year = QLineEdit(str(tab.f_year.value() or ""))
        self.pref = QComboBox()
        self.pref.addItems([label for _k, label in self.PREFS])
        self.keep = QComboBox()
        self.keep.addItems([label for _k, label in self.KEEP])
        self.keep.setToolTip("Lossy audio (Dolby Digital, DTS, AAC) can't gain anything from "
                             "FLAC. Keeping it in its original format gives the same sound in "
                             "a much smaller file.")
        self.keep.setCurrentIndex(next((i for i, (k, _l) in enumerate(self.KEEP)
                                        if k == tab.cfg.audio_keep), 0))
        self.out = QLineEdit(tab.cfg.output_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self.out.setText(
            QFileDialog.getExistingDirectory(d, "Save music to", self.out.text()) or self.out.text()))
        out_row = QHBoxLayout(); out_row.addWidget(self.out, 1); out_row.addWidget(browse)
        form.addRow("Title", self.title_combo)
        form.addRow("Artist", self.f_artist)
        form.addRow("Album", self.f_album)
        form.addRow("Year", self.f_year)
        form.addRow("Audio track", self.pref)
        form.addRow("Save as", self.keep)
        form.addRow("Save to", out_row)
        lay.addLayout(form)
        row = QHBoxLayout()
        self.mb_combo = QComboBox(); self.mb_combo.setVisible(False)
        self.mb_combo.currentIndexChanged.connect(self.use_mb)
        b = QPushButton(QIcon.fromTheme("edit-find"), "Track names from MusicBrainz")
        b.clicked.connect(self.lookup)
        row.addWidget(b); row.addWidget(self.mb_combo, 1)
        lay.addLayout(row)
        self.tracks = QTableWidget(0, 2)
        self.tracks.setHorizontalHeaderLabels(["", "Track name"])
        self.tracks.verticalHeader().setVisible(True)
        self.tracks.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tracks.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.tracks, 1)
        hint = QLabel("Untick chapters you don't want (intros, credits). Chapter counts come "
                      "from the disc; if MakeMKV reports none, names are applied in order.")
        hint.setWordWrap(True); hint.setStyleSheet("color: gray;")
        lay.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Rip audio")
        bb.accepted.connect(d.accept); bb.rejected.connect(d.reject)
        lay.addWidget(bb)
        self.mb_results = []
        self.fill_tracks()

    def fill_tracks(self, names=None):
        t = self.tab.titles[self.title_combo.currentIndex()]
        n = max(t.chapters, len(names or []), 1)
        old = [self.tracks.item(r, 1).text() for r in range(self.tracks.rowCount())]
        names = names or old
        self.tracks.setRowCount(n)
        for r in range(n):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Checked)
            self.tracks.setItem(r, 0, chk)
            self.tracks.setItem(r, 1, QTableWidgetItem(names[r] if r < len(names) and names[r]
                                                       else f"Track {r + 1:02d}"))

    def lookup(self):
        from .video.audio import mb_search
        try:
            self.mb_results = mb_search(self.f_album.text().strip(), self.f_artist.text().strip())
        except Exception as exc:
            QMessageBox.warning(self.dlg, "MusicBrainz", f"Lookup failed: {exc}")
            return
        if not self.mb_results:
            QMessageBox.information(self.dlg, "MusicBrainz",
                                    "No DVD or Blu-ray release with that album and artist.")
            return
        self.mb_combo.blockSignals(True)
        self.mb_combo.clear()
        for m in self.mb_results:
            self.mb_combo.addItem(f"{m.summary()} — {len(m.tracks)} tracks ({m.source})")
        self.mb_combo.blockSignals(False)
        self.mb_combo.setVisible(True)
        self.use_mb(0)

    def use_mb(self, i):
        if 0 <= i < len(self.mb_results):
            m = self.mb_results[i]
            self.f_artist.setText(m.album_artist); self.f_album.setText(m.album)
            self.f_year.setText(m.year)
            self.fill_tracks([t.title for t in m.tracks])

    def exec(self):
        from PyQt6.QtWidgets import QDialog
        from .metadata import AlbumMeta, TrackMeta
        if self.dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        mb = self.mb_results[self.mb_combo.currentIndex()] if self.mb_results else None
        artist = self.f_artist.text().strip()
        album = AlbumMeta(album=self.f_album.text().strip() or "Unknown Album",
                          album_artist=artist or "Unknown Artist",
                          date=self.f_year.text().strip(), source="MusicBrainz" if mb else "manual")
        if mb:
            album.mb_release_id, album.label, album.catalog = mb.mb_release_id, mb.label, mb.catalog
            album.date = album.date or mb.date
        album.tracks = [TrackMeta(self.tracks.item(r, 1).text().strip() or f"Track {r + 1:02d}",
                                  (mb.tracks[r].artist if mb and r < len(mb.tracks) else "") or
                                  album.album_artist)
                        for r in range(self.tracks.rowCount())]
        skip = {r + 1 for r in range(self.tracks.rowCount())
                if self.tracks.item(r, 0).checkState() != Qt.CheckState.Checked}
        self.tab.cfg.audio_keep = self.KEEP[self.keep.currentIndex()][0]
        return (self.tab.titles[self.title_combo.currentIndex()], album,
                self.PREFS[self.pref.currentIndex()][0], skip, self.out.text().strip(),
                self.tab.cfg.audio_keep)
