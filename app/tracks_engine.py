#!/usr/bin/env python3
"""
tracks_engine.py: the realtime half of Tracks (tracks.py is the offline half).

Runs as its own process so the UI can never starve it. It keeps one PipeWire playback stream and one capture
stream open for the whole session (pw-cat, raw float32 through pipes), mixes the loaded tracks into the
playback stream, and cuts recordings out of the capture stream at sample-exact positions.

Why sample-exact is possible: at start the engine links its own playback output to its own capture input for
a moment, sends a faint noise burst and finds it again in the capture ("round trip", RT frames). From then on
capture frame c belongs to playback frame c - RT, whatever the buffering, as long as both streams keep
running. A layer recorded while earlier layers play therefore lands exactly on them. The first take of a
piece (nothing playing yet) is placed from the wall-clock time of the first hit instead, which the capture
timing maps to a frame within a few milliseconds; two seconds of capture history make sure the attack of that
first hit is not lost.

Protocol: one JSON object per line. Commands on stdin:
  calibrate | links {ports:[out port ids]} | load {id,path,offset,gain_db,pan,mute,solo,eq} | unload {id}
  mix {id,...} | loop {frames} | region {start,end} | play {from,at_mono} | stop
  record {id,path,from,frames,at_mono} | record_stop | quit
Events on stdout: ready, calibrated {rt,ok}, links, loaded, pos (every ~20 ms: mono, f = playback frame now at
the output, pos = timeline frame, playing, cycle, rec, in/out peak levels), cycle, end, recorded
{id,path,frames,offset}, error.

The same Engine class runs in-process against FakeIO for the unit tests and the demo mode.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
import tracks as tr  # noqa: E402

try:
    import pipewire as pw
except Exception:  # noqa: BLE001  (pragma: no cover)
    pw = None

log = logging.getLogger("soundjam.tracks_engine")

RATE = 48000
BLOCK = 1024                   # frames the feeder renders at a time (21 ms: fewer Python round trips per second)
HISTORY_S = 2.0                # capture kept for "the first hit starts bar 1"
CAL_BURST = 4096               # frames of calibration noise (twice as long: twice the matched-filter gain)
CAL_AMP = 0.02                 # -34 dBFS: a short quiet hiss at start, plenty for a matched filter
CAL_WINDOW_S = 1.5             # how long the burst may take to come back
PLAY_LATENCY_MS = 40           # the layers' stream: room for a scheduling hiccup without a dropout
CAP_LATENCY_MS = 40            # the take's stream: a late read must never drop samples from a recording
PIPE_BYTES = 128 * 1024        # playback pipe capacity (a safety margin; the feeder keeps AHEAD_FRAMES queued, not the whole pipe)
AHEAD_FRAMES = 4096            # how far the feeder renders ahead of the capture clock (85 ms): the layers' delay, known exactly
DEVICE_LATENCY_FRAMES = 512    # what the sound card adds in and out (two periods + USB headroom, about 10 ms)
POS_EVERY_S = 0.04             # position reports (a small CPU: half as many JSON lines per second as before)
STALL_S = 0.5                  # capture this far behind the clock: the stream stalled (links gone, graph paused) - silence fills the gap
IDLE_CAPTURE_S = 0.25          # no capture this long: the feeder reports positions itself
RAM_TAKE_S = 20 * 60           # an open-ended take is mirrored in RAM up to this long, so it plays the moment it ends
OUT_NODE, IN_NODE = "SoundJam-Tracks-Out", "SoundJam-Tracks-In"


def split_ports(spec) -> tuple[list[int], list[int]]:
    """Capture source as (left port ids, right port ids): a {"left": [...], "right": [...]} dict, or a flat list
    whose first port feeds the left input and second the right (a single port feeds both)."""
    if isinstance(spec, dict):
        left = [int(p) for p in spec.get("left") or []]
        right = [int(p) for p in spec.get("right") or []]
        return left, right or left
    ports = [int(p) for p in (spec or [])]
    if not ports:
        return [], []
    return [ports[0]], [ports[1] if len(ports) > 1 else ports[0]]


# --------------------------------------------------------------------------- #
# audio back-ends
# --------------------------------------------------------------------------- #
class AudioIO:
    """What the engine needs from the outside world. Frames are float32 (n x 2)."""
    rate = RATE
    play_latency_frames = 0
    capture_latency_frames = 0

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def write(self, block) -> None: ...            # blocks until the stream accepted it
    def read(self, max_frames: int): ...           # (n x 2), n >= 1, or an empty array when stopped
    def now(self) -> float: return time.monotonic()
    def loopback(self, on: bool) -> bool: return False
    def link_capture(self, out_ports: list) -> tuple[int, str]: return 0, "no audio back-end"
    def describe(self) -> str: return type(self).__name__


class FakeIO(AudioIO):
    """In-memory stand-in: the capture stream is the playback stream delayed by `round_trip` (when the loopback
    is on) plus whatever `source(c0, n)` injects. Virtual time by default; realtime=True paces at the sample rate."""

    RING_S = 8.0

    def __init__(self, rate: int = RATE, round_trip: int = 6000, realtime: bool = False, source=None,
                 play_latency: int = 960, capture_latency: int = 240):
        self.rate, self.rt, self.realtime, self.source = rate, round_trip, realtime, source
        self.play_latency_frames, self.capture_latency_frames = play_latency, capture_latency
        self.ring = np.zeros((int(rate * self.RING_S), 2), np.float32)
        self.played = 0
        self.captured = 0
        self.links: list = []
        self._loop = False
        self._t0 = time.monotonic()
        self._stopped = False

    def start(self) -> None:
        self._t0 = time.monotonic()

    def stop(self) -> None:
        self._stopped = True

    def now(self) -> float:
        if self.realtime:
            return time.monotonic()
        return (self.captured + self.capture_latency_frames) / self.rate

    def write(self, block) -> None:
        n = len(block)
        idx = (self.played + np.arange(n)) % len(self.ring)
        self.ring[idx] = block
        self.played += n
        if self.realtime:
            target = self._t0 + (self.played - self.play_latency_frames) / self.rate
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(delay)

    def available(self) -> int:
        if self.realtime:
            produced = int((time.monotonic() - self._t0) * self.rate) - self.capture_latency_frames
        else:
            produced = self.played
        return max(0, produced - self.captured)

    def read(self, max_frames: int):
        if self._stopped:
            return np.zeros((0, 2), np.float32)
        if self.realtime:
            while self.available() < 1 and not self._stopped:
                time.sleep(0.002)
        n = min(max_frames, self.available())
        if n <= 0:
            return np.zeros((0, 2), np.float32)
        c0 = self.captured
        out = np.zeros((n, 2), np.float32)
        if self._loop:
            src = c0 - self.rt + np.arange(n)
            ok = (src >= 0) & (src < self.played) & (src > self.played - len(self.ring))
            out[ok] = self.ring[src[ok] % len(self.ring)]
        if self.source is not None:
            extra = self.source(c0, n)
            if extra is not None:
                out += np.asarray(extra, np.float32).reshape(n, -1)[:, :2] if np.ndim(extra) > 1 else np.asarray(extra, np.float32)[:, None]
        self.captured += n
        return out

    def loopback(self, on: bool) -> bool:
        self._loop = on
        return True

    def link_capture(self, out_ports) -> tuple[int, str]:
        left, right = split_ports(out_ports)
        self.links = left + right
        return len(self.links), "fake links"


class PwCatIO(AudioIO):
    """Two pw-cat processes: playback fed through a pipe, capture read from a pipe, both raw float32 stereo."""

    def __init__(self, rate: int = RATE, play_latency_ms: int = PLAY_LATENCY_MS, cap_latency_ms: int = CAP_LATENCY_MS):
        self.rate = rate
        self.play_latency_frames = int(rate * play_latency_ms / 1000)
        self.capture_latency_frames = int(rate * cap_latency_ms / 1000)
        self.play_latency_ms, self.cap_latency_ms = play_latency_ms, cap_latency_ms
        self.out: subprocess.Popen | None = None
        self.inp: subprocess.Popen | None = None
        self._out_ids: list[int] = []
        self._in_ids: list[int] = []
        self._cap_links: list[int] = []
        self._lock = threading.Lock()

    @staticmethod
    def available() -> bool:
        return shutil.which("pw-cat") is not None and pw is not None

    def _args(self, mode: str, latency_ms: int, props: str) -> list[str]:
        return ["pw-cat", f"--{mode}", "--raw", "--format", "f32", "--rate", str(self.rate), "--channels", "2",
                f"--latency={latency_ms}ms", "-P", props, "-"]

    def start(self) -> None:
        out_props = f'{{ node.name = "{OUT_NODE}", node.description = "SoundJam Tracks", media.name = "SoundJam Tracks" }}'
        in_props = (f'{{ node.name = "{IN_NODE}", node.description = "SoundJam Tracks record", '
                    f'media.name = "SoundJam Tracks record", node.autoconnect = false, stream.capture.sink = false }}')
        self.out = subprocess.Popen(self._args("playback", self.play_latency_ms, out_props), stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=0)
        self.inp = subprocess.Popen(self._args("record", self.cap_latency_ms, in_props), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        try:
            import fcntl
            fcntl.fcntl(self.out.stdin.fileno(), 1031, PIPE_BYTES)        # F_SETPIPE_SZ
        except (ImportError, OSError):
            pass
        self._find_ports()

    def _find_ports(self, tries: int = 30) -> None:
        for _ in range(tries):
            try:
                g = pw.dump()
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
                continue
            outs = g.nodes_for_pids([self.out.pid]) if self.out else []
            ins = g.nodes_for_pids([self.inp.pid]) if self.inp else []
            self._out_ids = [p.id for n in outs for p in n.audio_outputs()]
            self._in_ids = [p.id for n in ins for p in n.audio_inputs()]
            if self._out_ids and self._in_ids:
                return
            time.sleep(0.2)
        log.warning("tracks streams not visible in PipeWire (out ports %s, in ports %s)", self._out_ids, self._in_ids)

    def stop(self) -> None:
        for p in (self.out, self.inp):
            if p is None:
                continue
            try:
                if p.stdin:
                    p.stdin.close()
                p.terminate()
                p.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass

    def write(self, block) -> None:
        if self.out is None or self.out.stdin is None:
            return
        data = np.ascontiguousarray(block, dtype="<f4").tobytes()
        view = memoryview(data)
        while view:
            n = os.write(self.out.stdin.fileno(), view)
            view = view[n:]

    def read(self, max_frames: int):
        if self.inp is None or self.inp.stdout is None:
            return np.zeros((0, 2), np.float32)
        data = os.read(self.inp.stdout.fileno(), max_frames * 8)
        if not data:
            return np.zeros((0, 2), np.float32)
        n = len(data) // 8
        return np.frombuffer(data[: n * 8], dtype="<f4").reshape(n, 2).copy()

    def _unlink_capture(self, g) -> None:
        for in_id in self._in_ids:
            for lnk in g.links:
                if lnk.in_port == in_id:
                    pw.unlink(lnk.id)

    def loopback(self, on: bool) -> bool:
        if not (self._out_ids and self._in_ids):
            return False
        try:
            g = pw.dump()
            self._unlink_capture(g)
            if on:
                pairs = list(zip(self._out_ids, self._in_ids)) or []
                if len(self._out_ids) == 1:
                    pairs = [(self._out_ids[0], i) for i in self._in_ids]
                for o, i in pairs:
                    pw.link(o, i)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("loopback link failed: %s", exc)
            return False

    def link_capture(self, out_ports) -> tuple[int, str]:
        if not self._in_ids:
            return 0, "capture stream has no ports"
        try:
            g = pw.dump()
            self._unlink_capture(g)
            left, right = split_ports(out_ports)
            if not left and not right:
                return 0, "nothing to record from"
            pairs = [(o, self._in_ids[0]) for o in left] + [(o, self._in_ids[-1]) for o in right]
            n = 0
            for o, i in pairs:
                if pw.link(o, i):
                    n += 1
            return n, f"{n} links"
        except Exception as exc:  # noqa: BLE001
            return 0, f"link failed: {exc}"

    def describe(self) -> str:
        return f"pw-cat {self.rate} Hz, play {self.play_latency_ms} ms, capture {self.cap_latency_ms} ms"


# --------------------------------------------------------------------------- #
# the engine
# --------------------------------------------------------------------------- #
class TrackState:
    def __init__(self, tid: str, data, track: tr.Track, rate: int):
        self.id = tid
        self.data = data                    # (frames x 2) float32, memmap or array (a growing recording buffer)
        self.track = track
        self.frames = len(data)


class QueuedWavWriter:
    """A WAV writer with its own thread: the capture thread hands blocks over in RAM and returns at once, the disk
    is written behind it. A spinning disk that stalls for a moment then costs nothing but a little RAM - a stall in
    the capture thread would have overrun the capture stream and dropped samples out of the take."""

    def __init__(self, path: Path, rate: int):
        import queue
        self._q: "queue.Queue" = queue.Queue()
        self._writer = tr.WavWriter(path, rate)
        self._frames = 0
        self._error: Exception | None = None
        self._thread = threading.Thread(target=self._drain, name="take-writer", daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        while True:
            seg = self._q.get()
            if seg is None:
                break
            try:
                self._writer.write(seg)
            except Exception as exc:  # noqa: BLE001
                self._error = exc

    def write(self, seg) -> None:
        self._frames += len(seg)
        self._q.put(np.array(seg, dtype=np.float32, copy=True))

    @property
    def queued(self) -> int:
        return self._q.qsize()

    def close(self) -> int:
        self._q.put(None)
        self._thread.join(timeout=60)
        close = getattr(self._writer, "close", None)
        frames = close() if callable(close) else self._writer.frames
        if self._error is not None:
            log.warning("take writer: %s", self._error)
        return int(frames if isinstance(frames, int) else self._frames)


class Recording:
    def __init__(self, rid: str, path: Path, start: int, frames: int, loop: bool, rate: int):
        self.id, self.path, self.start, self.frames, self.loop = rid, path, start, frames, loop
        self.written = 0
        self.done = False
        self.buffer = np.zeros((frames, 2), np.float32) if frames else None
        self.writer = None if frames else QueuedWavWriter(path, rate)
        self.chunks: list = []                           # an open-ended take, mirrored in RAM while the writer works
        self.ram_frames = 0
        self.ram_limit = RAM_TAKE_S * rate
        self.note = ""

    def put(self, p: int, block) -> None:
        """Timeline frames [p, p+len) of captured audio; only the part inside the recording is kept."""
        n = len(block)
        a = max(p, self.start + self.written)          # never rewrite, never leave a gap
        if a > p + n:
            return
        if a > self.start + self.written:               # a gap (should not happen): fill it with silence
            gap = a - (self.start + self.written)
            self._append(np.zeros((gap, 2), np.float32))
        seg = block[a - p:]
        if self.frames:
            seg = seg[: self.frames - self.written]
        if len(seg):
            self._append(seg)

    def _append(self, seg) -> None:
        if self.buffer is not None:
            self.buffer[self.written: self.written + len(seg)] = seg
        else:
            self.writer.write(seg)
            if self.ram_frames < self.ram_limit:
                self.chunks.append(np.array(seg, dtype=np.float32, copy=True))
                self.ram_frames += len(seg)
        self.written += len(seg)

    def ram_copy(self, frames: int):
        """The whole take as one array when it all fits the RAM mirror, else None (the file is read instead)."""
        if not self.chunks or self.ram_frames < frames:
            return None
        data = self.chunks[0] if len(self.chunks) == 1 else np.concatenate(self.chunks)
        return data[:frames]

    @property
    def complete(self) -> bool:
        return bool(self.frames) and self.written >= self.frames


class Engine:
    def __init__(self, io: AudioIO, rate: int = RATE, block: int = BLOCK, emit=None):
        if np is None:
            raise tr.NeedsNumpy("numpy missing")
        self.io, self.rate, self.block = io, rate, block
        self.emit = emit or (lambda ev: None)
        self.lock = threading.RLock()
        self.tracks: dict[str, TrackState] = {}
        self.mixer = tr.Mixer(rate)
        self.loop_frames = 0
        self.region = [0, 0]
        self.playing = False
        self.origin = 0                 # playback frame index of timeline position 0
        self.fed = 0                    # frames handed to the playback stream
        self.captured = 0               # frames taken from the capture stream
        self.rt: int | None = None      # round trip in frames (capture index - playback index)
        self.rt_measured = False
        self.cycle = 0
        self.rec: Recording | None = None
        self._pending_play: tuple[int, float | None] | None = None
        self._cap_time = (io.now(), 0)  # (mono, captured) at the last read
        hist = int(HISTORY_S * rate)
        self.history = np.zeros((hist, 2), np.float32)
        self._cal = None                # {"burst", "fed_at", "buf", "collected"}
        self.in_peak = [0.0, 0.0]
        self.out_peak = [0.0, 0.0]
        self._last_pos_emit = 0.0
        self.stalls = 0                 # capture stalls seen (filled with silence)
        self.stalled_frames = 0
        self.running = False
        self._threads: list[threading.Thread] = []
        self._writer_threads: list[threading.Thread] = []

    # ---- clock helpers -----------------------------------------------------
    def rt_frames(self) -> int:
        """Render-to-capture round trip: measured with the calibration burst when it could be, otherwise the parts
        that are known: what the feeder keeps queued, the two streams' latencies and the card's own."""
        if self.rt is not None:
            return self.rt
        return AHEAD_FRAMES + self.io.play_latency_frames + self.io.capture_latency_frames + DEVICE_LATENCY_FRAMES

    def capture_at(self, mono: float) -> int:
        """Capture frame index that was produced at wall-clock time `mono`."""
        m, c = self._cap_time
        return int(round(c + (mono - m) * self.rate + self.io.capture_latency_frames))

    def expected_captured(self, mono: float) -> int:
        """Capture frames the clock says should have been read by wall-clock time `mono`: the last read, carried
        on at the sample rate. The feeder paces on this, not on the frames themselves - a capture stream that
        goes quiet (its links gone while a preset restarts, the graph paused) must never stop the playback."""
        m, c = self._cap_time
        return int(c + (mono - m) * self.rate)

    def playback_at(self, mono: float) -> int:
        """Playback frame index that reaches the output at wall-clock time `mono`."""
        return self.capture_at(mono) - self.rt_frames()

    def timeline_of_capture(self, c: int) -> int:
        return c - self.rt_frames() - self.origin

    def position(self) -> int:
        """Timeline frame now at the output."""
        return self.playback_at(self.io.now()) - self.origin

    # ---- commands (any thread) ---------------------------------------------
    def load(self, tid: str, path: str, **mix) -> dict:
        p = Path(path)
        try:
            data, rate = tr.read_wav(p)
        except (OSError, ValueError) as exc:
            return {"ev": "error", "msg": f"{p.name}: {exc}", "id": tid}
        track = tr.Track.from_dict({"id": tid, "name": tid, "file": p.name, **mix})
        data = np.array(data, dtype=np.float32, copy=True)      # in RAM: the disk is never read while playing
        with self.lock:
            self.tracks[tid] = TrackState(tid, data, track, self.rate)
            self.mixer.set_track(tid, track)
        return {"ev": "loaded", "id": tid, "frames": int(len(data))}

    def unload(self, tid: str) -> None:
        with self.lock:
            self.tracks.pop(tid, None)
            self.mixer.remove_track(tid)

    def mix(self, tid: str, **kw) -> None:
        with self.lock:
            st = self.tracks.get(tid)
            if st is None:
                return
            d = st.track.to_dict()
            d.update(kw)
            st.track = tr.Track.from_dict(d)
            self.mixer.set_track(tid, st.track)

    def set_buses(self, buses: dict) -> None:
        with self.lock:
            self.mixer.set_buses(buses)

    def set_master(self, master: dict) -> None:
        with self.lock:
            self.mixer.set_master(master)

    def set_loop(self, frames: int) -> None:
        with self.lock:
            self.loop_frames = max(0, int(frames))

    def set_region(self, start: int, end: int) -> None:
        with self.lock:
            self.region = [max(0, int(start)), max(0, int(end))]

    def play(self, frm: int = 0, at_mono: float | None = None) -> None:
        with self.lock:
            self._start_timeline(int(frm), at_mono)
            self.emit({"ev": "playing", "from": int(frm), "origin": self.origin})

    def _start_timeline(self, frm: int, at_mono: float | None) -> None:
        """Timeline position `frm` reaches the output at wall-clock `at_mono` (a past time is fine: the alignment
        is kept and playback simply joins in late), or at the next frame we feed when no time is given."""
        if at_mono is not None:
            self.origin = self.playback_at(at_mono) - frm
        else:
            self.origin = self.fed - frm
        self.playing = True
        self.cycle = 0

    def stop(self) -> None:
        with self.lock:
            was_rec = self.rec is not None and not self.rec.done
            self.playing = False
            if was_rec:
                self._finish_recording(stopped=True)

    def record(self, rid: str, path: str, frm: int = 0, frames: int = 0, at_mono: float | None = None) -> dict:
        with self.lock:
            if self.rec is not None and not self.rec.done:
                return {"ev": "error", "msg": "already recording"}
            loop = bool(frames) and self.loop_frames > 0
            first = not self.playing
            if first:                                   # the first take defines the timeline: `frm` is at at_mono
                self._start_timeline(int(frm), at_mono)
            c_now = self.captured
            p_now = self.timeline_of_capture(c_now)
            start = int(frm)
            if loop and not first:
                # a later loop layer always covers one whole cycle: the one that just began (its first moments come
                # from the history), or the next one when too much of this cycle has gone by
                L = self.loop_frames
                k = max(0, (p_now - start) // L)
                cand = start + k * L
                start = cand if p_now - cand <= min(len(self.history), L // 2) else cand + L
            rec = Recording(rid, Path(path), start, int(frames), loop, self.rate)
            self.rec = rec
            # frames of the take that already went by (the first hit, command latency) come from the history
            if p_now > rec.start:
                back = min(p_now - rec.start, len(self.history), c_now)
                if back > 0:
                    idx = (c_now - back + np.arange(back)) % len(self.history)
                    rec.put(p_now - back, self.history[idx])
                if p_now - rec.start > back:
                    rec.note = f"first {(p_now - rec.start - back) / self.rate * 1000:.0f} ms were already gone"
            if rec.buffer is not None:
                offset = rec.start % self.loop_frames if loop else rec.start
                prev = self.tracks.get(rid)
                track = prev.track if prev is not None else tr.Track.from_dict({"id": rid, "name": rid, "file": rec.path.name})
                track.offset = offset
                self.tracks[rid] = TrackState(rid, rec.buffer, track, self.rate)
                self.mixer.set_track(rid, track)
            return {"ev": "recording", "id": rid, "from": rec.start, "frames": rec.frames, "note": rec.note}

    def record_stop(self) -> None:
        with self.lock:
            if self.rec is not None and not self.rec.done:
                self._finish_recording(stopped=True)

    def _finish_recording(self, stopped: bool = False) -> None:
        rec = self.rec
        if rec is None or rec.done:
            return
        rec.done = True
        if rec.buffer is not None:
            frames = rec.written if stopped else rec.frames
            buf = rec.buffer[:frames].copy()
            path, rid = rec.path, rec.id

            def write_then_swap():
                try:
                    with tr.WavWriter(path, self.rate) as w:
                        w.write(buf)
                    with self.lock:                      # the take keeps playing from its own buffer in RAM
                        st = self.tracks.get(rid)
                        if st is not None:
                            st.data, st.frames = buf, len(buf)
                    self.emit({"ev": "recorded", "id": rid, "path": str(path), "frames": int(frames),
                               "offset": int(rec.start % self.loop_frames) if rec.loop and self.loop_frames else int(rec.start),
                               "note": rec.note})
                except Exception as exc:  # noqa: BLE001
                    self.emit({"ev": "error", "msg": f"could not write {path.name}: {exc}", "id": rid})

            t = threading.Thread(target=write_then_swap, name="tracks-write", daemon=True)
            self._writer_threads.append(t)
            t.start()
        else:
            frames = rec.writer.close()
            # the take plays from now on, from RAM - the Record page never had this step, so a finished take was
            # saved, listed, and silent until the piece was opened again
            data = rec.ram_copy(frames)
            if data is None and frames > 0:
                try:
                    data, _ = tr.read_wav(rec.path)
                    data = np.array(data, dtype=np.float32, copy=True)
                except (OSError, ValueError):
                    data = None
            if data is not None and len(data):
                prev = self.tracks.get(rec.id)
                track = prev.track if prev is not None else tr.Track.from_dict({"id": rec.id, "name": rec.id, "file": rec.path.name})
                track.offset = int(rec.start)
                self.tracks[rec.id] = TrackState(rec.id, data, track, self.rate)
                self.mixer.set_track(rec.id, track)
            rec.chunks = []
            self.emit({"ev": "recorded", "id": rec.id, "path": str(rec.path), "frames": int(frames), "offset": int(rec.start),
                       "note": rec.note})

    def calibrate(self) -> None:
        rng = np.random.RandomState(7)
        burst = (rng.uniform(-1, 1, CAL_BURST) * CAL_AMP).astype(np.float32)
        ok = self.io.loopback(True)
        with self.lock:
            self._cal = {"burst": burst, "fed_at": None, "chunks": [], "first_c": None, "collected": 0,
                         "want": int(CAL_WINDOW_S * self.rate) + CAL_BURST, "linked": ok}

    def _finish_calibration(self) -> None:
        cal = self._cal
        self._cal = None
        self.io.loopback(False)
        cap = np.concatenate(cal["chunks"])[:, 0] if cal["chunks"] else np.zeros(0, np.float32)
        ok, rt = False, None
        if len(cap) > CAL_BURST + 16 and cal["fed_at"] is not None and cal["linked"]:
            corr = np.correlate(cap.astype(np.float64), cal["burst"].astype(np.float64), mode="valid")
            peak_i = int(np.argmax(np.abs(corr)))
            peak = abs(corr[peak_i])
            noise = float(np.median(np.abs(corr))) + 1e-12
            if peak / noise > 8.0:
                c_b = cal["first_c"] + peak_i
                rt = int(c_b - cal["fed_at"])
                ok = rt > 0
        if ok:
            self.rt, self.rt_measured = rt, True
        self.emit({"ev": "calibrated", "ok": ok, "rt": self.rt_frames(), "measured": self.rt_measured,
                   "note": "" if ok else ("no loopback: using an estimate" if not cal["linked"] else "burst not found: using an estimate")})

    def links(self, ports: list) -> None:
        n, note = self.io.link_capture(ports)
        log.info("capture links: %s (%s)", note, ports)
        self.emit({"ev": "links", "n": n, "note": note, "ports": ports})

    # ---- feeder side -------------------------------------------------------
    def render_block(self, n: int | None = None):
        n = n or self.block
        with self.lock:
            out = np.zeros((n, 2), np.float32)
            if self._cal is not None and self._cal["fed_at"] is None:
                m = min(n, CAL_BURST)
                out[:m, 0] = self._cal["burst"][:m]
                out[:m, 1] = self._cal["burst"][:m]
                if m < CAL_BURST:                              # burst longer than a block: spill into the next blocks
                    self._cal["spill"] = self._cal["burst"][m:]
                self._cal["fed_at"] = self.fed
            elif self._cal is not None and self._cal.get("spill") is not None:
                sp = self._cal["spill"]
                m = min(n, len(sp))
                out[:m, 0] = sp[:m]
                out[:m, 1] = sp[:m]
                self._cal["spill"] = sp[m:] if m < len(sp) else None
            if self.playing:
                p = self.fed - self.origin
                L = self.loop_frames
                if p + n > 0:
                    any_solo = any(st.track.solo for st in self.tracks.values())
                    inputs = {}
                    for st in self.tracks.values():
                        t = st.track
                        if t.mute or (any_solo and not t.solo):
                            continue
                        seg = tr.track_block(t, st.data, p, n, L) if p >= 0 else \
                            np.concatenate([np.zeros((-p, 2), np.float32), tr.track_block(t, st.data, 0, n + p, L)])
                        inputs[st.id] = seg
                    if inputs or self.mixer.active:
                        out += self.mixer.process(inputs, n)
                end = self.region[1]
                if L:
                    if p >= 0 and (p + n) // L > max(p, 0) // L:
                        self.cycle += 1
                        self.emit({"ev": "cycle", "cycle": self.cycle})
                elif end and p + n >= end:
                    keep = max(0, end - p)
                    out[keep:] = 0
                    self.playing = False
                    if self.rec is not None and not self.rec.done and self.rec.frames == 0:
                        pass                                    # a song overdub keeps recording until stopped
                    self.emit({"ev": "end", "pos": int(end)})
            self.fed += n
            pk = np.abs(out).max(axis=0) if n else (0.0, 0.0)
            self.out_peak = [float(pk[0]), float(pk[1])]
        return out

    # ---- reader side -------------------------------------------------------
    def _fill_stall(self, missing: int, mono: float) -> None:
        """The capture stream delivered nothing for `missing` frames while the clock moved on: the frames are
        gone (a stream without links produces nothing), so silence stands in for them. Keeps the capture index
        in step with wall time - the feeder's pacing, the clock the UI and the looper run on, and a take's
        alignment all rest on that. Caller holds the lock."""
        self.stalls += 1
        self.stalled_frames += missing
        c0 = self.captured
        zeros = np.zeros((min(missing, len(self.history)), 2), np.float32)
        idx = (c0 + missing - len(zeros) + np.arange(len(zeros))) % len(self.history)
        self.history[idx] = 0.0
        rec = self.rec
        if rec is not None and not rec.done:
            p = self.timeline_of_capture(c0)
            for off in range(0, missing, len(zeros) or missing):
                rec.put(p + off, zeros[: missing - off])
            if rec.complete:
                self._finish_recording()
        self.captured += missing
        log.warning("capture stalled: %.2f s without input, filled with silence (stall %d)", missing / self.rate, self.stalls)
        self.emit({"ev": "stall", "seconds": round(missing / self.rate, 3), "n": self.stalls})

    def on_capture(self, block) -> None:
        n = len(block)
        if n == 0:
            return
        mono = self.io.now()
        with self.lock:
            missing = self.expected_captured(mono) - (self.captured + n)
            if missing > STALL_S * self.rate:
                self._fill_stall(int(missing), mono)
            c0 = self.captured
            self.captured += n
            self._cap_time = (mono, self.captured)
            idx = (c0 + np.arange(n)) % len(self.history)
            self.history[idx] = block
            pk = np.abs(block).max(axis=0)
            self.in_peak = [float(pk[0]), float(pk[1])]
            cal = self._cal
            if cal is not None and cal["fed_at"] is not None:
                if cal["first_c"] is None:
                    cal["first_c"] = c0
                cal["chunks"].append(block.copy())
                cal["collected"] += n
                if cal["collected"] >= cal["want"]:
                    self._finish_calibration()
            rec = self.rec
            if rec is not None and not rec.done:
                p = self.timeline_of_capture(c0)
                rec.put(p, block)
                if rec.complete:
                    self._finish_recording()
            self._emit_pos(mono, self.captured)

    def _emit_pos(self, mono: float, captured: int) -> None:
        """A position report (at most every POS_EVERY_S). Caller holds the lock."""
        if mono - self._last_pos_emit < POS_EVERY_S:
            return
        self._last_pos_emit = mono
        f = captured + self.io.capture_latency_frames - self.rt_frames()
        self.emit({"ev": "pos", "mono": mono, "f": int(f), "pos": int(f - self.origin) if self.playing else None,
                   "playing": self.playing, "cycle": self.cycle,
                   "rec": (self.rec.written if self.rec is not None and not self.rec.done else None),
                   "in": [round(self.in_peak[0], 4), round(self.in_peak[1], 4)],
                   "out": [round(self.out_peak[0], 4), round(self.out_peak[1], 4)]})

    def _idle_capture_pos(self, mono: float) -> None:
        """No capture for IDLE_CAPTURE_S (nothing linked to the record stream yet, or it stalled): the feeder
        keeps the position reports coming from the clock, so the pages and the looper's clock keep moving.
        Caller holds the lock."""
        if mono - self._cap_time[0] >= IDLE_CAPTURE_S:
            self._emit_pos(mono, self.expected_captured(mono))

    # ---- running -----------------------------------------------------------
    def step(self) -> None:
        """One feeder block then whatever the capture has: the unit tests and the demo drive this by hand."""
        self.io.write(self.render_block())
        blk = self.io.read(self.block)
        while len(blk):
            self.on_capture(blk)
            blk = self.io.read(self.block) if not getattr(self.io, "realtime", False) and self.io.available() else np.zeros((0, 2), np.float32)

    def start(self) -> None:
        self.io.start()
        self.running = True
        self._cap_time = (self.io.now(), 0)

        def feeder():
            # The playback stream stays a fixed AHEAD_FRAMES ahead of the capture clock. Left to the pipe's
            # backpressure it queued the whole pipe (340 ms): every layer was heard a third of a second after the
            # mixer made it, and the alignment estimate had that much to guess at when the burst was not found.
            # The clock is the capture's last read carried on at the sample rate, never the raw frame count: paced
            # on the frames, a record stream with nothing linked to it (the instrument restarting, no source yet)
            # froze the playback until it caught up - the looper and the Record page went silent.
            while self.running:
                mono = self.io.now()
                with self.lock:
                    ahead = self.fed - self.expected_captured(mono)
                    self._idle_capture_pos(mono)
                if ahead > AHEAD_FRAMES:
                    time.sleep(min(0.003, max(0.0005, (ahead - AHEAD_FRAMES) / self.rate)))
                    continue
                try:
                    self.io.write(self.render_block())
                except (OSError, ValueError) as exc:
                    if self.running:
                        self.emit({"ev": "error", "msg": f"playback stream: {exc}"})
                    break

        def reader():
            while self.running:
                try:
                    blk = self.io.read(self.block * 4)
                except (OSError, ValueError) as exc:
                    if self.running:
                        self.emit({"ev": "error", "msg": f"capture stream: {exc}"})
                    break
                if not len(blk):
                    if self.running:
                        time.sleep(0.005)
                    continue
                self.on_capture(blk)

        for name, fn in (("tracks-feeder", feeder), ("tracks-reader", reader)):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def shutdown(self) -> None:
        self.running = False
        with self.lock:
            if self.rec is not None and not self.rec.done:
                self._finish_recording(stopped=True)
        self.io.stop()
        for t in self._writer_threads:
            t.join(timeout=5)

    # ---- command dispatch --------------------------------------------------
    def handle(self, cmd: dict) -> None:
        kind = cmd.get("cmd")
        try:
            if kind == "calibrate":
                self.calibrate()
            elif kind == "links":
                self.links(cmd.get("ports") or {})
            elif kind == "load":
                keys = ("offset", "gain_db", "pan", "mute", "solo", "eq", "name", "comp", "send_echo", "send_reverb", "bus", "fx")
                self.emit(self.load(str(cmd["id"]), str(cmd["path"]), **{k: cmd[k] for k in keys if k in cmd}))
            elif kind == "unload":
                self.unload(str(cmd["id"]))
            elif kind == "mix":
                self.mix(str(cmd["id"]), **{k: v for k, v in cmd.items() if k not in ("cmd", "id")})
            elif kind == "buses":
                self.set_buses(cmd.get("buses") or {})
            elif kind == "master":
                self.set_master(cmd.get("master") or {})
            elif kind == "loop":
                self.set_loop(int(cmd.get("frames", 0)))
            elif kind == "region":
                self.set_region(int(cmd.get("start", 0)), int(cmd.get("end", 0)))
            elif kind == "play":
                self.play(int(cmd.get("from", 0)), cmd.get("at_mono"))
            elif kind == "stop":
                self.stop()
            elif kind == "record":
                self.emit(self.record(str(cmd["id"]), str(cmd["path"]), int(cmd.get("from", 0)), int(cmd.get("frames", 0)),
                                      cmd.get("at_mono")))
            elif kind == "record_stop":
                self.record_stop()
            elif kind == "quit":
                self.running = False
            else:
                self.emit({"ev": "error", "msg": f"unknown command {kind!r}"})
        except Exception as exc:  # noqa: BLE001
            self.emit({"ev": "error", "msg": f"{kind}: {exc}"})


# --------------------------------------------------------------------------- #
# process entry point
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SoundJam tracks engine")
    ap.add_argument("--rate", type=int, default=RATE)
    ap.add_argument("--block", type=int, default=BLOCK)
    ap.add_argument("--fake", action="store_true", help="no PipeWire: simulated audio (demo)")
    ap.add_argument("--fake-rt", type=int, default=6000)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s tracks_engine %(levelname)s %(message)s")
    out_lock = threading.Lock()

    def emit(ev: dict) -> None:
        line = json.dumps(ev, separators=(",", ":"))
        with out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    if args.fake or not PwCatIO.available():
        io = FakeIO(args.rate, round_trip=args.fake_rt, realtime=True)
        backend = "fake"
    else:
        io = PwCatIO(args.rate)
        backend = "pw-cat"
    eng = Engine(io, args.rate, args.block, emit)
    try:
        eng.start()
    except Exception as exc:  # noqa: BLE001
        emit({"ev": "error", "msg": f"could not start audio: {exc}", "fatal": True})
        return 1
    emit({"ev": "ready", "rate": args.rate, "block": args.block, "backend": backend, "io": io.describe(), "pid": os.getpid()})
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except json.JSONDecodeError:
                emit({"ev": "error", "msg": f"bad command line: {line[:80]}"})
                continue
            eng.handle(cmd)
            if not eng.running:
                break
    finally:
        eng.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
