"""Record from a turntable through PipeWire.

Any input the desktop sees works: a USB turntable, a USB audio interface or phono preamp,
or the computer's line-in.  Audio is captured as 32-bit integers from `pw-record` and
written as 24-bit WAV, while the level, clipping and lost audio are tracked as it comes in.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field

import numpy as np

RATES = (44100, 48000, 88200, 96000, 176400, 192000)
FULL = 2 ** 31 - 1
CLIP = int(FULL * 0.9995)            # within 0.005 dB of full scale


class CaptureError(RuntimeError):
    pass


@dataclass
class Source:
    name: str                        # PipeWire node.name (what pw-record --target takes)
    description: str
    rates: list[int] = field(default_factory=list)    # native rates the hardware offers
    bits: int = 0                    # native sample size, if known (16 / 24 / 32)
    usb: bool = False
    channels: int = 2

    @property
    def best_rate(self) -> int:
        return max(self.rates) if self.rates else 96000

    def label(self) -> str:
        fmt = []
        if self.bits:
            fmt.append(f"{self.bits}-bit")
        if self.rates:
            fmt.append("/".join(f"{r / 1000:g}" for r in sorted(self.rates)) + " kHz")
        return self.description + (f"  ({', '.join(fmt)})" if fmt else "")


_FORMAT_BITS = {"S16LE": 16, "S16": 16, "S24LE": 24, "S24": 24, "S24_32LE": 24, "S24_32": 24,
                "S32LE": 32, "S32": 32, "F32LE": 32, "F32": 32, "F32P": 32, "S24_32P": 24,
                "S16P": 16, "S32P": 32}


def _values(v) -> list:
    """PipeWire params give a value, a list, or {"default":…, "min":…, "max":…} / choice."""
    if isinstance(v, dict):
        out = []
        for k in ("default", "min", "max"):
            if k in v:
                out.append(v[k])
        for k in ("alt1", "alt2", "alt3", "alt4", "alt5", "alt6", "alt7", "alt8"):
            if k in v:
                out.append(v[k])
        return out
    if isinstance(v, list):
        return v
    return [v]


def parse_sources(dump: list) -> list[Source]:
    out = []
    for obj in dump or []:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        if props.get("media.class") != "Audio/Source":
            continue
        name = props.get("node.name", "")
        if not name:
            continue
        desc = props.get("node.description") or props.get("node.nick") or name
        usb = props.get("device.bus") == "usb" or "usb" in name.lower() \
            or props.get("api.alsa.card.driver") == "USB-Audio"
        rates, bits = set(), 0
        for p in ((info.get("params") or {}).get("EnumFormat") or []):
            rate = p.get("rate")
            if isinstance(rate, dict) and "min" in rate and "max" in rate:
                rates |= {r for r in RATES if rate["min"] <= r <= rate["max"]}
                rate = None
            for r in _values(rate) if rate is not None else []:
                if isinstance(r, int) and 8000 <= r <= 768000:
                    rates.add(r)
            for f in _values(p.get("format", [])):
                bits = max(bits, _FORMAT_BITS.get(str(f).upper(), 0))
        if isinstance(rate := props.get("audio.rate"), int) and not rates:
            rates.add(rate)
        ch = props.get("audio.channels")
        out.append(Source(name, desc, sorted(rates), bits, usb,
                          ch if isinstance(ch, int) and ch > 0 else 2))
    return sorted(out, key=lambda s: (not s.usb, s.description.lower()))


def parse_avfoundation(text: str) -> list[Source]:
    """Audio inputs from `ffmpeg -f avfoundation -list_devices true -i ""` (macOS)."""
    out, audio = [], False
    for line in text.splitlines():
        if "AVFoundation audio devices" in line:
            audio = True
            continue
        if "AVFoundation video devices" in line:
            audio = False
            continue
        m = re.search(r"\]\s*\[(\d+)\]\s*(.+)$", line)
        if audio and m:
            name = re.sub(r"\s*\[uid:[^\]]*\]\s*$", "", m.group(2)).strip()   # FFmpeg 9 adds the uid
            usb = any(w in name.lower() for w in ("usb", "turntable", "lp", "codec"))
            out.append(Source(f"avf:{m.group(1)}", name, [], 0, usb))
    return sorted(out, key=lambda s: (not s.usb, s.description.lower()))


def parse_dshow(text: str) -> list[Source]:
    """Audio inputs from `ffmpeg -f dshow -list_devices true -i dummy` (Windows)."""
    out, old_audio = [], False
    for line in text.splitlines():
        if "DirectShow audio devices" in line:              # FFmpeg before 5
            old_audio = True
        m = re.search(r'\]\s*"(.+)"\s*(\(([a-z, ]+)\))?\s*$', line)
        if not m or "Alternative name" in line:
            continue
        if (m.group(3) and "audio" in m.group(3)) or (not m.group(3) and old_audio):
            name = m.group(1)
            usb = any(w in name.lower() for w in ("usb", "turntable", "codec"))
            out.append(Source(f"dshow:{name}", name, [], 0, usb))
    return sorted(out, key=lambda s: (not s.usb, s.description.lower()))


def list_sources(run=subprocess.run) -> list[Source]:
    from .. import platform as plat
    if plat.IS_WIN:
        ff = plat.which("ffmpeg")
        if not ff:
            raise CaptureError(f"FFmpeg isn't installed ({plat.install_hint('ffmpeg')}); Verity "
                               "records through it on Windows.")
        try:
            p = run([ff, "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=15)
            return parse_dshow(p.stderr + p.stdout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CaptureError(f"Couldn't list audio inputs: {exc}")
    if plat.IS_MAC:
        ff = plat.which("ffmpeg")
        if not ff:
            raise CaptureError("FFmpeg isn't installed (brew install ffmpeg); Verity records "
                               "through it on a Mac.")
        try:
            p = run([ff, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                    capture_output=True, text=True, timeout=15)
            return parse_avfoundation(p.stderr + p.stdout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CaptureError(f"Couldn't list audio inputs: {exc}")
    if not shutil.which("pw-dump"):
        raise CaptureError("PipeWire's pw-dump isn't installed (sudo dnf install pipewire-utils).")
    try:
        p = run(["pw-dump"], capture_output=True, text=True, timeout=15)
        return parse_sources(json.loads(p.stdout or "[]"))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise CaptureError(f"Couldn't list audio inputs: {exc}")


@dataclass
class Levels:
    peak: list[float] = field(default_factory=lambda: [0.0, 0.0])     # 0..1 since last read
    clipped: int = 0                 # samples at or near full scale, whole recording
    seconds: float = 0.0             # audio written so far
    lost: float = 0.0                # seconds of audio that never arrived
    dropouts: int = 0


class Recorder:
    """pw-record → 24-bit WAV, with a live level meter.

    monitor() shows levels without writing; record(path) starts writing; pause()/resume()
    leave gaps out of the file; stop() finishes the WAV and returns its path."""

    def __init__(self, source: str, rate: int = 96000, channels: int = 2,
                 command: list[str] | None = None):
        self.source, self.rate, self.channels = source, rate, channels
        if command:
            self.command = command
        elif source.startswith("avf:"):        # macOS: Core Audio through FFmpeg
            from ..platform import which
            self.command = [which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
                            "-f", "avfoundation", "-i", f":{source[4:]}", "-ac", str(channels),
                            "-ar", str(rate), "-f", "s32le", "-acodec", "pcm_s32le", "-"]
        elif source.startswith("dshow:"):      # Windows: DirectShow through FFmpeg
            from ..platform import which
            self.command = [which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
                            "-f", "dshow", "-audio_buffer_size", "50", "-rtbufsize", "64M",
                            "-i", f"audio={source[6:]}", "-ac", str(channels),
                            "-ar", str(rate), "-f", "s32le", "-acodec", "pcm_s32le", "-"]
        else:
            self.command = ["pw-record", "--target", source, "--rate", str(rate),
                            "--channels", str(channels), "--format", "s32", "-"]
        self.levels = Levels()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._wav: wave.Wave_write | None = None
        self.path = ""
        self.paused = False
        self.error = ""
        self._thread: threading.Thread | None = None
        self._started = 0.0
        self._received = 0           # frames since recording started (incl. paused)
        self._paused_time = 0.0
        self._pause_at = 0.0
        self.recording = False

    # ---------------------------------------------------------------- control
    def monitor(self):
        if self._proc:
            return
        if not shutil.which(self.command[0]) and not os.path.exists(self.command[0]):
            if self.source.startswith(("avf:", "dshow:")):
                raise CaptureError("FFmpeg isn't installed.")
            raise CaptureError("PipeWire's pw-record isn't installed (sudo dnf install pipewire-utils).")
        self._proc = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def record(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        w = wave.open(path, "wb")
        w.setnchannels(self.channels)
        w.setsampwidth(3)
        w.setframerate(self.rate)
        with self._lock:
            self._wav, self.path = w, path
            self.levels = Levels()
            self.recording, self.paused = True, False
            self._started, self._received, self._paused_time = time.monotonic(), 0, 0.0
        self.monitor()

    def pause(self):
        with self._lock:
            if self.recording and not self.paused:
                self.paused, self._pause_at = True, time.monotonic()

    def resume(self):
        with self._lock:
            if self.paused:
                self._paused_time += time.monotonic() - self._pause_at
                self.paused = False

    def stop(self) -> str:
        with self._lock:
            w, self._wav = self._wav, None
            was = self.recording
            self.recording = False
            if was and self._started:
                wall = time.monotonic() - self._started - self._paused_time
                if self.paused:
                    wall -= time.monotonic() - self._pause_at
                got = self.levels.seconds
                # audio the system never delivered (allow for start-up latency)
                if wall - got > 0.5:
                    self.levels.lost += wall - got - 0.25
        if w:
            w.close()
        self.close()
        return self.path if was else ""

    def close(self):
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)

    def read_levels(self) -> Levels:
        """Levels since the last call (peaks reset), for the meter."""
        with self._lock:
            lv = self.levels
            out = Levels(list(lv.peak), lv.clipped, lv.seconds, lv.lost, lv.dropouts)
            lv.peak = [0.0] * self.channels
            return out

    # ---------------------------------------------------------------- the reader
    def _pump(self):
        proc = self._proc
        frame = 4 * self.channels
        block = frame * max(self.rate // 20, 1)          # 50 ms
        rest = b""
        while proc:
            data = proc.stdout.read(block)
            if not data:
                break
            data = rest + data
            cut = len(data) - len(data) % frame
            data, rest = data[:cut], data[cut:]
            if data:
                self._feed(data)
        if proc:
            try:
                err = proc.stderr.read().decode("utf-8", "replace").strip()
            except Exception:
                err = ""
            if proc.wait() not in (0, -15) and err and self._proc is proc:
                self.error = err.splitlines()[-1]

    def _feed(self, data: bytes):
        s = np.frombuffer(data, dtype="<i4").reshape(-1, self.channels)
        a = np.abs(s.astype(np.int64))
        peaks = a.max(axis=0) / FULL
        with self._lock:
            lv = self.levels
            lv.peak = [max(p, float(x)) for p, x in zip(lv.peak + [0.0] * self.channels, peaks)]
            if not (self.recording and self._wav) or self.paused:
                return
            self._received += len(s)
            lv.clipped += int((a >= CLIP).sum())
            lv.seconds += len(s) / self.rate
            # 24-bit little-endian, packed: drop each sample's low byte
            b = s.astype("<i4").view(np.uint8).reshape(-1, 4)[:, 1:]
            self._wav.writeframes(b.tobytes())
