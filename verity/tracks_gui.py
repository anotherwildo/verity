"""The "Tracks" tab: open MKV files and drop the audio and subtitle tracks you don't want."""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QCheckBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .gui import Worker, start_worker
from .mkvedit import keep_languages, lang_name, mkvmerge_binary, plan_text, read_file, remux

COLS = ["Track", "Type", "Language", "Details", "Default"]


class TracksTab(QWidget):
    def __init__(self, cfg, owner):
        super().__init__()
        self.cfg, self.owner = cfg, owner
        self.files = []
        self.busy = False
        self._build()

    def _build(self):
        root = QVBoxLayout(self)
        intro = QLabel("Open MKV files (for example a whole season) and untick the audio and "
                       "subtitle tracks you don't want. Nothing is re-encoded: the kept tracks "
                       "are copied into a new file that replaces the old one.")
        intro.setWordWrap(True)
        root.addWidget(intro)

        row = QHBoxLayout()
        b_files = QPushButton(QIcon.fromTheme("document-open"), "Open files…")
        b_files.clicked.connect(self.open_files)
        b_folder = QPushButton(QIcon.fromTheme("folder-open"), "Open folder…")
        b_folder.setToolTip("Every .mkv in the folder and its subfolders")
        b_folder.clicked.connect(self.open_folder)
        b_clear = QPushButton("Clear"); b_clear.clicked.connect(self.clear)
        for w in (b_files, b_folder, b_clear):
            row.addWidget(w)
        row.addStretch()
        root.addLayout(row)

        row = QHBoxLayout()
        self.f_audio = QLineEdit(self.cfg.keep_audio_langs)
        self.f_audio.setPlaceholderText("e.g. eng, jpn")
        self.f_subs = QLineEdit(self.cfg.keep_sub_langs)
        self.f_subs.setPlaceholderText("e.g. eng")
        self.chk_comm = QCheckBox("Keep commentary")
        b_apply = QPushButton("Tick by language")
        b_apply.setToolTip("Applies to every open file. Leave a box empty to leave that "
                           "track type as it is.")
        b_apply.clicked.connect(self.apply_languages)
        for w in (QLabel("Keep audio in"), self.f_audio, QLabel("subtitles in"), self.f_subs,
                  self.chk_comm, b_apply):
            row.addWidget(w)
        root.addLayout(row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLS)
        self.tree.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tree.itemChanged.connect(self.on_item_changed)
        root.addWidget(self.tree, 1)

        row = QHBoxLayout()
        self.summary = QLabel(""); self.summary.setStyleSheet("color: gray;")
        self.chk_backup = QCheckBox("Keep the original as .orig")
        self.btn_go = QPushButton(QIcon.fromTheme("edit-delete"), "Remove unticked tracks")
        self.btn_go.clicked.connect(self.run)
        row.addWidget(self.summary, 1)
        for w in (self.chk_backup, self.btn_go):
            row.addWidget(w)
        root.addLayout(row)
        self.progress = QProgressBar(); self.progress.setRange(0, 100)
        root.addWidget(self.progress)
        if not mkvmerge_binary():
            self.summary.setText("mkvmerge not found: install mkvtoolnix to use this tab.")
            self.btn_go.setEnabled(False)

    # ------------------------------------------------------------------ loading
    def open_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Open MKV files",
                                                self.cfg.video_output_dir, "Matroska (*.mkv)")
        self.load(paths)

    def open_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Folder with MKV files",
                                             self.cfg.video_output_dir)
        if d:
            found = []
            for base, _dirs, names in os.walk(d):
                found += [os.path.join(base, n) for n in names if n.lower().endswith(".mkv")]
            self.load(sorted(found))

    def load(self, paths):
        known = {f.path for f in self.files}
        errors = []
        for p in paths:
            if p in known:
                continue
            try:
                self.files.append(read_file(p))
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            QMessageBox.warning(self, "Open", "\n".join(errors[:10]))
        self.refresh()

    def clear(self):
        if not self.busy:
            self.files = []
            self.refresh()

    def refresh(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        for fi, f in enumerate(self.files):
            top = QTreeWidgetItem([os.path.basename(f.path)])
            top.setToolTip(0, f.path)
            top.setFirstColumnSpanned(True)
            self.tree.addTopLevelItem(top)
            for t in f.tracks:
                it = QTreeWidgetItem([str(t.id), t.type.capitalize(), lang_name(t.language),
                                      t.describe(), "✔" if t.default else ""])
                it.setData(0, Qt.ItemDataRole.UserRole, (fi, t.id))
                if t.type in ("audio", "subtitles"):
                    it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    it.setCheckState(0, Qt.CheckState.Checked if t.keep else Qt.CheckState.Unchecked)
                else:
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                    it.setForeground(0, self.palette().placeholderText())
                top.addChild(it)
            top.setExpanded(True)
        self.tree.blockSignals(False)
        self.update_summary()

    def on_item_changed(self, item, col):
        ref = item.data(0, Qt.ItemDataRole.UserRole)
        if col != 0 or not ref:
            return
        fi, tid = ref
        t = next(t for t in self.files[fi].tracks if t.id == tid)
        t.keep = item.checkState(0) == Qt.CheckState.Checked
        self.update_summary()

    def apply_languages(self):
        audio = {x.strip() for x in self.f_audio.text().replace(";", ",").split(",") if x.strip()}
        subs = {x.strip() for x in self.f_subs.text().replace(";", ",").split(",") if x.strip()}
        self.cfg.keep_audio_langs, self.cfg.keep_sub_langs = self.f_audio.text(), self.f_subs.text()
        for f in self.files:
            keep_languages(f, audio, subs, self.chk_comm.isChecked())
        self.refresh()

    def update_summary(self):
        if not mkvmerge_binary():
            return
        n_files = sum(any(not t.keep for t in f.removable) for f in self.files)
        n_tracks = sum(not t.keep for f in self.files for t in f.removable)
        self.summary.setText(f"{n_tracks} track(s) to remove from {n_files} file(s)"
                             if n_tracks else f"{len(self.files)} file(s) open")
        self.btn_go.setEnabled(bool(n_tracks) and not self.busy)

    # ------------------------------------------------------------------ remuxing
    def run(self):
        todo = [f for f in self.files if any(not t.keep for t in f.removable)]
        if not todo:
            return
        listing = "\n".join(f"• {os.path.basename(f.path)}: {plan_text(f)}" for f in todo[:12])
        if len(todo) > 12:
            listing += f"\n… and {len(todo) - 12} more"
        backup = self.chk_backup.isChecked()
        r = QMessageBox.question(
            self, "Remove tracks",
            f"Remove these tracks?\n\n{listing}\n\n"
            + ("The originals are kept as .orig files." if backup else
               "The original files are replaced, so the removed tracks can't be recovered "
               "without ripping again."))
        if r != QMessageBox.StandardButton.Yes:
            return
        worker = Worker(self._work, todo, backup)
        worker.rip_event.connect(self.on_event)
        self._worker = worker
        self.busy = True
        self.btn_go.setEnabled(False)
        start_worker(self.owner, worker, self.on_done, self.on_fail)

    def _work(self, todo, backup):
        results = []
        for i, f in enumerate(todo):
            def prog(frac, i=i):
                self._worker.rip_event.emit("progress", {"value": (i + frac) / len(todo)})
            try:
                remux(f, backup, prog)
                results.append((f.path, ""))
            except Exception as exc:
                results.append((f.path, str(exc)))
        return results

    def on_event(self, _kind, kw):
        self.progress.setValue(int(kw["value"] * 100))

    def on_done(self, results):
        self.busy = False
        self.progress.setValue(100)
        failed = [(p, e) for p, e in results if e]
        paths = [p for p, _e in results]
        self.files = [f for f in self.files if f.path not in paths]
        self.load(paths)                      # re-read so the tree shows what's left
        msg = f"{len(results) - len(failed)} file(s) updated."
        if failed:
            msg += "\n\nProblems:\n" + "\n".join(f"{os.path.basename(p)}: {e}" for p, e in failed)
            QMessageBox.warning(self, "Remove tracks", msg)
        else:
            QMessageBox.information(self, "Remove tracks", msg)

    def on_fail(self, msg):
        self.busy = False
        self.update_summary()
        QMessageBox.critical(self, "Remove tracks", msg)
