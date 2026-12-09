"""Metadata lookups: MusicBrainz (primary), GnuDB/CDDB (fallback), Cover Art Archive."""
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
