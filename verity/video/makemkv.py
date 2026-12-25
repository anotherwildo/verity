"""MakeMKV backend: runs `makemkvcon` in robot mode (-r) and parses what it prints.

Verity never ships or bundles MakeMKV.  If the user has installed it, it is used for
everything it supports (DVD, Blu-ray and UHD Blu-ray); otherwise the FFmpeg backend is
used where it can be.

Robot-mode lines used here:
  CINFO:id,code,"value"            disc info      (2 = name, 32 = volume label)
  TINFO:title,id,code,"value"      title info     (8 chapters, 9 duration, 11 bytes,
                                                   16 source file, 26 segment map,
                                                   27 output file name)
  SINFO:title,stream,id,code,"v"   stream info    (1 type, 30 description)
  MSG:code,flags,count,"text",...  messages
  PRGV:current,total,max           progress
"""
from __future__ import annotations

import csv
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Callable

from .disc import StreamInfo, VideoTitle

AP_NAME, AP_CHAPTERS, AP_DURATION, AP_BYTES = 2, 8, 9, 11
AP_SOURCE, AP_SEGMENTS, AP_OUTPUT, AP_TYPE, AP_DESC, AP_VOLUME = 16, 26, 27, 1, 30, 32
AP_ORIG_TITLE = 24                      # DVD title number ("01"); TheDiscDB uses it too
SP_LANG, SP_CODEC_SHORT, SP_CHANNELS, SP_FLAGS, SP_NAME = 3, 6, 14, 22, 2
STREAM_TYPES = {"Video": "video", "Audio": "audio", "Subtitles": "subtitles"}
FORCED_FLAG = 0x1000                    # MakeMKV marks "forced only" subtitle streams

# Messages that mean the copy may not be perfect.  MakeMKV words its errors in a few ways,
# so these are matched on the text rather than on message codes.
ERROR_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"error .*while reading", r"medium error", r"scsi error", r"read error",
        r"hash check (failed|error)", r"corrupt", r"failed to save", r"can't write",
        r"too many (read )?errors", r"aacs .*fail", r"failed to open disc",
    )
]
HASH_TABLE = re.compile(r"content hash table.*verify", re.I)
HASH_FAIL = re.compile(r"hash check (failed|error)|failed hash", re.I)
SAVED = re.compile(r"(\d+) titles? saved(?:\D+(\d+) failed)?", re.I)


class MakeMKVError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def parse_drive_index(lines, device: str) -> int | None:
    """From `info disc:9999` DRV lines: the index whose device matches (/dev/disk4 and
    /dev/rdisk4 are the same drive)."""
    want = re.sub(r"^/dev/r?", "", device or "")
    for line in lines:
        kind, f = split_robot(line.strip())
        if kind == "DRV" and len(f) >= 7 and f[6]:
            if re.sub(r"^/dev/r?", "", f[6]) == want:
                return int(f[0])
    return None


def makemkv_binary() -> str | None:
    from ..platform import makemkv_binary as find
    return find()


def license_status() -> str:
    """'' if a key looks configured, otherwise a hint for the user."""
    from ..platform import IS_WIN
    if IS_WIN:
        from ..windows import makemkv_setting
        if makemkv_setting("app_Key"):
            return ""
    conf = os.path.expanduser("~/.MakeMKV/settings.conf")
    try:
        with open(conf, encoding="utf-8", errors="replace") as fh:
            if re.search(r'^\s*app_Key\s*=\s*"\S+"', fh.read(), re.M):
                return ""
    except OSError:
        pass
    return ("No MakeMKV key saved. That's fine during MakeMKV's 30-day trial; after it, "
            "Blu-ray needs the free beta key or a purchased key (DVDs always work).")


def split_robot(line: str) -> tuple[str, list[str]]:
    kind, _, rest = line.partition(":")
    return kind, next(csv.reader([rest], skipinitialspace=False), [])


def parse_duration(text: str) -> float:
    parts = [float(p) for p in text.split(":") if p.strip()]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


@dataclass
class DiscInfo:
    name: str = ""
    volume: str = ""
    titles: list[VideoTitle] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)      # raw scan output (for TheDiscDB)


def parse_info(lines) -> DiscInfo:
    info = DiscInfo()
    t_attrs: dict[int, dict[int, str]] = {}
    streams: dict[int, dict[int, dict[int, str]]] = {}
    for raw in lines:
        line = raw.rstrip("\r\n")
        kind, f = split_robot(line)
        try:
            if kind == "CINFO" and len(f) >= 3:
                if int(f[0]) == AP_NAME:
                    info.name = f[2]
                elif int(f[0]) == AP_VOLUME:
                    info.volume = f[2]
            elif kind == "TINFO" and len(f) >= 4:
                t_attrs.setdefault(int(f[0]), {})[int(f[1])] = f[3]
            elif kind == "SINFO" and len(f) >= 5:
                streams.setdefault(int(f[0]), {}).setdefault(int(f[1]), {})[int(f[2])] = f[4]
            elif kind == "MSG" and len(f) >= 4:
                info.messages.append(f[3])
        except ValueError:
            continue
    for idx in sorted(t_attrs):
        a = t_attrs[idx]
        desc = []
        tracks = []
        for sidx in sorted(streams.get(idx, {})):
            s = streams[idx][sidx]
            if s.get(AP_TYPE) in ("Audio", "Subtitles") and s.get(AP_DESC):
                desc.append(s[AP_DESC])
            typ = STREAM_TYPES.get(s.get(AP_TYPE, ""))
            if not typ:
                continue
            try:
                flags = int(s.get(SP_FLAGS, "0") or 0)
                channels = int(s.get(SP_CHANNELS, "0") or 0)
            except ValueError:
                flags, channels = 0, 0
            text = f"{s.get(AP_DESC, '')} {s.get(SP_NAME, '')}".lower()
            tracks.append(StreamInfo(
                sidx, typ, s.get(SP_LANG) or "und", s.get(SP_CODEC_SHORT, ""), channels,
                s.get(AP_DESC, ""), bool(flags & FORCED_FLAG) or "forced" in text))
        info.titles.append(VideoTitle(
            index=idx, duration=parse_duration(a.get(AP_DURATION, "0")),
            size=int(a.get(AP_BYTES, "0") or 0), chapters=int(a.get(AP_CHAPTERS, "0") or 0),
            source_file=a.get(AP_SOURCE) or a.get(AP_ORIG_TITLE, ""), segment_map=a.get(AP_SEGMENTS, ""),
            name=a.get(AP_NAME, "") or f"Title {idx}", streams="; ".join(desc[:4]),
            tracks=tracks))
    return info


@dataclass
class RipReport:
    path: str = ""
    errors: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    hash_checked: bool = False      # Blu-ray AACS content hash table was used
    hash_failures: int = 0
    saved: int | None = None
    failed: int | None = None

    @property
    def ok(self) -> bool:
        return bool(self.path) and not self.errors and not self.failed


def classify_messages(messages: list[str], report: RipReport) -> None:
    for text in messages:
        report.messages.append(text)
        if HASH_TABLE.search(text):
            report.hash_checked = True
        if HASH_FAIL.search(text):
            report.hash_failures += 1
        m = SAVED.search(text)
        if m:
            report.saved = int(m.group(1))
            report.failed = int(m.group(2) or 0)
            continue
        if any(p.search(text) for p in ERROR_PATTERNS):
            report.errors.append(text)


class MakeMKV:
    name = "MakeMKV"

    def __init__(self, min_length: int = 120, binary: str | None = None):
        self.binary = binary or makemkv_binary()
        if not self.binary:
            raise MakeMKVError("makemkvcon not found. Install MakeMKV from makemkv.com.")
        self.min_length = min_length
        self._proc: subprocess.Popen | None = None

    def _source(self, disc) -> str:
        if not disc.device:
            return f"file:{disc.root}"
        from .. import platform as plat
        if plat.IS_MAC or plat.IS_WIN:
            n = self.disc_index(disc.device)
            if n is not None:
                return f"disc:{n}"
        return f"dev:{disc.device}"

    def disc_index(self, device: str) -> int | None:
        """MakeMKV's own number for the drive holding `device` (/dev/diskN, or D: on Windows)."""
        lines = []
        try:
            p = subprocess.run([self.binary, "-r", "--cache=1", "info", "disc:9999"],
                               capture_output=True, text=True, timeout=120)
            lines = p.stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            return None
        return parse_drive_index(lines, device)

    def _run(self, args, on_line: Callable[[str], None], cancel: threading.Event | None):
        cmd = [self.binary, "-r", "--progress=-same", "--noscan",
               f"--minlength={self.min_length}"] + args
        from ..platform import IS_WIN
        if IS_WIN:                         # its settings are in the registry, not a folder
            from ..windows import select_everything
            with select_everything:
                return self._run_with(cmd, None, None, on_line, cancel)
        return self._run_with(cmd, *select_all_env(), on_line, cancel)

    def _run_with(self, cmd, env, home, on_line, cancel):
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, errors="replace", bufsize=1, env=env)
        except Exception:
            if home:
                shutil.rmtree(home, ignore_errors=True)
            raise
        self._home = home
        try:
            for line in self._proc.stdout:
                if cancel is not None and cancel.is_set():
                    self._proc.kill()
                    raise Cancelled()
                on_line(line)
            return self._proc.wait()
        finally:
            if self._proc and self._proc.poll() is None:
                self._proc.kill()
            self._proc = None
            if getattr(self, "_home", None):
                shutil.rmtree(self._home, ignore_errors=True)
                self._home = None

    def cancel(self):
        if self._proc and self._proc.poll() is None:
            self._proc.kill()

    def scan(self, disc, progress=lambda f: None, cancel=None) -> DiscInfo:
        lines: list[str] = []

        def on_line(line):
            lines.append(line)
            if line.startswith("PRGV:"):
                _report_progress(line, progress)

        rc = self._run(["info", self._source(disc)], on_line, cancel)
        info = parse_info(lines)
        info.log = [ln.rstrip("\r\n") for ln in lines if not ln.startswith(("PRGV:", "PRGC:", "PRGT:"))]
        if not info.titles:
            last = "; ".join(info.messages[-3:])
            raise MakeMKVError(f"MakeMKV found no titles (exit {rc}). {last}")
        return info

    def rip(self, disc, title: VideoTitle, out_dir: str, progress=lambda f: None,
            cancel=None) -> RipReport:
        os.makedirs(out_dir, exist_ok=True)
        before = set(os.listdir(out_dir))
        msgs: list[str] = []

        def on_line(line):
            kind, f = split_robot(line.rstrip("\r\n"))
            if kind == "PRGV":
                _report_progress(line, progress)
            elif kind == "MSG" and len(f) >= 4:
                msgs.append(f[3])

        rc = self._run(["mkv", self._source(disc), str(title.index), out_dir], on_line, cancel)
        report = RipReport()
        classify_messages(msgs, report)
        new = sorted(n for n in set(os.listdir(out_dir)) - before if n.lower().endswith(".mkv"))
        if new:
            report.path = os.path.join(out_dir, new[0])
        if rc != 0 and not report.errors:
            report.errors.append(f"makemkvcon exited with code {rc}")
        if not new and not report.errors:
            report.errors.append("MakeMKV didn't produce a file")
        return report


def select_all_env() -> tuple[dict | None, str | None]:
    """Run makemkvcon with every audio and subtitle stream selected.

    MakeMKV's default selection rule leaves some streams out (other languages, Dolby
    TrueHD cores …), which would make Verity's track ticks meaningless.  makemkvcon reads
    its settings from ~/.MakeMKV, so it gets a private HOME whose .MakeMKV links to the
    real files (key, LibreDrive data, caches) except settings.conf, which is a copy with
    the selection rule set to "everything".  Verity then removes the unticked tracks.
    """
    import tempfile
    real = os.path.expanduser("~/.MakeMKV")
    home = tempfile.mkdtemp(prefix="verity-makemkv-")
    mk = os.path.join(home, ".MakeMKV")
    os.makedirs(mk)
    lines = []
    if os.path.isdir(real):
        for name in os.listdir(real):
            if name != "settings.conf":
                os.symlink(os.path.join(real, name), os.path.join(mk, name))
        try:
            with open(os.path.join(real, "settings.conf"), encoding="utf-8", errors="replace") as fh:
                lines = [l for l in fh.read().splitlines()
                         if not l.strip().startswith("app_DefaultSelectionString")]
        except OSError:
            pass
    lines.append('app_DefaultSelectionString = "+sel:all"')
    # macOS keeps MakeMKV's data (hash keys, LibreDrive firmware info) in ~/Library/MakeMKV
    lib = os.path.expanduser("~/Library/MakeMKV")
    if os.path.isdir(lib):
        os.makedirs(os.path.join(home, "Library"), exist_ok=True)
        os.symlink(lib, os.path.join(home, "Library", "MakeMKV"))
    with open(os.path.join(mk, "settings.conf"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    env = dict(os.environ, HOME=home)
    return env, home


def _report_progress(line: str, progress) -> None:
    try:
        _cur, total, mx = (int(x) for x in line.strip()[5:].split(","))
        if mx:
            progress(min(1.0, total / mx))
    except ValueError:
        pass
