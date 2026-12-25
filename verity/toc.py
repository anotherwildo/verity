"""Disc table of contents, drive discovery and disc identifiers.

All sector positions in this module are logical block addresses (LBA):
sector 0 is the first sector of the program area, i.e. *without* the
150-sector (2 second) lead-in that MSF addresses and disc IDs include.
"""
from __future__ import annotations

import base64
import glob
import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field

FRAMES_PER_SECOND = 75
LEADIN = 150                 # 2-second pregap counted by MSF / disc IDs
DATA_TRACK_GAP = 11400       # lead-out + lead-in between sessions on enhanced CDs
BYTES_PER_SECTOR = 2352
SAMPLES_PER_SECTOR = 588     # stereo 16-bit samples (4 bytes each)


@dataclass
class Track:
    number: int
    start: int                   # LBA of index 01
    length: int                  # sectors
    audio: bool = True
    pre_emphasis: bool = False
    copy_permitted: bool = False
    isrc: str = ""
    pregap: int = 0              # sectors of index 00 directly before `start`
    indexes: list = field(default_factory=list)   # LBAs of index 02, 03, …

    @property
    def end(self) -> int:
        """Last sector of the track (inclusive)."""
        return self.start + self.length - 1

    @property
    def seconds(self) -> float:
        return self.length / FRAMES_PER_SECOND

    @property
    def duration_str(self) -> str:
        return msf(self.length, with_frames=False)


@dataclass
class TOC:
    tracks: list[Track]
    leadout: int                 # LBA of the lead-out (first sector after the last track)
    mcn: str = ""
    device: str = ""
    extra: dict = field(default_factory=dict)
    gaps_detected: bool = False

    # ---------------------------------------------------------------- helpers
    @property
    def audio_tracks(self) -> list[Track]:
        return [t for t in self.tracks if t.audio]

    @property
    def is_enhanced(self) -> bool:
        """Audio session followed by a data track (CD-Extra / Enhanced CD)."""
        return bool(self.tracks) and not self.tracks[-1].audio and self.tracks[0].audio

    @property
    def audio_leadout(self) -> int:
        """End of the audio session (what AccurateRip and MusicBrainz use)."""
        if self.is_enhanced:
            return self.tracks[-1].start - DATA_TRACK_GAP
        return self.leadout

    @property
    def has_htoa(self) -> bool:
        """True when audio is hidden before track 1 (track 1 starts after LBA 0)."""
        return bool(self.tracks) and self.tracks[0].audio and self.tracks[0].start > 0

    @property
    def htoa_length(self) -> int:
        """Sectors of hidden audio before track 1's index 01 (0 if none)."""
        return self.tracks[0].start if self.has_htoa else 0

    @property
    def total_seconds(self) -> float:
        return sum(t.seconds for t in self.audio_tracks)

    # ---------------------------------------------------------------- disc IDs
    def freedb_id(self) -> int:
        """CDDB / freedb / GnuDB disc ID (uses every track, data included)."""
        def digit_sum(n: int) -> int:
            return sum(int(c) for c in str(n))

        n = sum(digit_sum((t.start + LEADIN) // FRAMES_PER_SECOND) for t in self.tracks)
        t = (self.leadout + LEADIN) // FRAMES_PER_SECOND - \
            (self.tracks[0].start + LEADIN) // FRAMES_PER_SECOND
        return ((n % 0xFF) << 24) | (t << 8) | len(self.tracks)

    def musicbrainz_id(self) -> str:
        """MusicBrainz disc ID (audio session only)."""
        audio = self.audio_tracks
        first, last = audio[0].number, audio[-1].number
        offsets = [0] * 100
        offsets[0] = self.audio_leadout + LEADIN
        for t in audio:
            offsets[t.number] = t.start + LEADIN
        text = f"{first:02X}{last:02X}" + "".join(f"{o:08X}" for o in offsets)
        digest = hashlib.sha1(text.encode("ascii")).digest()
        return base64.b64encode(digest).decode("ascii") \
            .replace("+", ".").replace("/", "_").replace("=", "-")

    def musicbrainz_toc(self) -> str:
        """TOC string usable for MusicBrainz fuzzy lookups (?toc=...)."""
        audio = self.audio_tracks
        parts = [audio[0].number, audio[-1].number, self.audio_leadout + LEADIN]
        parts += [t.start + LEADIN for t in audio]
        return " ".join(str(p) for p in parts)

    def accuraterip_ids(self) -> tuple[int, int, int]:
        """(disc_id1, disc_id2, cddb_id) as used in AccurateRip URLs."""
        audio = self.audio_tracks
        id1 = id2 = 0
        for i, t in enumerate(audio, start=1):
            id1 += t.start
            id2 += max(t.start, 1) * i
        leadout = self.audio_leadout
        id1 += leadout
        id2 += leadout * (len(audio) + 1)
        return id1 & 0xFFFFFFFF, id2 & 0xFFFFFFFF, self.freedb_id()

    def accuraterip_url(self) -> str:
        id1, id2, cddb = self.accuraterip_ids()
        n = len(self.audio_tracks)
        return ("http://www.accuraterip.com/accuraterip/"
                f"{id1 & 0xF:x}/{(id1 >> 4) & 0xF:x}/{(id1 >> 8) & 0xF:x}/"
                f"dBAR-{n:03d}-{id1:08x}-{id2:08x}-{cddb:08x}.bin")


def msf(sectors: int, with_frames: bool = True) -> str:
    m, rem = divmod(sectors, 60 * FRAMES_PER_SECOND)
    s, f = divmod(rem, FRAMES_PER_SECOND)
    return f"{m:02d}:{s:02d}.{f:02d}" if with_frames else f"{m}:{s:02d}"


def msf_cue(sectors: int) -> str:
    m, rem = divmod(sectors, 60 * FRAMES_PER_SECOND)
    s, f = divmod(rem, FRAMES_PER_SECOND)
    return f"{m:02d}:{s:02d}:{f:02d}"


# ============================================================== drives
@dataclass
class Drive:
    device: str
    vendor: str = ""
    model: str = ""
    revision: str = ""

    @property
    def label(self) -> str:
        name = f"{self.vendor} {self.model}".strip() or "Unknown drive"
        return f"{name} ({self.device})"


def _read_sys(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def list_drives() -> list[Drive]:
    from . import platform as plat
    if plat.IS_MAC:
        return [Drive(f"drive:{i}", v, m, r) for i, v, m, r in plat.mac_drives()]
    if plat.IS_WIN:
        from . import windows
        return [Drive(*d) for d in windows.drives()]
    drives = []
    for dev in sorted(glob.glob("/dev/sr[0-9]*")):
        name = os.path.basename(dev)
        base = f"/sys/block/{name}/device"
        drives.append(Drive(dev, _read_sys(f"{base}/vendor"), _read_sys(f"{base}/model"),
                            _read_sys(f"{base}/rev")))
    if not drives and os.path.exists("/dev/cdrom"):
        drives.append(Drive(os.path.realpath("/dev/cdrom")))
    return drives


def paranoia_binary() -> str | None:
    """Prefer Monty's cdparanoia; fall back to libcdio's cd-paranoia (the one on macOS)."""
    from .platform import which
    return which("cdparanoia", "cd-paranoia")


def cd_device(device: str) -> str:
    """The device cdparanoia should open.  On macOS: the drive's current disk, unmounted
    (macOS mounts audio CDs itself, and a mounted disc can't be read directly)."""
    from . import platform as plat
    if not plat.IS_MAC:
        return device
    plat.unmount(device)
    return plat.resolve(device)


# ============================================================== TOC reading
_Q_LINE = re.compile(
    r"^\s*(\d+)\.\s+(\d+)\s+\[[^\]]*\]\s+(\d+)\s+\[[^\]]*\]\s+(\w+)\s+(\w+)\s+(\d+)")


def parse_paranoia_query(text: str) -> list[Track]:
    """Parse the table printed by ``cdparanoia -Q`` (audio tracks only)."""
    tracks = []
    for line in text.splitlines():
        m = _Q_LINE.match(line)
        if m:
            num, length, begin, copy, pre, _ch = m.groups()
            tracks.append(Track(int(num), int(begin), int(length), True,
                                pre.lower() == "yes", copy.lower() in ("yes", "ok")))
    return tracks


class TOCError(RuntimeError):
    pass


def read_windows_toc(device: str) -> TOC:
    """Windows gives the whole TOC, with the data tracks, flags, ISRCs and MCN."""
    from . import windows
    try:
        entries, leadout = windows.read_toc(device)
    except (OSError, ValueError) as exc:
        raise TOCError(f"No audio CD found in drive: {exc}")
    tracks = [Track(n, start, length, not ctl & 4, bool(ctl & 1) and not ctl & 4, bool(ctl & 2))
              for n, start, length, ctl in entries]
    if not any(t.audio for t in tracks):
        raise TOCError("No audio CD found in drive: this disc only has data")
    mcn, isrc = windows.read_codes(device, [t.number for t in tracks if t.audio])
    for t in tracks:
        t.isrc = isrc.get(t.number, "")
    toc = TOC(tracks, leadout, mcn, device)
    toc.extra["toc_source"] = "Windows"
    return toc


def read_toc(device: str) -> TOC:
    """Read the TOC, combining libdiscid (full TOC, ISRC, MCN) and cdparanoia
    (which tracks are audio, pre-emphasis flags)."""
    from .platform import IS_WIN, install_hint
    if IS_WIN and re.fullmatch(r"[A-Za-z]:", device):
        return read_windows_toc(device)
    binary = paranoia_binary()
    if not binary:
        raise TOCError(f"cdparanoia is not installed ({install_hint('cdparanoia')})")
    drive_name, device = device, cd_device(device)

    proc = subprocess.run([binary, "-d", device, "-Q"], capture_output=True, text=True,
                          timeout=120)
    audio = parse_paranoia_query(proc.stderr + proc.stdout)
    if not audio:
        msg = (proc.stderr or proc.stdout).strip().splitlines()
        raise TOCError("No audio CD found in drive" + (f": {msg[-1]}" if msg else ""))
    audio_by_num = {t.number: t for t in audio}

    try:
        import discid  # python-discid -> libdiscid
        disc = discid.read(device, features=[f for f in ("mcn", "isrc")
                                             if discid.has_feature(f)])
        tracks = []
        for dt in disc.tracks:
            start = dt.offset - LEADIN
            at = audio_by_num.get(dt.number)
            tracks.append(Track(dt.number, start, dt.sectors, at is not None,
                                at.pre_emphasis if at else False,
                                at.copy_permitted if at else False,
                                (getattr(dt, "isrc", "") or "").strip()))
        toc = TOC(tracks, disc.sectors - LEADIN, (getattr(disc, "mcn", "") or "").strip(),
                  drive_name)
        if toc.mcn.strip("0") == "":
            toc.mcn = ""
        toc.extra["toc_source"] = "libdiscid + cdparanoia"
        return toc
    except Exception as exc:  # libdiscid missing, or read failed: fall back
        leadout = audio[-1].start + audio[-1].length
        toc = TOC(audio, leadout, "", drive_name)
        toc.extra["toc_source"] = "cdparanoia only"
        toc.extra["toc_note"] = f"libdiscid unavailable ({exc.__class__.__name__}); " \
                                "data tracks, ISRC and MCN not read"
        return toc


# ============================================================ gap detection (cdrdao)
_MSF = re.compile(r"^(\d+):(\d+):(\d+)$")


def parse_msf(text: str) -> int:
    """'mm:ss:ff' -> sectors.  A plain integer is taken as a count of samples."""
    text = text.strip()
    m = _MSF.match(text)
    if m:
        mm, ss, ff = map(int, m.groups())
        return (mm * 60 + ss) * FRAMES_PER_SECOND + ff
    return int(text) // SAMPLES_PER_SECTOR


@dataclass
class GapInfo:
    audio: bool
    section_start: int           # LBA where the track's section (index 00) begins
    index01: int                 # LBA of index 01
    indexes: list
    isrc: str = ""


def parse_cdrdao_toc(text: str) -> tuple[list[GapInfo], str]:
    """Parse the TOC file written by ``cdrdao read-toc``.

    In that file every audio track is a slice of one data file whose sample
    positions equal disc LBAs.  ``START`` gives the length of the pre-gap (index 00)
    counted from the beginning of the track's section; ``INDEX`` lines are relative
    to index 01.
    """
    tracks: list[GapInfo] = []
    catalog = ""
    cur = None
    silence = 0
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        word = line.split()[0]
        if word == "CATALOG":
            catalog = line.split('"')[1] if '"' in line else ""
        elif word == "TRACK":
            cur = GapInfo(line.split()[1] == "AUDIO", -1, -1, [])
            tracks.append(cur)
            silence = 0
        elif cur is None:
            continue
        elif word == "ISRC" and '"' in line:
            cur.isrc = line.split('"')[1]
        elif word in ("SILENCE", "ZERO", "PREGAP"):
            # synthetic silence not read from the disc (e.g. track 1's 2-second lead-in)
            silence += parse_msf(line.split()[-1])
        elif word in ("FILE", "AUDIOFILE", "DATAFILE"):
            parts = re.findall(r'"[^"]*"|\S+', line)
            if cur.section_start < 0:
                cur.section_start = parse_msf(parts[2]) if len(parts) > 2 and word != "DATAFILE" else 0
        elif word == "START":
            arg = line.split()[1] if len(line.split()) > 1 else "0"
            cur.index01 = cur.section_start + max(0, parse_msf(arg) - silence)
        elif word == "INDEX":
            cur.indexes.append(parse_msf(line.split()[1]))
    for t in tracks:
        if t.index01 < 0:
            t.index01 = t.section_start
        t.indexes = [t.index01 + rel for rel in t.indexes]
    return tracks, catalog


def cdrdao_binary() -> str | None:
    from .platform import IS_WIN, which
    if IS_WIN:
        return None                    # its Windows version is long gone
    return which("cdrdao")


class GapDetector:
    """Runs ``cdrdao read-toc`` (which scans the Q sub-channel) and merges the
    pre-gaps, index marks, ISRCs and MCN it finds into a TOC.  Takes a few minutes."""

    def __init__(self, device: str):
        self.device = device
        self.proc: subprocess.Popen | None = None
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()

    def run(self, toc: TOC, progress=lambda frac, text: None) -> TOC:
        import tempfile
        binary = cdrdao_binary()
        if not binary:
            from .platform import install_hint
            raise TOCError(f"Gap detection needs cdrdao ({install_hint('cdrdao')})")
        with tempfile.TemporaryDirectory(prefix="verity-gaps-") as tmp:
            toc_file = os.path.join(tmp, "disc.toc")
            from . import platform as plat
            dev = self.device
            if plat.IS_MAC:
                plat.unmount(dev)
                dev = plat.cdrdao_device(dev)
            cmd = [binary, "read-toc", "--device", dev, "--datafile", "data.wav", toc_file]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, errors="replace", bufsize=1)
            n = max(1, len(toc.tracks))
            tail = []
            for line in self.proc.stdout:
                tail = (tail + [line.strip()])[-4:]
                m = re.search(r"Analyzing track (\d+)", line)
                if m:
                    k = int(m.group(1))
                    progress((k - 1) / n, f"Detecting gaps: track {k} of {n}")
            rc = self.proc.wait()
            if self.cancelled:
                raise TOCError("Gap detection cancelled")
            if rc != 0 or not os.path.exists(toc_file):
                raise TOCError("cdrdao failed: " + " | ".join(t for t in tail if t))
            with open(toc_file, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        apply_gaps(toc, text)
        progress(1.0, "Gap detection finished")
        return toc


def apply_gaps(toc: TOC, cdrdao_text: str) -> TOC:
    infos, catalog = parse_cdrdao_toc(cdrdao_text)
    if len(infos) != len(toc.tracks):
        raise TOCError(f"cdrdao found {len(infos)} tracks, TOC has {len(toc.tracks)}")
    for t, g in zip(toc.tracks, infos):
        if abs(g.index01 - t.start) > 2:          # disagreement: trust the TOC, skip track
            continue
        t.pregap = max(0, t.start - g.section_start)
        if t.number > toc.tracks[0].number:
            prev = toc.tracks[toc.tracks.index(t) - 1]
            t.pregap = min(t.pregap, max(0, t.start - prev.start))
        t.indexes = [i for i in g.indexes if t.start < i <= t.end]
        if g.isrc and not t.isrc:
            t.isrc = g.isrc
    if catalog and not toc.mcn and catalog.strip("0"):
        toc.mcn = catalog
    toc.gaps_detected = True
    return toc


def eject(device: str) -> None:
    from . import platform as plat
    if plat.IS_MAC or plat.IS_WIN:
        plat.eject(device)
        return
    if shutil.which("eject"):
        subprocess.run(["eject", device], capture_output=True)
