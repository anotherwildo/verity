"""Write tags to FLAC (Vorbis comments) and WAV (ID3v2.4 chunk, as EAC/foobar2000 do)."""
from __future__ import annotations

from . import __version__
from .metadata import AlbumMeta, TrackMeta


def vorbis_fields(album: AlbumMeta, track: TrackMeta, number: int, total: int) -> dict:
    f = {
        "TITLE": track.title, "ARTIST": track.artist or album.album_artist,
        "ALBUM": album.album, "ALBUMARTIST": album.album_artist,
        "DATE": album.date, "GENRE": album.genre,
        "TRACKNUMBER": str(number), "TRACKTOTAL": str(total), "TOTALTRACKS": str(total),
        "DISCNUMBER": str(album.disc_number), "DISCTOTAL": str(album.disc_total),
        "TOTALDISCS": str(album.disc_total),
        "ISRC": track.isrc, "LABEL": album.label, "CATALOGNUMBER": album.catalog,
        "BARCODE": album.barcode, "RELEASECOUNTRY": album.country, "COMMENT": album.comment,
        "COMPILATION": "1" if album.compilation else "",
        "MUSICBRAINZ_ALBUMID": album.mb_release_id,
        "MUSICBRAINZ_RELEASEGROUPID": album.mb_release_group_id,
        "MUSICBRAINZ_ALBUMARTISTID": album.mb_album_artist_id,
        "MUSICBRAINZ_TRACKID": track.mb_recording_id,
        "MUSICBRAINZ_RELEASETRACKID": track.mb_track_id,
        "MUSICBRAINZ_ARTISTID": track.mb_artist_id,
        "ENCODED-BY": f"Verity {__version__}",
    }
    return {k: v for k, v in f.items() if v}


def tag_flac(path: str, album: AlbumMeta, track: TrackMeta, number: int, total: int,
             extra: dict | None = None, embed_cover: bool = True) -> None:
    from mutagen.flac import FLAC, Picture
    audio = FLAC(path)
    audio.delete()
    for k, v in vorbis_fields(album, track, number, total).items():
        audio[k] = v
    for k, v in (extra or {}).items():
        audio[k] = str(v)
    audio.clear_pictures()
    if embed_cover and album.cover:
        pic = Picture()
        pic.type = 3                                  # front cover
        pic.mime = album.cover_mime
        pic.desc = "Front Cover"
        pic.data = album.cover
        audio.add_picture(pic)
    audio.save()


def tag_wav(path: str, album: AlbumMeta, track: TrackMeta, number: int, total: int,
            extra: dict | None = None, embed_cover: bool = True) -> None:
    from mutagen import id3
    from mutagen.wave import WAVE
    audio = WAVE(path)
    if audio.tags is None:
        audio.add_tags()
    t = audio.tags
    t.clear()
    text = {
        "TIT2": track.title, "TPE1": track.artist or album.album_artist,
        "TALB": album.album, "TPE2": album.album_artist, "TDRC": album.date,
        "TCON": album.genre, "TRCK": f"{number}/{total}",
        "TPOS": f"{album.disc_number}/{album.disc_total}", "TSRC": track.isrc,
        "TPUB": album.label, "TENC": f"Verity {__version__}",
        "TCMP": "1" if album.compilation else "",
    }
    for frame, value in text.items():
        if value:
            t.add(getattr(id3, frame)(encoding=3, text=[value]))
    txxx = {
        "CATALOGNUMBER": album.catalog, "BARCODE": album.barcode,
        "MusicBrainz Album Id": album.mb_release_id,
        "MusicBrainz Release Group Id": album.mb_release_group_id,
        "MusicBrainz Album Artist Id": album.mb_album_artist_id,
        "MusicBrainz Release Track Id": track.mb_track_id,
        "MusicBrainz Artist Id": track.mb_artist_id,
    }
    txxx.update({k: str(v) for k, v in (extra or {}).items()})
    for desc, value in txxx.items():
        if value:
            t.add(id3.TXXX(encoding=3, desc=desc, text=[value]))
    if track.mb_recording_id:
        t.add(id3.UFID(owner="http://musicbrainz.org", data=track.mb_recording_id.encode()))
    if album.comment:
        t.add(id3.COMM(encoding=3, lang="eng", desc="", text=[album.comment]))
    if embed_cover and album.cover:
        t.add(id3.APIC(encoding=3, mime=album.cover_mime, type=3, desc="Front Cover",
                       data=album.cover))
    audio.save()
