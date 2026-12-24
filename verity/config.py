"""User settings, stored as JSON in ~/.config/verity/config.json (%APPDATA%\\verity on Windows)."""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field, fields

def _home_for(var: str, windows_var: str, fallback: str) -> str:
    base = os.environ.get(var) or (os.environ.get(windows_var) if sys.platform == "win32" else None)
    return os.path.join(base or os.path.expanduser(fallback), "verity")


CONFIG_DIR = _home_for("XDG_CONFIG_HOME", "APPDATA", "~/.config")
CACHE_DIR = _home_for("XDG_CACHE_HOME", "LOCALAPPDATA", "~/.cache")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

# Old addresses of the Verity rip database, and where it lives now.
MOVED_DB_URLS = {
    "https://verity-db.wildos-world.workers.dev": "https://verity-db.williammaitland.net",
}


def default_user_dir(kind: str, fallback: str) -> str:
    if sys.platform == "win32":
        return os.path.normpath(os.path.expanduser(fallback))
    if sys.platform == "darwin":
        return os.path.expanduser({"VIDEOS": "~/Movies"}.get(kind, fallback))
    try:
        import subprocess
        out = subprocess.run(["xdg-user-dir", kind], capture_output=True, text=True,
                             timeout=3).stdout.strip()
        if out and out != os.path.expanduser("~"):
            return out
    except Exception:
        pass
    return os.path.expanduser(fallback)


def default_music_dir() -> str:
    return default_user_dir("MUSIC", "~/Music")


@dataclass
class Config:
    device: str = ""
    # drive offsets, keyed by "VENDOR MODEL" so several drives can be remembered
    drive_offsets: dict = field(default_factory=dict)

    output_dir: str = field(default_factory=default_music_dir)
    naming: str = "%albumartist%/%year% - %album%/%disc%%tracknumber% - %title%"
    naming_various: str = "Various Artists/%year% - %album%/%disc%%tracknumber% - %artist% - %title%"

    output_format: str = "flac"          # flac | wav | both
    flac_level: int = 8

    test_and_copy: bool = True           # rip each track twice and compare CRCs
    max_attempts: int = 4                # total passes allowed before giving up on a match
    skip_copy_if_accurate: bool = False  # AccurateRip match on test pass is proof enough
    never_skip_retries: int = 20         # cdparanoia --never-skip retries (0 = default)
    abort_on_skip: bool = False
    read_speed: int = 0                  # 0 = drive default

    detect_gaps: bool = True             # scan pre-gaps/indexes with cdrdao (a few minutes)
    rip_htoa: bool = True                # rip hidden audio before track 1 when present
    accuraterip: bool = True
    use_gnudb: bool = True
    discogs_token: str = ""
    # ---- background service (verity serve)
    server_host: str = "127.0.0.1"       # 0.0.0.0 to reach it from other computers
    server_port: int = 8642
    server_token: str = ""               # generated on first start
    server_auto_cd: str = "matched"      # off | matched | always: queue CDs when inserted
    server_auto_video: str = "matched"   # same for DVD / Blu-ray
    server_disk_writes: str = "staged"   # staged | serial | parallel (several rips, one disk)
    server_writers_per_disk: int = 1     # rips writing to one disk at the same time
    server_staging_dir: str = ""         # "" = staging/ next to the settings
    queue_server: str = ""               # Queue tab: service address ("" = this computer)
    queue_token: str = ""                # Queue tab: its token ("" = this computer's)
    tracks_to_mkv: bool = False          # Tracks tab: save MP4/AVI… edits as MKV
    # ---- vinyl & tape
    vinyl_input: str = ""                # PipeWire node name
    vinyl_rate: int = 96000
    vinyl_kind: str = "vinyl"            # vinyl | cassette | reel | dat
    vinyl_format: str = "flac"           # flac | wav | both
    vinyl_declick: bool = False
    vinyl_dir: str = ""                  # where side recordings go ("" = Music/Verity recordings)              # optional, for searching Discogs by name
    embed_cover: bool = True
    cover_size: str = "500"              # 250 | 500 | 1200 | full
    save_cover_file: bool = True
    write_log: bool = True
    write_cue: bool = True
    write_m3u: bool = True
    eject_when_done: bool = True

    # ---- video discs (DVD / Blu-ray / UHD)
    video_output_dir: str = field(default_factory=lambda: default_user_dir("VIDEOS", "~/Videos"))
    video_movies_dir: str = ""           # movies go here when set (else video_output_dir)
    video_shows_dir: str = ""            # TV series go here when set (else video_output_dir)
    video_backend: str = "auto"          # auto | makemkv | ffmpeg
    video_min_length: int = 120          # seconds; shorter titles are ignored
    video_deep_check: bool = False       # decode every rip with FFmpeg to look for errors
    video_write_nfo: bool = True         # Jellyfin / Kodi .nfo files
    video_box_art: bool = True           # fetch box art / poster, save poster.jpg, embed it
    video_retry_suspicious: bool = True  # re-rip titles with read errors and compare
    video_retry_max: int = 2             # extra rips at most

    video_player: str = "system"         # system | mpv | vlc | ffplay (for ▶ Play)

    # ---- Verity rip database (checksums of DVD / Blu-ray rips, like AccurateRip)
    veritydb_url: str = ""               # e.g. https://verity-db.williammaitland.net
    veritydb_submit: bool = False        # share checksums of good rips (opt-in)
    veritydb_install: str = ""           # random id, generated on first use
    video_rip_extras: bool = True        # rip extras (TheDiscDB's, or titles that aren't episodes)
    # AI naming (Ollama): after ripping a disc no database knows, a local model checks which
    # title is which episode or extra.  Empty models = the best one installed.
    ai_naming: bool = False
    ai_url: str = ""                     # "" = $OLLAMA_URL or http://127.0.0.1:11434
    ai_vision_model: str = ""            # e.g. qwen2.5vl:7b, gemma3:4b
    ai_text_model: str = ""              # e.g. qwen3:8b; "" = the vision model
    ai_min_confidence: float = 0.7       # below this the guess stays and the log says why
    tmdb_api_key: str = ""               # optional, for discs TheDiscDB doesn't know
    audio_keep: str = "auto"             # disc audio: auto | flac | original
    keep_audio_langs: str = ""           # Tracks tab: "eng, jpn"
    keep_sub_langs: str = ""

    theme: str = "system"                # system | light | dark

    # ---- automation
    auto_detect_media: bool = True       # notice inserted discs, open the right tab, read them
    clear_on_eject: bool = True          # empty the window when the disc comes out
    auto_rip_cd: str = "off"             # off | matched | always
    auto_rip_video: str = "off"          # off | matched | always

    def offset_for(self, drive_key: str) -> int | None:
        v = self.drive_offsets.get(drive_key)
        return None if v is None else int(v)

    @classmethod
    def load(cls) -> "Config":
        try:
            with open(CONFIG_FILE, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return cls()
        names = {f.name for f in fields(cls)}
        cfg = cls(**{k: v for k, v in raw.items() if k in names})
        # The rip database moved to its own address in 1.6.3; follow it.
        if cfg.veritydb_url.rstrip("/") in MOVED_DB_URLS:
            cfg.veritydb_url = MOVED_DB_URLS[cfg.veritydb_url.rstrip("/")]
        return cfg

    def save(self) -> None:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(self), fh, indent=2)
        os.replace(tmp, CONFIG_FILE)
