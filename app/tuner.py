"""
Guitar tuner: SoundJam's own pitch tracker, listening to the guitar interface through a pw-cat capture stream.

(The first version hosted the x42 "Tuna" plugin in jalv and read its printed frequency; jalv's console build only
prints control changes while a plugin window is open, so on the kiosk it never said a thing.) Now pw-cat records
the guitar source - one channel, 48 kHz, 20 ms blocks - and the frequency is found here with a normalised
autocorrelation (the earliest peak, so the fundamental wins over its sub-octaves, refined by a parabola), ten
times a second, on a 4096-sample window. Note name and cents are computed from it. Demo mode (no pw-cat /
Windows) fakes a string being tuned so the screen can be tried anywhere.
"""
from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import threading
import time

import config
import pipewire as pw

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

log = logging.getLogger("soundjam.tuner")

CLIENT_NAME = "SoundJam_Tuner"
RATE = 48000
WINDOW = 4096                    # samples per pitch estimate (seven periods of the low E)
CHUNK = 1024                     # samples per read: about 21 ms, ten estimates a second with a sliding window
FMIN, FMAX = 55.0, 1300.0        # A1 to the top of the fretboard's harmonics
MIN_RMS = 0.002                  # below this the string is not sounding (-54 dBFS)
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
GUITAR_STRINGS = (("E", 82.41), ("A", 110.0), ("D", 146.83), ("G", 196.0), ("B", 246.94), ("e", 329.63))


def detect_pitch(samples, rate: int = RATE, fmin: float = FMIN, fmax: float = FMAX, min_rms: float = MIN_RMS) -> float:
    """The fundamental frequency of a block of samples (Hz), 0.0 when nothing periodic is sounding."""
    if np is None:
        return 0.0
    x = np.asarray(samples, dtype=np.float64)
    if x.size < 1024:
        return 0.0
    x = x - x.mean()
    if math.sqrt(float(np.mean(x * x))) < min_rms:
        return 0.0
    n = x.size
    spec = np.fft.rfft(x, 2 * n)
    ac = np.fft.irfft(spec * np.conj(spec))[:n]
    if ac[0] <= 0:
        return 0.0
    ac = ac / ac[0]
    lag_lo, lag_hi = max(2, int(rate / fmax)), min(n - 2, int(rate / fmin))
    if lag_hi <= lag_lo + 2:
        return 0.0
    seg = ac[lag_lo:lag_hi + 1]
    peak = float(seg.max())
    if peak < 0.45:
        return 0.0
    thresh = peak * 0.85                      # the earliest clear peak: the period itself, not twice or three times it
    local = (seg[1:-1] >= thresh) & (seg[1:-1] >= seg[:-2]) & (seg[1:-1] >= seg[2:])
    hits = np.flatnonzero(local)
    i = int(hits[0]) + 1 if hits.size else int(seg.argmax())
    lag = i + lag_lo
    y0, y1, y2 = float(ac[lag - 1]), float(ac[lag]), float(ac[lag + 1])
    denom = y0 - 2.0 * y1 + y2
    shift = 0.5 * (y0 - y2) / denom if denom != 0 else 0.0
    return float(rate / (lag + shift)) if lag + shift > 0 else 0.0


def freq_to_note(freq: float, a4: float = 440.0) -> tuple[int, float]:
    """(MIDI note, cents off) for a frequency; (0, 0.0) for silence."""
    if freq <= 0:
        return 0, 0.0
    midi = 69 + 12 * math.log2(freq / a4)
    note = int(round(midi))
    return note, (midi - note) * 100.0


def note_label(note: int) -> str:
    return f"{NOTE_NAMES[note % 12]}{note // 12 - 1}"


def nearest_string(freq: float) -> str:
    if freq <= 0:
        return ""
    return min(GUITAR_STRINGS, key=lambda s: abs(math.log2(freq / s[1])))[0]


class Reading:
    __slots__ = ("freq", "note", "cents", "when")

    def __init__(self, freq: float = 0.0, when: float = 0.0):
        self.freq = freq
        self.note, self.cents = freq_to_note(freq) if freq > 0 else (0, 0.0)
        self.when = when

    @property
    def valid(self) -> bool:
        return self.freq > 20.0

    def label(self) -> str:
        return note_label(self.note) if self.valid else "--"


class Tuner:
    """Start / stop the capture, hand out the latest Reading (thread-safe)."""

    def __init__(self, settings: dict, a4: float = 440.0):
        self.settings = settings
        self.a4 = a4
        self.proc: subprocess.Popen | None = None
        self.error = ""
        self.status = "off"                    # off | starting | listening | on | error | demo
        self.source_name = ""
        self._reading = Reading()
        self._lock = threading.Lock()
        self._demo_t0 = 0.0
        self._demo_target = 110.0

    @property
    def available(self) -> bool:
        return config.DEMO or (shutil.which("pw-cat") is not None and np is not None)

    @property
    def running(self) -> bool:
        return config.DEMO and self.status == "demo" or (self.proc is not None and self.proc.poll() is None)

    def start(self) -> bool:
        if self.running:
            return True
        if config.DEMO:
            self.status = "demo"
            self._demo_t0 = time.monotonic()
            self._demo_target = GUITAR_STRINGS[int(time.time()) % 6][1]
            return True
        if shutil.which("pw-cat") is None or np is None:
            self.error = "tuner needs pw-cat and numpy (setup.sh installs them)"
            self.status = "error"
            return False
        self.error = ""
        self.status = "starting"
        threading.Thread(target=self._run, name="tuner", daemon=True).start()
        return True

    def stop(self) -> None:
        self.status = "off"
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        with self._lock:
            self._reading = Reading()

    def reading(self) -> Reading:
        if config.DEMO and self.status == "demo":
            return self._demo_reading()
        with self._lock:
            return self._reading

    # ---- internals -----------------------------------------------------------
    def _find_source(self, seconds: float = 8.0) -> pw.Node | None:
        """The guitar interface's capture node (the same choice the guitar presets make), waited for briefly."""
        pattern = (self.settings.get("source_patterns") or {}).get("guitar", r"alsa_input\.usb-")
        deadline = time.monotonic() + seconds
        while self.status == "starting" and time.monotonic() < deadline:
            try:
                src = pw.dump().find_source(pattern)
            except pw.PipeWireError:
                src = None
            if src is not None:
                return src
            time.sleep(0.5)
        return None

    def _run(self) -> None:
        src = self._find_source()
        if src is None:
            if self.status == "starting":
                self.error = "guitar interface input not found"
                self.status = "error"
            return
        self.source_name = src.display_name
        props = f'{{ node.name = "{CLIENT_NAME}", node.description = "SoundJam Tuner", media.name = "SoundJam Tuner" }}'
        argv = ["pw-cat", "--record", "--raw", "--format", "f32", "--rate", str(RATE), "--channels", "1", "--latency=20ms",
                "--target", src.name, "-P", props, "-"]
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         bufsize=0, env=env, start_new_session=True)
        except OSError as exc:
            self.error = f"could not start pw-cat: {exc}"
            self.status = "error"
            return
        proc = self.proc
        self.status = "listening"
        log.info("tuner listening to %s", src.display_name)
        window = np.zeros(WINDOW, dtype=np.float32)
        have = 0
        buf = b""
        try:
            while self.proc is proc and proc.poll() is None:
                data = proc.stdout.read(CHUNK * 4)
                if not data:
                    break
                buf += data
                usable = len(buf) - len(buf) % 4
                if usable < CHUNK * 4:
                    continue
                block = np.frombuffer(buf[:usable], dtype=np.float32)
                buf = buf[usable:]
                k = min(len(block), WINDOW)
                window = np.roll(window, -k)
                window[-k:] = block[-k:]
                have = min(WINDOW, have + k)
                if have < WINDOW // 2:
                    continue
                freq = detect_pitch(window[-have:], RATE)
                with self._lock:
                    self._reading = Reading(freq, time.monotonic()) if freq > 0 else Reading(0.0, self._reading.when)
                if freq > 0 and self.status == "listening":
                    self.status = "on"
        except (OSError, ValueError) as exc:
            log.warning("tuner stream: %s", exc)
        if self.proc is proc and self.status not in ("off",):
            err = ""
            try:
                err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            except (OSError, ValueError):
                err = []
            self.error = (err[0][:120] if err else "") or "tuner stopped"
            self.status = "error"

    def _demo_reading(self) -> Reading:
        t = time.monotonic() - self._demo_t0
        # a player tuning up: starts 30 cents flat, settles over ~6 seconds, small wobble
        drift = max(0.0, 30.0 - t * 5.0) * -1.0 + math.sin(t * 7.0) * 2.5
        freq = self._demo_target * (2 ** (drift / 1200.0))
        return Reading(freq, time.monotonic())


__all__ = ["Tuner", "Reading", "freq_to_note", "note_label", "nearest_string", "parse_line", "GUITAR_STRINGS"]
