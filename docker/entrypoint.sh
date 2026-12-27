#!/bin/sh
# Start Verity as the user who should own the files (PUID / PGID), with access to the
# drives that were passed in, and a config suited to a container on first start.
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = 0 ]; then
    getent group "$PGID" >/dev/null || groupadd -o -g "$PGID" verity
    getent passwd "$PUID" >/dev/null || useradd -o -u "$PUID" -g "$PGID" -d /config -M -s /sbin/nologin verity
    USER_NAME="$(getent passwd "$PUID" | cut -d: -f1)"
    # join the groups that own the drives (cdrom on most systems).  VERITY_DRIVE_GID names
    # them too, so a drive plugged in after the container started can be opened (hotplug)
    gids="$(echo "${VERITY_DRIVE_GID:-}" | tr ',' ' ')"
    for dev in /dev/sr* /dev/sg*; do
        [ -e "$dev" ] && gids="$gids $(stat -c %g "$dev")"
    done
    for gid in $(echo $gids | tr ' ' '\n' | sort -un); do
        [ "$gid" = 0 ] && continue
        name="$(getent group "$gid" | cut -d: -f1)"
        if [ -z "$name" ]; then
            name="drives$gid"
            groupadd -o -g "$gid" "$name"
        fi
        usermod -aG "$name" "$USER_NAME" 2>/dev/null || true
    done
    mkdir -p /config
    chown "$PUID:$PGID" /config
fi

# first start: container defaults; every start: settings given as environment variables
python3 - <<'PY'
import os
from verity.config import Config, CONFIG_FILE
first = not os.path.exists(CONFIG_FILE)
cfg = Config.load()
if first:
    cfg.output_dir, cfg.video_output_dir = "/music", "/videos"
# separate film and series libraries, when those folders are mapped
if os.path.isdir("/movies") and not cfg.video_movies_dir:
    cfg.video_movies_dir = "/movies"
if os.path.isdir("/shows") and not cfg.video_shows_dir:
    cfg.video_shows_dir = "/shows"
if first:
    cfg.eject_when_done = True
# auto-rip: the compose values are the starting point; after that the Queue tab's choice is kept
marker = os.path.join(os.path.dirname(CONFIG_FILE), ".auto-set")
if not os.path.exists(marker):
    for env, key in (("VERITY_AUTO_CD", "server_auto_cd"), ("VERITY_AUTO_VIDEO", "server_auto_video")):
        if os.environ.get(env):
            setattr(cfg, key, os.environ[env])
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    open(marker, "w").close()
for env, key, conv in (("VERITY_TOKEN", "server_token", str),
                       ("VERITY_MUSIC_DIR", "output_dir", str), ("VERITY_VIDEO_DIR", "video_output_dir", str),
                       ("VERITY_MOVIES_DIR", "video_movies_dir", str), ("VERITY_SHOWS_DIR", "video_shows_dir", str),
                       ("VERITY_DB_URL", "veritydb_url", str), ("VERITY_DISCOGS_TOKEN", "discogs_token", str),
                       ("TMDB_API_KEY", "tmdb_api_key", str),
                       ("VERITY_AI_URL", "ai_url", str),
                       ("VERITY_AI_VISION_MODEL", "ai_vision_model", str),
                       ("VERITY_AI_TEXT_MODEL", "ai_text_model", str),
                       ("VERITY_DISK_WRITES", "server_disk_writes", str),
                       ("VERITY_STAGING_DIR", "server_staging_dir", str)):
    if os.environ.get(env):
        setattr(cfg, key, conv(os.environ[env]))
cfg.server_host = "0.0.0.0"            # inside a container: reachable through the published port
os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
cfg.save()
key = os.environ.get("MAKEMKV_KEY", "").strip()
if key:
    d = os.path.expanduser("~/.MakeMKV")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "settings.conf")
    lines = []
    if os.path.exists(p):
        lines = [l for l in open(p, encoding="utf-8", errors="replace").read().splitlines()
                 if not l.startswith("app_Key")]
    lines.append(f'app_Key = "{key}"')
    open(p, "w", encoding="utf-8").write("\n".join(lines) + "\n")
PY
[ "$(id -u)" = 0 ] && chown -R "$PUID:$PGID" /config 2>/dev/null || true

if [ "$1" = "serve" ] || [ "$1" = "queue" ] || [ "$1" = "drives" ] || [ "$1" = "offset" ] \
   || [ "$1" = "info" ] || [ "$1" = "rip" ] || [ "$1" = "video" ] || [ "$1" = "split" ] \
   || [ "$1" = "--version" ]; then
    set -- verity "$@"
fi
if [ "$(id -u)" = 0 ]; then
    exec setpriv --reuid="$PUID" --regid="$PGID" --init-groups --reset-env -- \
        env HOME=/config XDG_CONFIG_HOME=/config PYTHONUNBUFFERED=1 PATH="$PATH" TZ="${TZ:-}" "$@"
fi
exec "$@"
