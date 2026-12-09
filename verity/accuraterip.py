"""AccurateRip: checksum calculation (v1 and v2), database lookup and drive offsets."""
from __future__ import annotations

import re
import struct
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import numpy as np

from . import __version__
from .toc import TOC, SAMPLES_PER_SECTOR

USER_AGENT = f"Verity/{__version__} ( https://github.com/ )"
SKIP_SAMPLES = 5 * SAMPLES_PER_SECTOR      # 2940 samples ignored at disc start / end


# ============================================================ checksums
def checksums(pcm: bytes | np.ndarray, is_first: bool, is_last: bool) -> tuple[int, int]:
    """Return (v1, v2) AccurateRip CRCs for one track of 16-bit stereo PCM.

    Each stereo sample is read as one little-endian 32-bit word and multiplied by
    its 1-based position.  The first 5 sectors (minus one sample) of the first
    track and the last 5 sectors of the last track are skipped, because drives
    with different read offsets cannot all read those areas.
    """
    samples = np.frombuffer(pcm, dtype="<u4") if not isinstance(pcm, np.ndarray) else pcm
    n = samples.size
    if n == 0:
        return 0, 0
    lo_pos = SKIP_SAMPLES if is_first else 1          # 1-based, inclusive
    hi_pos = n - SKIP_SAMPLES if is_last else n
    if hi_pos < lo_pos:
        return 0, 0
    seg = samples[lo_pos - 1:hi_pos].astype(np.uint64)
    mult = np.arange(lo_pos, hi_pos + 1, dtype=np.uint64)
    product = seg * mult                              # < 2**60, never overflows
    lo = product & np.uint64(0xFFFFFFFF)
    hi = product >> np.uint64(32)
    s_lo = int(lo.sum(dtype=np.uint64))
    s_hi = int(hi.sum(dtype=np.uint64))
    v1 = s_lo & 0xFFFFFFFF
    v2 = (s_lo + s_hi) & 0xFFFFFFFF
    return v1, v2


def checksums_reference(pcm: bytes, is_first: bool, is_last: bool) -> tuple[int, int]:
    """Slow, literal port of the reference algorithm (used by the test-suite)."""
    words = struct.unpack(f"<{len(pcm) // 4}I", pcm)
    start = SKIP_SAMPLES if is_first else 0
    end = len(words) - SKIP_SAMPLES if is_last else len(words)
    v1 = v2 = 0
    for pos, w in enumerate(words, start=1):
        if start <= pos <= end:
            v1 = (v1 + pos * w) & 0xFFFFFFFF
            p = pos * w
            v2 = (v2 + (p & 0xFFFFFFFF) + (p >> 32)) & 0xFFFFFFFF
    return v1, v2


# ============================================================ database
@dataclass
class ARTrackEntry:
    confidence: int
    crc: int
    crc450: int


@dataclass
class ARResponse:
    pressings: list[list[ARTrackEntry]] = field(default_factory=list)


def parse_response(data: bytes, track_count: int) -> ARResponse:
    resp = ARResponse()
    pos = 0
    while pos + 13 <= len(data):
        count = data[pos]
        pos += 13                                     # count + id1 + id2 + cddb
        entries = []
        for _ in range(count):
            if pos + 9 > len(data):
                break
            conf, crc, crc450 = struct.unpack_from("<BII", data, pos)
            entries.append(ARTrackEntry(conf, crc, crc450))
            pos += 9
        if count == track_count:
            resp.pressings.append(entries)
    return resp


class ARLookupError(RuntimeError):
    pass


def fetch(toc: TOC, timeout: float = 15) -> ARResponse | None:
    """Download AccurateRip results.  Returns None when the disc is not in the database."""
    req = urllib.request.Request(toc.accuraterip_url(), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as fh:
            return parse_response(fh.read(), len(toc.audio_tracks))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise ARLookupError(f"AccurateRip returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ARLookupError(f"AccurateRip unreachable: {exc}") from exc


@dataclass
class ARResult:
    status: str            # "accurate", "mismatch", "not_in_db", "unavailable"
    version: int = 0       # 1 or 2 when accurate
    confidence: int = 0    # submissions agreeing with this rip
    total: int = 0         # highest confidence of any pressing for this track
    expected: list[int] = field(default_factory=list)

    def describe(self) -> str:
        if self.status == "accurate":
            return f"Accurately ripped (v{self.version}, confidence {self.confidence})"
        if self.status == "mismatch":
            return f"Not accurate (no match among {self.total} submissions)"
        if self.status == "not_in_db":
            return "Disc not present in AccurateRip database"
        if self.status == "hidden":
            return "Hidden track (AccurateRip does not cover it)"
        return "AccurateRip not checked"


def verify_track(resp: ARResponse | None, index: int, v1: int, v2: int,
                 available: bool = True) -> ARResult:
    """index is the 0-based position among audio tracks."""
    if not available:
        return ARResult("unavailable")
    if resp is None or not resp.pressings:
        return ARResult("not_in_db")
    best = ARResult("mismatch")
    for pressing in resp.pressings:
        entry = pressing[index]
        best.total = max(best.total, entry.confidence)
        best.expected.append(entry.crc)
        for version, crc in ((2, v2), (1, v1)):
            if entry.crc == crc and entry.confidence > best.confidence:
                best.status, best.version, best.confidence = "accurate", version, entry.confidence
    return best


# ============================================================ drive offsets
OFFSETS_URL = "http://www.accuraterip.com/driveoffsets.htm"
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def parse_offset_table(html: str) -> dict[str, int]:
    table = {}
    for row in _ROW.findall(html):
        cells = [_TAG.sub("", c).replace("&nbsp;", " ").strip() for c in _CELL.findall(row)]
        if len(cells) >= 2 and re.fullmatch(r"[+-]?\d+", cells[1].replace(" ", "")):
            table[cells[0]] = int(cells[1].replace(" ", ""))
    return table


def lookup_drive_offset(vendor: str, model: str, timeout: float = 15) -> tuple[int, str] | None:
    """Look up a drive's read offset in AccurateRip's public list.
    Returns (offset, matched_name) or None."""
    req = urllib.request.Request(OFFSETS_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as fh:
        html = fh.read().decode("latin-1")
    return match_drive_offset(parse_offset_table(html), vendor, model)


def match_drive_offset(table: dict[str, int], vendor: str, model: str):
    v, m = _norm(vendor), _norm(model)
    if not m:
        return None
    exact = partial = None
    for name, off in table.items():
        if " - " in name:
            tv, tm = name.split(" - ", 1)
        else:
            tv, tm = "", name
        ntv, ntm = _norm(tv), _norm(tm)
        if ntm == m and (not v or ntv == v):
            exact = (off, name)
            break
        if partial is None and m in ntm and (not v or v[:4] in ntv):
            partial = (off, name)
    return exact or partial
