"""
Guitar tuner: the x42 "Tuna" LV2 pitch tracker hosted by jalv, listening to the guitar interface.

jalv -p prints every control-output change as "symbol = value"; the detected frequency is all we use,
note name and cents are computed here (so any pitch tracker with a frequency output would do). The
tuner's audio input is linked to the guitar source with pw-link, in parallel with the running rig.
Demo mode (no jalv / Windows) fakes a string being tuned so the screen can be tried anywhere.
"""
from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time

import config
import pipewire as pw

log = logging.getLogger("soundjam.tuner")

TUNA_URI = "http://gareus.org/oss/lv2/tuna#one"
CLIENT_NAME = "SoundJam_Tuner"
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
GUITAR_STRINGS = (("E", 82.41), ("A", 110.0), ("D", 146.83), ("G", 196.0), ("B", 246.94), ("e", 329.63))
LINE_RX = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(-?[0-9.]+(?:e-?[0-9]+)?)\s*$")


def freq_to_note(freq: float, a4: float = 440.0) -> tuple[int, float]:
    """(MIDI note, cents off that note) for a frequency; cents in -50..50."""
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


def parse_line(line: str) -> tuple[str, float] | None:
    m = LINE_RX.match(line)
    if not m:
        return None
    try:
        return m.group(1), float(m.group(2))
    except ValueError:
        return None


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
    """Start/stop the jalv-hosted tracker; reading() is what the screen shows."""

    def __init__(self, settings: dict, a4: float = 440.0):
        self.settings = settings
        self.a4 = a4
        self.proc: subprocess.Popen | None = None
        self.error = ""
        self.status = "off"
        self._reading = Reading()
        self._lock = threading.Lock()
        self._demo_t0 = 0.0
        self._demo_target = 110.0

    @property
    def available(self) -> bool:
        return config.DEMO or (shutil.which("jalv") is not None)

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
        if shutil.which("jalv") is None:
            self.error = "tuner needs jalv (sudo apt install jalv x42-plugins)"
            self.status = "error"
            return False
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        env["JACK_NO_START_SERVER"] = "1"
        try:
            self.proc = subprocess.Popen(["jalv", "-p", "-n", CLIENT_NAME, TUNA_URI], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                         env=env, start_new_session=True)
        except OSError as exc:
            self.error = f"could not start jalv: {exc}"
            self.status = "error"
            return False
        self.error = ""
        self.status = "starting"
        threading.Thread(target=self._pump, name="tuner-out", daemon=True).start()
        threading.Thread(target=self._connect, name="tuner-link", daemon=True).start()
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
    def _pump(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            kv = parse_line(line)
            if kv is None:
                low = line.lower()
                if "error" in low or "failed" in low or "no plugin" in low:
                    self.error = line.strip()[:120]
                continue
            sym, val = kv
            if "freq" in sym.lower():
                with self._lock:
                    self._reading = Reading(val, time.monotonic())
                if self.status == "starting":
                    self.status = "on"
        if self.status not in ("off",):
            self.status = "error"
            self.error = self.error or "tuner stopped"

    def _connect(self) -> None:
        """Link the guitar interface to the tuner once its ports exist (retries for a few seconds)."""
        proc = self.proc
        pattern = (self.settings.get("source_patterns") or {}).get("guitar", r"alsa_input\.usb-")
        deadline = time.monotonic() + 8.0
        while proc is not None and proc.poll() is None and time.monotonic() < deadline:
            try:
                graph = pw.dump()
            except pw.PipeWireError:
                time.sleep(0.5)
                continue
            nodes = graph.nodes_for_pids([proc.pid])
            ins = [p for n in nodes for p in n.audio_inputs()]
            src = graph.find_source(pattern)
            if ins and src is not None and src.audio_outputs():
                for i, port in enumerate(ins[:2]):
                    outs = src.audio_outputs()
                    pw.link(outs[min(i, len(outs) - 1)].id, port.id)
                self.status = "on" if self.status == "on" else "listening"
                log.info("tuner linked from %s", src.display_name)
                return
            if ins and src is None:
                self.error = "guitar interface input not found"
            time.sleep(0.3)
        if self.status == "starting":
            self.error = self.error or "tuner ports did not appear"

    def _demo_reading(self) -> Reading:
        t = time.monotonic() - self._demo_t0
        # a player tuning up: starts 30 cents flat, settles over ~6 seconds, small wobble
        drift = max(0.0, 30.0 - t * 5.0) * -1.0 + math.sin(t * 7.0) * 2.5
        freq = self._demo_target * (2 ** (drift / 1200.0))
        return Reading(freq, time.monotonic())


__all__ = ["Tuner", "Reading", "freq_to_note", "note_label", "nearest_string", "parse_line", "GUITAR_STRINGS"]
