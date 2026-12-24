"""Working out what is on a video disc.

1. TheDiscDB (thediscdb.com) – looked up by the disc's content hash.  A match says which
   title is the main feature, which are episodes (with season/episode numbers and names)
   and which are extras, plus the TMDB id.
2. TMDB – when TheDiscDB doesn't know the disc, search by the disc's name (needs a free
   API key).  For series, episode names come from TMDB's season listing.
3. Guessing – longest title is the main feature; runs of similar-length titles are
   episodes; "play all" titles (one long title made of the episodes) are skipped.
"""
from __future__ import annotations

import json
import re
import statistics
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .. import __version__
from .disc import VideoTitle

USER_AGENT = f"Verity/{__version__} ( verity-cd-ripper )"
DISCDB_URL = "https://thediscdb.com/graphql"
TMDB_URL = "https://api.themoviedb.org/3"

# TheDiscDB item types → Jellyfin extras folders
EXTRA_FOLDERS = {
    "DeletedScene": "deleted scenes", "Trailer": "trailers", "Featurette": "featurettes",
    "BehindTheScenes": "behind the scenes", "Interview": "interviews", "Short": "shorts",
    "Scene": "scenes", "Clip": "clips", "Sample": "samples",
}
KINDS = ("main", "episode", "extra", "skip")


@dataclass
class TitlePlan:
    """What Verity will do with one title."""
    kind: str = "skip"              # main | episode | extra | skip
    name: str = ""                  # episode or extra name
    season: int = 0
    episode: int = 0
    last_episode: int = 0           # multi-episode files (S01E01-E02)
    extra_folder: str = "extras"
    source: str = ""                # where the plan came from: TheDiscDB / guess / manual

    def describe(self) -> str:
        if self.kind == "main":
            return "Main feature"
        if self.kind == "episode":
            ep = f"S{self.season:02d}E{self.episode:02d}"
            if self.last_episode > self.episode:
                ep += f"-E{self.last_episode:02d}"
            return f"{ep} {self.name}".strip()
        if self.kind == "extra":
            return f"Extra: {self.name}" if self.name else "Extra"
        return "Skip"


@dataclass
class Identity:
    """What the whole disc is."""
    title: str = ""
    year: int = 0
    is_series: bool = False
    season: int = 1
    tmdb_id: str = ""
    imdb_id: str = ""
    source: str = "manual"          # TheDiscDB | TMDB | manual
    release: str = ""               # e.g. "The Complete Series (Blu-ray)"
    disc_name: str = ""             # e.g. "Season 1 Disc 1"
    release_slug: str = ""          # TheDiscDB release folder, for its box art
    folder: str = ""                # existing library folder to rip into ("" = Title (Year))
    cover: bytes | None = None      # box art / poster
    cover_mime: str = "image/jpeg"
    cover_source: str = ""
    plans: dict[int, TitlePlan] = field(default_factory=dict)   # by title index
    disc_titles: list[dict] = field(default_factory=list)       # raw TheDiscDB titles

    def summary(self) -> str:
        s = f"{self.title} ({self.year})" if self.year else self.title or "(unknown)"
        bits = [b for b in (self.release, self.disc_name) if b]
        return f"{self.source}: {s}" + (f" – {', '.join(bits)}" if bits else "")


def _http_json(url: str, body: dict | None = None, headers: dict | None = None,
               timeout: float = 20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as fh:
        return json.loads(fh.read().decode("utf-8"))


# ============================================================ TheDiscDB
DISCDB_QUERY = """
query ($hash: String) {
  mediaItems(where: {releases: {some: {discs: {some: {contentHash: {eq: $hash}}}}}}) {
    nodes {
      title year type
      externalids { tmdb }
      releases {
        title slug
        discs {
          index name format contentHash
          titles(order: {index: ASC}) {
            index duration sourceFile segmentMap size
            item { title season episode type }
          }
        }
      }
    }
  }
}"""


def discdb_lookup(content_hash: str, fetch=_http_json) -> list[Identity]:
    if not content_hash:
        return []
    data = fetch(DISCDB_URL, {"query": DISCDB_QUERY, "variables": {"hash": content_hash}})
    if data.get("errors"):
        raise RuntimeError("TheDiscDB: " + "; ".join(e.get("message", "?") for e in data["errors"]))
    out = []
    for node in ((data.get("data") or {}).get("mediaItems") or {}).get("nodes") or []:
        ext = node.get("externalids") or {}
        for rel in node.get("releases") or []:
            for disc in rel.get("discs") or []:
                if (disc.get("contentHash") or "").upper() != content_hash.upper():
                    continue
                out.append(Identity(
                    title=node.get("title") or "", year=int(node.get("year") or 0),
                    is_series=(node.get("type") or "").lower() == "series",
                    tmdb_id=str(ext.get("tmdb") or ""),
                    source="TheDiscDB", release=rel.get("title") or "",
                    release_slug=rel.get("slug") or "",
                    disc_name=disc.get("name") or "", disc_titles=disc.get("titles") or []))
    return out


def _dur(text) -> float:
    if isinstance(text, (int, float)):
        return float(text)
    sec = 0.0
    for p in str(text or "0").split(":"):
        try:
            sec = sec * 60 + float(p)
        except ValueError:
            return 0.0
    return sec


def _int(v) -> int:
    m = re.match(r"\d+", str(v or ""))
    return int(m.group()) if m else 0


def apply_discdb(ident: Identity, titles: list[VideoTitle]) -> Identity:
    """Map TheDiscDB's titles onto the titles this backend found.

    Titles are matched on source file + segment map (what MakeMKV reports and what the
    MPLS / IFO parsers produce), then source file alone, then duration within 2 seconds.
    """
    used: set[int] = set()
    db = ident.disc_titles

    def find(t: VideoTitle):
        for test in (
            lambda d: d.get("sourceFile") == t.source_file and t.source_file
                      and (d.get("segmentMap") or "") == t.segment_map,
            lambda d: d.get("sourceFile") == t.source_file and t.source_file
                      and abs(_dur(d.get("duration")) - t.duration) < 3,
            lambda d: abs(_dur(d.get("duration")) - t.duration) < 2,
        ):
            for k, d in enumerate(db):
                if k not in used and test(d):
                    used.add(k)
                    return d
        return None

    seasons = []
    for t in titles:
        d = find(t)
        item = (d or {}).get("item")
        if not item:
            ident.plans[t.index] = TitlePlan("skip", source="TheDiscDB" if d else "")
            continue
        typ = item.get("type") or ""
        name = item.get("title") or ""
        if typ == "MainMovie":
            plan = TitlePlan("main", name, source="TheDiscDB")
        elif typ == "Episode":
            season, ep = _int(item.get("season")), _int(item.get("episode"))
            seasons.append(season)
            last = ep
            m = re.search(r"(\d+)\s*-\s*(\d+)", str(item.get("episode") or ""))
            if m:
                ep, last = int(m.group(1)), int(m.group(2))
            plan = TitlePlan("episode", name, season, ep, last, source="TheDiscDB")
        else:
            plan = TitlePlan("extra", name, extra_folder=EXTRA_FOLDERS.get(typ, "extras"),
                             source="TheDiscDB")
        ident.plans[t.index] = plan
    if seasons:
        ident.season = statistics.mode(seasons)
    return ident


# ============================================================ TMDB
def tmdb_search(query: str, api_key: str, year: int = 0, fetch=_http_json) -> list[Identity]:
    """Search movies and TV shows.  Accepts a v3 API key or a v4 read access token."""
    if not api_key or not query.strip():
        return []
    scored = []
    for kind in ("movie", "tv"):
        params = {"query": query, "include_adult": "false"}
        if year:
            params["year" if kind == "movie" else "first_air_date_year"] = str(year)
        data = fetch(*_tmdb_req(f"/search/{kind}", params, api_key))
        for r in (data.get("results") or [])[:6]:
            date = r.get("release_date") or r.get("first_air_date") or ""
            scored.append((float(r.get("popularity") or 0), Identity(
                title=r.get("title") or r.get("name") or "", year=_int(date[:4]),
                is_series=kind == "tv", tmdb_id=str(r.get("id") or ""), source="TMDB",
                release="TV series" if kind == "tv" else "Movie")))
    scored.sort(key=lambda x: -x[0])
    out = [i for _p, i in scored]
    return out


def tmdb_season(tmdb_id: str, season: int, api_key: str, fetch=_http_json) -> dict[int, dict]:
    """Episode number → {name, overview, runtime (minutes)} for one season."""
    url, data, headers = _tmdb_req(f"/tv/{tmdb_id}/season/{season}", {}, api_key)
    out = {}
    for e in (fetch(url, data, headers) or {}).get("episodes") or []:
        if e.get("episode_number") is not None:
            out[int(e["episode_number"])] = {"name": e.get("name") or "",
                                             "overview": e.get("overview") or "",
                                             "runtime": e.get("runtime") or 0}
    return out


def tmdb_episodes(tmdb_id: str, season: int, api_key: str, fetch=_http_json) -> dict[int, str]:
    data = fetch(*_tmdb_req(f"/tv/{tmdb_id}/season/{season}", {}, api_key))
    return {int(e["episode_number"]): e.get("name") or "" for e in data.get("episodes") or []
            if e.get("episode_number") is not None}


def _tmdb_req(path: str, params: dict, key: str):
    headers = {}
    if len(key) > 40:                      # v4 read access token (a JWT)
        headers["Authorization"] = f"Bearer {key}"
    else:
        params = dict(params, api_key=key)
    url = f"{TMDB_URL}{path}?{urllib.parse.urlencode(params)}"
    return url, None, headers


# ============================================================ guessing
def is_play_all(t: VideoTitle, titles: list[VideoTitle]) -> bool:
    """A title whose segments are made of two or more other titles' segments."""
    segs = set(t.segment_map.split(",")) if "," in t.segment_map else set()
    if len(segs) < 2:
        return False
    parts = [o for o in titles if o is not t and o.segment_map
             and "," not in o.segment_map and o.segment_map in segs]
    return len(parts) >= 2


def duplicates(titles: list[VideoTitle]) -> set[int]:
    """Titles that are the same video as an earlier one: the same segments, or the same
    length and size (angles, language versions, a second copy for another region)."""
    dup, seen = set(), []
    for t in sorted(titles, key=lambda t: t.index):
        for o in seen:
            same_segs = t.segment_map and t.segment_map == o.segment_map
            same_len = abs(t.duration - o.duration) < 1.0 and (
                not t.size or not o.size or abs(t.size - o.size) <= 0.01 * max(t.size, o.size))
            if same_segs or same_len:
                dup.add(t.index)
                break
        else:
            seen.append(t)
    return dup


def episode_group(titles: list[VideoTitle]) -> tuple[list[VideoTitle], float]:
    """The titles that look like this disc's episodes, and their typical length.

    Episodes are the biggest group of titles of about the same length, between 5 and 100
    minutes (so 11-minute cartoons and hour-long dramas both work).  One title alone counts
    only if it is 15-90 minutes long."""
    cands = [t for t in titles if 5 * 60 <= t.duration <= 100 * 60]
    best: list[VideoTitle] = []
    for c in cands:
        group = [t for t in cands if abs(t.duration - c.duration) <= 0.2 * c.duration]
        if (len(group), sum(t.duration for t in group)) > (len(best), sum(t.duration for t in best)):
            best = group
    if len(best) < 2:          # no group: the longest 15-90 minute title, if any
        single = [t for t in cands if 15 * 60 <= t.duration <= 90 * 60]
        best = [max(single, key=lambda t: t.duration)] if single else []
    if not best:
        return [], 0.0
    return best, statistics.median(t.duration for t in best)


def guess_plans(titles: list[VideoTitle], is_series: bool, season: int = 1,
                first_episode: int = 1, extras: bool = True) -> dict[int, TitlePlan]:
    """A best guess when no database knows the disc.

    Films: the longest title is the film.  Series: the group of similar-length titles are
    episodes in disc order, and a title about twice that length is a double episode
    (S01E03-E04).  Everything else that isn't a "play all" title or a copy of another
    title is an extra, so nothing on the disc is quietly left out."""
    plans = {t.index: TitlePlan("skip", source="guess") for t in titles}
    dup = duplicates(titles)
    real = [t for t in titles if not is_play_all(t, titles) and t.index not in dup]
    if not real:
        return plans
    taken: set[int] = set()
    if not is_series:
        main = max(real, key=lambda t: (t.duration, t.size))
        plans[main.index] = TitlePlan("main", source="guess")
        taken.add(main.index)
    else:
        eps, med = episode_group(real)
        doubles = [t for t in real if med and t not in eps
                   and abs(t.duration - 2 * med) <= 0.15 * 2 * med]
        n = first_episode
        for t in sorted(eps + doubles, key=lambda t: t.index):
            last = n + 1 if t in doubles else n
            plans[t.index] = TitlePlan("episode", f"Episode {n}" if last == n else
                                       f"Episodes {n}-{last}", season, n, last, source="guess")
            taken.add(t.index)
            n = last + 1
    if extras:
        k = 0
        for t in sorted(real, key=lambda t: t.index):
            if t.index not in taken:
                k += 1
                plans[t.index] = TitlePlan("extra", f"Extra {k}", season if is_series else 0,
                                           source="guess")
    return plans


def apply_episode_names(plans: dict[int, TitlePlan], names: dict[int, str]) -> None:
    for p in plans.values():
        if p.kind == "episode" and p.episode in names:
            if p.last_episode > p.episode and p.last_episode in names:
                p.name = f"{names[p.episode]} / {names[p.last_episode]}"
            else:
                p.name = names[p.episode]
