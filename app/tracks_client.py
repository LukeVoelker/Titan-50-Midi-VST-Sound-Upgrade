"""
tracks_client.py: the app's handle on the tracks engine.

TracksClient starts tracks_engine.py as a subprocess (JSON lines over pipes) or, for the demo and the tests,
runs an Engine in-process on FakeIO. Either way the app talks to one object:

    client.start(); client.calibrate(); client.links([port ids])
    client.load(id, path, gain_db=.., pan=.., ...) / unload / mix
    client.set_loop(frames) / set_region(start, end)
    client.play(frm, at=<clock seconds>) / stop
    client.record(id, path, frm, frames, at=<clock seconds>) / record_stop

and gets events through `on_event(dict)` on a background thread (the UI marshals them to its own thread).

The clock: the engine reports, every 20 ms, which playback frame is at the output at which wall-clock time.
AudioClock turns that into seconds that run with the audio stream, so the looper's click, count-in and bar
display follow the recorded layers exactly instead of drifting against them. Until the engine reports,
the clock is plain time.monotonic().
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("soundjam.tracks_client")

APP_DIR = Path(__file__).resolve().parent
ENGINE_PY = APP_DIR / "tracks_engine.py"
RATE = 48000


JUMP_S = 0.25      # an anchor this far from where the clock was heading is a stall or a restart, not drift: re-base


class AudioClock:
    """Seconds locked to the audio stream. now() never goes backwards, and never freezes: an anchor that lands
    far from where the clock was heading (the capture stream stalled, then came back; the engine restarted) moves
    the base so the clock runs on from where it was instead of standing still until wall time catches up."""

    def __init__(self, rate: int = RATE):
        self.rate = rate
        self._base: float | None = None       # clock seconds of playback frame 0
        self._anchor: tuple[float, int] | None = None   # (mono, playback frame at the output then)
        self._last = 0.0
        self._lock = threading.Lock()
        self.jumps = 0

    @property
    def locked(self) -> bool:
        return self._anchor is not None

    def update(self, mono: float, frame: int) -> None:
        with self._lock:
            if self._base is None:
                self._base = mono - frame / self.rate
            elif self._anchor is not None:
                m, f = self._anchor
                heading = self._base + (f + (mono - m) * self.rate) / self.rate
                landing = self._base + frame / self.rate
                if abs(landing - heading) > JUMP_S:
                    self._base += heading - landing
                    self.jumps += 1
            self._anchor = (mono, frame)

    def reset(self) -> None:
        with self._lock:
            self._base, self._anchor = None, None

    def from_mono(self, mono: float) -> float:
        with self._lock:
            if self._anchor is None:
                return mono
            m, f = self._anchor
            return self._base + (f + (mono - m) * self.rate) / self.rate

    def to_mono(self, t: float) -> float:
        with self._lock:
            if self._anchor is None:
                return t
            m, f = self._anchor
            return m + ((t - self._base) * self.rate - f) / self.rate

    def now(self) -> float:
        t = self.from_mono(time.monotonic())
        with self._lock:
            if t < self._last:
                t = self._last
            self._last = t
        return t

    def of_frame(self, frame: int) -> float:
        """Clock time at which playback frame `frame` is at the output."""
        with self._lock:
            if self._base is None:
                return time.monotonic()
            return self._base + frame / self.rate

    def frame_at(self, t: float) -> int:
        with self._lock:
            if self._base is None:
                return 0
            return int(round((t - self._base) * self.rate))


class _SubprocessTransport:
    def __init__(self, argv: list[str], on_line):
        self.argv, self.on_line = argv, on_line
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.stderr_tail: list[str] = []

    def start(self) -> None:
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, bufsize=1, cwd=str(APP_DIR))
        threading.Thread(target=self._pump, name="tracks-events", daemon=True).start()
        threading.Thread(target=self._pump_err, name="tracks-stderr", daemon=True).start()

    def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            line = line.strip()
            if line:
                self.on_line(line)
        self.on_line(None)

    def _pump_err(self) -> None:
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            line = line.rstrip()
            if line:
                self.stderr_tail = (self.stderr_tail + [line])[-20:]
                log.debug("engine: %s", line)

    def send(self, cmd: dict) -> bool:
        if self.proc is None or self.proc.stdin is None or self.proc.poll() is not None:
            return False
        try:
            with self._lock:
                self.proc.stdin.write(json.dumps(cmd, separators=(",", ":")) + "\n")
                self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def stop(self) -> None:
        if self.proc is None:
            return
        self.send({"cmd": "quit"})
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


class _InProcessTransport:
    """An Engine in this process (FakeIO unless an io is given). Events arrive on the engine's threads."""

    def __init__(self, on_line, io=None, realtime: bool = True, rate: int = RATE):
        import tracks_engine as te
        self.te = te
        self.on_line = on_line
        self.io = io or te.FakeIO(rate, realtime=realtime)
        self.engine = te.Engine(self.io, rate, te.BLOCK, emit=lambda ev: on_line(json.dumps(ev)))
        self.realtime = realtime

    def start(self) -> None:
        if self.realtime:
            self.engine.start()
        else:
            self.io.start()
            self.engine.running = True
        self.on_line(json.dumps({"ev": "ready", "rate": self.engine.rate, "block": self.engine.block, "backend": "fake",
                                 "io": self.io.describe(), "pid": os.getpid()}))

    def send(self, cmd: dict) -> bool:
        self.engine.handle(cmd)
        return True

    def pump(self, steps: int = 1) -> None:
        for _ in range(steps):
            self.engine.step()

    def stop(self) -> None:
        self.engine.shutdown()

    @property
    def alive(self) -> bool:
        return self.engine.running


class TracksClient:
    def __init__(self, rate: int = RATE, on_event=None, fake: bool = False, python: str | None = None):
        self.rate = rate
        self.on_event = on_event or (lambda ev: None)
        self.fake = fake
        self.python = python or sys.executable
        self.clock = AudioClock(rate)
        self.transport = None
        self.ready = False
        self.backend = ""
        self.rt: int | None = None
        self.rt_measured = False
        self.playing = False
        self.cycle = 0
        self.rec_frames: int | None = None
        self.levels_in = [0.0, 0.0]
        self.levels_out = [0.0, 0.0]
        self.last_error = ""
        self._pos: tuple[float, int | None] = (0.0, None)
        self._ready_evt = threading.Event()
        self._cal_evt = threading.Event()

    # ---- lifecycle ---------------------------------------------------------
    def start(self, timeout: float = 8.0, in_process_io=None, realtime: bool = True) -> bool:
        if self.fake or in_process_io is not None:
            self.transport = _InProcessTransport(self._on_line, io=in_process_io, realtime=realtime, rate=self.rate)
        else:
            self.transport = _SubprocessTransport([self.python, str(ENGINE_PY), "--rate", str(self.rate)], self._on_line)
        try:
            self.transport.start()
        except OSError as exc:
            self.last_error = f"could not start the tracks engine: {exc}"
            log.error(self.last_error)
            return False
        if not self._ready_evt.wait(timeout) and isinstance(self.transport, _SubprocessTransport):
            self.last_error = "tracks engine did not answer: " + " | ".join(self.transport.stderr_tail[-3:])
            log.error(self.last_error)
            return False
        return self.ready

    def shutdown(self) -> None:
        if self.transport is not None:
            try:
                self.transport.stop()
            except Exception:  # noqa: BLE001
                pass
        self.ready = False

    @property
    def alive(self) -> bool:
        return self.transport is not None and self.transport.alive and self.ready

    def pump(self, steps: int = 1) -> None:
        """Virtual-time in-process engines only (tests)."""
        if isinstance(self.transport, _InProcessTransport):
            self.transport.pump(steps)

    # ---- events ------------------------------------------------------------
    def _on_line(self, line: str | None) -> None:
        if line is None:
            self.ready = False
            self.on_event({"ev": "gone"})
            return
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            log.debug("engine said: %s", line)
            return
        kind = ev.get("ev")
        if kind == "pos":
            self.clock.update(float(ev["mono"]), int(ev["f"]))
            self._pos = (float(ev["mono"]), ev.get("pos"))
            self.playing = bool(ev.get("playing"))
            self.cycle = int(ev.get("cycle", 0))
            self.rec_frames = ev.get("rec")
            self.levels_in = ev.get("in", self.levels_in)
            self.levels_out = ev.get("out", self.levels_out)
        elif kind == "ready":
            self.ready = True
            self.backend = str(ev.get("backend", ""))
            self._ready_evt.set()
        elif kind == "calibrated":
            self.rt = int(ev.get("rt", 0))
            self.rt_measured = bool(ev.get("measured"))
            self._cal_evt.set()
        elif kind == "error":
            self.last_error = str(ev.get("msg", ""))
            log.warning("tracks engine: %s", self.last_error)
        elif kind == "end":
            self.playing = False
        self.on_event(ev)

    # ---- position ----------------------------------------------------------
    def position(self) -> int | None:
        """Timeline frame now at the output (None when not playing)."""
        mono, pos = self._pos
        if pos is None:
            return None
        return int(pos + (time.monotonic() - mono) * self.rate)

    # ---- commands ----------------------------------------------------------
    def _send(self, **cmd) -> bool:
        if self.transport is None:
            return False
        return self.transport.send(cmd)

    def calibrate(self, wait: float = 0.0) -> bool:
        self._cal_evt.clear()
        ok = self._send(cmd="calibrate")
        if ok and wait:
            self._cal_evt.wait(wait)
        return ok

    def links(self, ports) -> bool:
        """Capture source: {"left": [port ids], "right": [port ids]} or a flat list (first = left, second = right)."""
        if isinstance(ports, dict):
            spec = {"left": [int(p) for p in ports.get("left") or []], "right": [int(p) for p in ports.get("right") or []]}
        else:
            spec = [int(p) for p in ports]
        return self._send(cmd="links", ports=spec)

    def load(self, track_id: str, path: str | Path, **mix) -> bool:
        return self._send(cmd="load", id=track_id, path=str(path), **mix)

    def unload(self, track_id: str) -> bool:
        return self._send(cmd="unload", id=track_id)

    def mix(self, track_id: str, **kw) -> bool:
        return self._send(cmd="mix", id=track_id, **kw)

    def buses(self, buses: dict) -> bool:
        return self._send(cmd="buses", buses=buses)

    def master(self, master: dict) -> bool:
        return self._send(cmd="master", master=master)

    def set_loop(self, frames: int) -> bool:
        return self._send(cmd="loop", frames=int(frames))

    def set_region(self, start: int, end: int) -> bool:
        return self._send(cmd="region", start=int(start), end=int(end))

    def play(self, frm: int = 0, at: float | None = None) -> bool:
        """`at` is in clock seconds (AudioClock); None = as soon as possible."""
        cmd = {"cmd": "play", "from": int(frm)}
        if at is not None:
            cmd["at_mono"] = self.clock.to_mono(at)
        return self._send(**cmd)

    def stop(self) -> bool:
        self.playing = False
        return self._send(cmd="stop")

    def record(self, track_id: str, path: str | Path, frm: int = 0, frames: int = 0, at: float | None = None) -> bool:
        cmd = {"cmd": "record", "id": track_id, "path": str(path), "from": int(frm), "frames": int(frames)}
        if at is not None:
            cmd["at_mono"] = self.clock.to_mono(at)
        return self._send(**cmd)

    def record_stop(self) -> bool:
        return self._send(cmd="record_stop")


def engine_available() -> tuple[bool, str]:
    """Can the real engine run here? (numpy + pw-cat)"""
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False, "python3-numpy is not installed"
    import shutil
    if shutil.which("pw-cat") is None:
        return False, "pw-cat (pipewire-bin) not found"
    return True, ""


__all__ = ["TracksClient", "AudioClock", "engine_available", "RATE"]
