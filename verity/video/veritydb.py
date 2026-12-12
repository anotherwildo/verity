"""The Verity rip database: AccurateRip, but for DVD and Blu-ray titles.

Each ripped title is fingerprinted by the SHA-256 of every stream's packets (FFmpeg's
streamhash), which doesn't depend on MKV headers, dates or tags.  Those checksums are
looked up against other people's rips of the same disc (identified by its TheDiscDB
content hash and the title's playlist / title number and segment map) and, if the user
opts in, shared after a good rip.  Nothing else is sent: no file names, no paths, and a
random install id that the server stores only as a salted hash.
"""
from __future__ import annotations

import json
import subprocess
import urllib.request
import uuid
from dataclasses import dataclass, field

from .. import __version__

TYPES = {"v": "video", "a": "audio", "s": "subtitle"}


@dataclass
class Stream:
    index: int
    type: str                      # video | audio | subtitle
    hash: str
    codec: str = ""
    lang: str = ""


def stream_hashes(path: str) -> list[Stream]:
    """One SHA-256 per stream, in file order (needs a full read of the file)."""
    meta = {}
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "stream=index,codec_type,codec_name:stream_tags=language",
                            "-of", "json", path], capture_output=True, text=True, timeout=120)
        for s in json.loads(p.stdout or "{}").get("streams") or []:
            meta[int(s["index"])] = (s.get("codec_name", ""), (s.get("tags") or {}).get("language", ""))
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", "0",
                            "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-"],
                           capture_output=True, text=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) != 3 or "=" not in parts[2]:
            continue
        typ = TYPES.get(parts[1])
        if not typ:
            continue
        idx = int(parts[0])
        codec, lang = meta.get(idx, ("", ""))
        out.append(Stream(idx, typ, parts[2].split("=", 1)[1].lower(), codec, lang))
    return out


def title_key(title) -> str:
    """'00800.mpls|262' (Blu-ray) or '01|1-30' (DVD): the same on every machine,
    whichever backend or MakeMKV setting numbered the titles."""
    return f"{title.source_file or title.index}|{title.segment_map}"[:64]


@dataclass
class Match:
    video: int = 0                 # how many other rips have the same video stream
    audio: list[int] = field(default_factory=list)   # per audio stream of this rip
    known: bool = False            # the database has this title at all

    @property
    def verified(self) -> bool:
        return self.video > 0 and (not self.audio or any(self.audio))

    def describe(self) -> str:
        if not self.known:
            return "not in the database yet"
        if not self.video:
            return "doesn't match the rips in the database"
        a = ""
        if self.audio:
            a = f"; audio {sum(1 for n in self.audio if n)} of {len(self.audio)} track(s) match"
        return f"video matches {self.video} other rip{'s' if self.video != 1 else ''}{a}"


def compare(known: dict, streams: list[Stream]) -> Match:
    """known = the database's entry for this title ({"streams": {hash: {count}}})."""
    if not known:
        return Match()
    have = known.get("streams") or {}
    m = Match(known=True)
    for s in streams:
        n = int((have.get(s.hash) or {}).get("count", 0))
        if s.type == "video" and not m.video:
            m.video = n
        elif s.type == "audio":
            m.audio.append(n)
    return m


def _http(url: str, body: dict | None = None, timeout: float = 20) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": f"Verity/{__version__}", "Accept": "application/json",
        **({"Content-Type": "application/json"} if data else {})})
    with urllib.request.urlopen(req, timeout=timeout) as fh:
        return json.loads(fh.read().decode("utf-8"))


def install_id(cfg) -> str:
    if not cfg.veritydb_install:
        cfg.veritydb_install = uuid.uuid4().hex
        try:
            cfg.save()
        except Exception:
            pass
    return cfg.veritydb_install


class VerityDB:
    def __init__(self, url: str, install: str, fetch=None):
        self.url = url.rstrip("/")
        self.install = install
        self._fetch = fetch

    def fetch(self, url: str, body: dict | None = None) -> dict:
        return (self._fetch or _http)(url, body)

    def lookup(self, disc_hash: str) -> dict:
        """{title_key: {"duration":…, "streams": {hash: {"type", "count"}}}}"""
        if not disc_hash:
            return {}
        data = self.fetch(f"{self.url}/v1/discs/{disc_hash}?me={self.install}")
        return data.get("titles") or {}

    def submit(self, disc_hash: str, titles: list[dict]) -> dict:
        if not (disc_hash and titles):
            return {}
        return self.fetch(f"{self.url}/v1/submissions",
                          {"install": self.install, "disc_hash": disc_hash, "titles": titles})


def submission(title, streams: list[Stream], backend: str, duration: float) -> dict:
    return {"key": title_key(title), "duration": round(duration, 3), "backend": backend[:48],
            "streams": [{"type": s.type, "codec": s.codec, "lang": s.lang, "hash": s.hash}
                        for s in streams][:64]}
