"""Glue shared by the terminal commands and the window: open → scan → identify → rip."""
from __future__ import annotations

from ..config import Config
from .disc import VideoDisc, VideoTitle
from .identify import (Identity, apply_discdb, apply_episode_names, discdb_lookup,
                       guess_plans, tmdb_episodes, tmdb_search)


def identify_disc(cfg: Config, disc: VideoDisc, titles: list[VideoTitle], query: str = "",
                  year: int = 0) -> tuple[list[Identity], list[str]]:
    """Candidates, best first.  The last one is always a manual entry built from guesses."""
    cands: list[Identity] = []
    errors: list[str] = []
    try:
        for ident in discdb_lookup(disc.content_hash):
            cands.append(finish_discdb(cfg, ident, titles))
    except Exception as exc:                      # offline, site down, schema change …
        errors.append(f"TheDiscDB lookup failed: {exc}")
    if not cands and cfg.tmdb_api_key:
        try:
            cands += tmdb_search(query or disc.best_name, cfg.tmdb_api_key, year)
        except Exception as exc:
            errors.append(f"TMDB search failed: {exc}")
    looks_like_series = _looks_like_series(disc, titles)
    cands.append(Identity(title=query or disc.best_name, year=year,
                          is_series=looks_like_series, source="manual"))
    for c in cands:
        if c.source != "TheDiscDB":
            c.plans = guess_plans(titles, c.is_series, c.season,
                                  next_episode(cfg, c) if c.is_series else 1, cfg.video_rip_extras)
    return cands, errors


def next_episode(cfg: Config, ident: Identity) -> int:
    """The first episode number for this disc: one after the highest episode of this season
    already in the library (disc 2 carries on from disc 1), else 1."""
    import os
    import re
    from .naming import existing_folder, library_dir, show_folder
    base = library_dir(cfg, ident)
    if not base or not ident.title:
        return 1
    folder = ident.folder or existing_folder(base, show_folder(ident))
    season = ident.season or 1
    sdir = os.path.join(base, folder, f"Season {season:02d}")
    pat = re.compile(rf"S0*{season}E(\d+)(?:-?E(\d+))?", re.I)
    top = 0
    try:
        for name in os.listdir(sdir):
            m = pat.search(name)
            if m and name.lower().endswith((".mkv", ".mp4", ".m4v", ".avi")):
                top = max(top, int(m.group(2) or m.group(1)))
    except OSError:
        return 1
    return top + 1


def finish_discdb(cfg: Config, ident: Identity, titles: list[VideoTitle]) -> Identity:
    apply_discdb(ident, titles)
    if not cfg.video_rip_extras:
        for p in ident.plans.values():
            if p.kind == "extra":
                p.kind = "skip"
    return ident


def replan(cfg: Config, ident: Identity, titles: list[VideoTitle], first_episode: int | None = None,
           errors: list[str] | None = None) -> Identity:
    """Re-guess plans after the user changes movie/series, season or first episode, then
    fill in episode names from TMDB when possible.  TheDiscDB plans are kept as they are."""
    if ident.source == "TheDiscDB":
        return ident
    if first_episode is None:
        first_episode = next_episode(cfg, ident) if ident.is_series else 1
    ident.plans = guess_plans(titles, ident.is_series, ident.season, first_episode,
                              cfg.video_rip_extras)
    if ident.is_series and ident.tmdb_id and cfg.tmdb_api_key:
        try:
            apply_episode_names(ident.plans, tmdb_episodes(ident.tmdb_id, ident.season,
                                                           cfg.tmdb_api_key))
        except Exception as exc:
            if errors is not None:
                errors.append(f"TMDB episode names unavailable: {exc}")
    return ident


def fetch_art(cfg: Config, ident: Identity) -> Identity:
    """Find box art for the chosen identification, unless the user already set an image."""
    from .artwork import find_box_art
    if ident.cover or not cfg.video_box_art:
        return ident
    hit = find_box_art(ident, cfg.tmdb_api_key)
    if hit:
        ident.cover, ident.cover_mime, ident.cover_source = hit
    return ident


def _looks_like_series(disc: VideoDisc, titles: list[VideoTitle]) -> bool:
    import re
    name = f"{disc.label} {disc.disc_title}"
    if re.search(r"(season|series|\bS\d{1,2}\b|_S\d{1,2}(_|D)|\bS\d{1,2}D\d)", name, re.I):
        return True
    eps = [t for t in titles if 15 * 60 <= t.duration <= 70 * 60]
    return len(eps) >= 3 and not any(t.duration > 80 * 60 for t in titles)
