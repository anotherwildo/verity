"""What a job does: the same steps as the window and `verity rip`, without asking anything.

Where the window would ask, a job decides by its parameters: which release to use
(`release`, default the first match), and whether an unrecognised disc may be ripped with
guessed names (`require_match`).  A disc that needs a person's decision ends in the
`needs_review` state instead of being ripped with the wrong names."""
from __future__ import annotations

import copy
import os
import threading

from ..config import Config


class JobError(RuntimeError):
    """The job can't go on (shown to the user as the reason)."""


class NeedsReview(RuntimeError):
    """A person has to decide something before this disc can be ripped."""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


class JobContext:
    def __init__(self, store, job):
        self.store, self.job = store, job
        self.cancel_event = threading.Event()
        self._cancellers = []
        self._last_progress = (-1.0, "")

    def say(self, text: str, kind: str = "message"):
        self.store.event(self.job.id, kind, text)

    def progress(self, fraction: float, phase: str = ""):
        fraction = max(0.0, min(1.0, fraction))
        last, last_phase = self._last_progress
        if abs(fraction - last) >= 0.005 or phase != last_phase:
            self._last_progress = (fraction, phase)
            self.store.update(self.job.id, progress=fraction, phase=phase)

    def set_title(self, title: str):
        self.store.update(self.job.id, title=title)

    def on_cancel(self, fn):
        self._cancellers.append(fn)
        if self.cancel_event.is_set():
            fn()

    def cancel(self):
        self.cancel_event.set()
        for fn in list(self._cancellers):
            try:
                fn()
            except Exception:
                pass

    def check(self):
        if self.cancel_event.is_set():
            raise JobError("cancelled")


# settings a job may change for itself
OVERRIDES = {"output_dir", "video_output_dir", "output_format", "flac_level", "test_and_copy",
             "detect_gaps", "rip_htoa", "eject_when_done", "keep_audio_langs", "keep_sub_langs",
             "video_deep_check", "video_box_art", "video_retry_suspicious"}


def job_config(cfg: Config, params: dict) -> Config:
    c = copy.deepcopy(cfg)
    for k, v in (params.get("settings") or {}).items():
        if k in OVERRIDES:
            setattr(c, k, v)
    return c


def _drive(device: str):
    from ..toc import Drive, list_drives
    return next((d for d in list_drives() if d.device == device), Drive(device))


# ============================================================ audio CD
def run_cd(cfg: Config, job, ctx: JobContext) -> dict:
    from ..metadata import AlbumMeta, fetch_cover_anywhere, lookup_all
    from ..ripper import Ripper
    from ..toc import GapDetector, TOCError, eject, read_toc
    p = job.params
    drive = _drive(job.drive)
    key = f"{drive.vendor} {drive.model}".strip()
    offset = p.get("offset", cfg.offset_for(key))
    if offset is None:
        raise JobError(f"The read offset of {drive.label} isn't known yet. Set it once in the "
                       "window (Detect) or with `verity offset --save`.")
    ctx.say(f"Reading the disc's TOC in {drive.label}")
    toc = read_toc(drive.device)
    ctx.say(f"{len(toc.audio_tracks)} audio tracks, MusicBrainz disc ID {toc.musicbrainz_id()}")
    ctx.check()
    if cfg.detect_gaps:
        ctx.say("Detecting pre-gaps (cdrdao, a few minutes)")
        gd = GapDetector(drive.device)
        ctx.on_cancel(gd.cancel)
        try:
            gd.run(toc, lambda f, text: ctx.progress(f * 0.05, "gaps"))
        except TOCError as exc:
            ctx.say(f"Gap detection unavailable: {exc}")
        ctx.check()
    cands, errs = lookup_all(toc, cfg.use_gnudb)
    for e in errs:
        ctx.say(e, "warning")
    if cands:
        album = cands[min(int(p.get("release", 0)), len(cands) - 1)]
        ctx.say(f"Using {album.source}: {album.summary()}" +
                (f" (one of {len(cands)} matches)" if len(cands) > 1 else ""))
    elif p.get("require_match"):
        raise NeedsReview("Not in MusicBrainz or GnuDB: open it in the window to search by "
                          "name, or queue it again allowing unknown discs.",
                          {"musicbrainz_id": toc.musicbrainz_id()})
    else:
        album = AlbumMeta.blank(toc)
        ctx.say("No match found: ripping with track numbers as names")
    ctx.set_title(album.summary())
    if (cfg.embed_cover or cfg.save_cover_file) and album.source != "manual":
        try:
            src = fetch_cover_anywhere(album, cfg.cover_size, cfg.discogs_token)
            ctx.say(f"Cover: {src or 'none found'}")
        except Exception as exc:
            ctx.say(f"Cover lookup failed: {exc}", "warning")
    n = max(len(toc.audio_tracks), 1)

    def on_event(kind, **kw):
        if kind == "message":
            ctx.say(kw.get("text", ""))
        elif kind == "progress":
            ctx.progress(0.05 + 0.95 * ((kw["number"] - 1) + kw["fraction"]) / n,
                         f"track {kw['number']:02d} {kw.get('phase', '')}".strip())
        elif kind == "track_done":
            r = kw["result"]
            ctx.say(f"Track {r.track.number:02d}: {r.status} {r.ar.describe()}", "track")

    ripper = Ripper(cfg, toc, album, drive, offset, on_event=on_event)
    ctx.on_cancel(ripper.cancel)
    res = ripper.run()
    if res.cancelled:
        raise JobError("cancelled")
    if cfg.eject_when_done:
        eject(drive.device)
    ok = res.all_ok
    tracks = [{"number": t.track.number, "title": t.title, "status": t.status,
               "accuraterip": t.ar.describe()} for t in res.tracks]
    return {"ok": ok, "folder": res.album_dir, "log": res.log_path or "", "tracks": tracks,
            "summary": ("All tracks accurate" if ok else "Finished with problems: see the log")}


# ============================================================ DVD / Blu-ray
def run_video(cfg: Config, job, ctx: JobContext) -> dict:
    from ..toc import eject
    from ..video.disc import open_disc
    from ..video.ripper import VideoRipper, pick_backend
    from ..video.workflow import fetch_art, identify_disc
    p = job.params
    path = p.get("path", "")
    disc = open_disc("" if path else job.drive, path)
    backend = pick_backend(cfg, disc.kind, True)
    if getattr(backend, "blocked", ""):
        raise JobError(f"Can't rip this disc: {backend.blocked}")
    ctx.say(f"{disc.kind_name}: {disc.best_name or disc.label}; scanning titles with {backend.name}")
    ctx.progress(0.0, "scanning")
    info = backend.scan(disc, cancel=ctx.cancel_event)
    titles = info.titles
    ctx.check()
    cands, errs = identify_disc(cfg, disc, titles, p.get("name", ""), int(p.get("year") or 0))
    for e in errs:
        ctx.say(e, "warning")
    ident = cands[min(int(p.get("match", 0)), len(cands) - 1)]
    known = ident.source not in ("manual", "")
    if not known and p.get("require_match"):
        raise NeedsReview("TheDiscDB doesn't know this disc: name its titles in the window "
                          "(and add it to TheDiscDB), or queue it again allowing unknown discs.",
                          {"guess": ident.summary(), "content_hash": disc.content_hash})
    ctx.set_title(ident.summary())
    ctx.say(f"Using {ident.summary()}")
    if cfg.video_box_art:
        fetch_art(cfg, ident)
        ctx.say(f"Box art: {ident.cover_source or 'none found'}")
    chosen = [t for t in titles if (ident.plans.get(t.index) and ident.plans[t.index].kind != "skip")]
    if not chosen:
        raise NeedsReview("Nothing to rip: no title was picked for this disc.")
    done = {"n": 0}

    def on_event(kind, **kw):
        if kind == "progress":
            ctx.progress((done["n"] + kw.get("fraction", 0)) / len(chosen),
                         f"title {kw.get('index')} {kw.get('phase', '')}".strip())
        elif kind == "title_done":
            done["n"] += 1
            r = kw["result"]
            ctx.say(f"Title {r.title.index}: {r.status} {r.plan.describe()}"
                    + (f" ({r.message})" if r.problems else ""), "track")
        elif kind == "message":
            ctx.say(kw.get("text", ""))

    ripper = VideoRipper(cfg, disc, backend, titles, ident, cfg.video_output_dir,
                         "" if path else _drive(job.drive).label, on_event=on_event)
    ctx.on_cancel(ripper.cancel)
    res = ripper.run()
    if res.cancelled:
        raise JobError("cancelled")
    if cfg.eject_when_done and not path:
        eject(disc.device)
    ok = res.all_ok
    return {"ok": ok, "folder": res.base_dir, "log": res.log_path or "",
            "checksums": res.checksum_path or "",
            "tracks": [{"title": t.title.index, "status": t.status, "name": t.plan.describe(),
                        "file": t.path or ""} for t in res.titles],
            "summary": "All titles verified" if ok else "Finished with problems: see the log"}


PIPELINES = {"cd": run_cd, "video": run_video}


def guess_kind(device: str) -> str | None:
    """cd / video for the disc in the drive, None if empty or unknown."""
    from ..discwatch import media_kind
    k = media_kind(device)
    return {"audio": "cd", "dvd": "video", "bluray": "video"}.get(k or "")


def log_text(result: dict) -> str:
    path = (result or {}).get("log", "")
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    return ""
