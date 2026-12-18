"""Discs, matches and names as JSON, so the app can name a disc the service is holding
for review and send the names back."""
from __future__ import annotations

from dataclasses import asdict, fields

from ..metadata import AlbumMeta, TrackMeta
from ..toc import TOC, Track
from ..video.disc import StreamInfo, VideoTitle
from ..video.identify import Identity, TitlePlan


def _pick(cls, d: dict) -> dict:
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in (d or {}).items() if k in names}


# ------------------------------------------------------------ video
def title_to_dict(t: VideoTitle) -> dict:
    return asdict(t)


def title_from_dict(d: dict) -> VideoTitle:
    d = dict(_pick(VideoTitle, d))
    d["tracks"] = [StreamInfo(**_pick(StreamInfo, s)) for s in d.get("tracks") or []]
    return VideoTitle(**d)


def ident_to_dict(i: Identity) -> dict:
    d = asdict(i)
    d.pop("cover", None)
    d.pop("disc_titles", None)
    d["plans"] = {str(k): asdict(p) for k, p in i.plans.items()}
    return d


def ident_from_dict(d: dict) -> Identity:
    d = dict(_pick(Identity, d))
    plans = d.pop("plans", {}) or {}
    d.pop("cover", None)
    i = Identity(**d)
    i.plans = {int(k): TitlePlan(**_pick(TitlePlan, p)) for k, p in plans.items()}
    return i


# ------------------------------------------------------------ CD
def toc_to_dict(toc: TOC) -> dict:
    return {"tracks": [asdict(t) for t in toc.tracks], "leadout": toc.leadout, "mcn": toc.mcn,
            "musicbrainz_id": toc.musicbrainz_id()}


def toc_from_dict(d: dict) -> TOC:
    return TOC([Track(**_pick(Track, t)) for t in d.get("tracks") or []], int(d.get("leadout", 0)),
               d.get("mcn", ""))


def album_to_dict(a: AlbumMeta) -> dict:
    d = asdict(a)
    d.pop("cover", None)
    return d


def album_from_dict(d: dict) -> AlbumMeta:
    d = dict(_pick(AlbumMeta, d))
    tracks = d.pop("tracks", []) or []
    d.pop("cover", None)
    a = AlbumMeta(**d)
    a.tracks = [TrackMeta(**_pick(TrackMeta, t)) for t in tracks]
    return a
