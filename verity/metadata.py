"""Metadata lookups: MusicBrainz (primary), GnuDB/CDDB (fallback), search by name on
MusicBrainz and Discogs, and covers from the Cover Art Archive, Discogs, iTunes and Deezer."""
from __future__ import annotations

import getpass
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import __version__
from .toc import TOC, LEADIN, FRAMES_PER_SECOND

USER_AGENT = f"Verity/{__version__} ( verity-cd-ripper )"
MB_ROOT = "https://musicbrainz.org/ws/2"


@dataclass
class TrackMeta:
    title: str = ""
    artist: str = ""
    isrc: str = ""
    mb_recording_id: str = ""
    mb_track_id: str = ""
    mb_artist_id: str = ""
    position: str = ""               # on records and tapes: "A1", "B3"…


@dataclass
class AlbumMeta:
    album: str = ""
    album_artist: str = ""
    date: str = ""
    genre: str = ""
    disc_number: int = 1
    disc_total: int = 1
    label: str = ""
    catalog: str = ""
    barcode: str = ""
    country: str = ""
    comment: str = ""
    compilation: bool = False
    mb_release_id: str = ""
    mb_release_group_id: str = ""
    mb_album_artist_id: str = ""
    source: str = "manual"
    tracks: list[TrackMeta] = field(default_factory=list)
    htoa: TrackMeta = field(default_factory=lambda: TrackMeta("Hidden Track One Audio"))
    cover: bytes | None = None
    cover_mime: str = "image/jpeg"
    cover_source: str = ""
    extra_cover_url: str = ""           # e.g. the Discogs release's front image

    @property
    def year(self) -> str:
        return self.date[:4]

    def summary(self) -> str:
        bits = [self.album_artist, self.album]
        extra = ", ".join(x for x in (self.year, self.country, self.label, self.catalog) if x)
        s = " – ".join(b for b in bits if b) or "(untitled)"
        if self.disc_total > 1:
            s += f" (disc {self.disc_number}/{self.disc_total})"
        return f"{s}  [{extra}]" if extra else s

    @classmethod
    def blank(cls, toc: TOC) -> "AlbumMeta":
        return cls(album="Unknown Album", album_artist="Unknown Artist",
                   tracks=[TrackMeta(f"Track {t.number:02d}", "", t.isrc)
                           for t in toc.audio_tracks])


class LookupError_(RuntimeError):
    pass


def _get(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as fh:
        return fh.read()


# ============================================================ MusicBrainz
def _credit(credits: list) -> tuple[str, str]:
    name = "".join(c.get("name", "") + c.get("joinphrase", "") for c in credits or [])
    first_id = (credits[0].get("artist", {}) or {}).get("id", "") if credits else ""
    return name, first_id


def _release_to_meta(rel: dict, toc: TOC, disc_id: str) -> AlbumMeta | None:
    n_audio = len(toc.audio_tracks)
    media = rel.get("media", [])
    medium = None
    for m in media:                                   # exact disc-ID match first
        if any(d.get("id") == disc_id for d in m.get("discs", [])):
            medium = m
            break
    if medium is None:                                # fuzzy TOC match: same track count
        medium = next((m for m in media if len(m.get("tracks", [])) == n_audio), None)
    if medium is None:
        return None

    album_artist, aa_id = _credit(rel.get("artist-credit"))
    labels = rel.get("label-info") or []
    rg = rel.get("release-group") or {}
    genres = sorted(rel.get("genres") or rg.get("genres") or [],
                    key=lambda g: -g.get("count", 0))
    meta = AlbumMeta(
        album=rel.get("title", ""),
        album_artist=album_artist,
        date=rel.get("date", "") or "",
        genre=genres[0]["name"].title() if genres else "",
        disc_number=medium.get("position", 1) or 1,
        disc_total=len(media) or 1,
        label=((labels[0].get("label") or {}).get("name", "") if labels else ""),
        catalog=(labels[0].get("catalog-number") or "") if labels else "",
        barcode=rel.get("barcode") or "",
        country=rel.get("country") or "",
        compilation=aa_id == "89ad4ac3-39f7-470e-963a-56509c546377",  # Various Artists
        mb_release_id=rel.get("id", ""),
        mb_release_group_id=rg.get("id", ""),
        mb_album_artist_id=aa_id,
        source="MusicBrainz",
    )
    for tr in medium.get("tracks", [])[:n_audio]:
        rec = tr.get("recording") or {}
        artist, a_id = _credit(tr.get("artist-credit") or rec.get("artist-credit"))
        isrcs = rec.get("isrcs") or []
        meta.tracks.append(TrackMeta(tr.get("title") or rec.get("title", ""), artist,
                                     isrcs[0] if isrcs else "", rec.get("id", ""),
                                     tr.get("id", ""), a_id))
    if album_artist and any(t.artist != album_artist for t in meta.tracks):
        meta.compilation = meta.compilation or len({t.artist for t in meta.tracks}) > 2
    return meta


def musicbrainz_lookup(toc: TOC) -> list[AlbumMeta]:
    disc_id = toc.musicbrainz_id()
    params = urllib.parse.urlencode({
        "inc": "artist-credits recordings labels release-groups isrcs genres",
        "fmt": "json", "cdstubs": "no", "toc": toc.musicbrainz_toc()})
    url = f"{MB_ROOT}/discid/{disc_id}?{params}"
    try:
        data = json.loads(_get(url))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []
        raise LookupError_(f"MusicBrainz returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise LookupError_(f"MusicBrainz unreachable: {exc}") from exc
    results = []
    for rel in data.get("releases", []):
        meta = _release_to_meta(rel, toc, disc_id)
        if meta:
            results.append(meta)
    return results


def fetch_cover(meta: AlbumMeta, size: str = "500") -> bool:
    """Fetch front cover from the Cover Art Archive. size: 250, 500, 1200 or 'full'."""
    if not meta.mb_release_id:
        return False
    suffix = "front" if size == "full" else f"front-{size}"
    for kind, ident in (("release", meta.mb_release_id),
                        ("release-group", meta.mb_release_group_id)):
        if not ident:
            continue
        try:
            req = urllib.request.Request(f"https://coverartarchive.org/{kind}/{ident}/{suffix}",
                                         headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as fh:
                meta.cover = fh.read()
                meta.cover_mime = fh.headers.get_content_type() or "image/jpeg"
                return True
        except (urllib.error.URLError, OSError):
            continue
    return False


# ============================================================ GnuDB (CDDB protocol)
GNUDB_URL = "https://gnudb.gnudb.org/~cddb/cddb.cgi"


def _cddb_cmd(cmd: str) -> list[str]:
    hello = f"{getpass.getuser() or 'user'} {socket.gethostname() or 'localhost'} " \
            f"Verity {__version__}"
    url = GNUDB_URL + "?" + urllib.parse.urlencode({"cmd": cmd, "hello": hello, "proto": "6"})
    return _get(url).decode("utf-8", errors="replace").splitlines()


def gnudb_lookup(toc: TOC) -> list[AlbumMeta]:
    disc_id = f"{toc.freedb_id():08x}"
    offsets = " ".join(str(t.start + LEADIN) for t in toc.tracks)
    seconds = (toc.leadout + LEADIN) // FRAMES_PER_SECOND
    try:
        lines = _cddb_cmd(f"cddb query {disc_id} {len(toc.tracks)} {offsets} {seconds}")
    except (urllib.error.URLError, OSError) as exc:
        raise LookupError_(f"GnuDB unreachable: {exc}") from exc
    if not lines:
        return []
    code = lines[0][:3]
    matches = []
    if code == "200":
        matches.append(lines[0][4:].split(" ", 2)[:2])
    elif code in ("210", "211"):
        for ln in lines[1:]:
            if ln.strip() == ".":
                break
            matches.append(ln.split(" ", 2)[:2])
    results = []
    for category, mid in matches[:5]:
        try:
            body = _cddb_cmd(f"cddb read {category} {mid}")
        except (urllib.error.URLError, OSError):
            continue
        meta = parse_xmcd(body, len(toc.audio_tracks))
        if meta:
            results.append(meta)
    return results


def parse_xmcd(lines: list[str], n_audio: int) -> AlbumMeta | None:
    fields: dict[str, str] = {}
    for ln in lines:
        if "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1)
            fields[k] = fields.get(k, "") + v
    if "DTITLE" not in fields:
        return None
    artist, _, album = fields["DTITLE"].partition(" / ")
    meta = AlbumMeta(album=album or artist, album_artist=artist if album else "",
                     date=fields.get("DYEAR", ""), genre=fields.get("DGENRE", ""),
                     source="GnuDB")
    various = artist.lower() in ("various", "various artists")
    for i in range(n_audio):
        title = fields.get(f"TTITLE{i}", f"Track {i + 1:02d}")
        t_artist = meta.album_artist
        if " / " in title and various:
            t_artist, title = title.split(" / ", 1)
        meta.tracks.append(TrackMeta(title, t_artist))
    meta.compilation = various
    return meta


def lookup_all(toc: TOC, use_gnudb: bool = True) -> tuple[list[AlbumMeta], list[str]]:
    """Return candidates from every source plus a list of non-fatal error messages."""
    results, errors = [], []
    try:
        results += musicbrainz_lookup(toc)
    except LookupError_ as exc:
        errors.append(str(exc))
    if use_gnudb and not results:
        try:
            results += gnudb_lookup(toc)
        except LookupError_ as exc:
            errors.append(str(exc))
    for meta in results:                              # fill per-track artist & ISRC gaps
        for tm, t in zip(meta.tracks, toc.audio_tracks):
            tm.artist = tm.artist or meta.album_artist
            tm.isrc = tm.isrc or t.isrc
    return results, errors


# ============================================================ searching by name
# When the disc's TOC isn't in MusicBrainz or GnuDB, the release can still be found by
# artist and album: MusicBrainz's text search (no key), Discogs (search needs a free
# personal token; a release link works without one).
import re as _re
import time as _time

DISCOGS_API = "https://api.discogs.com"


def _json(url: str, headers: dict | None = None, timeout: float = 20):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as fh:
        return json.loads(fh.read().decode("utf-8"))


def _norm(s: str) -> str:
    return _re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def musicbrainz_search(toc: TOC, artist: str, album: str, fetch=_json, pause: float = 1.0,
                       limit: int = 8) -> list[AlbumMeta]:
    """Releases named like this with a CD of the right track count."""
    q = " AND ".join(p for p in (f'release:"{album}"' if album else "",
                                 f'artist:"{artist}"' if artist else "",
                                 f"tracks:{len(toc.audio_tracks)}") if p)
    data = fetch(f"{MB_ROOT}/release?" + urllib.parse.urlencode({"query": q, "fmt": "json",
                                                                 "limit": str(limit)}))
    out = []
    for hit in data.get("releases", [])[:limit]:
        if pause:
            _time.sleep(pause)                       # MusicBrainz allows one request a second
        try:
            rel = fetch(f"{MB_ROOT}/release/{hit['id']}?" + urllib.parse.urlencode({
                "inc": "artist-credits recordings labels release-groups isrcs genres discids",
                "fmt": "json"}))
        except (urllib.error.URLError, OSError, ValueError):
            continue
        meta = _release_to_meta(rel, toc, toc.musicbrainz_id())
        if meta:
            meta.source = "MusicBrainz search"
            out.append(meta)
    return out


def discogs_release_id(text: str) -> int | None:
    """12345 from 'https://www.discogs.com/release/12345-Artist-Album', '[r12345]' or '12345'."""
    m = _re.search(r"(?:release[s]?/|\[r|^r?)(\d{3,})", (text or "").strip())
    return int(m.group(1)) if m else None


def _discogs_artist(artists: list) -> str:
    s = ""
    for a in artists or []:
        name = _re.sub(r"\s\(\d+\)$", "", a.get("anv") or a.get("name", ""))
        join = a.get("join", "")
        s += name + (f" {join} " if join and join != "," else (", " if join == "," else ""))
    return s.strip().rstrip(",")


def _discogs_tracks(tracklist: list) -> dict[int, list[dict]]:
    """Tracks per disc, from positions like '3', 'A3', '1-3', 'CD2-3'."""
    discs: dict[int, list[dict]] = {}
    for t in tracklist or []:
        if t.get("type_", "track") != "track":
            for sub in t.get("sub_tracks") or []:          # index tracks: use their parts
                discs.setdefault(1, []).append(sub)
            continue
        pos = t.get("position", "")
        m = _re.match(r"(?:CD|DVD|Disc)?\s*(\d+)[-.](\d+)$", pos, _re.I)
        discs.setdefault(int(m.group(1)) if m else 1, []).append(t)
    return discs


def discogs_release(release_id: int, toc: TOC, token: str = "", fetch=_json) -> AlbumMeta | None:
    headers = {"Authorization": f"Discogs token={token}"} if token else {}
    rel = fetch(f"{DISCOGS_API}/releases/{release_id}", headers)
    n = len(toc.audio_tracks)
    discs = _discogs_tracks(rel.get("tracklist"))
    disc_no = next((d for d, ts in sorted(discs.items()) if len(ts) == n), None)
    if disc_no is None:
        disc_no = 1 if discs else None
    if disc_no is None:
        return None
    album_artist = _discogs_artist(rel.get("artists"))
    labels = rel.get("labels") or []
    barcode = next((i.get("value", "") for i in rel.get("identifiers") or []
                    if i.get("type") == "Barcode"), "")
    meta = AlbumMeta(album=rel.get("title", ""), album_artist=album_artist,
                     date=str(rel.get("released") or rel.get("year") or "").replace("-00", ""),
                     genre=((rel.get("styles") or rel.get("genres") or [""])[0]),
                     disc_number=disc_no, disc_total=max(len(discs), 1),
                     label=_re.sub(r"\s\(\d+\)$", "", labels[0].get("name", "")) if labels else "",
                     catalog=labels[0].get("catno", "") if labels else "",
                     barcode=_re.sub(r"\D", "", barcode), country=rel.get("country", "") or "",
                     compilation=album_artist.lower() in ("various", "various artists"),
                     source="Discogs")
    meta.comment = f"Discogs release {release_id}"
    for t in discs[disc_no][:n]:
        meta.tracks.append(TrackMeta(t.get("title", ""), _discogs_artist(t.get("artists")) or album_artist))
    images = rel.get("images") or []
    img = next((i for i in images if i.get("type") == "primary"), images[0] if images else None)
    meta.extra_cover_url = (img or {}).get("uri", "")
    return meta


def discogs_search(toc: TOC, artist: str, album: str, token: str, fetch=_json,
                   limit: int = 8) -> list[AlbumMeta]:
    if not token:
        raise LookupError_("Searching Discogs needs a personal access token "
                           "(Options → Settings → Metadata). A release link works without one.")
    params = {"type": "release", "format": "CD", "per_page": str(limit)}
    if artist:
        params["artist"] = artist
    if album:
        params["release_title"] = album
    data = fetch(f"{DISCOGS_API}/database/search?" + urllib.parse.urlencode(params),
                 {"Authorization": f"Discogs token={token}"})
    out = []
    for hit in (data.get("results") or [])[:limit]:
        try:
            meta = discogs_release(int(hit["id"]), toc, token, fetch)
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            continue
        if meta and len(meta.tracks) == len(toc.audio_tracks):
            out.append(meta)
    return out


def search_by_name(toc: TOC, artist: str, album: str, discogs_token: str = "",
                   fetch=_json, pause: float = 1.0) -> tuple[list[AlbumMeta], list[str]]:
    results, errors = [], []
    ref = discogs_release_id(album) if "discogs" in (album or "").lower() or \
        (album or "").strip().isdigit() else None
    if ref:
        try:
            m = discogs_release(ref, toc, discogs_token, fetch)
            return ([m] if m else []), ([] if m else [f"Discogs release {ref} has no tracks"])
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return [], [f"Discogs: {exc}"]
    for name, fn in (("MusicBrainz", lambda: musicbrainz_search(toc, artist, album, fetch, pause)),
                     ("Discogs", lambda: discogs_search(toc, artist, album, discogs_token, fetch))):
        if name == "Discogs" and not discogs_token:
            continue
        try:
            results += fn()
        except LookupError_ as exc:
            errors.append(str(exc))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(f"{name}: {exc}")
    for meta in results:
        for tm, t in zip(meta.tracks, toc.audio_tracks):
            tm.isrc = tm.isrc or t.isrc
    return results, errors


# ============================================================ more cover sources
def _img(url: str) -> tuple[bytes, str] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as fh:
            data = fh.read()
            mime = fh.headers.get_content_type() or "image/jpeg"
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return (data, mime) if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" else None


def itunes_cover_url(artist: str, album: str, fetch=_json) -> str:
    data = fetch("https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": f"{artist} {album}", "entity": "album", "limit": "10"}))
    for r in data.get("results") or []:
        if _norm(r.get("collectionName", "")).startswith(_norm(album)[:20]) and \
                (not artist or _norm(artist) in _norm(r.get("artistName", ""))
                 or _norm(r.get("artistName", "")) in _norm(artist)):
            url = r.get("artworkUrl100", "")
            return url.replace("100x100bb", "1200x1200bb") if url else ""
    return ""


def deezer_cover_url(artist: str, album: str, fetch=_json) -> str:
    q = f'artist:"{artist}" album:"{album}"' if artist else f'album:"{album}"'
    data = fetch("https://api.deezer.com/search/album?" + urllib.parse.urlencode({"q": q}))
    for r in data.get("data") or []:
        if _norm(r.get("title", "")).startswith(_norm(album)[:20]):
            return r.get("cover_xl") or r.get("cover_big") or ""
    return ""


def fetch_cover_anywhere(meta: AlbumMeta, size: str = "500", discogs_token: str = "",
                         fetch=_json, get_image=_img) -> str:
    """Front cover from the Cover Art Archive, else Discogs, iTunes or Deezer.  Returns the
    source's name ('' if nothing was found)."""
    if meta.mb_release_id and fetch_cover(meta, size):
        return "Cover Art Archive"
    if not (meta.album and meta.album != "Unknown Album"):
        return ""
    tries = []
    if getattr(meta, "extra_cover_url", ""):
        tries.append(("Discogs", lambda: meta.extra_cover_url))
    tries += [("iTunes", lambda: itunes_cover_url(meta.album_artist, meta.album, fetch)),
              ("Deezer", lambda: deezer_cover_url(meta.album_artist, meta.album, fetch))]
    for name, find in tries:
        try:
            url = find()
        except (urllib.error.URLError, OSError, ValueError):
            continue
        hit = get_image(url) if url else None
        if hit:
            meta.cover, meta.cover_mime = hit
            return name
    return ""
