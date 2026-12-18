"""Check a recorded side and find the tracks on it.

What can be verified about an analogue recording is that the digital side of it is clean:
no clipping, no audio lost on the way in (dropouts show up as stretches of exact digital
silence, which a playing record never produces), no large DC offset, and a sensible level.
"""
from __future__ import annotations

import math
import wave
from dataclasses import dataclass, field

import numpy as np

STEP = 0.1                           # envelope resolution, seconds


@dataclass
class SideReport:
    path: str
    rate: int
    bits: int
    channels: int
    seconds: float
    peak_db: list[float]             # per channel, dBFS
    rms_db: float                    # loudness of the music part
    clipped: int                     # samples at full scale
    clip_times: list[float]          # where clipping happened (first few)
    dc_offset: list[float]           # per channel, fraction of full scale
    dropouts: list[tuple[float, float]]   # (time, milliseconds) of digital silence mid-side
    envelope: np.ndarray = field(repr=False, default=None)   # dBFS every STEP seconds
    noise_db: float = -120.0         # surface noise between tracks

    @property
    def problems(self) -> list[str]:
        out = []
        if self.clipped:
            out.append(f"{self.clipped} clipped sample(s) (first at {mmss(self.clip_times[0])}): "
                       "turn the input gain down and record again")
        if self.dropouts:
            out.append(f"{len(self.dropouts)} dropout(s) (first at {mmss(self.dropouts[0][0])}): "
                       "audio was lost between the input and the computer")
        if max(self.peak_db) < -18 and self.seconds > 30:
            out.append(f"low level (peak {max(self.peak_db):.1f} dBFS): turn the input gain up "
                       "for a better recording")
        if max(abs(d) for d in self.dc_offset) > 0.01:
            out.append("DC offset above 1%: check the preamp / interface")
        return out

    @property
    def ok(self) -> bool:
        return not (self.clipped or self.dropouts)


def mmss(t: float) -> str:
    t = max(t, 0)
    return f"{int(t // 60)}:{t % 60:04.1f}"


def db(x: float) -> float:
    return 20 * math.log10(x) if x > 0 else -120.0


def read_block(w: wave.Wave_read, frames: int) -> np.ndarray:
    """Next frames as int32 (scaled to 32-bit full scale), shape (n, channels)."""
    return decode(w.readframes(frames), w.getsampwidth(), w.getnchannels())


def decode(raw: bytes, width: int, ch: int) -> np.ndarray:
    """PCM bytes → int32 scaled to 32-bit full scale, shape (n, channels)."""
    if not raw:
        return np.zeros((0, ch), dtype=np.int32)
    if width == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        x = np.zeros((len(b), 4), dtype=np.uint8)
        x[:, 1:] = b
        s = x.view("<i4").reshape(-1)
    elif width == 2:
        s = np.frombuffer(raw, dtype="<i2").astype(np.int32) << 16
    elif width == 4:
        s = np.frombuffer(raw, dtype="<i4")
    else:
        s = (np.frombuffer(raw, dtype=np.uint8).astype(np.int32) - 128) << 24
    return s.reshape(-1, ch)


def analyze(path: str, progress=None) -> SideReport:
    with wave.open(path, "rb") as w:
        rate, ch, width, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        hop = max(int(rate * STEP), 1)
        env, peaks, sums = [], np.zeros(ch), np.zeros(ch)
        clipped, clip_times, dropouts = 0, [], []
        full = 2 ** 31 - 1
        clip_at = int(full * 0.9995) if width >= 3 else (32767 << 16)
        zero_run, zero_start = 0, 0
        min_zero = max(int(rate * 0.001), 2)          # 1 ms of exact silence
        pos = 0
        while True:
            s = read_block(w, hop * 50)
            if not len(s):
                break
            a = np.abs(s.astype(np.int64))
            peaks = np.maximum(peaks, a.max(axis=0))
            sums += s.sum(axis=0, dtype=np.float64)
            hit = (a >= clip_at).any(axis=1)
            if hit.any():
                clipped += int((a >= clip_at).sum())
                if len(clip_times) < 20:
                    clip_times += [(pos + i) / rate for i in np.flatnonzero(hit)[:20]]
            # dropouts: runs of frames that are exactly zero on every channel
            z = ~s.any(axis=1)
            if z.any() or zero_run:
                idx = np.flatnonzero(np.diff(np.concatenate(([0], z.astype(np.int8), [0]))))
                starts, ends = idx[0::2], idx[1::2]
                for st, en in zip(starts, ends):
                    if st == 0 and zero_run:
                        zero_run += en
                    else:
                        if zero_run >= min_zero:
                            dropouts.append((zero_start / rate, zero_run / rate * 1000))
                        zero_start, zero_run = pos + st, en - st
                    if en < len(z):
                        if zero_run >= min_zero:
                            dropouts.append((zero_start / rate, zero_run / rate * 1000))
                        zero_run = 0
            # loudness every STEP seconds (louder channel)
            m = len(s) // hop * hop
            if m:
                f = s[:m].astype(np.float64) / full
                pw = (f * f).reshape(-1, hop, ch).mean(axis=1).max(axis=1)
                env.append(10 * np.log10(np.maximum(pw, 1e-12)))
            if len(s) > m:
                f = s[m:].astype(np.float64) / full
                env.append(np.array([10 * math.log10(max(float((f * f).mean(axis=0).max()), 1e-12))]))
            pos += len(s)
            if progress and n:
                progress(pos / n)
        if zero_run >= min_zero and pos - zero_start - zero_run > 0:
            dropouts.append((zero_start / rate, zero_run / rate * 1000))
    envelope = np.concatenate(env) if env else np.zeros(0)
    seconds = pos / rate if rate else 0
    # silence at the very start or end is not a dropout (the needle wasn't down yet)
    dropouts = [(t, ms) for t, ms in dropouts if t > 0.05 and t + ms / 1000 < seconds - 0.05]
    floor = float(np.percentile(envelope, 5)) if len(envelope) else -120.0
    music = envelope[envelope > floor + 10] if len(envelope) else envelope
    rms = float(10 * np.log10(np.mean(10 ** (music / 10)))) if len(music) else floor
    return SideReport(path, rate, width * 8, ch, seconds,
                      [db(p / full) for p in peaks], rms, clipped, clip_times[:20],
                      [float(x) / max(pos, 1) / full for x in sums], dropouts, envelope, floor)


# ============================================================ finding the tracks
def detect_tracks(rep: SideReport, count: int | None = None, min_gap: float = 1.0,
                  min_track: float = 20.0, sensitivity: float = 0.3) -> list[tuple[float, float]]:
    """(start, end) of each track, in seconds.

    The quiet grooves between tracks are found relative to this record's own surface noise
    and loudness.  With `count`, the count-1 clearest gaps are used, which is the reliable
    way when the release's track list is known.  Tracks are contiguous, so nothing between
    the first and last note is thrown away; only the lead-in and lead-out are trimmed."""
    env = rep.envelope
    if env is None or not len(env):
        return []
    floor = rep.noise_db
    loud = float(np.percentile(env, 75))
    thr = floor + max(4.0, (loud - floor) * sensitivity)
    # smooth over 0.3 s so single clicks don't break a quiet stretch
    k = 3
    sm = np.convolve(env, np.ones(k) / k, mode="same")
    quiet = sm < thr
    runs = []
    i = 0
    while i < len(quiet):
        if quiet[i]:
            j = i
            while j < len(quiet) and quiet[j]:
                j += 1
            runs.append((i * STEP, j * STEP, float(sm[i:j].mean())))
            i = j
        else:
            i += 1
    total = len(env) * STEP
    start, end = 0.0, total
    if runs and runs[0][0] <= STEP:                        # lead-in groove
        start = max(runs[0][1] - 0.5, 0.0)
        runs = runs[1:]
    if runs and runs[-1][1] >= total - STEP:               # lead-out groove
        end = min(runs[-1][0] + 1.5, total)
        runs = runs[:-1]
    gaps = [r for r in runs if r[1] - r[0] >= (0.4 if count else min_gap)
            and r[0] > start + 2 and r[1] < end - 2]
    if count:
        # the clearest gaps: longest and quietest first
        gaps.sort(key=lambda r: ((r[1] - r[0]) * (thr - r[2] + 1)), reverse=True)
        gaps = gaps[:max(count - 1, 0)]
    gaps.sort()
    cuts = [max(g[1] - 0.3, (g[0] + g[1]) / 2) for g in gaps]
    bounds = [start] + cuts + [end]
    tracks = [(a, b) for a, b in zip(bounds, bounds[1:])]
    if not count:
        # merge tracks that are too short to be songs (a quiet passage inside a song)
        merged = []
        for t in tracks:
            if merged and (t[1] - t[0] < min_track or merged[-1][1] - merged[-1][0] < min_track):
                merged[-1] = (merged[-1][0], t[1])
            else:
                merged.append(t)
        tracks = merged
    return tracks
