"""Find a record's (or tape's) track list: Discogs and MusicBrainz, by name or link.

Tracks keep their positions on the record ("A1", "B3"), so each recorded side gets the
right titles and the number of tracks to look for on it."""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse

from ..metadata import (DISCOGS_API, MB_ROOT, AlbumMeta, LookupError_, TrackMeta, _credit,
                        _discogs_artist, _json, discogs_release_id)

FORMATS = {"vinyl": ("Vinyl",), "cassette": ("Cassette",), "dat": ("DAT",),
           "reel": ("Reel-To-Reel", "Reel"), "other": ()}
MB_FORMATS = {"vinyl": ("vinyl",), "cassette": ("cassette",), "dat": ("dat",),
              "reel": ("reel-to-reel",), "other": ()}


def side_of(position: str) -> str:
    """'A' from 'A1', 'B' from 'B12', 'C' from 'C'; '' for '3' or '1-3'."""
    m = re.match(r"\s*([A-Za-z]{1,2})\s*\d*", position or "")
    return m.group(1).upper() if m and not position.lower().startswith(("cd", "dvd")) else ""


def sides(meta: AlbumMeta) -> dict[str, list[int]]:
    """{'A': [0, 1, 2], 'B': [3, 4]}: track indexes per side, in order.  Releases without
    side letters are split in half, as on a two-sided record or tape."""
    out: dict[str, list[int]] = {}
    for i, t in enumerate(meta.tracks):
        s = side_of(t.position)
        if not s:
            out = {}
            break
        out.setdefault(s, []).append(i)
    if out or not meta.tracks:
        return out
    half = (len(meta.tracks) + 1) // 2
    return {"A": list(range(half)), "B": list(range(half, len(meta.tracks)))}


# ------------------------------------------------------------ Discogs
def discogs_record(release_id: int, token: str = "", fetch=_json) -> AlbumMeta | None:
    headers = {"Authorization": f"Discogs token={token}"} if token else {}
    rel = fetch(f"{DISCOGS_API}/releases/{release_id}", headers)
    album_artist = _discogs_artist(rel.get("artists"))
    labels = rel.get("labels") or []
    fmts = [f.get("name", "") for f in rel.get("formats") or []]
    meta = AlbumMeta(album=rel.get("title", ""), album_artist=album_artist,
                     date=str(rel.get("released") or rel.get("year") or "").replace("-00", ""),
                     genre=((rel.get("styles") or rel.get("genres") or [""])[0]),
                     label=re.sub(r"\s\(\d+\)$", "", labels[0].get("name", "")) if labels else "",
                     catalog=labels[0].get("catno", "") if labels else "",
                     country=rel.get("country", "") or "",
                     compilation=album_artist.lower() in ("various", "various artists"),
                     source="Discogs")
    meta.comment = f"Discogs release {release_id}" + (f" ({', '.join(fmts)})" if fmts else "")
    for t in rel.get("tracklist") or []:
        if t.get("type_", "track") == "index":
            for sub in t.get("sub_tracks") or []:
                meta.tracks.append(TrackMeta(sub.get("title", ""), _discogs_artist(sub.get("artists"))
                                             or album_artist, position=sub.get("position", "")))
        elif t.get("type_", "track") == "track":
            meta.tracks.append(TrackMeta(t.get("title", ""), _discogs_artist(t.get("artists"))
                                         or album_artist, position=t.get("position", "")))
    images = rel.get("images") or []
    img = next((i for i in images if i.get("type") == "primary"), images[0] if images else None)
    meta.extra_cover_url = (img or {}).get("uri", "")
    return meta if meta.tracks else None


def discogs_search(artist: str, album: str, token: str, kind: str = "vinyl", fetch=_json,
                   limit: int = 8) -> list[AlbumMeta]:
    if not token:
        raise LookupError_("Searching Discogs needs a personal access token "
                           "(Options → Settings). A release link works without one.")
    params = {"type": "release", "per_page": str(limit)}
    if FORMATS.get(kind):
        params["format"] = FORMATS[kind][0]
    if artist:
        params["artist"] = artist
    if album:
        params["release_title"] = album
    data = fetch(f"{DISCOGS_API}/database/search?" + urllib.parse.urlencode(params),
                 {"Authorization": f"Discogs token={token}"})
    out = []
    for hit in (data.get("results") or [])[:limit]:
        try:
            m = discogs_record(int(hit["id"]), token, fetch)
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            continue
        if m:
            out.append(m)
    return out


# ------------------------------------------------------------ MusicBrainz
def musicbrainz_search(artist: str, album: str, kind: str = "vinyl", fetch=_json,
                       pause: float = 1.0, limit: int = 8) -> list[AlbumMeta]:
    fmt = MB_FORMATS.get(kind) or ()
    q = " AND ".join(p for p in (f'release:"{album}"' if album else "",
                                 f'artist:"{artist}"' if artist else "",
                                 f'format:"{FORMATS[kind][0]}"' if FORMATS.get(kind) else "") if p)
    data = fetch(f"{MB_ROOT}/release?" + urllib.parse.urlencode({"query": q, "fmt": "json",
                                                                 "limit": str(limit)}))
    out = []
    for hit in data.get("releases", [])[:limit]:
        if pause:
            time.sleep(pause)
        try:
            rel = fetch(f"{MB_ROOT}/release/{hit['id']}?" + urllib.parse.urlencode({
                "inc": "artist-credits recordings labels release-groups genres", "fmt": "json"}))
        except (urllib.error.URLError, OSError, ValueError):
            continue
        media = [m for m in rel.get("media", [])
                 if not fmt or any(f in (m.get("format") or "").lower() for f in fmt)]
        if not media:
            continue
        album_artist, aa_id = _credit(rel.get("artist-credit"))
        labels = rel.get("label-info") or []
        rg = rel.get("release-group") or {}
        meta = AlbumMeta(album=rel.get("title", ""), album_artist=album_artist,
                         date=rel.get("date", "") or "",
                         label=((labels[0].get("label") or {}).get("name", "") if labels else ""),
                         catalog=(labels[0].get("catalog-number") or "") if labels else "",
                         barcode=rel.get("barcode") or "", country=rel.get("country") or "",
                         mb_release_id=rel.get("id", ""), mb_release_group_id=rg.get("id", ""),
                         mb_album_artist_id=aa_id, source="MusicBrainz",
                         compilation=aa_id == "89ad4ac3-39f7-470e-963a-56509c546377")
        letters = iter("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        for m in media:
            tracks = m.get("tracks", [])
            numbered = all(side_of(t.get("number", "")) for t in tracks)
            if not numbered:                     # "1, 2, 3…": split the record in half
                half = (len(tracks) + 1) // 2
                a, b = next(letters, "?"), next(letters, "?")
            for i, tr in enumerate(tracks):
                rec = tr.get("recording") or {}
                artist, a_id = _credit(tr.get("artist-credit") or rec.get("artist-credit"))
                pos = tr.get("number", "") if numbered else \
                    (f"{a}{i + 1}" if i < half else f"{b}{i - half + 1}")
                meta.tracks.append(TrackMeta(tr.get("title") or rec.get("title", ""), artist, "",
                                             rec.get("id", ""), tr.get("id", ""), a_id, pos))
        if meta.tracks:
            out.append(meta)
    return out


def search(artist: str, album: str, kind: str = "vinyl", discogs_token: str = "",
           fetch=_json, pause: float = 1.0) -> tuple[list[AlbumMeta], list[str]]:
    """By name on MusicBrainz (and Discogs with a token), or a Discogs release link."""
    ref = discogs_release_id(album) if "discogs" in (album or "").lower() or \
        (album or "").strip().isdigit() else None
    if ref:
        try:
            m = discogs_record(ref, discogs_token, fetch)
            return ([m] if m else []), ([] if m else [f"Discogs release {ref} has no tracks"])
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return [], [f"Discogs: {exc}"]
    results, errors = [], []
    jobs = [("MusicBrainz", lambda: musicbrainz_search(artist, album, kind, fetch, pause))]
    if discogs_token:
        jobs.append(("Discogs", lambda: discogs_search(artist, album, discogs_token, kind, fetch)))
    for name, fn in jobs:
        try:
            results += fn()
        except LookupError_ as exc:
            errors.append(str(exc))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
    return results, errors
