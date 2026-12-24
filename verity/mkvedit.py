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
    container: str = "matroska"      # matroska, or what ffprobe calls the format (mp4, avi…)

    @property
    def is_matroska(self) -> bool:
        return self.container == "matroska"

    @property
    def removable(self) -> list[MkvTrack]:
        return [t for t in self.tracks if t.type in ("audio", "subtitles")]


def mkvmerge_binary() -> str | None:
    return shutil.which("mkvmerge")


# Files other than MKV are read with ffprobe and rewritten with FFmpeg (stream copy), keeping
# their own format or converting to MKV.
MKV_EXTS = (".mkv", ".mka", ".mk3d")
VIDEO_EXTS = MKV_EXTS + (".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".mts", ".webm",
                         ".wmv", ".asf", ".flv", ".mpg", ".mpeg", ".vob", ".ogm", ".3gp")
_FFMPEG_MUXER = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".avi": "avi", ".ts": "mpegts",
                 ".m2ts": "mpegts", ".mts": "mpegts", ".webm": "webm", ".wmv": "asf",
                 ".asf": "asf", ".flv": "flv", ".mpg": "mpeg", ".mpeg": "mpeg", ".vob": "vob",
                 ".ogm": "ogg", ".3gp": "3gp"}


def read_file(path: str) -> MkvFile:
    if not path.lower().endswith(MKV_EXTS):
        return read_other(path)
    exe = mkvmerge_binary()
    if not exe:
        from .platform import install_hint
        raise EditError(f"mkvmerge not found. Install mkvtoolnix ({install_hint('mkvtoolnix')}).")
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


def read_other(path: str) -> MkvFile:
    """An MP4, AVI, TS… file, read with ffprobe.  Track ids are FFmpeg's stream indexes."""
    if not shutil.which("ffprobe"):
        raise EditError("ffprobe not found. Install FFmpeg to edit files that aren't MKV.")
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                       capture_output=True, text=True, timeout=120)
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        data = {}
    if not data.get("streams"):
        raise EditError(f"{os.path.basename(path)}: not a video file FFmpeg can read")
    fmt = data.get("format") or {}
    ext = os.path.splitext(path)[1].lower()
    f = MkvFile(path, container=_FFMPEG_MUXER.get(ext, (fmt.get("format_name") or "?").split(",")[0]))
    try:
        f.duration = float(fmt.get("duration") or 0)
    except ValueError:
        pass
    kinds = {"video": "video", "audio": "audio", "subtitle": "subtitles"}
    for s in data["streams"]:
        typ = kinds.get(s.get("codec_type", ""))
        if not typ:
            continue
        if typ == "video" and (s.get("disposition") or {}).get("attached_pic"):
            continue                                  # cover art in an MP4: kept as video
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        disp = s.get("disposition") or {}
        handler = tags.get("handler_name", "")
        name = tags.get("title") or ("" if handler.lower().endswith("handler") else handler)
        f.tracks.append(MkvTrack(
            id=int(s["index"]), type=typ, codec=s.get("codec_name", ""),
            language=tags.get("language") or "und", name=name,
            default=bool(disp.get("default")), forced=bool(disp.get("forced")),
            channels=int(s.get("channels") or 0)))
    return f


def remux_other(f: MkvFile, backup: bool = False, progress=lambda frac: None,
                to_mkv: bool = False) -> str:
    """FFmpeg stream copy without the unticked tracks; same format, or MKV.  Returns the
    path of the new file (the original is replaced, or renamed .orig with backup)."""
    if not shutil.which("ffmpeg"):
        raise EditError("ffmpeg not found. Install FFmpeg to edit files that aren't MKV.")
    if not any(not t.keep for t in f.removable) and not to_mkv:
        raise EditError("Nothing to remove.")
    if not any(t.keep for t in f.tracks if t.type in ("video", "audio")):
        raise EditError("At least one video or audio track has to stay.")
    base, ext = os.path.splitext(f.path)
    out_ext = ".mkv" if to_mkv else ext
    tmp = base + ".verity-edit" + out_ext
    kept = [t for t in f.tracks if t.keep]
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-progress", "pipe:1", "-fflags", "+genpts",
           "-i", f.path]
    for t in kept:
        cmd += ["-map", f"0:{t.id}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]
    # keep a default audio / subtitle track if the default one was removed
    for typ, spec in (("audio", "a"), ("subtitles", "s")):
        tracks = [t for t in f.tracks if t.type == typ]
        k = [t for t in kept if t.type == typ]
        if k and any(t.default for t in tracks) and not any(t.default for t in k):
            cmd += [f"-disposition:{spec}:0", "default"]
    if to_mkv:
        cmd += ["-f", "matroska"]
    else:
        cmd += ["-f", f.container]
        if f.container in ("mp4", "mov", "3gp"):
            cmd += ["-movflags", "+faststart"]
    cmd.append(tmp)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            errors="replace")
    for line in proc.stdout:
        if line.startswith("out_time_us=") and f.duration:
            try:
                progress(min(int(line.split("=")[1]) / 1e6 / f.duration, 0.99))
            except ValueError:
                pass
    err = proc.stderr.read()
    if proc.wait() != 0 or not os.path.exists(tmp):
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise EditError("ffmpeg failed: " + err.strip()[-400:])
    removed = plan_text(f)
    final = base + out_ext
    if backup:
        os.replace(f.path, unique_name(f.path + ".orig"))
    elif final != f.path:
        os.unlink(f.path)                          # converted: the MKV takes its place
    n = 2
    while final != f.path and os.path.exists(final):
        final = f"{base} ({n}){out_ext}"
        n += 1
    os.replace(tmp, final)
    update_records(final, sha256(final), removed + (" (converted to MKV)" if to_mkv else ""))
    progress(1.0)
    return final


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
            rel = os.path.relpath(path, d).replace(os.sep, "/")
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
