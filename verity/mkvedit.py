"""Remove unwanted audio and subtitle tracks from MKV files, losslessly, with mkvmerge.

Nothing is re-encoded: mkvmerge copies the tracks you keep into a new file (chapters,
tags and attachments come along), which then replaces the original.  If the file was
ripped by Verity, its line in the disc's .sha256 file is updated and a note is added to
the disc's log, so `sha256sum -c` keeps working.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime

LANG_NAMES = {
    "eng": "English", "en": "English", "fre": "French", "fra": "French", "fr": "French",
    "spa": "Spanish", "es": "Spanish", "ger": "German", "deu": "German", "de": "German",
    "ita": "Italian", "it": "Italian", "jpn": "Japanese", "ja": "Japanese",
    "por": "Portuguese", "pt": "Portuguese", "chi": "Chinese", "zho": "Chinese",
    "zh": "Chinese", "kor": "Korean", "ko": "Korean", "rus": "Russian", "ru": "Russian",
    "dut": "Dutch", "nld": "Dutch", "nl": "Dutch", "swe": "Swedish", "sv": "Swedish",
    "dan": "Danish", "da": "Danish", "nor": "Norwegian", "no": "Norwegian",
    "fin": "Finnish", "fi": "Finnish", "pol": "Polish", "pl": "Polish", "cze": "Czech",
    "ces": "Czech", "cs": "Czech", "hun": "Hungarian", "hu": "Hungarian", "tur": "Turkish",
    "tr": "Turkish", "gre": "Greek", "ell": "Greek", "el": "Greek", "heb": "Hebrew",
    "he": "Hebrew", "ara": "Arabic", "ar": "Arabic", "hin": "Hindi", "hi": "Hindi",
    "tha": "Thai", "th": "Thai", "und": "Undetermined",
}
# ISO 639-2 bibliographic/terminologic and 639-1 codes that mean the same language
_SAME = [{"eng", "en"}, {"fre", "fra", "fr"}, {"ger", "deu", "de"}, {"spa", "es"},
         {"ita", "it"}, {"jpn", "ja"}, {"por", "pt"}, {"chi", "zho", "zh"}, {"kor", "ko"},
         {"rus", "ru"}, {"dut", "nld", "nl"}, {"swe", "sv"}, {"dan", "da"}, {"nor", "no"},
         {"fin", "fi"}, {"pol", "pl"}, {"cze", "ces", "cs"}, {"hun", "hu"}, {"tur", "tr"},
         {"gre", "ell", "el"}, {"heb", "he"}, {"ara", "ar"}, {"hin", "hi"}, {"tha", "th"}]


class EditError(RuntimeError):
    pass


def lang_key(code: str) -> str:
    """Normalise 'fre', 'fra', 'fr', 'fr-CA' to one key."""
    c = (code or "und").lower().split("-")[0]
    for group in _SAME:
        if c in group:
            return sorted(group)[0]
    return c


def lang_name(code: str) -> str:
    c = (code or "und").lower()
    return LANG_NAMES.get(c) or LANG_NAMES.get(c.split("-")[0]) or code


@dataclass
class MkvTrack:
    id: int
    type: str                   # video | audio | subtitles
    codec: str
    language: str = "und"
    name: str = ""
    default: bool = False
    forced: bool = False
    channels: int = 0
    keep: bool = True

    def describe(self) -> str:
        bits = [self.codec]
        if self.channels:
            bits.append({1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(self.channels,
                                                                       f"{self.channels} ch"))
        if self.name:
            bits.append(f"“{self.name}”")
        if self.forced:
            bits.append("forced")
        return ", ".join(bits)


@dataclass
class MkvFile:
    path: str
    tracks: list[MkvTrack] = field(default_factory=list)
    duration: float = 0.0

    @property
    def removable(self) -> list[MkvTrack]:
        return [t for t in self.tracks if t.type in ("audio", "subtitles")]


def mkvmerge_binary() -> str | None:
    return shutil.which("mkvmerge")


def read_file(path: str) -> MkvFile:
    exe = mkvmerge_binary()
    if not exe:
        raise EditError("mkvmerge not found. Install mkvtoolnix (sudo dnf install mkvtoolnix).")
    r = subprocess.run([exe, "-J", path], capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise EditError(f"mkvmerge couldn't read {os.path.basename(path)}")
    if not (data.get("container") or {}).get("recognized", True) or "tracks" not in data:
        msg = "; ".join(data.get("errors") or []) or "not a Matroska file"
        raise EditError(f"{os.path.basename(path)}: {msg}")
    f = MkvFile(path)
    dur = ((data.get("container") or {}).get("properties") or {}).get("duration")
    f.duration = (dur or 0) / 1e9
    for t in data["tracks"]:
        p = t.get("properties") or {}
        f.tracks.append(MkvTrack(
            id=int(t["id"]), type=t.get("type", ""), codec=t.get("codec", ""),
            language=p.get("language_ietf") or p.get("language") or "und",
            name=p.get("track_name") or "", default=bool(p.get("default_track")),
            forced=bool(p.get("forced_track")), channels=int(p.get("audio_channels") or 0)))
    return f


def keep_languages(f: MkvFile, audio: set[str], subs: set[str],
                   keep_commentary: bool = False) -> None:
    """Tick tracks by language.  Empty set = leave that type alone.  Each file keeps at
    least one audio track even if none matches."""
    a_keys = {lang_key(x) for x in audio}
    s_keys = {lang_key(x) for x in subs}
    for t in f.tracks:
        if t.type == "audio" and a_keys:
            t.keep = lang_key(t.language) in a_keys and (keep_commentary or not is_commentary(t))
        elif t.type == "subtitles" and s_keys:
            t.keep = lang_key(t.language) in s_keys
    audio_tracks = [t for t in f.tracks if t.type == "audio"]
    if audio_tracks and not any(t.keep for t in audio_tracks):
        audio_tracks[0].keep = True


def is_commentary(t: MkvTrack) -> bool:
    return "comment" in t.name.lower()


def plan_text(f: MkvFile) -> str:
    gone = [t for t in f.removable if not t.keep]
    return ", ".join(f"{t.type[:-1] if t.type.endswith('s') else t.type} {t.id} "
                     f"({lang_name(t.language)})" for t in gone)


def remux(f: MkvFile, backup: bool = False, progress=lambda frac: None,
          records: bool = True) -> str:
    """Write a copy without the unticked tracks and put it in place of the original.
    Returns the SHA-256 of the new file (or '' with records=False, where nothing is
    hashed because the caller does that itself)."""
    exe = mkvmerge_binary()
    if not exe:
        raise EditError("mkvmerge not found. Install mkvtoolnix.")
    if not any(not t.keep for t in f.removable):
        raise EditError("Nothing to remove.")
    if not any(t.keep for t in f.tracks if t.type in ("video", "audio")):
        raise EditError("At least one video or audio track has to stay.")
    keep_a = [str(t.id) for t in f.tracks if t.type == "audio" and t.keep]
    keep_s = [str(t.id) for t in f.tracks if t.type == "subtitles" and t.keep]
    tmp = f.path + ".verity-edit.mkv"
    cmd = [exe, "--gui-mode", "-o", tmp]
    cmd += ["--audio-tracks", ",".join(keep_a)] if keep_a else ["--no-audio"]
    cmd += ["--subtitle-tracks", ",".join(keep_s)] if keep_s else ["--no-subtitles"]
    # if the default audio/subtitle track is removed, make the first kept one the default
    for typ, kept in (("audio", keep_a), ("subtitles", keep_s)):
        tracks = [t for t in f.tracks if t.type == typ]
        if kept and not any(t.default and t.keep for t in tracks) and any(t.default for t in tracks):
            cmd += ["--default-track-flag", f"{kept[0]}:1"]
    cmd.append(f.path)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace")
    out = []
    for line in proc.stdout:
        out.append(line.strip())
        if line.startswith("#GUI#progress"):
            try:
                progress(int(line.split()[-1].rstrip("%")) / 100)
            except ValueError:
                pass
    rc = proc.wait()
    if rc >= 2 or not os.path.exists(tmp):          # 1 = warnings only
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise EditError("mkvmerge failed: " + " ".join(l for l in out if "rror" in l)[-400:])
    removed = plan_text(f)
    if backup:
        os.replace(f.path, unique_name(f.path + ".orig"))
    os.replace(tmp, f.path)
    if not records:
        progress(1.0)
        return ""
    digest = sha256(f.path)
    update_records(f.path, digest, removed)
    progress(1.0)
    return digest


def match_tracks(streams, tracks: list[MkvTrack]) -> dict[int, int]:
    """Pair the tracks of a ripped file with the streams listed before ripping:
    {mkv track id: stream index}.  Streams come out in the same order, so pairing goes
    forward by type and language; a track that can't be paired is left out of the
    result, and so is always kept.  (Channel counts aren't compared: a disc's metadata
    and the written track don't always agree on them.)"""
    mapping, j = {}, 0
    streams = list(streams)
    for t in tracks:
        for k in range(j, len(streams)):
            s = streams[k]
            if s.type == t.type and lang_key(s.language) == lang_key(t.language):
                mapping[t.id] = s.index
                j = k + 1
                break
    return mapping


def unique_name(path: str) -> str:
    n, out = 1, path
    while os.path.exists(out):
        n += 1
        out = f"{path}{n}"
    return out


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def update_records(path: str, digest: str, removed: str) -> list[str]:
    """Find the Verity .sha256 file that lists this file (in its folder or up to three
    levels above), update the hash there and note the change in the matching .log."""
    changed = []
    d = os.path.dirname(os.path.abspath(path))
    for _ in range(4):
        for name in sorted(os.listdir(d)):
            if not name.endswith(".sha256"):
                continue
            sums = os.path.join(d, name)
            rel = os.path.relpath(path, d)
            with open(sums, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            hit = False
            for i, line in enumerate(lines):
                old, sep, fname = line.partition("  ")
                if sep and fname == rel:
                    lines[i] = f"{digest}  {rel}"
                    hit = True
            if not hit:
                continue
            with open(sums, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            changed.append(sums)
            log = sums[:-7] + ".log"
            if os.path.exists(log):
                with open(log, "a", encoding="utf-8") as fh:
                    fh.write(f"\nTracks edited {datetime.now():%d %B %Y, %H:%M}: {rel}\n"
                             f"     Removed               {removed}\n"
                             f"     New SHA-256           {digest}\n")
                changed.append(log)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return changed
