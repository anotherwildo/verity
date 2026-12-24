"""The service: one worker per drive taking jobs from the queue, plus a watcher that
queues a rip when a disc goes in."""
from __future__ import annotations

import threading
import time
import traceback

from ..config import Config
from .jobs import FINISHED, JobStore
from .pipelines import PIPELINES, JobContext, JobError, NeedsReview, guess_kind, job_config


def _list_drives():
    from ..toc import list_drives
    return list_drives()


AUTO_CHOICES = ("off", "matched", "always")   # queue discs when inserted: never / recognised / all


class Service:
    def __init__(self, store: JobStore, load_cfg=Config.load, pipelines=None,
                 drives=_list_drives, watch: bool = True, kind_of=guess_kind,
                 watcher_factory=None, poll: float = 2.0, grace: float = 6.0, save_cfg=None):
        self.store, self.load_cfg = store, load_cfg
        self.save_cfg = save_cfg or (lambda cfg: cfg.save())
        self.pipelines = pipelines or PIPELINES
        self.drives_fn, self.watch, self.kind_of = drives, watch, kind_of
        self.poll, self.grace = poll, grace
        self._watcher_factory = watcher_factory
        self._stop = threading.Event()
        self._lanes: dict[str, threading.Thread] = {}
        self._running: dict[int, JobContext] = {}
        self._lock = threading.Lock()
        self.drives: dict[str, dict] = {}         # device -> {"label", "disc"}
        self._watchers: dict[str, object] = {}
        self._born: dict[str, float] = {}
        from .staging import DiskGate
        try:
            limit = load_cfg().server_writers_per_disk
        except Exception:
            limit = 1
        self.gate = DiskGate(limit)
        self._finishers: list[threading.Thread] = []
        self._monitor: threading.Thread | None = None

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        recovered = self.store.recover()
        self.refresh_drives()
        self._lane("")                              # jobs that read files, not a drive
        self._monitor = threading.Thread(target=self._monitor_loop, name="verity-monitor", daemon=True)
        self._monitor.start()
        return recovered

    def stop(self, timeout: float = 10):
        self._stop.set()
        with self._lock:
            ctxs = list(self._running.values())
        for c in ctxs:
            c.cancel()
        with self.store.changed:
            self.store.changed.notify_all()
        for t in list(self._lanes.values()) + ([self._monitor] if self._monitor else []) + self._finishers:
            t.join(timeout)

    def refresh_drives(self):
        try:
            found = self.drives_fn()
        except Exception:
            found = []
        for d in found:
            if d.device not in self.drives:
                self.drives[d.device] = {"device": d.device, "label": d.label, "disc": None}
                self._lane(d.device)
        return list(self.drives.values())

    def _lane(self, drive: str):
        if drive in self._lanes and self._lanes[drive].is_alive():
            return
        t = threading.Thread(target=self._lane_loop, args=(drive,), daemon=True,
                             name=f"verity-lane{drive.replace('/', '-') or '-files'}")
        self._lanes[drive] = t
        t.start()

    # ---------------------------------------------------------------- workers
    def _lane_loop(self, drive: str):
        while not self._stop.is_set():
            job = self.store.next_for(drive)
            if not job:
                with self.store.changed:
                    self.store.changed.wait(1.0)
                continue
            self._run(job)

    def _run(self, job):
        fn = self.pipelines.get(job.kind)
        if not fn:
            self.store.set_state(job.id, "failed", f"unknown job kind {job.kind!r}")
            return
        ctx = JobContext(self.store, job)
        ctx.gate = self.gate
        with self._lock:
            self._running[job.id] = ctx
        self.store.set_state(job.id, "running")
        handed_off = False
        try:
            cfg = job_config(self.load_cfg(), job.params)
            result = fn(cfg, job, ctx) or {}
            finish = result.pop("_finish", None)
            if finish:
                # the files still have to be moved into the library; the drive is free for
                # the next disc meanwhile
                self.store.update(job.id, result=result, phase="waiting to move into the library")
                t = threading.Thread(target=self._finish, args=(job, ctx, finish), daemon=True,
                                     name=f"verity-finish-{job.id}")
                self._finishers.append(t)
                handed_off = True
                ctx.finishing = True
                t.start()
                return
            self.store.update(job.id, result=result, progress=1.0, phase="")
            self.store.set_state(job.id, "done")
        except NeedsReview as exc:
            self.store.update(job.id, result={"review": exc.details})
            self.store.set_state(job.id, "needs_review", str(exc))
        except JobError as exc:
            if ctx.cancel_event.is_set():
                self.store.set_state(job.id, "cancelled")
            else:
                self.store.set_state(job.id, "failed", str(exc))
        except Exception as exc:
            ctx.say(traceback.format_exc(), "error")
            self.store.set_state(job.id, "cancelled" if ctx.cancel_event.is_set() else "failed",
                                 "" if ctx.cancel_event.is_set() else (str(exc) or exc.__class__.__name__))
        finally:
            if not handed_off:
                with self._lock:
                    self._running.pop(job.id, None)

    def _finish(self, job, ctx, finish):
        try:
            result = finish()
            self.store.update(job.id, result=result, progress=1.0, phase="")
            self.store.set_state(job.id, "done")
        except InterruptedError:
            self.store.set_state(job.id, "cancelled")
        except Exception as exc:
            ctx.say(traceback.format_exc(), "error")
            self.store.set_state(job.id, "failed", f"moving into the library failed: {exc}")
        finally:
            with self._lock:
                self._running.pop(job.id, None)

    # ---------------------------------------------------------------- control
    def add(self, kind: str, drive: str = "", params: dict | None = None, source: str = "user"):
        if kind not in self.pipelines:
            raise ValueError(f"unknown job kind {kind!r} (use one of {', '.join(self.pipelines)})")
        if drive and drive not in self.drives:
            self.refresh_drives()
            if drive not in self.drives:
                raise ValueError(f"no drive {drive}")
        if not drive and not (params or {}).get("path"):
            raise ValueError("a job needs a drive, or a path to a disc image / folder")
        return self.store.add(kind, drive, params, source)

    def cancel(self, job_id: int) -> bool:
        job = self.store.get(job_id)
        if not job:
            return False
        if job.state == "queued":
            self.store.set_state(job_id, "cancelled")
            return True
        with self._lock:
            ctx = self._running.get(job_id)
        if ctx:
            ctx.say("Cancelling…")
            ctx.cancel()
            return True
        return False

    def retry(self, job_id: int, params: dict | None = None) -> bool:
        job = self.store.get(job_id)
        if not job or job.state not in FINISHED:
            return False
        if params:
            merged = dict(job.params); merged.update(params)
            self.store.update(job_id, params=merged)
        self.store.update(job_id, result={})
        self.store.set_state(job_id, "queued")
        return True

    def status(self) -> dict:
        with self._lock:
            running = {ctx.job.drive: ctx.job.id for ctx in self._running.values()
                       if not getattr(ctx, "finishing", False)}
            moving = sorted(ctx.job.id for ctx in self._running.values() if getattr(ctx, "finishing", False))
        drives = []
        for dev, d in sorted(self.drives.items()):
            nxt = self.store.next_for(dev)
            drives.append(dict(d, job=running.get(dev), queued=nxt.id if nxt else None))
        return {"drives": drives, "running": sorted(running.values()), "moving": moving,
                "watching": self.watch, "settings": self.settings()}

    # ---------------------------------------------------------------- settings the app can change
    def settings(self) -> dict:
        cfg = self.load_cfg()
        return {"auto_cd": cfg.server_auto_cd, "auto_video": cfg.server_auto_video,
                "ai_naming": cfg.ai_naming}

    def update_settings(self, changes: dict) -> dict:
        """Change auto-ripping while the service runs; kept in the config file."""
        cfg = self.load_cfg()
        for key, attr in (("auto_cd", "server_auto_cd"), ("auto_video", "server_auto_video")):
            if key in changes:
                value = str(changes[key])
                if value not in AUTO_CHOICES:
                    raise ValueError(f"{key} must be one of {', '.join(AUTO_CHOICES)}")
                setattr(cfg, attr, value)
        if "ai_naming" in changes:
            cfg.ai_naming = bool(changes["ai_naming"])
        self.save_cfg(cfg)
        return self.settings()

    def _ripping(self, dev: str) -> bool:
        with self._lock:
            return any(c.job.drive == dev and not getattr(c, "finishing", False)
                       for c in self._running.values())

    def _drive_taken(self, dev: str) -> bool:
        """A disc in this drive is being ripped or waits in the queue."""
        return self._ripping(dev) or bool(self.store.next_for(dev))

    # ---------------------------------------------------------------- disc watching
    def _make_watcher(self, device: str):
        if self._watcher_factory:
            return self._watcher_factory(device)
        from ..discwatch import Watcher
        return Watcher(device)

    def _monitor_loop(self):
        last_refresh = 0.0
        while not self._stop.wait(self.poll):
            if time.monotonic() - last_refresh > 15:
                self.refresh_drives()
                last_refresh = time.monotonic()
            for dev in list(self.drives):
                w = self._watchers.get(dev)
                if w is None:
                    w = self._watchers[dev] = self._make_watcher(dev)
                    self._born[dev] = time.monotonic()
                # a disc that was already in the drive when Verity started isn't ripped again
                first = time.monotonic() - self._born.get(dev, 0) < self.grace
                if self._ripping(dev):
                    continue                         # the drive is busy; don't poll it
                try:
                    ev = w.poll()
                except Exception:
                    ev = None
                if not ev:
                    continue
                what, kind = ev
                if what == "removed":
                    self.drives[dev]["disc"] = None
                    continue
                self.drives[dev]["disc"] = kind
                if self.watch and not first:
                    self._auto_queue(dev)

    def _auto_queue(self, dev: str):
        cfg = self.load_cfg()
        kind = self.kind_of(dev)
        if not kind:
            return
        policy = cfg.server_auto_cd if kind == "cd" else cfg.server_auto_video
        if policy == "off" or self._drive_taken(dev):
            return
        self.store.add(kind, dev, {"require_match": policy == "matched"}, "auto")
