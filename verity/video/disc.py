"""Finding and reading a video disc.

Nothing here needs decryption: the DVD IFO files and Blu-ray playlist (MPLS) files are
never encrypted, so title lists, durations and chapters can be read straight from the
mounted disc.  The content hash is the one TheDiscDB uses to recognise a disc.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field

KINDS = {"dvd": "DVD", "bluray": "Blu-ray", "uhd": "UHD Blu-ray"}


class DiscError(RuntimeError):
    pass


@dataclass
class StreamInfo:
    """One audio or subtitle (or video) stream of a title, as listed before ripping."""
    index: int                      # position in the title's stream list
    type: str                       # video | audio | subtitles
    language: str = "und"           # ISO 639-2 code, e.g. "eng"
    codec: str = ""                 # e.g. "TrueHD", "DTS-HD MA", "PGS"
    channels: int = 0
    description: str = ""           # MakeMKV's line, e.g. "TrueHD Surround 7.1 English"
    forced: bool = False

    def describe(self) -> str:
        bits = [self.codec] if self.codec else []
        if self.channels:
            bits.append({1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(self.channels,
                                                                       f"{self.channels} ch"))
        if self.forced:
            bits.append("forced")
        return self.description or ", ".join(bits)


@dataclass
class VideoTitle:
    """One playable title, as a backend sees it."""
    index: int                      # backend's own id (MakeMKV title / DVD title / mpls no.)
    duration: float                 # seconds
    size: int = 0                   # bytes, 0 if unknown
    chapters: int = 0
    source_file: str = ""           # "00800.mpls" (Blu-ray) or "01" (DVD title number)
    segment_map: str = ""           # "262" / "1-30", as MakeMKV and TheDiscDB write it
    name: str = ""
    streams: str = ""               # short human summary of video/audio/subtitle tracks
    chapter_times: list[float] = field(default_factory=list)
    tracks: list[StreamInfo] = field(default_factory=list)     # empty = not known before ripping

    @property
    def duration_str(self) -> str:
        s = int(round(self.duration))
        return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"

    @property
    def size_str(self) -> str:
        if not self.size:
            return ""
        gb = self.size / 1024 ** 3
        return f"{gb:.1f} GB" if gb >= 1 else f"{self.size / 1024 ** 2:.0f} MB"


@dataclass
class VideoDisc:
    device: str                     # /dev/sr0, or "" for a folder / ISO backup
    root: str                       # mount point or backup folder
    kind: str                       # dvd | bluray | uhd
    label: str = ""                 # volume label
    disc_title: str = ""            # title the disc's own metadata gives, if any
    content_hash: str = ""          # TheDiscDB ContentHash

    @property
    def kind_name(self) -> str:
        return KINDS.get(self.kind, self.kind)

    @property
    def source(self) -> str:
        return self.device or self.root

    @property
    def best_name(self) -> str:
        raw = self.disc_title or clean_label(self.label)
        return strip_disc_number(raw) or raw


# ============================================================ finding the disc
def mount_point(device: str) -> str | None:
    """Where `device` is mounted, from /proc/self/mounts (diskutil on macOS)."""
    from .. import platform as plat
    if plat.IS_MAC or plat.IS_WIN:
        return plat.mount_point(device)
    want = os.path.realpath(device)
    try:
        with open("/proc/self/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and os.path.realpath(parts[0]) == want:
                    return parts[1].replace("\\040", " ")
    except OSError:
        pass
    return None


def mount(device: str) -> str:
    """Mount the disc with udisks (no root needed on a desktop) and return the mount point."""
    from .. import platform as plat
    if plat.IS_MAC or plat.IS_WIN:
        mp = plat.mount(device)
        if not mp:
            raise DiscError(f"Couldn't mount the disc in {device}.")
        return mp
    mp = mount_point(device)
    if mp:
        return mp
    if not shutil.which("udisksctl"):
        raise DiscError(f"{device} isn't mounted and udisksctl isn't available to mount it.")
    r = subprocess.run(["udisksctl", "mount", "--no-user-interaction", "-b", device],
                       capture_output=True, text=True, timeout=60)
    mp = mount_point(device)
    if not mp:
        msg = (r.stderr or r.stdout).strip()
        raise DiscError(f"Couldn't mount {device}: {msg or 'no disc?'}")
    return mp


def volume_label(device: str) -> str:
    from .. import platform as plat
    if plat.IS_MAC or plat.IS_WIN:
        return plat.volume_label(device)
    if device and shutil.which("blkid"):
        try:
            return subprocess.run(["blkid", "-o", "value", "-s", "LABEL", device],
                                  capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def find_child(path: str, name: str) -> str | None:
    """Case-insensitive lookup of one entry inside `path` (discs mount in either case)."""
    try:
        for entry in os.listdir(path):
            if entry.lower() == name.lower():
                return os.path.join(path, entry)
    except OSError:
        pass
    return None


def detect_kind(root: str) -> str | None:
    bdmv = find_child(root, "BDMV")
    if bdmv:
        index = find_child(bdmv, "index.bdmv")
        try:
            with open(index, "rb") as fh:
                head = fh.read(8)
        except (OSError, TypeError):
            head = b""
        return "uhd" if head == b"INDX0300" else "bluray"
    if find_child(root, "VIDEO_TS"):
        return "dvd"
    return None


def bluray_title(root: str) -> str:
    """Title from BDMV/META/DL/bdmt_eng.xml, which most studio discs include."""
    dl = find_child(find_child(find_child(root, "BDMV") or "", "META") or "", "DL")
    if not dl:
        return ""
    files = sorted(f for f in os.listdir(dl) if f.lower().startswith("bdmt_"))
    files.sort(key=lambda f: 0 if f.lower() == "bdmt_eng.xml" else 1)
    for f in files:
        try:
            with open(os.path.join(dl, f), encoding="utf-8", errors="replace") as fh:
                m = re.search(r"<di:name>(.*?)</di:name>", fh.read(), re.S)
        except OSError:
            continue
        if m and m.group(1).strip():
            import html
            return html.unescape(m.group(1).strip())
    return ""


_NUM_WORDS = "one|two|three|four|five|six|seven|eight|nine|ten"
_DISC_RE = re.compile(
    rf"[\s\-–—:_,.(\[]*\b(?:disc|disk)\s*(?:\d+|{_NUM_WORDS})\b(?:\s*(?:of|/)\s*\d+)?[)\]]?",
    re.I)


def strip_disc_number(name: str) -> str:
    """'Doctor Who - The Celestial Toymaker - Disc 1' → 'Doctor Who - The Celestial Toymaker',
    'Breaking Bad S1 D2' → 'Breaking Bad S1'.  The disc number belongs to the box set,
    not to the show, so it shouldn't end up in folder and file names."""
    s = _DISC_RE.sub("", name or "")
    s = re.sub(r"\b(S\d{1,2})\s*D\d{1,2}\b", r"\1", s, flags=re.I)     # S1D2 → S1
    s = re.sub(r"[\s_]+D\d{1,2}\s*$", "", s, flags=re.I)                  # trailing D2
    return s.strip(" -–—:_,.")


def clean_label(label: str) -> str:
    """'BREAKING_BAD_S1_D1' → 'Breaking Bad S1 D1' – a starting point for a search."""
    s = re.sub(r"[_.]+", " ", label or "").strip()
    s = re.sub(r"\s+", " ", s)
    return s.title() if s.isupper() else s


def open_disc(device: str = "", path: str = "") -> VideoDisc:
    """Open a physical disc (mounting it if needed) or a folder backup of one."""
    if path:
        root = path
        if os.path.basename(root.rstrip("/")).upper() in ("BDMV", "VIDEO_TS"):
            root = os.path.dirname(root.rstrip("/"))
        label = os.path.basename(root.rstrip("/"))
    else:
        from .. import platform as plat
        device = plat.resolve(device)        # macOS: "drive:1" → /dev/disk4
        root = mount(device)
        label = volume_label(device) or os.path.basename(root.rstrip("/"))
    kind = detect_kind(root)
    if not kind:
        raise DiscError("This isn't a video DVD or Blu-ray (no VIDEO_TS or BDMV folder).")
    disc = VideoDisc(device, root, kind, label)
    if kind in ("bluray", "uhd"):
        disc.disc_title = bluray_title(root)
    disc.content_hash = content_hash(root, kind)
    return disc


# ============================================================ TheDiscDB content hash
def hash_files(root: str, kind: str) -> list[tuple[str, int]]:
    if kind == "dvd":
        folder, pattern = find_child(root, "VIDEO_TS"), None
    else:
        folder = find_child(find_child(root, "BDMV") or "", "STREAM")
        pattern = ".m2ts"
    if not folder:
        return []
    out = []
    for name in os.listdir(folder):
        p = os.path.join(folder, name)
        if pattern and not name.lower().endswith(pattern):
            continue
        if os.path.isfile(p):
            out.append((name, os.path.getsize(p)))
    return sorted(out)


def content_hash_of(sizes) -> str:
    """MD5 over each file's size as a little-endian int64, in file-name order."""
    m = hashlib.md5()
    for size in sizes:
        m.update(struct.pack("<q", int(size)))
    return m.hexdigest().upper()


def content_hash(root: str, kind: str) -> str:
    files = hash_files(root, kind)
    return content_hash_of(size for _n, size in files) if files else ""


# ============================================================ DVD IFO parsing
def _u8(b, o): return b[o]
def _u16(b, o): return struct.unpack_from(">H", b, o)[0]
def _u32(b, o): return struct.unpack_from(">I", b, o)[0]


def _bcd(x: int) -> int:
    return (x >> 4) * 10 + (x & 0x0F)


def dvd_time(b: bytes, o: int) -> float:
    """dvd_time_t: BCD hours, minutes, seconds, then frames with the frame rate in bits 7-6."""
    h, m, s, f = b[o], b[o + 1], b[o + 2], b[o + 3]
    fps = 30000 / 1001 if (f >> 6) == 3 else 25.0
    return _bcd(h) * 3600 + _bcd(m) * 60 + _bcd(s) + _bcd(f & 0x3F) / fps


def read_dvd_titles(root: str) -> list[VideoTitle]:
    vts_dir = find_child(root, "VIDEO_TS")
    if not vts_dir:
        raise DiscError("No VIDEO_TS folder")

    def ifo(name):
        p = find_child(vts_dir, name) or find_child(vts_dir, name[:-3] + "BUP")
        if not p:
            raise DiscError(f"{name} is missing")
        with open(p, "rb") as fh:
            return fh.read()

    vmg = ifo("VIDEO_TS.IFO")
    if not vmg.startswith(b"DVDVIDEO-VMG"):
        raise DiscError("VIDEO_TS.IFO isn't a DVD-Video IFO")
    tt = _u32(vmg, 0xC4) * 2048
    count = _u16(vmg, tt)
    vts_cache: dict[int, bytes] = {}
    titles = []
    for i in range(count):
        e = tt + 8 + i * 12
        n_angles, n_ptts = _u8(vmg, e + 1), _u16(vmg, e + 2)
        vtsn, vts_ttn = _u8(vmg, e + 6), _u8(vmg, e + 7)
        try:
            vts = vts_cache.get(vtsn) or ifo(f"VTS_{vtsn:02d}_0.IFO")
        except DiscError:
            continue
        vts_cache[vtsn] = vts
        ptt = _u32(vts, 0xC8) * 2048
        pgci = _u32(vts, 0xCC) * 2048
        if vts_ttn < 1 or vts_ttn > _u16(vts, ptt):
            continue
        start = ptt + _u32(vts, ptt + 8 + (vts_ttn - 1) * 4)
        pgcns: list[int] = []
        for k in range(n_ptts):
            pgcn = _u16(vts, start + k * 4)
            if pgcn not in pgcns:
                pgcns.append(pgcn)
        duration, cells = 0.0, 0
        for pgcn in pgcns:
            if pgcn < 1 or pgcn > _u16(vts, pgci):
                continue
            pgc = pgci + _u32(vts, pgci + 8 + (pgcn - 1) * 8 + 4)
            duration += dvd_time(vts, pgc + 4)
            cells += _u8(vts, pgc + 3)
        titles.append(VideoTitle(
            index=i + 1, duration=duration, chapters=n_ptts,
            source_file=f"{i + 1:02d}", segment_map=f"1-{cells}" if cells > 1 else str(cells),
            name=f"Title {i + 1}" + (f" ({n_angles} angles)" if n_angles > 1 else "")))
    return titles


# ============================================================ Blu-ray MPLS parsing
@dataclass
class Playlist:
    number: int
    clips: list[str]
    duration: float
    chapter_times: list[float]


def parse_mpls(data: bytes, number: int = 0) -> Playlist:
    if data[:4] != b"MPLS":
        raise DiscError("not an MPLS playlist")
    pl, marks = _u32(data, 8), _u32(data, 12)
    n_items = _u16(data, pl + 6)
    pos = pl + 10
    clips, starts, ins = [], [], []
    total = 0.0
    for _ in range(n_items):
        length = _u16(data, pos)
        clip = data[pos + 2:pos + 7].decode("ascii", "replace")
        in_t, out_t = _u32(data, pos + 14), _u32(data, pos + 18)
        clips.append(clip)
        starts.append(total)
        ins.append(in_t)
        total += max(0, out_t - in_t) / 45000
        pos += 2 + length
    chapter_times = []
    if marks and marks + 6 <= len(data):
        for k in range(_u16(data, marks + 4)):
            m = marks + 6 + k * 14
            if m + 14 > len(data):
                break
            if data[m + 1] != 1:          # only entry marks are chapters
                continue
            item, stamp = _u16(data, m + 2), _u32(data, m + 4)
            if item < len(starts):
                t = starts[item] + max(0, stamp - ins[item]) / 45000
                if not chapter_times or t - chapter_times[-1] > 0.5:
                    chapter_times.append(round(t, 3))
    return Playlist(number, clips, total, chapter_times)


def read_bluray_titles(root: str, min_length: float = 0) -> list[VideoTitle]:
    pdir = find_child(find_child(root, "BDMV") or "", "PLAYLIST")
    if not pdir:
        raise DiscError("No BDMV/PLAYLIST folder")
    stream_dir = find_child(find_child(root, "BDMV") or "", "STREAM") or ""
    sizes = {n.split(".")[0]: s for n, s in hash_files(root, "bluray")} if stream_dir else {}
    seen, titles = set(), []
    for name in sorted(os.listdir(pdir)):
        if not name.lower().endswith(".mpls"):
            continue
        try:
            with open(os.path.join(pdir, name), "rb") as fh:
                p = parse_mpls(fh.read(), int(name[:5]))
        except (OSError, ValueError, struct.error, DiscError):
            continue
        key = tuple(p.clips)
        if p.duration < min_length or key in seen:
            continue                       # duplicates are usually decoy or menu copies
        seen.add(key)
        titles.append(VideoTitle(
            index=p.number, duration=p.duration,
            size=sum(sizes.get(c, 0) for c in dict.fromkeys(p.clips)),
            chapters=len(p.chapter_times), source_file=name.lower(),
            segment_map=",".join(str(int(c)) for c in p.clips if c.isdigit()),
            name=f"Playlist {name[:5]}", chapter_times=p.chapter_times))
    return titles
