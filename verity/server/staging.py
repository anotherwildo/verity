"""Keeping several rips from fighting over one destination disk.

Each rip writes to a staging folder (on the disk Verity's settings live on, normally the
system SSD), so drives can rip side by side.  When a rip is finished and verified, its
files are moved into the library one rip at a time per destination disk.  This also means
Jellyfin never sees half-written files.  When staging isn't possible (not enough room, or
the staging folder is on the destination disk anyway), jobs that write to the same disk
take turns instead.

server_disk_writes:  staged (default) | serial | parallel
"""
from __future__ import annotations

import contextlib
import os
import shutil
import threading

TEXT_EXTS = (".log", ".cue", ".m3u", ".m3u8", ".sha256", ".nfo", ".txt", ".json")
GB = 1024 ** 3


def existing_parent(path: str) -> str:
    p = os.path.abspath(path or ".")
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    return p


def device_of(path: str) -> int:
    return os.stat(existing_parent(path)).st_dev


def free_bytes(path: str) -> int:
    try:
        return shutil.disk_usage(existing_parent(path)).free
    except OSError:
        return 0


class DiskGate:
    """At most `limit` writers per destination disk (filesystem)."""

    def __init__(self, limit: int = 1):
        self.limit = max(1, int(limit or 1))
        self._sems: dict[int, threading.BoundedSemaphore] = {}
        self._lock = threading.Lock()
        self.waiting: dict[int, int] = {}

    def _sem(self, path: str):
        dev = device_of(path)
        with self._lock:
            if dev not in self._sems:
                self._sems[dev] = threading.BoundedSemaphore(self.limit)
            return dev, self._sems[dev]

    @contextlib.contextmanager
    def hold(self, path: str, cancel: threading.Event | None = None, on_wait=None):
        dev, sem = self._sem(path)
        if not sem.acquire(blocking=False):
            if on_wait:
                on_wait()
            while not sem.acquire(timeout=0.5):
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled while waiting for the disk")
        try:
            yield
        finally:
            sem.release()


def staging_root(cfg) -> str:
    from ..config import CONFIG_DIR
    return cfg.server_staging_dir or os.path.join(CONFIG_DIR, "staging")


def plan(cfg, final_dir: str, need_bytes: int, job_id: int) -> tuple[str | None, str]:
    """(staging folder or None, reason).  None means: write directly, taking turns."""
    mode = cfg.server_disk_writes
    if mode == "parallel":
        return None, "writing directly (server_disk_writes = parallel)"
    if mode == "serial":
        return None, "writing directly, one rip at a time on this disk"
    root = staging_root(cfg)
    os.makedirs(root, exist_ok=True)
    os.makedirs(existing_parent(final_dir), exist_ok=True)
    try:
        if device_of(root) == device_of(final_dir):
            return None, "staging is on the destination disk: rips to it take turns"
    except OSError:
        pass
    if free_bytes(root) < need_bytes + 2 * GB:
        return None, (f"not enough room to stage ({free_bytes(root) // GB} GB free, about "
                      f"{need_bytes // GB + 1} GB needed): rips to this disk take turns")
    stage = os.path.join(root, f"job-{job_id}")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)
    return stage, f"ripping to {stage}, then moving into {final_dir}"


def publish(stage: str, final: str, progress=lambda frac: None,
            cancel: threading.Event | None = None) -> dict[str, str]:
    """Move everything under stage into final (merging folders, never overwriting).  Paths
    inside logs, cue sheets, playlists and checksum files are updated.  Returns
    {old path: new path} for every file."""
    files = []
    for base, _dirs, names in os.walk(stage):
        for n in names:
            files.append(os.path.join(base, n))
    total = sum(os.path.getsize(f) for f in files) or 1
    done, moved = 0, {}
    same_disk = device_of(stage) == device_of(final)
    for src in sorted(files, key=lambda f: f.endswith(TEXT_EXTS)):   # media first, logs last
        if cancel is not None and cancel.is_set():
            raise InterruptedError("cancelled while moving files")
        rel = os.path.relpath(src, stage)
        dest = os.path.join(final, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest):
            stem, ext = os.path.splitext(dest)
            n = 2
            while os.path.exists(f"{stem} ({n}){ext}"):
                n += 1
            dest = f"{stem} ({n}){ext}"
        size = os.path.getsize(src)
        if same_disk:
            os.replace(src, dest)
        else:
            tmp = dest + ".verity-part"
            with open(src, "rb") as fi, open(tmp, "wb") as fo:
                while True:
                    chunk = fi.read(8 << 20)
                    if not chunk:
                        break
                    fo.write(chunk)
                    done += len(chunk)
                    progress(min(done / total, 1.0))
                    if cancel is not None and cancel.is_set():
                        fo.close(); os.unlink(tmp)
                        raise InterruptedError("cancelled while moving files")
                fo.flush()
                os.fsync(fo.fileno())
            shutil.copystat(src, tmp)
            os.replace(tmp, dest)
            os.unlink(src)
        if same_disk:
            done += size
            progress(min(done / total, 1.0))
        moved[src] = dest
    for src, dest in moved.items():
        if dest.endswith(TEXT_EXTS):
            try:
                with open(dest, encoding="utf-8") as fh:
                    text = fh.read()
                if stage in text:
                    with open(dest, "w", encoding="utf-8") as fh:
                        fh.write(text.replace(stage.rstrip("/"), final.rstrip("/")))
            except (OSError, UnicodeDecodeError):
                pass
    shutil.rmtree(stage, ignore_errors=True)
    return moved


def rebase(value, stage: str, final: str, moved: dict | None = None):
    """Swap the staging folder for the library folder in result paths."""
    if isinstance(value, str):
        if moved and value in moved:
            return moved[value]
        return final + value[len(stage):] if value.startswith(stage) else value
    if isinstance(value, list):
        return [rebase(v, stage, final, moved) for v in value]
    if isinstance(value, dict):
        return {k: rebase(v, stage, final, moved) for k, v in value.items()}
    return value
