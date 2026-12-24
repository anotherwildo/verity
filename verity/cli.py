"""Entry point.  `verity` opens the window; `verity <command>` works in a terminal."""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .config import Config


def _drive(cfg: Config, device: str | None):
    from .toc import Drive, list_drives
    drives = list_drives()
    dev = device or cfg.device or (drives[0].device if drives else "/dev/sr0")
    return next((d for d in drives if d.device == dev), Drive(dev))


def cmd_drives(args, cfg):
    from .toc import list_drives
    for d in list_drives() or []:
        off = cfg.offset_for(f"{d.vendor} {d.model}".strip())
        print(f"{d.device}\t{d.vendor} {d.model} {d.revision}\toffset: "
              f"{'unknown' if off is None else f'{off:+d}'}")
    return 0


def cmd_offset(args, cfg):
    from .accuraterip import lookup_drive_offset
    d = _drive(cfg, args.device)
    hit = lookup_drive_offset(d.vendor, d.model)
    if not hit:
        print(f"{d.vendor} {d.model}: not found in the AccurateRip offset list")
        return 1
    off, name = hit
    print(f"{name}: read offset {off:+d}")
    if args.save:
        cfg.drive_offsets[f"{d.vendor} {d.model}".strip()] = off
        cfg.save()
        print("Saved.")
    return 0


def cmd_info(args, cfg):
    from .toc import msf, read_toc
    toc = read_toc(_drive(cfg, args.device).device)
    if args.gaps:
        from .toc import GapDetector
        GapDetector(toc.device).run(toc, lambda f, text: print(f"\r{text}", end="", flush=True))
        print()
    if toc.has_htoa:
        print(f"HTOA {msf(0)}  {msf(toc.htoa_length)}  hidden audio before track 1")
    for t in toc.tracks:
        gap = f"  gap {msf(t.pregap)}" if toc.gaps_detected and t.pregap else ""
        print(f"{t.number:3d}  {msf(t.start)}  {msf(t.length)}  {'audio' if t.audio else 'data '}"
              f"{gap}  {'PRE ' if t.pre_emphasis else ''}{t.isrc}")
    print(f"MusicBrainz: {toc.musicbrainz_id()}\nfreedb: {toc.freedb_id():08x}\n"
          f"AccurateRip: {toc.accuraterip_url()}")
    return 0


def cmd_rip(args, cfg):
    from .metadata import AlbumMeta, fetch_cover, lookup_all
    from .ripper import Ripper
    from .toc import eject, read_toc

    drive = _drive(cfg, args.device)
    key = f"{drive.vendor} {drive.model}".strip()
    offset = args.offset if args.offset is not None else cfg.offset_for(key)
    if offset is None:
        print("Drive read offset unknown. Run `verity offset --save` or pass --offset N.")
        return 2
    if args.format:
        cfg.output_format = args.format
    if args.output:
        cfg.output_dir = args.output
    if args.no_test_copy:
        cfg.test_and_copy = False

    toc = read_toc(drive.device)
    print(f"{len(toc.audio_tracks)} audio tracks, MusicBrainz ID {toc.musicbrainz_id()}")
    if toc.has_htoa:
        print(f"Hidden track before track 1: {toc.htoa_length / 75:.1f} s")
    if args.no_htoa:
        cfg.rip_htoa = False
    if cfg.detect_gaps and not args.no_gaps:
        from .toc import GapDetector, TOCError
        print("Detecting pre-gaps (cdrdao, a few minutes; --no-gaps skips this)…")
        try:
            GapDetector(drive.device).run(
                toc, lambda f, text: print(f"\r  {text}", end="", flush=True))
            print()
        except TOCError as exc:
            print(f"\nGap detection unavailable: {exc}")
    cands, errs = lookup_all(toc, cfg.use_gnudb)
    for e in errs:
        print("warning:", e)
    if cands:
        for i, c in enumerate(cands):
            print(f"  [{i}] {c.source}: {c.summary()}")
        album = cands[min(args.release, len(cands) - 1)]
        print("Using:", album.summary())
        if cfg.embed_cover or cfg.save_cover_file:
            fetch_cover(album, cfg.cover_size)
    else:
        print("No metadata found; using generic track names.")
        album = AlbumMeta.blank(toc)

    def on_event(kind, **kw):
        if kind == "message":
            print(kw["text"])
        elif kind == "progress":
            print(f"\r  track {kw['number']:02d} {kw['phase']:<10} {kw['fraction'] * 100:5.1f}%",
                  end="", flush=True)
        elif kind == "track_done":
            r = kw["result"]
            print(f"\r  track {r.track.number:02d} {r.status.upper():<10} {r.ar.describe()}"
                  + " " * 10)

    res = Ripper(cfg, toc, album, drive, offset, on_event=on_event).run()
    print(f"\nFinished: {res.album_dir}")
    if res.log_path:
        print(f"Log: {res.log_path}")
    if cfg.eject_when_done and not res.cancelled:
        eject(drive.device)
    return 0 if res.all_ok else 1


# ============================================================ cue sheet images
def cmd_split(args, cfg):
    from .cuesplit import open_image, split_config
    from .metadata import fetch_cover, lookup_all
    from .ripper import Ripper
    if args.format:
        cfg.output_format = args.format
    if args.output:
        cfg.output_dir = args.output
    if args.here:
        cfg.output_dir = os.path.dirname(os.path.abspath(args.cue))
    img = open_image(args.cue)
    try:
        toc = img.toc
        print(f"{img.image}: {len(toc.audio_tracks)} tracks, "
              f"{int(toc.total_seconds // 60)}:{int(toc.total_seconds % 60):02d}")
        if toc.extra.get("toc_note"):
            print("note:", toc.extra["toc_note"])
        cands = [img.album]
        if args.lookup or args.release:
            more, errs = lookup_all(toc, cfg.use_gnudb)
            for e in errs:
                print("warning:", e)
            cands += more
        for i, c in enumerate(cands):
            print(f"  [{i}] {c.source}: {c.summary()}")
        album = cands[min(args.release, len(cands) - 1)]
        if album is not img.album and img.album.cover and not album.cover:
            album.cover, album.cover_mime = img.album.cover, img.album.cover_mime
        elif album.mb_release_id and not album.cover and (cfg.embed_cover or cfg.save_cover_file):
            fetch_cover(album, cfg.cover_size)
        print("Using:", album.summary())

        def on_event(kind, **kw):
            if kind == "message":
                print(kw["text"])
            elif kind == "track_done":
                r = kw["result"]
                print(f"  track {r.track.number:02d} {r.status.upper():<10} {r.ar.describe()}")

        res = Ripper(split_config(cfg), toc, album, img.drive, 0, on_event=on_event,
                     reader=img.reader).run()
    finally:
        img.close()
    print(f"\nFinished: {res.album_dir}")
    if res.log_path:
        print(f"Log: {res.log_path}")
    return 0 if res.all_ok else 1


# ============================================================ video discs
def _video_open(args, cfg, require=True):
    from .video.disc import open_disc
    from .video.ripper import pick_backend
    device = "" if args.path else _drive(cfg, args.device).device
    disc = open_disc(device, args.path or "")
    backend = pick_backend(cfg, disc.kind, require)
    if getattr(backend, "blocked", ""):
        print(f"note: can list this disc but not rip it: {backend.blocked}")
    print(f"{disc.kind_name}: {disc.best_name or disc.label}  (label {disc.label!r})")
    print(f"TheDiscDB hash: {disc.content_hash or '-'}")
    print(f"Scanning titles with {backend.name}…")
    info = backend.scan(disc, cancel=None)
    args.scan_log = getattr(info, "log", [])
    return disc, backend, info.titles


def _video_candidates(args, cfg, disc, titles):
    from .video.workflow import identify_disc, replan
    cands, errs = identify_disc(cfg, disc, titles, args.name or "", args.year or 0)
    for e in errs:
        print("warning:", e)
    ident = cands[min(args.match, len(cands) - 1)]
    if args.series or args.movie or args.season or args.first_episode:
        if args.series or args.movie:
            ident.is_series = bool(args.series)
        if args.season:
            ident.season = args.season
        if ident.source == "TheDiscDB" and (args.series or args.movie):
            ident.source = "manual"          # user overrides the database's layout
        replan(cfg, ident, titles, args.first_episode or None, errs)
    if args.name:
        ident.title = args.name
    if args.year:
        ident.year = args.year
    return cands, ident


def _print_plan(ident, titles):
    print(f"\n{ident.summary()}  ({'series, season %d' % ident.season if ident.is_series else 'movie'})")
    for t in titles:
        p = ident.plans.get(t.index)
        print(f"  {t.index:>5}  {t.duration_str:>8}  {t.size_str:>8}  {t.source_file:<11} "
              f"{p.describe() if p else 'Skip'}")


def cmd_video_info(args, cfg):
    from .video.ffmpeg import capabilities
    from .video.makemkv import license_status, makemkv_binary
    caps = capabilities()
    mk = makemkv_binary()
    print(f"MakeMKV: {mk or 'not installed'}" + (f"  ({license_status()})" if mk and license_status() else ""))
    print("FFmpeg: " + ", ".join(f"{k} {'yes' if v else 'no'}" for k, v in caps.items()))
    disc, _backend, titles = _video_open(args, cfg, require=False)
    cands, ident = _video_candidates(args, cfg, disc, titles)
    if len(cands) > 1:
        print("\nMatches (use --match N):")
        for i, c in enumerate(cands):
            print(f"  [{i}] {c.summary()}")
    _print_plan(ident, titles)
    if args.contribute:
        from .video.contribute import CONTRIBUTE_URL, write_pack
        files = write_pack(args.contribute, disc, ident, titles, args.scan_log)
        print(f"\nTheDiscDB contribution files written to {args.contribute}:")
        for f in files:
            print("  " + f)
        if not args.scan_log:
            print("  (no MakeMKV scan log: install MakeMKV, TheDiscDB's form needs it)")
        print(f"Submit them at {CONTRIBUTE_URL} (see README.txt there).")
    return 0


def cmd_video_rip(args, cfg):
    from .video.identify import TitlePlan
    from .video.ripper import VideoRipper
    if args.output:
        cfg.video_output_dir = args.output
    if args.keep_audio is not None:
        cfg.keep_audio_langs = args.keep_audio
    if args.keep_subs is not None:
        cfg.keep_sub_langs = args.keep_subs
    if args.deep_check:
        cfg.video_deep_check = True
    if args.no_db:
        cfg.veritydb_url = ""
    disc, backend, titles = _video_open(args, cfg)
    _cands, ident = _video_candidates(args, cfg, disc, titles)
    if args.titles:
        wanted = {int(x) for x in args.titles.split(",") if x.strip()}
        for t in titles:
            p = ident.plans.get(t.index) or TitlePlan()
            if t.index in wanted and p.kind == "skip":
                p.kind = "episode" if ident.is_series else "extra"
                p.name = p.name or f"Title {t.index}"
            elif t.index not in wanted:
                p.kind = "skip"
            ident.plans[t.index] = p
    if args.cover:
        with open(args.cover, "rb") as fh:
            ident.cover = fh.read()
        ident.cover_mime = "image/png" if args.cover.lower().endswith(".png") else "image/jpeg"
        ident.cover_source = f"your image ({os.path.basename(args.cover)})"
    elif cfg.video_box_art and not args.no_art:
        from .video.workflow import fetch_art
        fetch_art(cfg, ident)
        print(f"Box art: {ident.cover_source or 'none found'}")
    if args.no_art:
        cfg.video_box_art = False
    _print_plan(ident, titles)
    if not any(p.kind != "skip" for p in ident.plans.values()):
        print("Nothing to rip. Pick titles with --titles 1,2,3.")
        return 2

    def on_event(kind, **kw):
        if kind == "progress":
            print(f"\r  title {kw['index']:>5} {kw['phase']:<9} {kw['fraction'] * 100:5.1f}%",
                  end="", flush=True)
        elif kind == "title_done":
            r = kw["result"]
            print(f"\r  title {r.title.index:>5} {r.status.upper():<10} {r.plan.describe()}"
                  + (f"  ({r.message})" if r.problems else "") + " " * 10)

    drive = "" if args.path else _drive(cfg, args.device).label
    from .video.naming import library_dir
    res = VideoRipper(cfg, disc, backend, titles, ident, library_dir(cfg, ident),
                      drive, on_event=on_event).run()
    print(f"\nFinished: {res.base_dir}")
    if res.log_path:
        print(f"Log: {res.log_path}")
    if res.checksum_path:
        print(f"Checksums: {res.checksum_path}  (check later with sha256sum -c)")
    if cfg.eject_when_done and not res.cancelled and not args.path:
        from .toc import eject
        eject(disc.device)
    return 0 if res.all_ok else 1


def cmd_video_audio(args, cfg):
    from .metadata import AlbumMeta, fetch_cover
    from .video.audio import AudioRipper, mb_search
    if args.output:
        cfg.output_dir = args.output
    if args.format:
        cfg.output_format = "flac"
    disc, backend, titles = _video_open(args, cfg, require=not args.list)
    if args.title is not None:
        title = next((t for t in titles if t.index == args.title), None)
        if not title:
            print(f"No title {args.title}. Titles: {', '.join(str(t.index) for t in titles)}")
            return 2
    else:
        title = max(titles, key=lambda t: (t.duration, t.size))
    print(f"Title {title.index}: {title.duration_str}, {title.chapters} chapter(s)"
          + (f"  [{title.streams}]" if title.streams else ""))
    if args.list:
        return 0
    album = AlbumMeta(album=args.name or disc.best_name, album_artist=args.artist or "",
                      date=str(args.year or ""), source="manual")
    if args.lookup:
        cands = mb_search(album.album, album.album_artist)
        for i, c in enumerate(cands):
            print(f"  [{i}] {c.source}: {c.summary()}, {len(c.tracks)} tracks")
        if cands:
            album = cands[min(args.release, len(cands) - 1)]
            if cfg.embed_cover or cfg.save_cover_file:
                fetch_cover(album, cfg.cover_size)
    print("Using:", album.summary())
    skip = {int(x) for x in (args.skip or "").split(",") if x.strip()}

    def on_event(kind, **kw):
        if kind == "message":
            print(kw["text"])
        elif kind == "progress":
            print(f"\r  {kw['phase']:<10} {kw['fraction'] * 100:5.1f}%", end="", flush=True)
        elif kind == "track_done":
            r = kw["result"]
            print(f"\r  track {r.number:02d} {r.status.upper():<10} {r.title}  ({r.message})")

    res = AudioRipper(cfg, disc, backend, title, album, args.prefer, args.stream, skip,
                      on_event=on_event, output=args.keep).run()
    print(f"\nFinished: {res.album_dir}")
    if res.log_path:
        print(f"Log: {res.log_path}")
    return 0 if res.all_ok else 1


# ============================================================ vinyl & tape
def cmd_vinyl_inputs(args, cfg) -> int:
    from .vinyl.capture import list_sources
    srcs = list_sources()
    if not srcs:
        print("No audio inputs found. Plug in the turntable or interface.")
        return 1
    for s in srcs:
        print(f"{'*' if s.name == cfg.vinyl_input else ' '} {s.name}\n    {s.label()}" + ("  [USB]" if s.usb else ""))
    return 0


def cmd_vinyl_record(args, cfg) -> int:
    import math
    import time
    from .vinyl.analyze import analyze, mmss
    from .vinyl.capture import Recorder, list_sources
    name = args.input or cfg.vinyl_input
    srcs = list_sources()
    src = next((s for s in srcs if s.name == name), None) or (srcs[0] if srcs else None)
    if not src:
        print("No audio input found.", file=sys.stderr)
        return 1
    rate = args.rate or (cfg.vinyl_rate if not src.rates or cfg.vinyl_rate in src.rates else src.best_rate)
    rec = Recorder(src.name, rate, min(src.channels, 2))
    rec.record(args.output)
    print(f"Recording {src.description} at {rate / 1000:g} kHz / 24-bit to {args.output}. "
          "Ctrl+C to stop.")
    start = time.monotonic()
    try:
        while args.seconds is None or time.monotonic() - start < args.seconds:
            time.sleep(0.25)
            lv = rec.read_levels()
            bar = "#" * int(max(0, (20 * math.log10(max(max(lv.peak), 1e-6)) + 60)) / 2)
            print(f"\r{mmss(lv.seconds)}  {bar:<30} {'CLIP ' + str(lv.clipped) if lv.clipped else ''}",
                  end="", flush=True)
            if rec.error:
                break
    except KeyboardInterrupt:
        pass
    path = rec.stop()
    print()
    if rec.error:
        print(f"input error: {rec.error}", file=sys.stderr)
    if path:
        r = analyze(path)
        print(f"{mmss(r.seconds)} recorded, peak {max(r.peak_db):.1f} dBFS, {r.clipped} clipped, "
              f"{len(r.dropouts)} dropouts")
        for p in r.problems:
            print("  ! " + p)
    cfg.vinyl_input, cfg.vinyl_rate = src.name, rate
    cfg.save()
    return 0 if path else 1


def cmd_vinyl_check(args, cfg) -> int:
    from .vinyl.analyze import analyze, detect_tracks, mmss
    bad = 0
    for path in args.sides:
        r = analyze(path)
        tracks = detect_tracks(r)
        print(f"{path}: {mmss(r.seconds)}, {r.rate / 1000:g} kHz / {r.bits}-bit, peak "
              + " / ".join(f"{p:.1f}" for p in r.peak_db) + f" dBFS, {r.clipped} clipped, "
              f"{len(r.dropouts)} dropouts, {len(tracks)} tracks")
        for i, (a, b) in enumerate(tracks, 1):
            print(f"  {i:2d}. {mmss(a)} – {mmss(b)}  ({mmss(b - a)})")
        for p in r.problems:
            print("  ! " + p)
        bad += not r.ok
    return 1 if bad else 0


def cmd_vinyl_split(args, cfg) -> int:
    from .metadata import AlbumMeta
    from .vinyl.analyze import analyze, detect_tracks
    from .vinyl.export import Session, Side, export
    from .vinyl.meta import search, sides as release_sides
    album = AlbumMeta(album=args.album, album_artist=args.artist, date=args.year, source="manual")
    if args.release:
        found, errors = search("", args.release, args.kind, cfg.discogs_token)
        for e in errors:
            print(e, file=sys.stderr)
        if not found:
            return 1
        album = found[0]
        album.album = args.album or album.album
        album.album_artist = args.artist or album.album_artist
        album.date = args.year or album.date
        from .metadata import fetch_cover_anywhere
        try:
            fetch_cover_anywhere(album, cfg.cover_size, cfg.discogs_token)
        except Exception:
            pass
    if not (album.album and album.album_artist):
        print("Give --artist and --album, or --release.", file=sys.stderr)
        return 2
    counts = [int(x) for x in args.tracks.split(",")] if args.tracks else []
    per = release_sides(album) if album.tracks else {}
    sess = Session(args.kind, album=album, declick=args.declick)
    for i, path in enumerate(args.sides):
        letter = "ABCDEFGHIJKLMNOP"[i]
        r = analyze(path)
        want = counts[i] if i < len(counts) else (len(per[letter]) if per.get(letter) else None)
        sess.sides.append(Side(letter, path, r, detect_tracks(r, want)))
        sess.rate = r.rate
        print(f"Side {letter}: {len(sess.sides[-1].tracks)} tracks" + ("" if r.ok else "  (! " + "; ".join(r.problems) + ")"))
    if args.out:
        cfg.output_dir = args.out
    if args.format:
        cfg.vinyl_format = args.format
    res = export(sess, cfg, lambda i, n, t: print(f"  [{i}/{n}] {t}") if t else None)
    for t in res.tracks:
        print(f"{t.number:2d}. {t.position:<4} {t.title}  {'verified' if t.verified else 'NOT VERIFIED'}"
              + (f"  ! {t.message}" if t.message else ""))
    print(f"Saved to {res.folder}\nLog: {res.log_path}")
    return 0 if res.ok else 1


# ============================================================ background service
def cmd_serve(args, cfg) -> int:
    from .config import CONFIG_DIR
    from .server.api import serve
    db = args.db or os.path.join(CONFIG_DIR, "queue.db")
    os.makedirs(os.path.dirname(os.path.abspath(db)), exist_ok=True)
    return serve(cfg, db, args.host, args.port, not args.no_watch)


def _job_line(j: dict) -> str:
    prog = f" {j['progress'] * 100:3.0f}% {j['phase']}" if j["state"] == "running" else ""
    note = j.get("error") or (j.get("result") or {}).get("summary") or ""
    where = j["drive"] or (j["params"] or {}).get("path", "")
    return (f"{j['id']:>4}  {j['state']:<12} {j['kind']:<5} {where:<10} "
            f"{j['title'] or '-'}{prog}" + (f"\n      {note}" if note else ""))


def cmd_queue(args, cfg) -> int:
    import time
    from .server.client import Client
    c = Client.from_config(cfg, args.server or "", args.token or "")
    cmd = args.qcmd or "list"
    if cmd == "list":
        st = c.status()
        for d in st["drives"]:
            busy = f"job {d['job']}" if d.get("job") else ("job %s waiting" % d["queued"] if d.get("queued") else "idle")
            print(f"{d['device']:<10} {d['label']:<32} {d.get('disc') or 'empty':<8} {busy}")
        jobs = c.jobs()
        print("\n".join(_job_line(j) for j in jobs) if jobs else "No jobs.")
        return 0
    if cmd == "add":
        drive = args.drive
        if not drive and not args.path:
            drives = c.status()["drives"]
            if not drives:
                print("No drives.", file=sys.stderr)
                return 1
            drive = drives[0]["device"]
        params = {"require_match": not args.allow_unknown}
        for k in ("path", "release", "name"):
            if getattr(args, k, None) is not None:
                params[k] = getattr(args, k)
        j = c.add(args.kind, drive, params)
        print(f"Queued job {j['id']}")
        return 0
    if cmd == "cancel":
        print(c.cancel(args.id))
        return 0
    if cmd == "retry":
        j = c.retry(args.id, {"require_match": False} if args.allow_unknown else None)
        print(f"Job {j['id']} queued again")
        return 0
    if cmd == "remove":
        c.remove(args.id)
        return 0
    if cmd == "log":
        print(c.log(args.id))
        return 0
    if cmd == "follow":
        after = 0
        while True:
            for ev in c.events(args.id, after):
                after = ev["id"]
                print(time.strftime("%H:%M:%S", time.localtime(ev["ts"])), ev["text"])
            j = c.job(args.id)
            if j["state"] not in ("queued", "running"):
                print(_job_line(j))
                return 0 if j["state"] == "done" else 1
            time.sleep(1)
    return 2


def main(argv=None) -> int:
    from .platform import setup_path
    setup_path()
    p = argparse.ArgumentParser(prog="verity", description="Secure CD, DVD and Blu-ray ripper")
    p.add_argument("--version", action="version", version=f"Verity {__version__}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="open the window (default)")
    s = sub.add_parser("drives", help="list optical drives")
    s = sub.add_parser("offset", help="look up the drive read offset in AccurateRip's list")
    s.add_argument("-d", "--device")
    s.add_argument("--save", action="store_true")
    s = sub.add_parser("info", help="show the disc's TOC and IDs")
    s.add_argument("-d", "--device")
    s.add_argument("--gaps", action="store_true", help="also scan pre-gaps with cdrdao")
    s = sub.add_parser("rip", help="rip the disc from the terminal")
    s.add_argument("-d", "--device")
    s.add_argument("--offset", type=int)
    s.add_argument("--format", choices=["flac", "wav", "both"])
    s.add_argument("-o", "--output")
    s.add_argument("--release", type=int, default=0, help="index of the metadata match to use")
    s.add_argument("--no-test-copy", action="store_true")
    s.add_argument("--no-gaps", action="store_true", help="skip pre-gap detection")
    s.add_argument("--no-htoa", action="store_true", help="don't rip hidden track one audio")
    s = sub.add_parser("split", help="split an album image (FLAC/WAV/APE…) into tracks by its cue sheet")
    s.add_argument("cue", help="the .cue file")
    s.add_argument("--format", choices=["flac", "wav", "both"])
    s.add_argument("-o", "--output", help="folder to save into (default: your rip folder)")
    s.add_argument("--here", action="store_true", help="save next to the image")
    s.add_argument("--lookup", action="store_true", help="also look the disc up on MusicBrainz")
    s.add_argument("--release", type=int, default=0,
                   help="which tag source to use: 0 = cue sheet, 1+ = lookup results")
    v = sub.add_parser("video", help="DVD / Blu-ray / UHD: show or rip titles")
    vsub = v.add_subparsers(dest="vcmd", required=True)
    for name, hlp in (("info", "list titles and how they'd be named"),
                      ("rip", "rip, verify and tag the disc"),
                      ("audio", "save a title's audio as FLAC tracks, one per chapter")):
        s = vsub.add_parser(name, help=hlp)
        s.add_argument("-d", "--device")
        s.add_argument("--path", help="a folder backup (with VIDEO_TS or BDMV) instead of a disc")
        s.add_argument("--match", type=int, default=0, help="index of the identification to use")
        s.add_argument("--name", help="movie or show name (overrides the lookup)")
        s.add_argument("--year", type=int)
        g = s.add_mutually_exclusive_group()
        g.add_argument("--movie", action="store_true")
        g.add_argument("--series", action="store_true")
        s.add_argument("--season", type=int)
        s.add_argument("--first-episode", type=int, help="episode number of the first episode")
        if name == "audio":
            s.add_argument("--title", type=int, help="title to use (default: the longest)")
            s.add_argument("--stream", type=int, help="audio track number (0 = first)")
            s.add_argument("--prefer", choices=["best", "stereo", "surround"], default="best",
                           help="which audio track to pick automatically")
            s.add_argument("--artist")
            s.add_argument("--lookup", action="store_true",
                           help="get track names from MusicBrainz (DVD/Blu-ray releases)")
            s.add_argument("--release", type=int, default=0)
            s.add_argument("--skip", help="comma-separated chapter numbers to leave out")
            s.add_argument("--keep", choices=["auto", "flac", "original", "wav"], default="auto",
                           help="auto: FLAC for lossless audio, original format (.mka) for "
                                "lossy audio; flac / original / wav: always that")
            s.add_argument("-o", "--output", help="music folder (default: your CD rip folder)")
            s.add_argument("--list", action="store_true", help="only show the titles")
            s.add_argument("--format", choices=["flac"], help=argparse.SUPPRESS)
        if name == "info":
            s.add_argument("--contribute", metavar="DIR",
                           help="write the files TheDiscDB's contribution form needs to DIR")
        if name == "rip":
            s.add_argument("--no-db", action="store_true",
                           help="don't check or share checksums with the Verity rip database")
            s.add_argument("--titles", help="comma-separated title numbers to rip")
            s.add_argument("-o", "--output")
            s.add_argument("--deep-check", action="store_true",
                           help="decode every file with FFmpeg to look for errors")
            s.add_argument("--keep-audio", metavar="LANGS",
                           help="audio languages to keep, e.g. eng,jpn (default: settings)")
            s.add_argument("--keep-subs", metavar="LANGS",
                           help="subtitle languages to keep, e.g. eng (default: settings)")
            s.add_argument("--cover", help="use this image as the box art")
            s.add_argument("--no-art", action="store_true", help="don't fetch or save box art")
    vn = sub.add_parser("vinyl", help="vinyl / tape: list inputs, record a side, check and split recordings")
    vns = vn.add_subparsers(dest="vncmd", required=True)
    vns.add_parser("inputs", help="list audio inputs (USB turntables, interfaces…)")
    s = vns.add_parser("record", help="record a side to a 24-bit WAV (Ctrl+C to stop)")
    s.add_argument("output", help="WAV file to write")
    s.add_argument("--input", help="input name from 'verity vinyl inputs' (default: last used)")
    s.add_argument("--rate", type=int, help="sample rate, e.g. 96000")
    s.add_argument("--seconds", type=float, help="stop after this many seconds")
    s = vns.add_parser("check", help="check recorded sides for clipping, dropouts and level, and show the tracks found")
    s.add_argument("sides", nargs="+", help="WAV files, one per side (A, B, …)")
    s = vns.add_parser("split", help="split recorded sides into tagged, verified FLAC tracks")
    s.add_argument("sides", nargs="+", help="WAV files, one per side, in order (A, B, …)")
    s.add_argument("--artist", default=""); s.add_argument("--album", default="")
    s.add_argument("--year", default="")
    s.add_argument("--release", help="Discogs release link or number for the track list")
    s.add_argument("--tracks", help="tracks per side, e.g. 5,4 (default: from --release, else found automatically)")
    s.add_argument("--kind", choices=["vinyl", "cassette", "reel", "dat"], default="vinyl")
    s.add_argument("--format", choices=["flac", "wav", "both"])
    s.add_argument("--declick", action="store_true", help="remove clicks with FFmpeg's adeclick")
    s.add_argument("--out", help="output folder (default: your music folder)")
    s = sub.add_parser("serve", help="run Verity in the background: a rip queue for every drive, "
                                     "a web page and API")
    s.add_argument("--host", help="address to listen on (default 127.0.0.1; 0.0.0.0 for the network)")
    s.add_argument("--port", type=int, help="port (default 8642)")
    s.add_argument("--no-watch", action="store_true", help="don't queue discs when they're inserted")
    s.add_argument("--db", help="queue database (default ~/.config/verity/queue.db)")
    q = sub.add_parser("queue", help="see and control the background service's rip queue")
    q.add_argument("--server", help="service address, e.g. http://chunk:8642 (default: this computer)")
    q.add_argument("--token", help="the service's token (default: from this computer's config)")
    qs = q.add_subparsers(dest="qcmd")
    qs.add_parser("list", help="drives and jobs (the default)")
    s = qs.add_parser("add", help="queue a rip")
    s.add_argument("kind", choices=["cd", "video"])
    s.add_argument("drive", nargs="?", default="", help="e.g. /dev/sr1 (default: first drive)")
    s.add_argument("--path", help="video: a disc image (.iso) or folder instead of a drive")
    s.add_argument("--allow-unknown", action="store_true",
                   help="rip even if the disc isn't recognised (default: wait for review)")
    s.add_argument("--release", type=int, help="which match to use (0 = first)")
    s.add_argument("--name", help="video: the title, for discs TheDiscDB doesn't know")
    for name in ("cancel", "retry", "log", "remove"):
        s = qs.add_parser(name, help={"cancel": "stop a queued or running job",
                                      "retry": "run a finished job again",
                                      "log": "show a job's rip log", "remove": "forget a finished job"}[name])
        s.add_argument("id", type=int)
        if name == "retry":
            s.add_argument("--allow-unknown", action="store_true",
                           help="rip a disc that was waiting for review with guessed names")
    s = qs.add_parser("follow", help="show a job's progress as it happens")
    s.add_argument("id", type=int)
    args = p.parse_args(argv)
    cfg = Config.load()

    if args.cmd in (None, "gui"):
        from .gui import run
        return run()
    try:
        if args.cmd == "split":
            return cmd_split(args, cfg)
        if args.cmd == "serve":
            return cmd_serve(args, cfg)
        if args.cmd == "queue":
            return cmd_queue(args, cfg)
        if args.cmd == "vinyl":
            return {"inputs": cmd_vinyl_inputs, "record": cmd_vinyl_record,
                    "check": cmd_vinyl_check, "split": cmd_vinyl_split}[args.vncmd](args, cfg)
        if args.cmd == "video":
            return {"info": cmd_video_info, "rip": cmd_video_rip,
                    "audio": cmd_video_audio}[args.vcmd](args, cfg)
        return {"drives": cmd_drives, "offset": cmd_offset, "info": cmd_info,
                "rip": cmd_rip}[args.cmd](args, cfg)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
