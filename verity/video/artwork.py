"""Box art for video discs.

1. TheDiscDB keeps a scan of each release's front cover (the edition you own: a
   Criterion spine number, a 4K steelbook, a season box).  Their data is published on
   GitHub, laid out as data/<movie|series>/<Title (Year)>/<release slug>/front.jpg, so
   Verity fetches it from there.  The title's own poster (cover.jpg one level up) is the
   fallback.
2. TMDB's poster, when there's an API key and a TMDB id.
3. The poster on the film's or show's English Wikipedia page (no key needed).
4. Whatever image the user loads, pastes or drags in (Search online… opens an image
   search in the browser to find one).

Saved as poster.jpg where Jellyfin looks for it, and embedded in each MKV as the
Matroska cover attachment.
"""
from __future__ import annotations

import re
import urllib.parse
import urllib.request

from .identify import USER_AGENT, Identity, _http_json, _tmdb_req

DISCDB_RAW = "https://raw.githubusercontent.com/lfoust/thediscdb-data/main/data"
TMDB_IMAGES = "https://image.tmdb.org/t/p/w780"
WIKI_API = "https://en.wikipedia.org/w/api.php"


def _get_image(url: str, timeout: float = 20) -> tuple[bytes, str] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as fh:
            data = fh.read()
            ctype = fh.headers.get("Content-Type", "")
    except Exception:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return data, "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data, "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return data, "image/webp"
    return None if not ctype.startswith("image/") else (data, ctype)


def folder_names(title: str, year: int) -> list[str]:
    """TheDiscDB's folder for a title: the name made filename-safe.  Their files drop
    characters like ':' and '?' and use a plain hyphen for dashes, so try the likely forms."""
    base = title.replace("–", "-").replace("—", "-").replace("’", "'")
    forms = [
        re.sub(r'[<>:"/\\|?*]', "", base),
        re.sub(r'\s*:\s*', " - ", re.sub(r'[<>"/\\|?*]', "", base)),
        re.sub(r"[^\w\s'&,.!()-]", "", base),
    ]
    out = []
    for f in forms:
        f = re.sub(r"\s+", " ", f).strip()
        name = f"{f} ({year})" if year else f
        if name not in out:
            out.append(name)
    return out


def discdb_urls(ident: Identity) -> list[tuple[str, str]]:
    if ident.source != "TheDiscDB" or not ident.title:
        return []
    kind = "series" if ident.is_series else "movie"
    urls = []
    for folder in folder_names(ident.title, ident.year):
        q = urllib.parse.quote(folder)
        if ident.release_slug:
            urls.append((f"{DISCDB_RAW}/{kind}/{q}/{urllib.parse.quote(ident.release_slug)}/front.jpg",
                         f"TheDiscDB box art ({ident.release or ident.release_slug})"))
    for folder in folder_names(ident.title, ident.year):
        urls.append((f"{DISCDB_RAW}/{kind}/{urllib.parse.quote(folder)}/cover.jpg",
                     "TheDiscDB poster"))
    return urls


def tmdb_poster_url(ident: Identity, api_key: str, fetch=_http_json) -> str:
    if not (api_key and ident.tmdb_id):
        return ""
    kind = "tv" if ident.is_series else "movie"
    data = fetch(*_tmdb_req(f"/{kind}/{ident.tmdb_id}", {}, api_key))
    path = data.get("poster_path") or ""
    return f"{TMDB_IMAGES}{path}" if path else ""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def wikipedia_poster_url(ident: Identity, fetch=_http_json) -> tuple[str, str]:
    """(image URL, page title) of the poster in the Wikipedia article about this film or
    show, or ('', '')."""
    if not ident.title:
        return "", ""
    what = "television series" if ident.is_series else "film"
    queries = [f"{ident.title} {ident.year} {what}" if ident.year else f"{ident.title} {what}",
               ident.title]
    want = _norm(ident.title)
    for q in queries:
        params = {"action": "query", "format": "json", "generator": "search", "gsrsearch": q,
                  "gsrlimit": "5", "prop": "pageimages", "piprop": "original",
                  "pilicense": "any", "redirects": "1"}
        data = fetch(f"{WIKI_API}?{urllib.parse.urlencode(params)}")
        pages = sorted(((data.get("query") or {}).get("pages") or {}).values(),
                       key=lambda p: p.get("index", 99))
        for p in pages:
            title = p.get("title", "")
            img = (p.get("original") or {}).get("source", "")
            # the article must be about this title ("Heat (1995 film)", "Doctor Who")
            if img and _norm(re.sub(r"\s*\(.*\)$", "", title)) == want \
                    and not img.lower().endswith((".svg", ".gif")):
                return img, title
    return "", ""


def image_search_url(ident: Identity) -> str:
    """A web image search for the box art, for the user to pick from."""
    q = " ".join(str(x) for x in (ident.title, ident.year or "", ident.release or "",
                                   "blu-ray cover" if not ident.release else "cover") if x)
    return "https://www.google.com/search?" + urllib.parse.urlencode({"tbm": "isch", "q": q})


def find_box_art(ident: Identity, tmdb_key: str = "", get=_get_image,
                 fetch=_http_json) -> tuple[bytes, str, str] | None:
    """(image bytes, mime type, where it came from) or None."""
    for url, label in discdb_urls(ident):
        hit = get(url)
        if hit:
            return hit[0], hit[1], label
    try:
        url = tmdb_poster_url(ident, tmdb_key, fetch)
    except Exception:
        url = ""
    if url:
        hit = get(url)
        if hit:
            return hit[0], hit[1], "TMDB poster"
    try:
        url, page = wikipedia_poster_url(ident, fetch)
    except Exception:
        url = ""
    if url:
        hit = get(url)
        if hit:
            return hit[0], hit[1], f"Wikipedia ({page})"
    return None
