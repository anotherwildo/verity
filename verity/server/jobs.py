"""The job queue, kept in SQLite so it survives restarts and crashes."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field

STATES = ("queued", "running", "done", "failed", "cancelled", "needs_review")
FINISHED = ("done", "failed", "cancelled", "needs_review")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  kind      TEXT NOT NULL,          -- cd | video
  drive     TEXT NOT NULL DEFAULT '',  -- /dev/sr0, or '' for jobs that don't need one
  params    TEXT NOT NULL DEFAULT '{}',
  state     TEXT NOT NULL DEFAULT 'queued',
  title     TEXT NOT NULL DEFAULT '',  -- what's being ripped, once known
  phase     TEXT NOT NULL DEFAULT '',
  progress  REAL NOT NULL DEFAULT 0,
  result    TEXT NOT NULL DEFAULT '{}',
  error     TEXT NOT NULL DEFAULT '',
  source    TEXT NOT NULL DEFAULT 'user',  -- user | auto
  created   REAL NOT NULL,
  started   REAL,
  finished  REAL
);
CREATE TABLE IF NOT EXISTS events (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  job    INTEGER NOT NULL,
  ts     REAL NOT NULL,
  kind   TEXT NOT NULL,
  text   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events (job, id);
"""


@dataclass
class Job:
    id: int
    kind: str
    drive: str = ""
    params: dict = field(default_factory=dict)
    state: str = "queued"
    title: str = ""
    phase: str = ""
    progress: float = 0.0
    result: dict = field(default_factory=dict)
    error: str = ""
    source: str = "user"
    created: float = 0.0
    started: float | None = None
    finished: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class JobStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self.changed = threading.Condition(self._lock)

    def close(self):
        with self._lock:
            self._db.close()

    # ---------------------------------------------------------------- jobs
    def _row(self, r) -> Job:
        return Job(r["id"], r["kind"], r["drive"], json.loads(r["params"]), r["state"], r["title"],
                   r["phase"], r["progress"], json.loads(r["result"]), r["error"], r["source"],
                   r["created"], r["started"], r["finished"])

    def add(self, kind: str, drive: str = "", params: dict | None = None,
            source: str = "user") -> Job:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO jobs (kind, drive, params, source, created) VALUES (?, ?, ?, ?, ?)",
                (kind, drive, json.dumps(params or {}), source, time.time()))
            job = self.get(cur.lastrowid)
            self.changed.notify_all()
        self.event(job.id, "state", f"queued ({source})")
        return job

    def get(self, job_id: int) -> Job | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, states: tuple[str, ...] | None = None, limit: int = 200) -> list[Job]:
        q, args = "SELECT * FROM jobs", []
        if states:
            q += f" WHERE state IN ({','.join('?' * len(states))})"
            args = list(states)
        q += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            return [self._row(r) for r in self._db.execute(q, args + [limit]).fetchall()]

    def next_for(self, drive: str) -> Job | None:
        """Oldest queued job for this drive ('' = jobs that need no drive)."""
        with self._lock:
            r = self._db.execute("SELECT * FROM jobs WHERE state = 'queued' AND drive = ? "
                                 "ORDER BY id LIMIT 1", (drive,)).fetchone()
        return self._row(r) if r else None

    def active_for(self, drive: str) -> Job | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM jobs WHERE drive = ? AND state IN ('queued', 'running') "
                                 "ORDER BY id LIMIT 1", (drive,)).fetchone()
        return self._row(r) if r else None

    def update(self, job_id: int, **fields) -> None:
        if not fields:
            return
        for k in ("params", "result"):
            if k in fields:
                fields[k] = json.dumps(fields[k])
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE jobs SET {sets} WHERE id = ?", list(fields.values()) + [job_id])
            self.changed.notify_all()

    def set_state(self, job_id: int, state: str, error: str = "") -> None:
        now = time.time()
        f = {"state": state}
        if state == "running":
            f.update(started=now, finished=None, error="", progress=0.0, phase="")
        elif state in FINISHED:
            f["finished"] = now
            if error:
                f["error"] = error
        elif state == "queued":
            f.update(started=None, finished=None, error="", progress=0.0, phase="")
        self.update(job_id, **f)
        self.event(job_id, "state", state + (f": {error}" if error else ""))

    def delete(self, job_id: int) -> bool:
        with self._lock:
            j = self.get(job_id)
            if not j or j.state == "running":
                return False
            self._db.execute("DELETE FROM events WHERE job = ?", (job_id,))
            self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self.changed.notify_all()
            return True

    def recover(self) -> list[int]:
        """Jobs that were running when the service stopped go back in the queue."""
        with self._lock:
            ids = [r["id"] for r in self._db.execute("SELECT id FROM jobs WHERE state = 'running'")]
        for i in ids:
            self.event(i, "message", "Verity stopped during this job; it will start again")
            self.set_state(i, "queued")
        return ids

    # ---------------------------------------------------------------- events
    def event(self, job_id: int, kind: str, text: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events (job, ts, kind, text) VALUES (?, ?, ?, ?)",
                             (job_id, time.time(), kind, text[:2000]))
            # keep the last 2000 events per job
            self._db.execute("DELETE FROM events WHERE job = ? AND id <= (SELECT id FROM events "
                             "WHERE job = ? ORDER BY id DESC LIMIT 1 OFFSET 2000)", (job_id, job_id))
            self.changed.notify_all()

    def events(self, job_id: int, after: int = 0, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, ts, kind, text FROM events WHERE job = ? AND id > ? "
                                    "ORDER BY id LIMIT ?", (job_id, after, limit)).fetchall()
        return [dict(r) for r in rows]
