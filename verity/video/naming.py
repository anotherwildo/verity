"""Jellyfin-style names, MKV tags and .nfo files.

  Movies:  Title (Year)/Title (Year).mkv
           Title (Year)/extras/<name>.mkv            (or "deleted scenes", "trailers", …)
  Series:  Show (Year)/Season 01/Show S01E01 - Episode Name.mkv
           Show (Year)/Season 01/extras/<name>.mkv
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from xml.sax.saxutils import escape

from .. import __version__
from .identify import Identity, TitlePlan

BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe(name: str) -> str:
    s = BAD.sub(lambda m: " -" if m.group() == ":" else "", name or "")
    s = re.sub(r"\s+", " ", s).strip().rstrip(".")
    return s or "Untitled"


def show_folder(ident: Identity) -> str:
    if ident.folder:
        return ident.folder
    base = safe(ident.title or "Unknown")
    return f"{base} ({ident.year})" if ident.year else base


def library_dir(cfg, ident: Identity) -> str:
    """Where this disc goes: the movies or TV shows folder, if set, else the video folder."""
    d = cfg.video_shows_dir if ident.is_series else cfg.video_movies_dir
    return d or cfg.video_output_dir


def library_attr(cfg, ident: Identity) -> str:
    """The setting library_dir() used (for code that swaps it for a staging folder)."""
    if ident.is_series and cfg.video_shows_dir:
        return "video_shows_dir"
    if not ident.is_series and cfg.video_movies_dir:
        return "video_movies_dir"
    return "video_output_dir"


def existing_folder(base: str, name: str) -> str:
    """The library's own folder for this title if it already has one: same name in any
    case, or with Jellyfin/Plex id tags ("Doctor Who (1963) {tvdb-761481}").  Otherwise
    the new name."""
    try:
        entries = [e for e in os.listdir(base) if os.path.isdir(os.path.join(base, e))]
    except OSError:
        return name
    low = name.lower()
    for e in entries:
        if e.lower() == low:
            return e
    for e in sorted(entries):
        if e.lower().startswith((low + " {", low + " [")):
            return e
    return name


def relative_path(ident: Identity, plan: TitlePlan, title_index: int) -> str:
    top = show_folder(ident)
    if ident.is_series:
        season = plan.season or ident.season or 1
        sdir = os.path.join(top, f"Season {season:02d}")
        if plan.kind == "episode":
            ep = f"S{season:02d}E{plan.episode:02d}"
            if plan.last_episode > plan.episode:
                ep += f"-E{plan.last_episode:02d}"
            name = f"{safe(ident.title)} {ep}"
            if plan.name:
                name += f" - {safe(plan.name)}"
            return os.path.join(sdir, name + ".mkv")
        if plan.kind == "extra":
            return os.path.join(sdir, plan.extra_folder,
                                safe(plan.name or f"Extra {title_index}") + ".mkv")
        return os.path.join(sdir, f"{safe(ident.title)} title {title_index}.mkv")
    if plan.kind == "main":
        return os.path.join(top, top + ".mkv")
    if plan.kind == "extra":
        return os.path.join(top, plan.extra_folder,
                            safe(plan.name or f"Extra {title_index}") + ".mkv")
    return os.path.join(top, f"{top} title {title_index}.mkv")


def unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


# ============================================================ MKV tags
def display_title(ident: Identity, plan: TitlePlan) -> str:
    if plan.kind == "main":
        return ident.title
    if plan.kind == "episode":
        return plan.name or f"Episode {plan.episode}"
    return plan.name or ident.title


def tags_xml(ident: Identity, plan: TitlePlan, extra: dict | None = None) -> str:
    """Matroska global tags.  Episodes get a level-70 collection (the show) and a level-60
    season, as the Matroska tagging guidelines describe."""
    def simple(name, value):
        return (f"      <Simple><Name>{escape(name)}</Name>"
                f"<String>{escape(str(value))}</String></Simple>\n") if value not in ("", None, 0) else ""

    out = ['<?xml version="1.0" encoding="UTF-8"?>\n<Tags>\n']
    if ident.is_series and plan.kind == "episode":
        out.append('  <Tag>\n    <Targets><TargetTypeValue>70</TargetTypeValue></Targets>\n'
                   + simple("TITLE", ident.title) + simple("DATE_RELEASED", ident.year)
                   + simple("TMDB", f"tv/{ident.tmdb_id}" if ident.tmdb_id else "")
                   + "  </Tag>\n")
        out.append('  <Tag>\n    <Targets><TargetTypeValue>60</TargetTypeValue></Targets>\n'
                   + simple("PART_NUMBER", plan.season) + "  </Tag>\n")
        body = (simple("TITLE", display_title(ident, plan)) + simple("PART_NUMBER", plan.episode))
    else:
        body = (simple("TITLE", display_title(ident, plan))
                + simple("DATE_RELEASED", ident.year if plan.kind == "main" else "")
                + simple("TMDB", f"movie/{ident.tmdb_id}" if ident.tmdb_id and not ident.is_series else "")
                + simple("IMDB", ident.imdb_id))
    body += simple("ENCODER_SETTINGS", f"Verity {__version__}")
    for k, v in (extra or {}).items():
        body += simple(k, v)
    out.append('  <Tag>\n    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>\n'
               + body + "  </Tag>\n</Tags>\n")
    return "".join(out)


def tag_mkv(path: str, ident: Identity, plan: TitlePlan, extra: dict | None = None,
            cover_path: str = "") -> str:
    """Write the segment title, global tags and (optionally) the cover attachment in place.
    Returns '' or an error message."""
    if not shutil.which("mkvpropedit"):
        return "mkvpropedit not found (install mkvtoolnix); file left untagged"
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8") as fh:
        fh.write(tags_xml(ident, plan, extra))
        tmp = fh.name
    try:
        cmd = ["mkvpropedit", path, "--edit", "info", "--set",
               f"title={display_title(ident, plan)}", "--tags", f"global:{tmp}"]
        if cover_path:
            # Matroska's convention: an attachment called cover.jpg / cover.png is the cover
            ext = os.path.splitext(cover_path)[1]
            cmd += ["--attachment-name", f"cover{ext}", "--attachment-mime-type",
                    "image/png" if ext == ".png" else "image/jpeg",
                    "--add-attachment", cover_path]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        return "" if r.returncode in (0, 1) else (r.stdout + r.stderr).strip()[-300:]
    finally:
        os.unlink(tmp)


# ============================================================ box art files
def write_box_art(base_dir: str, ident: Identity, plans) -> list[str]:
    """poster.jpg in the movie or show folder (left alone if one is there), and for a
    single-season disc set whose box names that season, in the season folder too."""
    if not ident.cover:
        return []
    ext = ".png" if "png" in ident.cover_mime else ".jpg"
    show = os.path.join(base_dir, show_folder(ident))
    targets = [os.path.join(show, "poster" + ext)]
    if ident.is_series:
        seasons = {p.season or ident.season for p in plans if p.kind != "skip"}
        label = f"{ident.release} {ident.disc_name}".lower()
        if len(seasons) == 1 and "season" in label and "complete" not in label:
            s = seasons.pop()
            targets.append(os.path.join(show, f"Season {s:02d}", "poster" + ext))
    written = []
    for t in targets:
        if os.path.exists(t) or not os.path.isdir(os.path.dirname(t)):
            continue
        with open(t, "wb") as fh:
            fh.write(ident.cover)
        written.append(t)
    return written


# ============================================================ .nfo files (Jellyfin / Kodi)
def _nfo(root: str, fields: list[tuple[str, object]], tmdb: str = "", imdb: str = "") -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', f"<{root}>"]
    for k, v in fields:
        if v not in ("", None, 0):
            lines.append(f"  <{k}>{escape(str(v))}</{k}>")
    if tmdb:
        lines.append(f'  <uniqueid type="tmdb" default="true">{escape(tmdb)}</uniqueid>')
    if imdb:
        lines.append(f'  <uniqueid type="imdb">{escape(imdb)}</uniqueid>')
    lines.append(f"</{root}>")
    return "\n".join(lines) + "\n"


def write_nfos(base_dir: str, ident: Identity, plan: TitlePlan, mkv_path: str) -> list[str]:
    """Movie: <movie>.nfo next to the file.  Series: tvshow.nfo in the show folder plus
    an <episode>.nfo next to each episode.  Extras get none (Jellyfin doesn't need them)."""
    written = []

    def put(path, text):
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            written.append(path)

    stem = os.path.splitext(mkv_path)[0] + ".nfo"
    if ident.is_series:
        show = os.path.join(base_dir, show_folder(ident), "tvshow.nfo")
        put(show, _nfo("tvshow", [("title", ident.title), ("year", ident.year)], ident.tmdb_id))
        if plan.kind == "episode":
            with open(stem, "w", encoding="utf-8") as fh:
                fh.write(_nfo("episodedetails", [("title", plan.name), ("showtitle", ident.title),
                                                 ("season", plan.season), ("episode", plan.episode)]))
            written.append(stem)
    elif plan.kind == "main":
        with open(stem, "w", encoding="utf-8") as fh:
            fh.write(_nfo("movie", [("title", ident.title), ("year", ident.year)],
                          ident.tmdb_id, ident.imdb_id))
        written.append(stem)
    return written


# ============================================================ renaming after the rip
def rename_ripped(out_dir: str, ident: Identity, plan: TitlePlan, title_index: int,
                  old_path: str, retag: bool = True, nfo: bool = False) -> tuple[str, str]:
    """Move an already-ripped title to the name its (changed) plan gives, and update its
    tags and .nfo.  Returns (new path, '' or a warning)."""
    new = os.path.join(out_dir, relative_path(ident, plan, title_index))
    if os.path.abspath(new) == os.path.abspath(old_path):
        new = old_path
    else:
        new = unique_path(new)
        os.makedirs(os.path.dirname(new), exist_ok=True)
        shutil.move(old_path, new)
        old_nfo = os.path.splitext(old_path)[0] + ".nfo"
        if os.path.exists(old_nfo):
            os.remove(old_nfo)
        try:                               # tidy up a folder the move emptied
            os.removedirs(os.path.dirname(old_path))
        except OSError:
            pass
    warn = tag_mkv(new, ident, plan) if retag else ""
    if nfo:
        try:
            write_nfos(out_dir, ident, plan, new)
        except OSError as exc:
            warn = warn or str(exc)
    return new, warn
