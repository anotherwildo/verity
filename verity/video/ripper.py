"""Rips the chosen titles, checks each file, names and tags it, and writes the log.

Verification for video is different from CD audio.  DVD and Blu-ray sectors carry strong
error correction, so a read is either exact or it fails; there is no AccurateRip for video.
Each title is therefore checked by:
  • read errors   – any read/SCSI/hash error the backend reports marks it Suspicious
  • AACS hashes   – on Blu-ray, MakeMKV checks every unit against the disc's own content
                    hash table; Verity records whether that check ran and passed
  • duration      – the MKV must be as long as the title on the disc
  • deep check    – optional full decode with FFmpeg, reporting any stream errors
  • SHA-256       – of the finished file, in the log and in a sha256sum-compatible file
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from .. import __version__
from ..config import Config
from .disc import VideoDisc, VideoTitle
from .identify import Identity, TitlePlan
from .makemkv import Cancelled, RipReport
from .naming import (relative_path, safe, show_folder, tag_mkv, unique_path, write_box_art,
                     write_nfos)


@dataclass
class TitleResult:
    title: VideoTitle
    plan: TitlePlan
    status: str = "pending"         # ok | suspicious | failed | cancelled
    path: str = ""
    sha256: str = ""
    out_duration: float = 0.0
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    attempts: list[tuple[str, list[str]]] = field(default_factory=list)   # backend messages per rip
    streams: list = field(default_factory=list)          # veritydb.Stream checksums
    db: str = ""                                         # what the Verity database said
    recovered: list[str] = field(default_factory=list)   # read errors a matching re-rip cleared
    report: RipReport | None = None
    seconds: float = 0.0
    # between ripping and placing (AI naming looks at the file in between)
    _ripped: str = ""
    _streams: dict = field(default_factory=dict)
    _matched: bool = False
    _t0: float = 0.0

    @property
    def message(self) -> str:
        return "; ".join(self.problems)


@dataclass
class VideoRipResult:
    titles: list[TitleResult] = field(default_factory=list)
    base_dir: str = ""
    log_path: str = ""
    checksum_path: str = ""
    art_files: list[str] = field(default_factory=list)
    cancelled: bool = False
    ai_notes: list[str] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        done = [t for t in self.titles if t.status != "skipped"]
        return bool(done) and all(t.status == "ok" for t in done)


def probe(path: str) -> tuple[float, dict]:
    """(duration in seconds, {codec_type: count}) from ffprobe."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "format=duration:stream=codec_type", "-of", "json", path],
                           capture_output=True, text=True, timeout=120)
        data = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0, {}
    counts: dict = {}
    for s in data.get("streams") or []:
        counts[s.get("codec_type")] = counts.get(s.get("codec_type"), 0) + 1
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return dur, counts


def sha256_file(path: str, progress=lambda f: None, cancel: threading.Event | None = None) -> str:
    h, total, done = hashlib.sha256(), os.path.getsize(path) or 1, 0
    with open(path, "rb") as fh:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = fh.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            progress(done / total)
    return h.hexdigest()


def deep_check(path: str, duration: float, progress=lambda f: None,
               cancel: threading.Event | None = None) -> list[str]:
    """Decode every stream; return FFmpeg's error lines (empty = clean)."""
    proc = subprocess.Popen(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
                             "-progress", "pipe:1", "-nostats", "-i", path, "-map", "0",
                             "-f", "null", "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace")
    errs: list[str] = []
    t = threading.Thread(target=lambda: errs.extend(l.strip() for l in proc.stderr if l.strip()),
                         daemon=True)
    t.start()
    try:
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.kill()
                raise Cancelled()
            if line.startswith("out_time_us=") and duration:
                try:
                    progress(min(1.0, int(line.split("=")[1]) / 1e6 / duration))
                except ValueError:
                    pass
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
    t.join(5)
    return errs


def content_hash(path: str, cancel: threading.Event | None = None) -> str:
    """SHA-256 of every stream's data (not the container): two rips of the same title have
    different MKV headers (dates, IDs) but identical streams when the reads were identical."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", "0",
                            "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"],
                           capture_output=True, text=True)
    except OSError:
        return ""
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    return r.stdout.strip() if r.returncode == 0 else ""


ERROR_DETAIL = re.compile(r"error|retry|offset|sector|lba|scsi|medium|hash|corrupt|skipp", re.I)


def duration_ok(expected: float, actual: float) -> bool:
    if not expected:
        return actual > 0
    return abs(expected - actual) <= max(2.0, expected * 0.005)


class VideoRipper:
    def __init__(self, cfg: Config, disc: VideoDisc, backend, titles: list[VideoTitle],
                 ident: Identity, out_dir: str, drive_name: str = "",
                 on_event: Callable[..., None] = lambda kind, **kw: None,
                 drops: dict[int, set[int]] | None = None):
        self.cfg, self.disc, self.backend = cfg, disc, backend
        # stream indexes (VideoTitle.tracks) to leave out, by title; titles not listed use
        # the "keep languages" rule from the settings
        self.drops = drops if drops is not None else default_drops(cfg, titles)
        self.db = None
        self.db_known: dict = {}
        self.db_note = ""
        if cfg.veritydb_url:
            from .veritydb import VerityDB, install_id
            self.db = VerityDB(cfg.veritydb_url, install_id(cfg))
        self.titles, self.ident, self.out_dir = titles, ident, out_dir
        self.drive_name = drive_name
        self.emit = on_event
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()
        try:
            self.backend.cancel()
        except Exception:
            pass

    def chosen(self) -> list[tuple[VideoTitle, TitlePlan]]:
        return [(t, self.ident.plans[t.index]) for t in self.titles
                if self.ident.plans.get(t.index) and self.ident.plans[t.index].kind != "skip"]

    def run(self) -> VideoRipResult:
        if getattr(self.backend, "blocked", ""):
            raise RuntimeError(self.backend.blocked)
        if not self.ident.folder:       # rip into the library's existing folder for this title
            from .naming import existing_folder
            name = show_folder(self.ident)
            found = existing_folder(self.out_dir, name)
            self.ident.folder = found if found != name else ""
        res = VideoRipResult(base_dir=os.path.join(self.out_dir, show_folder(self.ident)))
        # its own temporary folder, even when several rips run in one process (verity serve)
        os.makedirs(self.out_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix=".verity-tmp-", dir=self.out_dir)
        started = datetime.now()
        self.cover_path = ""
        if not self.ident.cover and self.cfg.video_box_art and self.ident.source != "manual":
            try:
                from .workflow import fetch_art
                fetch_art(self.cfg, self.ident)
            except Exception:
                pass
        if self.db:
            try:
                self.db_known = self.db.lookup(self.disc.content_hash)
                self.db_note = (f"{len(self.db_known)} title(s) of this disc known"
                                if self.db_known else "this disc isn't in it yet")
            except Exception as exc:
                self.db_note = f"unavailable ({exc})"
        if self.ident.cover and self.cfg.video_box_art:
            os.makedirs(work, exist_ok=True)
            self.cover_path = os.path.join(
                work, "cover.png" if "png" in self.ident.cover_mime else "cover.jpg")
            with open(self.cover_path, "wb") as fh:
                fh.write(self.ident.cover)
        # AI naming looks at the ripped files before they get their names, so place later
        ai = self.cfg.ai_naming and any(p.source == "guess" for _, p in self.chosen())
        try:
            for title, plan in self.chosen():
                tr = TitleResult(title, plan)
                res.titles.append(tr)
                self.emit("title_start", index=title.index)
                try:
                    self._rip_one(tr, work, place=not ai)
                except Cancelled:
                    tr.status = "cancelled"
                    res.cancelled = True
                    self.emit("title_done", result=tr)
                    break
                if not ai:
                    self.emit("title_done", result=tr)
            if ai and not res.cancelled:
                res.ai_notes = self._ai_naming(res)
            if ai:
                for tr in res.titles:
                    if tr.status != "cancelled" and getattr(tr, "_ripped", ""):
                        try:
                            self._place(tr)
                        except Cancelled:
                            tr.status = "cancelled"
                            res.cancelled = True
                    self.emit("title_done", result=tr)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self._share(res)
        if any(t.path for t in res.titles):
            os.makedirs(res.base_dir, exist_ok=True)
            if self.cfg.video_box_art:
                res.art_files = write_box_art(self.out_dir, self.ident,
                                              [t.plan for t in res.titles if t.path])
            self._write_checksums(res)
            if self.cfg.write_log:
                self._write_log(res, started)
        return res

    def _rip_one(self, tr: TitleResult, work: str, place: bool = True) -> None:
        t0 = time.monotonic()
        title = tr.title

        def prog(phase):
            return lambda f: self.emit("progress", index=title.index, phase=phase, fraction=f)

        report = self.backend.rip(self.disc, title, work, prog("ripping"), self._cancel)
        if self._cancel.is_set():
            raise Cancelled()
        tr.attempts.append(("rip 1", report.messages))
        matched = False
        first_errors = report.errors[:10]
        if report.path and (report.errors or report.hash_failures) and self.cfg.video_retry_suspicious:
            report, matched = self._retry(title, report, work, tr, prog)
        tr.report = report
        if matched:
            tr.recovered = first_errors             # a clean read gave the same data
        else:
            tr.problems += report.errors[:10]
        if report.hash_failures:
            tr.problems.append(f"{report.hash_failures} AACS hash check failure(s)")
        if not report.path:
            tr.status = "failed"
            tr.seconds = time.monotonic() - t0
            return

        self._trim_tracks(title, report.path, tr)
        tr.out_duration, streams = probe(report.path)
        if not streams.get("video"):
            tr.problems.append("no video stream in the output")
        if not duration_ok(title.duration, tr.out_duration):
            tr.problems.append(f"duration {tr.out_duration:.1f} s, disc says {title.duration:.1f} s")
        if self.cfg.video_deep_check:
            errs = deep_check(report.path, tr.out_duration or title.duration, prog("checking"),
                              self._cancel)
            if errs:
                tr.problems.append(f"decode check: {len(errs)} error(s), first: {errs[0]}")
        tr._ripped, tr._streams, tr._matched, tr._t0 = report.path, streams, matched, t0
        if place:
            self._place(tr)

    def _place(self, tr: TitleResult) -> None:
        """Move a ripped title into the library under its name, tag, hash and check it."""
        title, report, streams, matched = tr.title, tr.report, tr._streams, tr._matched
        tr.plan = self.ident.plans.get(title.index, tr.plan)      # AI naming may have changed it
        if tr.plan.kind == "skip":
            tr.status = "skipped"
            tr.seconds = time.monotonic() - tr._t0
            return

        def prog(phase):
            return lambda f: self.emit("progress", index=title.index, phase=phase, fraction=f)

        dest = unique_path(os.path.join(self.out_dir, relative_path(self.ident, tr.plan,
                                                                     title.index)))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(tr._ripped, dest)
        tr.path = dest
        err = tag_mkv(dest, self.ident, tr.plan,
                      {"VERITY_SOURCE": f"{self.disc.kind_name} {title.source_file}".strip()},
                      getattr(self, "cover_path", ""))
        if err:
            tr.problems.append(f"tagging: {err}")
        # hash the finished, tagged file so `sha256sum -c` checks what is actually on disk
        tr.sha256 = sha256_file(dest, prog("hashing"), self._cancel)
        if self.cfg.video_write_nfo:
            write_nfos(self.out_dir, self.ident, tr.plan, dest)

        serious = (report.errors and not matched) or report.hash_failures \
            or not streams.get("video") \
            or not duration_ok(title.duration, tr.out_duration) \
            or any(p.startswith("decode check") for p in tr.problems)
        tr.status = "suspicious" if serious else "ok"
        if self.db:
            self._check_database(tr, title, dest, prog)
        tr.seconds = time.monotonic() - tr._t0

    def _ai_naming(self, res) -> list[str]:
        """Ask the local AI which ripped title is which; changes self.ident.plans."""
        from . import ai
        episodes = {}
        if self.ident.is_series and self.ident.tmdb_id and self.cfg.tmdb_api_key:
            try:
                from .identify import tmdb_season
                episodes = tmdb_season(self.ident.tmdb_id, self.ident.season or 1,
                                       self.cfg.tmdb_api_key)
            except Exception:
                episodes = {}
        items = [(tr.title, self.ident.plans.get(tr.title.index, tr.plan), tr._ripped)
                 for tr in res.titles if getattr(tr, "_ripped", "")]
        first = items[0][0].index if items else 0
        try:
            return ai.name_titles(
                self.cfg, self.ident, items, episodes,
                lambda text, f: self.emit("progress", index=first, phase=text, fraction=f),
                self._cancel.is_set)
        except Exception as exc:                     # never lose a rip over the AI step
            return [f"AI naming failed: {exc}"]

    def _check_database(self, tr: TitleResult, title: VideoTitle, path: str, prog) -> None:
        """Compare the finished file's stream checksums with other people's rips.  A match
        clears read-error doubts, as an AccurateRip match does for CDs."""
        from .veritydb import compare, stream_hashes, title_key
        self.emit("progress", index=title.index, phase="fingerprinting", fraction=0)
        tr.streams = stream_hashes(path)
        if not tr.streams:
            tr.db = "couldn't fingerprint the file"
            return
        m = compare(self.db_known.get(title_key(title)), tr.streams)
        tr.db = m.describe()
        only_read_errors = tr.status == "suspicious" and tr.out_duration and \
            duration_ok(title.duration, tr.out_duration) and \
            not any(p.startswith(("decode check", "no video")) for p in tr.problems)
        if m.verified and only_read_errors:
            tr.status = "ok"
            tr.notes.append("matches other people's rips in the Verity database, so the read "
                            "errors didn't affect the data")

    def _share(self, res) -> None:
        if not (self.db and self.cfg.veritydb_submit):
            return
        from .veritydb import submission
        titles = [submission(t.title, t.streams, getattr(self.backend, "name", ""), t.out_duration)
                  for t in res.titles if t.status == "ok" and t.streams]
        if not titles:
            return
        try:
            self.db.submit(self.disc.content_hash, titles)
            self.db_note += f"; shared {len(titles)} title(s)"
        except Exception as exc:
            self.db_note += f"; sharing failed ({exc})"

    def _retry(self, title: VideoTitle, first: RipReport, work: str, tr: TitleResult, prog):
        """Rip a title that had read errors again, like EAC's test and copy: if two rips
        carry identical stream data, the errors were recovered and that copy is kept.
        Returns (report to keep, whether two rips matched)."""
        self.emit("progress", index=title.index, phase="comparing", fraction=0)
        rips = [(first, content_hash(first.path, self._cancel))]
        for n in range(max(1, self.cfg.video_retry_max)):
            if self._cancel.is_set():
                raise Cancelled()
            again = self.backend.rip(self.disc, title, os.path.join(work, f"retry{n + 1}"),
                                     prog("re-ripping"), self._cancel)
            if self._cancel.is_set():
                raise Cancelled()
            tr.attempts.append((f"rip {n + 2}", again.messages))
            if not again.path:
                continue
            h = content_hash(again.path, self._cancel)
            for k, (r, hk) in enumerate(rips):
                if h and h == hk:
                    keep = again if len(again.errors) < len(r.errors) else r
                    for other, _ in rips + [(again, h)]:
                        if other is not keep and other.path and os.path.exists(other.path):
                            os.unlink(other.path)
                    if again.errors and r.errors:
                        # identical, but both reads hit errors: the drive most likely skips
                        # the same damaged spot every time, so this proves nothing
                        tr.notes.append(f"ripped {len(rips) + 1} times; the data was identical "
                                        "but every read reported errors, so the same damaged "
                                        "spot is probably being skipped each time")
                        return keep, False
                    tr.notes.append(f"ripped {len(rips) + 1} times; rips {k + 1} and "
                                    f"{len(rips) + 1} are identical and one read was clean, so "
                                    "the read errors were recovered")
                    return keep, True
            rips.append((again, h))
        best = min(rips, key=lambda x: (len(x[0].errors) + x[0].hash_failures))[0]
        for r, _ in rips:
            if r is not best and r.path and os.path.exists(r.path):
                os.unlink(r.path)
        tr.notes.append(f"ripped {len(rips)} times and no two rips matched; kept the one with "
                        "the fewest errors")
        return best, False

    def _trim_tracks(self, title: VideoTitle, path: str, tr: TitleResult) -> None:
        """Remove the audio and subtitle tracks the user unticked (or the language rule
        leaves out), losslessly with mkvmerge, before the file is checked and hashed."""
        from .. import mkvedit
        drops = self.drops.get(title.index)
        rule_a, rule_s = langs(self.cfg.keep_audio_langs), langs(self.cfg.keep_sub_langs)
        if not drops and not (not title.tracks and (rule_a or rule_s)):
            return
        if not mkvedit.mkvmerge_binary():
            tr.problems.append("mkvmerge not found, so unwanted tracks were kept")
            return
        try:
            f = mkvedit.read_file(path)
            if title.tracks:
                mapping = mkvedit.match_tracks(title.tracks, f.tracks)
                for t in f.removable:
                    if mapping.get(t.id) in drops:
                        t.keep = False
                unmatched = [t for t in f.removable if t.id not in mapping]
                if unmatched:
                    tr.notes.append(f"{len(unmatched)} track(s) couldn't be matched to the "
                                    "disc's list and were kept")
            else:
                mkvedit.keep_languages(f, rule_a, rule_s)
            gone = [t for t in f.removable if not t.keep]
            if not gone:
                return
            self.emit("progress", index=title.index, phase="trimming", fraction=0)
            mkvedit.remux(f, False, lambda x: self.emit("progress", index=title.index,
                                                        phase="trimming", fraction=x),
                          records=False)
            na = sum(t.type == "audio" for t in gone)
            ns = len(gone) - na
            tr.notes.append(f"removed {na} audio and {ns} subtitle track(s)")
        except Exception as exc:
            tr.problems.append(f"couldn't remove tracks: {exc}")

    # ------------------------------------------------------------------ outputs
    def _disc_stem(self) -> str:
        bits = [self.ident.disc_name or self.disc.label or "disc"]
        return safe(" ".join(bits))

    def _write_checksums(self, res: VideoRipResult) -> None:
        path = os.path.join(res.base_dir, f"{self._disc_stem()}.sha256")
        with open(path, "w", encoding="utf-8") as fh:
            for t in res.titles:
                if t.path and t.sha256:
                    rel = os.path.relpath(t.path, res.base_dir).replace(os.sep, "/")
                    fh.write(f"{t.sha256}  {rel}\n")
        res.checksum_path = path

    def _write_log(self, res: VideoRipResult, started: datetime) -> None:
        d, i = self.disc, self.ident
        L = [f"Verity {__version__} video extraction log from {started:%d %B %Y, %H:%M}", "",
             f"{i.title} ({i.year})" if i.year else i.title, ""]
        backend_version = ""
        for t in res.titles:
            for m in (t.report.messages if t.report else []):
                if m.startswith("MakeMKV v"):
                    backend_version = m.split(" started")[0]
                    break
        rows = [
            ("Used drive", self.drive_name or d.device or "(folder backup)"),
            ("Disc type", d.kind_name),
            ("Volume label", d.label),
            ("Disc title", d.disc_title),
            ("TheDiscDB content hash", d.content_hash),
            ("Identified from", i.summary()),
            ("TMDB id", i.tmdb_id),
            ("Box art", i.cover_source if i.cover and self.cfg.video_box_art else "none"),
            ("Ripping backend", backend_version or self.backend.name),
            ("Decode check", "Yes" if self.cfg.video_deep_check else "No"),
            ("Verity database", self.db_note if self.db else "not set up"),
        ]
        L += [f"{k:<28}: {v}" for k, v in rows if v] + ["", ""]
        if res.ai_notes:
            L += ["AI naming (local model; checksums aren't affected)", ""]
            L += [f"     {n}" for n in res.ai_notes] + ["", ""]
        for t in res.titles:
            r = t.report or RipReport()
            L.append(f"Title {t.title.index}  ({t.title.source_file}"
                     + (f", segments {t.title.segment_map}" if t.title.segment_map else "") + ")")
            L.append("")
            L.append(f"     Saved as              {os.path.relpath(t.path, self.out_dir) if t.path else '-'}")
            L.append(f"     Identified as         {t.plan.describe()}  [{t.plan.source or 'manual'}]")
            L.append(f"     Length on disc        {t.title.duration_str}")
            if t.out_duration:
                L.append(f"     Length of file        {t.out_duration:.3f} s")
            if t.path:
                L.append(f"     File size             {os.path.getsize(t.path):,} bytes")
            if self.backend.name == "MakeMKV" and d.kind != "dvd":
                hc = ("Passed" if r.hash_checked and not r.hash_failures else
                      f"{r.hash_failures} failure(s)" if r.hash_failures else "Not available")
                L.append(f"     AACS hash check       {hc}")
            if t.recovered:
                L.append(f"     Errors                {len(t.recovered)}, recovered "
                         "(a re-rip gave identical data)")
                for e in t.recovered:
                    L.append(f"        {e}")
            else:
                L.append(f"     Errors                {len(r.errors) or 'None'}")
                for e in r.errors[:10]:
                    L.append(f"        {e}")
            details = [(label, m) for label, msgs in t.attempts for m in msgs
                       if ERROR_DETAIL.search(m) and "content hash table" not in m.lower()]
            if details and (r.errors or t.recovered or len(t.attempts) > 1):
                L.append("     Error details")
                for label, m in details[:20]:
                    L.append(f"        [{label}] {m}")
            if t.sha256:
                L.append(f"     SHA-256               {t.sha256}")
            if t.db:
                L.append(f"     Verity database       {t.db}")
            for n in t.notes:
                L.append(f"     Tracks                {n}")
            L.append(f"     Status                {t.status.capitalize()}"
                     + (f" ({t.message})" if t.problems else ""))
            L.append("")
        ok = sum(t.status == "ok" for t in res.titles)
        L += ["", f"{ok} of {len(res.titles)} titles ripped without problems"
              + (" – cancelled" if res.cancelled else ""), "", "==== End of log ===="]
        path = os.path.join(res.base_dir, f"{self._disc_stem()}.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(L) + "\n")
        res.log_path = path
        # everything the ripping backend said, for looking into problems later
        if any(t.attempts for t in res.titles):
            with open(os.path.join(res.base_dir, f"{self._disc_stem()}.{self.backend.name.lower()}.txt"),
                      "w", encoding="utf-8") as fh:
                for t in res.titles:
                    for label, msgs in t.attempts:
                        fh.write(f"==== Title {t.title.index}, {label} ====\n")
                        fh.write("\n".join(msgs) + "\n\n")


def langs(text: str) -> set[str]:
    return {x.strip() for x in (text or "").replace(";", ",").split(",") if x.strip()}


def default_drops(cfg: Config, titles: list[VideoTitle]) -> dict[int, set[int]]:
    """Streams the "keep languages" rule leaves out, for titles whose streams are known.
    Every title keeps at least one audio stream."""
    from ..mkvedit import lang_key
    a = {lang_key(x) for x in langs(cfg.keep_audio_langs)}
    s = {lang_key(x) for x in langs(cfg.keep_sub_langs)}
    out = {}
    for t in titles:
        if not t.tracks or not (a or s):
            continue
        drop = set()
        for st in t.tracks:
            if st.type == "audio" and a and lang_key(st.language) not in a:
                drop.add(st.index)
            elif st.type == "subtitles" and s and lang_key(st.language) not in s:
                drop.add(st.index)
        audio = [st.index for st in t.tracks if st.type == "audio"]
        if audio and all(i in drop for i in audio):
            drop.discard(audio[0])
        out[t.index] = drop
    return out


def pick_backend(cfg: Config, kind: str, require: bool = True):
    """'auto' prefers MakeMKV when installed, else FFmpeg where it can handle the disc.

    With require=False a backend that can only *read* the disc structure is returned too
    (its `blocked` attribute says why it can't rip), so titles can still be listed and
    identified before the user installs what's missing."""
    from .ffmpeg import FFmpegBackend, unsupported_reason
    from .makemkv import MakeMKV, makemkv_binary
    choice = cfg.video_backend
    if choice == "makemkv" or (choice == "auto" and makemkv_binary()):
        return MakeMKV(cfg.video_min_length)
    why = unsupported_reason(kind)
    if why and choice != "ffmpeg":
        why += " Install MakeMKV (makemkv.com) to rip this disc."
    if why and require:
        raise RuntimeError(why)
    backend = FFmpegBackend(cfg.video_min_length)
    backend.blocked = why
    return backend
