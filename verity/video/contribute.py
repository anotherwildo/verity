"""Help add a disc that TheDiscDB doesn't know yet.

TheDiscDB (https://thediscdb.com) takes new discs through its website's contribution
form.  The form wants the disc's MakeMKV scan log and, for each title worth naming, what
it is.  Verity already has both after you've named the titles, so this writes them in the
same layout TheDiscDB keeps in its data repository:

    <folder>/disc01.txt            MakeMKV robot-mode scan log (drive serials removed)
    <folder>/disc01-summary.txt    one block per named title
    <folder>/disc01.json           the same as JSON, with the content hash
    <folder>/README.txt            what to do with them
"""
from __future__ import annotations

import json
import os
import re

from .disc import VideoDisc, VideoTitle
from .identify import Identity, TitlePlan

CONTRIBUTE_URL = "https://thediscdb.com/contribute"
TYPES = {"main": "MainMovie", "episode": "Episode", "extra": "Extra"}
FORMATS = {"dvd": "DVD", "bluray": "Blu-ray", "uhd": "4K"}


def hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return ""


def redact_log(lines: list[str]) -> list[str]:
    """Drop drive model / serial numbers, as TheDiscDB's own logs do."""
    out = []
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("DRV:"):
            parts = line.split(",")
            if len(parts) >= 7:
                parts[4:7] = ['"***"' if p.strip('"') else '""' for p in parts[4:7]]
            line = ",".join(parts)
        line = re.sub(r"(?i)(serial(?: number)?[:= ]+)\S+", r"\1***", line)
        out.append(line)
    return out


def file_name(ident: Identity, plan: TitlePlan) -> str:
    name = plan.name or ""
    if plan.kind == "episode":
        ep = f"S{plan.season:02d}.E{plan.episode:02d}"
        return f"{ep}.{name}.mkv" if name else f"{ep}.mkv"
    if plan.kind == "main":
        base = f"{ident.title} ({ident.year})" if ident.year else ident.title
        return f"{base}.mkv"
    return f"{name or 'Extra'}.mkv"


def item(ident: Identity, plan: TitlePlan) -> dict:
    d = {"Title": plan.name or (ident.title if plan.kind == "main" else ""),
         "Type": TYPES.get(plan.kind, "Extra")}
    if plan.kind == "episode":
        d["Season"] = str(plan.season)
        d["Episode"] = str(plan.episode)
    return d


def summary_text(ident: Identity, titles: list[VideoTitle]) -> str:
    blocks = []
    for t in titles:
        plan = ident.plans.get(t.index)
        if not plan or plan.kind == "skip":
            continue
        it = item(ident, plan)
        L = [f"Name: {it['Title']}",
             f"Source file name: {t.source_file}",
             f"Duration: {hms(t.duration)}",
             f"Chapters count: {t.chapters}",
             f"Size: {human_size(t.size)}",
             f"Segment count: {len([s for s in t.segment_map.split(',') if s])}",
             f"Segment Map: {t.segment_map}"]
        if plan.kind == "episode":
            L += [f"Season: {plan.season}", f"Episode: {plan.episode}"]
        L += [f"Type: {it['Type']}", f"File name: {file_name(ident, plan)}"]
        blocks.append("\n".join(L))
    return "\n\n".join(blocks) + "\n"


def disc_json(disc: VideoDisc, ident: Identity, titles: list[VideoTitle]) -> dict:
    out = []
    for t in titles:
        plan = ident.plans.get(t.index)
        d = {"Index": t.index, "SourceFile": t.source_file, "SegmentMap": t.segment_map,
             "Duration": hms(t.duration), "Size": t.size, "DisplaySize": human_size(t.size)}
        if plan and plan.kind != "skip":
            d["Item"] = item(ident, plan)
        out.append(d)
    name = ident.disc_name or disc.label
    return {"Index": 1, "Slug": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
            "Name": name, "Format": FORMATS.get(disc.kind, disc.kind),
            "ContentHash": disc.content_hash, "Titles": out}


def readme(disc: VideoDisc, ident: Identity) -> str:
    what = f"{ident.title} ({ident.year})" if ident.year else ident.title or disc.label
    return f"""Adding this disc to TheDiscDB
==============================

Disc:          {what}
Volume label:  {disc.label}
Format:        {FORMATS.get(disc.kind, disc.kind)}
Content hash:  {disc.content_hash}

1. Open {CONTRIBUTE_URL} and sign in (their disc scan step needs Chrome or Edge).
2. Pick the movie or show, then the release (check the UPC on the case).
3. When it asks for the MakeMKV log, paste or upload disc01.txt.
4. Name the titles as in disc01-summary.txt.  The source file names and
   segment maps there are what the form shows for each title.

Once they've reviewed it, Verity (and everyone else) will recognise this disc.
"""


def write_pack(folder: str, disc: VideoDisc, ident: Identity, titles: list[VideoTitle],
               scan_log: list[str]) -> list[str]:
    os.makedirs(folder, exist_ok=True)
    files = {
        "disc01-summary.txt": summary_text(ident, titles),
        "disc01.json": json.dumps(disc_json(disc, ident, titles), indent=2, ensure_ascii=False) + "\n",
        "README.txt": readme(disc, ident),
    }
    if scan_log:
        files["disc01.txt"] = "\n".join(redact_log(scan_log)) + "\n"
    written = []
    for name, text in files.items():
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        written.append(path)
    return written
