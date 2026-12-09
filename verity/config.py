"""User settings, stored as JSON in ~/.config/verity/config.json."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                          "verity")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")


def default_music_dir() -> str:
    try:
        import subprocess
        out = subprocess.run(["xdg-user-dir", "MUSIC"], capture_output=True, text=True,
                             timeout=3).stdout.strip()
        if out and out != os.path.expanduser("~"):
            return out
    except Exception:
        pass
    return os.path.expanduser("~/Music")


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
    embed_cover: bool = True
    cover_size: str = "500"              # 250 | 500 | 1200 | full
    save_cover_file: bool = True
    write_log: bool = True
    write_cue: bool = True
    write_m3u: bool = True
    eject_when_done: bool = True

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
        return cls(**{k: v for k, v in raw.items() if k in names})

    def save(self) -> None:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(asdict(self), fh, indent=2)
        os.replace(tmp, CONFIG_FILE)
