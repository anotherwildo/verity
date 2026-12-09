"""Entry point.  `verity` opens the window; `verity <command>` works in a terminal."""
from __future__ import annotations

import argparse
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


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="verity", description="Secure CD ripper")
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
    args = p.parse_args(argv)
    cfg = Config.load()

    if args.cmd in (None, "gui"):
        from .gui import run
        return run()
    try:
        return {"drives": cmd_drives, "offset": cmd_offset, "info": cmd_info,
                "rip": cmd_rip}[args.cmd](args, cfg)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
