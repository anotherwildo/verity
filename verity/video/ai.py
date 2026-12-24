"""AI naming: a local model (Ollama) looks at what was ripped and says which title is which.

Used when no database knows the disc, so titles only have Verity's length-based guess.
After the titles are ripped, and before they are moved into the library:

1. For each title, two contact sheets of frames (the opening minutes, where title cards and
   episode captions are, and the rest, up to the end credits) and some subtitle text, if the
   subtitles are text.
2. A vision model describes each title: an episode or an extra, what kind of extra, and any
   title or episode text on screen.
3. A text step matches those descriptions, the lengths and the disc order with the season's
   episode list from TMDB (names, plot summaries and running times).
4. Confident answers replace the guess; unsure ones are written in the rip log.

Nothing leaves the computer except the requests to your Ollama server.  A checksum match
from the rip database or TheDiscDB always wins: those titles are never touched.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field

DEFAULT_URL = "http://127.0.0.1:11434"
# models that can see images, best first (what fits a 6-8 GB graphics card)
VISION = ("qwen2.5vl", "qwen3-vl", "gemma3", "llama3.2-vision", "minicpm-v", "llava", "moondream")
TEXT = ("qwen3:8b", "qwen3", "qwen2.5", "llama3.1", "gemma3", "mistral")
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
# Jellyfin / Plex / Kodi extras folders
EXTRA_FOLDERS = {
    "behind the scenes": "behind the scenes", "making of": "behind the scenes",
    "documentary": "behind the scenes", "deleted scene": "deleted scenes",
    "interview": "interviews", "featurette": "featurettes", "trailer": "trailers",
    "short": "shorts", "scene": "scenes", "clip": "clips", "sample": "samples",
}


class AIError(RuntimeError):
    pass


# ================================================================ Ollama
class Ollama:
    def __init__(self, url: str = "", timeout: float = 600):
        self.url = (url or os.environ.get("OLLAMA_URL") or DEFAULT_URL).rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, body: dict, timeout: float):
        req = urllib.request.Request(self.url + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def models(self) -> list[str]:
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=5) as r:
                return [m["name"] for m in json.load(r).get("models", [])
                        if "embed" not in m["name"].lower()]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def chat_json(self, model: str, prompt: str, images: list[bytes] = (), system: str = "") -> dict:
        msgs = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt,
             **({"images": [base64.b64encode(i).decode() for i in images]} if images else {})}]
        body = {"model": model, "messages": msgs, "stream": False, "format": "json",
                "think": False, "options": {"temperature": 0.1, "num_ctx": 8192}}
        try:
            try:
                out = self._post("/api/chat", body, self.timeout)
            except urllib.error.HTTPError as e:
                if "think" not in _err(e).lower():
                    raise AIError(_err(e)) from None
                body.pop("think")                        # a model that can't turn thinking off
                out = self._post("/api/chat", body, self.timeout)
        except urllib.error.HTTPError as e:
            raise AIError(_err(e)) from None
        except OSError as e:
            raise AIError(f"couldn't reach Ollama at {self.url}: {e}") from None
        text = ((out or {}).get("message") or {}).get("content") or ""
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
        try:
            return json.loads(text)
        except ValueError:
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except ValueError:
                    pass
        raise AIError(f"{model} didn't answer in JSON: {text[:120]!r}")


def _err(e) -> str:
    try:
        return json.loads(e.read()).get("error") or f"Ollama said {e.code}"
    except (ValueError, OSError, AttributeError):
        return f"Ollama said {getattr(e, 'code', '?')}"


def pick(models: list[str], wanted: str, families: tuple[str, ...]) -> str:
    """The wanted model if it's installed, else the best installed one of these families."""
    if wanted:
        for m in models:
            if m == wanted or m == f"{wanted}:latest":
                return m
    for fam in families:
        for m in models:
            if m == fam or m.startswith(fam + ":") or m.startswith(fam + "-"):
                return m
    return ""


def check(cfg) -> dict:
    """What naming would use: {'url', 'vision', 'text', 'models', 'error'}."""
    client = Ollama(cfg.ai_url)
    models = client.models()
    vision = pick(models, cfg.ai_vision_model, VISION)
    text = pick(models, cfg.ai_text_model, TEXT) or vision
    err = ""
    if not models:
        err = f"Ollama isn't answering at {client.url}"
    elif not vision:
        err = ("no model that can see pictures is installed; try: ollama pull qwen2.5vl:7b "
               "(or gemma3:4b)")
    return {"url": client.url, "vision": vision, "text": text, "models": models, "error": err}


# ================================================================ clues from a ripped file
@dataclass
class Clues:
    index: int
    duration: float
    position: int                      # order on the disc (1 = first)
    guess: str = ""                    # Verity's length-based guess, e.g. "S01E09"
    sheets: list[bytes] = field(default_factory=list)
    dialogue: str = ""
    seen: dict = field(default_factory=dict)   # what the vision model said


def _times(duration: float) -> tuple[list[float], list[float]]:
    d = max(duration, 1.0)
    opening = [t for t in (8, 25, 45, 70, 100, 140) if t < d * 0.4] or [d * 0.05]
    body = [d * f for f in (0.2, 0.4, 0.6, 0.8)] + [max(d - 90, d * 0.9), max(d - 25, d * 0.95)]
    return opening, body


def contact_sheet(path: str, times: list[float], width: int = 448, ffmpeg: str = "ffmpeg") -> bytes:
    """Frames at these times, side by side in rows of three, as one JPEG."""
    times = times[:6]
    if not times:
        return b""
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    for t in times:
        args += ["-ss", f"{t:.2f}", "-i", path]
    n = len(times)
    cols = min(3, n)
    chains = "".join(f"[{i}:v:0]scale={width}:-2,setsar=1,trim=end_frame=1[f{i}];" for i in range(n))
    layout = "|".join(f"{'+'.join(['w0'] * (i % cols)) or '0'}_{'+'.join(['h0'] * (i // cols)) or '0'}"
                      for i in range(n))
    graph = chains + "".join(f"[f{i}]" for i in range(n)) + \
        (f"xstack=inputs={n}:layout={layout}:fill=black[out]" if n > 1 else "null[out]")
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "sheet.jpg")
        try:
            subprocess.run(args + ["-filter_complex", graph, "-map", "[out]", "-frames:v", "1",
                                   "-q:v", "4", "-y", out],
                           capture_output=True, timeout=180, check=True)
            with open(out, "rb") as fh:
                return fh.read()
        except (OSError, subprocess.SubprocessError):
            return b""


def subtitle_text(path: str, limit: int = 1200, ffprobe: str = "ffprobe", ffmpeg: str = "ffmpeg") -> str:
    """Some dialogue from the first text subtitle track (picture subtitles are skipped)."""
    try:
        p = subprocess.run([ffprobe, "-v", "error", "-select_streams", "s", "-show_entries",
                            "stream=index,codec_name:stream_tags=language", "-of", "json", path],
                           capture_output=True, text=True, timeout=60)
        streams = json.loads(p.stdout or "{}").get("streams") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    text_streams = [s for s in streams if (s.get("codec_name") or "") in TEXT_SUBS]
    text_streams.sort(key=lambda s: ((s.get("tags") or {}).get("language", "") not in ("eng", "en"),))
    if not text_streams:
        return ""
    try:
        p = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-i", path, "-map",
                            f"0:{text_streams[0]['index']}", "-f", "srt", "-"],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [ln.strip() for ln in p.stdout.splitlines()
             if ln.strip() and not ln.strip().isdigit() and "-->" not in ln]
    text = " ".join(re.sub(r"<[^>]+>|\{[^}]+\}", "", ln) for ln in lines)
    if len(text) <= limit:
        return text
    half = limit // 2                       # the start and the middle of the title
    mid = len(text) // 2
    return text[:half] + " … " + text[mid:mid + half]


def gather(path: str, index: int, duration: float, position: int, guess: str = "") -> Clues:
    opening, body = _times(duration)
    c = Clues(index, duration, position, guess)
    for times in (opening, body):
        sheet = contact_sheet(path, times)
        if sheet:
            c.sheets.append(sheet)
    c.dialogue = subtitle_text(path)
    return c


# ================================================================ asking the models
SYSTEM = ("You help catalogue a DVD or Blu-ray rip. Answer only with JSON. Never guess "
          "text you can't read; leave it empty.")


def _mmss(s: float) -> str:
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def describe(client: Ollama, model: str, show: str, is_series: bool, c: Clues) -> dict:
    what = f'the TV series "{show}"' if is_series else f'the film "{show}"'
    prompt = (
        f"These are frames from one title ({_mmss(c.duration)} long) on a disc of {what}.\n"
        "Picture 1: frames from the first two minutes (opening titles, title cards, "
        "episode captions). Picture 2: frames from later in the title and the end credits.\n"
        + (f"Some dialogue from its subtitles: \"{c.dialogue}\"\n" if c.dialogue else "")
        + "Say what this title is. JSON keys:\n"
        '  "kind": "episode" (an episode or part of the series itself), "main" (the film '
        'itself), or "extra" (anything else: documentary, making-of, interview, trailer, '
        'deleted scene, promo, gallery, menu loop),\n'
        '  "extra_type": for extras one of "behind the scenes", "documentary", "interview", '
        '"deleted scene", "featurette", "trailer", "short", "other"; else "",\n'
        '  "screen_title": story, episode or programme title written on screen, exactly as '
        'shown, or "",\n'
        '  "screen_part": part or episode number written on screen (e.g. "Episode 3", '
        '"Part Two"), or "",\n'
        '  "summary": one or two sentences on what happens or what it shows.')
    return client.chat_json(model, prompt, c.sheets, SYSTEM)


def match(client: Ollama, model: str, show: str, season: int, clues: list[Clues],
          episodes: dict[int, dict], first_episode: int) -> list[dict]:
    """Decide, for every title at once, which episode it is or what kind of extra."""
    eps = "\n".join(
        f"  E{n}: {e.get('name') or ''}"
        + (f" ({e['runtime']} min)" if e.get("runtime") else "")
        + (f" — {(e.get('overview') or '')[:220]}" if e.get("overview") else "")
        for n, e in sorted(episodes.items())) or "  (no episode list available)"
    rows = "\n".join(
        f"  Title {c.index}: disc position {c.position}, {_mmss(c.duration)}, current guess "
        f"{c.guess or 'none'}; looks like: {json.dumps(c.seen, ensure_ascii=False)}"
        + (f'; dialogue: "{c.dialogue[:300]}"' if c.dialogue else "")
        for c in clues)
    prompt = (
        f'A disc of "{show}", season {season}. Verity guessed episodes by length and disc '
        f"order, starting at episode {first_episode}.\n"
        f"The season's episodes:\n{eps}\n\nThe titles on the disc:\n{rows}\n\n"
        "Decide what each title is. Episodes on a disc are normally in order and consecutive. "
        "Match on-screen titles and plot to the episode list; a title about twice an "
        "episode's length can be two episodes. Documentaries and other extras are not "
        "episodes even when they are as long as one.\n"
        'Answer {"titles": [{"title": <title number>, "kind": "episode" | "extra" | "skip", '
        '"episode": <number or 0>, "last_episode": <number or 0>, '
        '"extra_type": "" or one of "behind the scenes", "documentary", "interview", '
        '"deleted scene", "featurette", "trailer", "short", "other", '
        '"name": "<episode or extra name>", "confidence": <0.0-1.0>, '
        '"why": "<a few words>"}]}. Use "skip" only for menus, logos or repeats.')
    out = client.chat_json(model, prompt, (), SYSTEM)
    rows = out.get("titles") if isinstance(out, dict) else out
    return [r for r in (rows or []) if isinstance(r, dict)]


# ================================================================ putting it together
def extra_folder(kind: str) -> str:
    return EXTRA_FOLDERS.get((kind or "").strip().lower(), "extras")


def apply(plans: dict, answers: list[dict], episodes: dict[int, dict], season: int,
          min_conf: float, is_series: bool) -> list[str]:
    """Use the confident answers; return log lines for everything that was looked at."""
    from .identify import TitlePlan
    notes, used = [], set()
    answers = sorted(answers, key=lambda a: -_num(a.get("confidence")))
    for a in answers:
        idx = int(_num(a.get("title")))
        plan = plans.get(idx)
        if plan is None or plan.source not in ("guess", "AI"):
            continue
        conf = _num(a.get("confidence"))
        kind = str(a.get("kind") or "")
        why = str(a.get("why") or "")[:80]
        new = None
        if kind == "episode" and is_series:
            ep = int(_num(a.get("episode")))
            last = max(ep, int(_num(a.get("last_episode"))))
            span = set(range(ep, last + 1))
            if ep <= 0 or (episodes and not span <= set(episodes)) or span & used or last - ep > 3:
                notes.append(f"title {idx}: AI said episode {ep}, which doesn't fit; kept the guess")
                continue
            name = " / ".join(episodes[n]["name"] for n in sorted(span)
                              if episodes.get(n, {}).get("name")) or str(a.get("name") or "")
            new = TitlePlan("episode", name, season, ep, last, source="AI")
        elif kind == "extra":
            folder = extra_folder(str(a.get("extra_type") or ""))
            name = str(a.get("name") or "").strip() or f"Extra {idx}"
            new = TitlePlan("extra", name[:80], season if is_series else 0, extra_folder=folder,
                            source="AI")
        elif kind == "skip":
            new = TitlePlan("skip", source="AI")
        else:
            continue
        label = new.describe() if new.kind != "skip" else "skip"
        if conf >= min_conf:
            if new.kind == "episode":
                used |= set(range(new.episode, new.last_episode + 1))
            if new.kind == "skip" and plan.kind != "skip":
                notes.append(f"title {idx}: AI says it's a menu or repeat ({conf:.0%}); kept it "
                             f"as {plan.describe()} to be safe")
                continue
            notes.append(f"title {idx}: {plan.describe()} → {label} ({conf:.0%}; {why})")
            plans[idx] = new
        else:
            if plan.kind == "episode":
                used |= set(range(plan.episode, plan.last_episode + 1))
            notes.append(f"title {idx}: AI unsure ({conf:.0%}), maybe {label}; kept "
                         f"{plan.describe()} ({why})")
    return notes


def clashes(plans: dict) -> list[str]:
    """Two titles named as the same episode: say so (the second file gets " (2)")."""
    seen, out = {}, []
    for idx, p in sorted(plans.items()):
        if p.kind != "episode":
            continue
        for n in range(p.episode, max(p.episode, p.last_episode) + 1):
            if n in seen:
                out.append(f"check: titles {seen[n]} and {idx} are both episode {n}")
            seen.setdefault(n, idx)
    return out


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def name_titles(cfg, ident, items: list[tuple], episodes: dict[int, dict] | None = None,
                progress=lambda text, f: None, cancelled=lambda: False) -> list[str]:
    """items: (title, plan, ripped file).  Changes ident.plans; returns log lines."""
    guessed = [(t, p, path) for t, p, path in items if p.source == "guess" and path]
    if not guessed:
        return []
    found = check(cfg)
    if found["error"]:
        return [f"AI naming skipped: {found['error']}"]
    client = Ollama(found["url"])
    first = min((p.episode for _, p, _ in guessed if p.kind == "episode"), default=1)
    clues = []
    order = sorted(t.index for t, _, _ in items)
    for n, (t, p, path) in enumerate(guessed):
        if cancelled():
            return ["AI naming cancelled"]
        progress(f"AI: looking at title {t.index}", n / (len(guessed) + 1))
        c = gather(path, t.index, t.duration, order.index(t.index) + 1,
                   p.describe() if p.kind != "skip" else "")
        try:
            c.seen = describe(client, found["vision"], ident.title, ident.is_series, c)
        except AIError as e:
            return [f"AI naming stopped: {e}"]
        clues.append(c)
    progress("AI: matching titles to episodes", len(guessed) / (len(guessed) + 1))
    notes = [f"AI naming with {found['vision']}"
             + (f" and {found['text']}" if found["text"] != found["vision"] else "")
             + f" at {found['url']}"]
    if ident.is_series:
        try:
            answers = match(client, found["text"], ident.title, ident.season or 1, clues,
                            episodes or {}, first)
        except AIError as e:
            return notes + [f"AI matching stopped: {e}"]
    else:   # a film: only sort the extras (the main feature stays the longest title)
        answers = [{"title": c.index, "kind": c.seen.get("kind"), "extra_type":
                    c.seen.get("extra_type"), "name": c.seen.get("screen_title") or "",
                    "confidence": 0.8 if c.seen.get("kind") == "extra" else 0}
                   for c in clues if ident.plans[c.index].kind == "extra"]
    for c in clues:
        s = c.seen
        notes.append(f"  title {c.index} ({_mmss(c.duration)}): {s.get('kind', '?')}"
                     + (f", on screen: {s.get('screen_title')} {s.get('screen_part') or ''}".rstrip()
                        if s.get("screen_title") else "")
                     + (f" — {str(s.get('summary'))[:160]}" if s.get("summary") else ""))
    notes += apply(ident.plans, answers, episodes or {}, ident.season or 1,
                   cfg.ai_min_confidence, ident.is_series)
    notes += clashes(ident.plans)
    progress("AI: done", 1.0)
    return notes
