"""
The metronome click: a small FluidSynth of its own, told what to play over its command pipe.

No MIDI port, no PipeWire links to manage: `audio.jack.autoconnect=1` puts it on the default output
(the 3.5 mm jack SoundJam selects), `synth.dynamic-sample-loading` keeps the GM soundfont out of RAM
except for the two percussion notes used, and `noteon 9 76 110` lines on stdin trigger them.
Starts lazily (the first time a click is needed), stays up afterwards.
"""
from __future__ import annotations

import glob
import logging
import os
import shutil
import subprocess
import threading
import time

import config

log = logging.getLogger("soundjam.click")

SOUNDFONT_CANDIDATES = (
    "/usr/share/sounds/sf2/FluidR3_GM.sf2", "/usr/share/sounds/sf2/TimGM6mb.sf2", "/usr/share/sounds/sf2/*.sf2",
    "/usr/share/soundfonts/*.sf2",
)
CLIENT_NAME = "SoundJam_Click"
ACCENT_NOTE, BEAT_NOTE, SUB_NOTE = 76, 77, 37      # GM: high woodblock, low woodblock, side stick
# click tones: name -> (accent note, beat note, sub note) on the GM percussion channel
TONES = {
    "woodblock": (76, 77, 37),      # hi / lo wood block, side stick
    "claves": (75, 75, 37),
    "cowbell": (56, 56, 37),
    "hihat": (42, 42, 42),          # closed hi-hat
    "clap": (39, 39, 37),
    "triangle": (81, 80, 80),       # open / mute triangle
    "sticks": (31, 31, 31),
}
TONE_LABELS = {"woodblock": "Woodblock", "claves": "Claves", "cowbell": "Cowbell", "hihat": "Hi-hat", "clap": "Clap",
               "triangle": "Triangle", "sticks": "Sticks"}


def find_soundfont() -> str | None:
    for pat in SOUNDFONT_CANDIDATES:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[0]
    return None


class ClickEngine:
    """fluidsynth with a command pipe. Silent (but harmless) in demo mode or when fluidsynth is missing."""

    def __init__(self, gain: float = 0.9):
        self.gain = gain
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.error = ""
        self.sent = 0

    @property
    def available(self) -> bool:
        return not config.DEMO and shutil.which("fluidsynth") is not None and find_soundfont() is not None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return True
            if not self.available:
                self.error = "demo mode" if config.DEMO else "fluidsynth or a GM soundfont is missing"
                return False
            sf2 = find_soundfont()
            argv = ["fluidsynth", "-a", "jack", "-m", "jack", "-o", f"audio.jack.id={CLIENT_NAME}",
                    "-o", f"midi.jack.id={CLIENT_NAME}", "-o", "audio.jack.autoconnect=1",
                    "-o", "synth.dynamic-sample-loading=1", "-o", "synth.polyphony=16",
                    "-o", "synth.reverb.active=0", "-o", "synth.chorus.active=0", "-g", f"{self.gain:.2f}", str(sf2)]
            env = dict(os.environ)
            env.pop("DISPLAY", None)
            env["JACK_NO_START_SERVER"] = "1"
            try:
                self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env,
                                             start_new_session=(os.name == "posix"))
            except OSError as exc:
                self.error = str(exc)
                self.proc = None
                return False
            self.error = ""
            log.info("click engine started (pid %s, %s)", self.proc.pid, sf2)
            return True

    def _cmd(self, line: str) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            self.sent += 1
        except (OSError, ValueError) as exc:
            log.warning("click: %s", exc)

    def beat(self, kind: str = "beat", volume: float = 1.0, tone: str = "woodblock") -> None:
        """kind: accent (bar start) | beat | sub (eighths in 6/8); tone: a key of TONES."""
        if not self.running and not self.start():
            return
        accent_n, beat_n, sub_n = TONES.get(tone, TONES["woodblock"])
        note, vel = {"accent": (accent_n, 118), "sub": (sub_n, 70)}.get(kind, (beat_n, 96))
        vel = max(1, min(127, int(vel * max(0.0, min(1.0, volume)))))
        self._cmd(f"noteon 9 {note} {vel}")

    def stop(self) -> None:
        with self._lock:
            proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("quit\n")
                    proc.stdin.flush()
                proc.wait(timeout=1.5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
            time.sleep(0.05)


__all__ = ["ClickEngine", "find_soundfont", "CLIENT_NAME"]
