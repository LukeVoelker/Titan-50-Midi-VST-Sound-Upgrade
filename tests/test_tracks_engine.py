"""tracks_engine.py against FakeIO in virtual time: calibration, first take, aligned layers, song mode, mixing."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SOUNDJAM_DEMO", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

import tracks as tr  # noqa: E402
import tracks_engine as te  # noqa: E402

RATE = 48000
RT = 6000
L = 24000          # half a second loop


class Impulses:
    """A fake instrument: 1.0 at the given capture frame indices."""

    def __init__(self, at=()):
        self.at = set(at)

    def __call__(self, c0, n):
        hits = [c - c0 for c in self.at if c0 <= c < c0 + n]
        if not hits:
            return None
        out = np.zeros((n, 2), np.float32)
        out[hits] = 1.0
        return out


def make(tmp, source=None, rt=RT):
    events = []
    io = te.FakeIO(RATE, round_trip=rt, source=source)
    eng = te.Engine(io, RATE, 512, emit=events.append)
    io.start()
    return eng, io, events


def run_until(eng, events, kind, max_steps=2000, since=None):
    """Step until an event of `kind` appears (events emitted since index `since` count too)."""
    start = len(events) if since is None else since
    for _ in range(max_steps + 1):
        for ev in events[start:]:
            if ev.get("ev") == kind:
                return ev
        start = len(events)
        eng.step()
    raise AssertionError(f"no {kind} event after {max_steps} steps: {events[-3:]}")


def finish(eng, *arrays):
    """Drop every memory map so Windows lets the temp folder go."""
    import gc
    eng.shutdown()
    eng.tracks.clear()
    for a in arrays:
        del a
    gc.collect()


def run_steps(eng, n):
    for _ in range(n):
        eng.step()


def calibrate(eng, events):
    eng.calibrate()
    ev = run_until(eng, events, "calibrated")
    return ev


@unittest.skipUnless(np is not None, "numpy not installed")
class Calibration(unittest.TestCase):
    def test_round_trip_is_found_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            ev = calibrate(eng, events)
            self.assertTrue(ev["ok"], ev)
            self.assertEqual(ev["rt"], RT)
            self.assertFalse(io._loop)                    # loopback removed afterwards

    def test_without_loopback_an_estimate_is_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            io.loopback = lambda on: False
            ev = calibrate(eng, events)
            self.assertFalse(ev["ok"])
            self.assertIn("estimate", ev["note"])
            self.assertGreater(ev["rt"], 0)


@unittest.skipUnless(np is not None, "numpy not installed")
class LoopLayers(unittest.TestCase):
    def test_first_take_from_the_first_hit_then_plays_in_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            calibrate(eng, events)
            eng.set_loop(L)
            c_first = io.captured + 4000                              # the first hit, a moment from now
            io.source = Impulses([c_first + k * 12000 for k in range(5)])   # then every quarter second
            # the command arrives a few thousand frames after the hit (MIDI, IPC)
            while io.captured < c_first + 4000:
                eng.step()
            ev = eng.record("t1", f"{tmp}/t1.wav", 0, L, at_mono=c_first / RATE)
            self.assertEqual(ev["ev"], "recording")
            self.assertEqual(ev["note"], "")
            rec = run_until(eng, events, "recorded")
            self.assertEqual((rec["id"], rec["frames"], rec["offset"]), ("t1", L, 0))
            data, _ = tr.read_wav(rec["path"])
            self.assertEqual(len(data), L)
            self.assertEqual(float(data[0, 0]), 1.0)                # the first hit, rescued from the history
            self.assertEqual(float(data[12000, 0]), 1.0)
            self.assertEqual(float(np.abs(data).sum()), 4.0)         # exactly those two hits, both channels
            # the loop plays from cycle 2 on, aligned: origin = c(T) - RT
            origin = c_first - RT
            self.assertEqual(eng.origin, origin)
            run_steps(eng, 200)

            def played(i):
                return float(io.ring[i % len(io.ring), 0])

            for k in (1, 2, 3):
                self.assertEqual(played(origin + k * L), 1.0, k)
                self.assertEqual(played(origin + k * L + 12000), 1.0, k)
            self.assertEqual(played(origin + L + 6000), 0.0)
            self.assertGreaterEqual(eng.cycle, 2)
            del data
            finish(eng)

    def test_second_layer_lands_sample_exact_on_the_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            calibrate(eng, events)
            eng.set_loop(L)
            c_first = io.captured + 2000
            io.source = Impulses([c_first])
            run_steps(eng, 8)
            eng.record("t1", f"{tmp}/t1.wav", 0, L, at_mono=c_first / RATE)
            run_until(eng, events, "recorded")
            origin = eng.origin
            # layer 2: played at timeline 6000 of the cycle after next; asked for shortly after that cycle begins
            # (the app sends the command at the count-in end)
            target = (eng.timeline_of_capture(io.captured) // L + 2) * L
            io.source = Impulses([origin + RT + target + 6000])
            while eng.timeline_of_capture(io.captured) < target + 300:
                eng.step()
            ev = eng.record("t2", f"{tmp}/t2.wav", 0, L)
            self.assertEqual(ev["from"], target)                     # snapped to the cycle that just began
            rec = run_until(eng, events, "recorded")
            self.assertEqual((rec["id"], rec["frames"], rec["offset"]), ("t2", L, 0))
            data, _ = tr.read_wav(rec["path"])
            self.assertEqual(float(data[6000, 0]), 1.0)
            self.assertEqual(float(np.abs(data).sum()), 2.0)
            # far into a cycle the recording waits for the next one
            while eng.timeline_of_capture(io.captured) % L < L // 2 + 1000:
                eng.step()
            ev = eng.record("t3", f"{tmp}/t3.wav", 0, L)
            self.assertEqual(ev["from"] % L, 0)
            self.assertGreater(ev["from"], eng.timeline_of_capture(io.captured))
            del data
            finish(eng)

    def test_stop_during_a_loop_take_keeps_what_was_played(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            calibrate(eng, events)
            eng.set_loop(L)
            eng.record("t1", f"{tmp}/t1.wav", 0, L, at_mono=io.now())
            run_steps(eng, 10)
            mark = len(events)
            eng.stop()
            rec = run_until(eng, events, "recorded", since=mark)
            self.assertLess(rec["frames"], L)
            self.assertGreater(rec["frames"], 0)
            self.assertFalse(eng.playing)
            finish(eng)


class StallingIO(te.FakeIO if np is not None else object):
    """Realtime fake whose capture goes dead between the two `stall` times (seconds after start), like a record
    stream whose links vanished: nothing arrives, and nothing is queued up for later."""

    def __init__(self, rate=RATE, round_trip=RT, stall=(0.4, 1.0)):
        super().__init__(rate, round_trip=round_trip, realtime=True)
        self.stall = stall
        self.stalled = False

    def available(self):
        t = time.monotonic() - self._t0
        if self.stall[0] <= t < self.stall[1]:
            self.stalled = True
            return 0
        if self.stalled:                                  # back, with no backlog: the stall's frames never existed
            self.stalled = False
            self.captured = int(t * self.rate) - self.capture_latency_frames
        return super().available()


@unittest.skipUnless(np is not None, "numpy not installed")
class DeadCapture(unittest.TestCase):
    def test_playback_keeps_going_while_the_capture_stream_is_dead(self):
        """Paced on raw capture frames, the feeder stopped when the record stream stopped (its links gone while a
        preset restarted): the looper and the Record page fell silent until the frames caught up. Paced on the
        clock it plays on; the stall is filled with silence and the position reports keep coming."""
        io = StallingIO(stall=(0.3, 0.9))
        events = []
        eng = te.Engine(io, RATE, 512, emit=events.append)
        eng.start()
        try:
            time.sleep(0.15)
            eng.play(0)
            t0, played0 = time.monotonic(), io.played
            time.sleep(1.1)                                    # spans the dead 0.6 s
            dt = time.monotonic() - t0
            rate = (io.played - played0) / dt
            self.assertGreater(rate, RATE * 0.85, f"the feeder kept feeding through the stall ({rate:.0f} frames/s)")
            self.assertGreaterEqual(eng.stalls, 1, "the stall was noticed")
            wall = int((time.monotonic() - io._t0) * RATE) - io.capture_latency_frames
            self.assertLess(abs(eng.captured - wall), 0.25 * RATE, "silence filled the gap: the capture index follows the clock")
            during = [e for e in events if e.get("ev") == "pos" and io._t0 + 0.45 <= e["mono"] <= io._t0 + 0.85]
            self.assertGreater(len(during), 3, "positions were reported while nothing was captured")
            self.assertTrue(any(e.get("ev") == "stall" for e in events))
        finally:
            eng.shutdown()


@unittest.skipUnless(np is not None, "numpy not installed")
class SongMode(unittest.TestCase):
    def test_free_take_plays_back_without_a_load(self):
        """The Record page's bug: an open-ended take was written and listed but never loaded for playback."""
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            calibrate(eng, events)
            c_start = io.captured + 3000
            io.source = Impulses([c_start + 1000])
            while io.captured < c_start + 500:
                eng.step()
            eng.record("a", f"{tmp}/a.wav", 0, 0, at_mono=c_start / RATE)
            while eng.timeline_of_capture(io.captured) < 30000:
                eng.step()
            mark = len(events)
            eng.record_stop()
            rec = run_until(eng, events, "recorded", since=mark)
            self.assertIn("a", eng.tracks, "the finished take is loaded by the engine itself")
            self.assertGreaterEqual(eng.tracks["a"].frames, 30000)
            self.assertEqual(eng.tracks["a"].frames, rec["frames"], "from the RAM mirror, the same length as the file")
            eng.stop()
            T2 = (io.captured + 30000) / RATE
            io.source = Impulses([])
            eng.play(0, at_mono=T2)
            while eng.playback_at(io.now()) < 20000 or io.played < eng.origin + 5000:
                eng.step()
            played = io.ring[: io.played]
            self.assertEqual(float(played[eng.origin + 1000, 0]), 1.0, "the take's hit comes back at its place, no load needed")
            finish(eng)

    def test_free_take_then_overdub_then_region_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            calibrate(eng, events)
            c_start = io.captured + 3000
            t_start = c_start / RATE
            io.source = Impulses([c_start + 1000])
            while io.captured < c_start + 500:
                eng.step()
            eng.record("a", f"{tmp}/a.wav", 0, 0, at_mono=t_start)
            while eng.timeline_of_capture(io.captured) < 40000:
                eng.step()
            mark = len(events)
            eng.record_stop()
            rec = run_until(eng, events, "recorded", since=mark)
            self.assertEqual(rec["offset"], 0)
            self.assertGreaterEqual(rec["frames"], 40000)
            data, _ = tr.read_wav(rec["path"])
            self.assertEqual(float(data[1000, 0]), 1.0)
            self.assertEqual(float(np.abs(data).sum()), 2.0)
            eng.stop()
            # overdub: play and record from timeline 0 at a future time T2; a hit at T2 + 5000 frames
            now_c = io.captured
            T2 = (now_c + 30000) / RATE
            io.source = Impulses([now_c + 30000 + 5000])
            eng.load("a", rec["path"], offset=0)
            eng.play(0, at_mono=T2)
            eng.record("b", f"{tmp}/b.wav", 0, 0, at_mono=T2)
            while eng.timeline_of_capture(io.captured) < 12000:
                eng.step()
            mark = len(events)
            eng.record_stop()
            rec2 = run_until(eng, events, "recorded", since=mark)
            data2, _ = tr.read_wav(rec2["path"])
            self.assertEqual(float(data2[5000, 0]), 1.0)
            self.assertEqual(float(np.abs(data2).sum()), 2.0)
            # and the earlier track was played back in time underneath: its hit at timeline 1000
            played = io.ring[: io.played]
            self.assertEqual(float(played[eng.origin + 1000, 0]), 1.0)
            # a region end stops playback with an event
            eng.set_region(0, 20000)
            eng.play(0)
            ev = run_until(eng, events, "end")
            self.assertEqual(ev["pos"], 20000)
            self.assertFalse(eng.playing)
            del data, data2
            finish(eng)


@unittest.skipUnless(np is not None, "numpy not installed")
class Mixing(unittest.TestCase):
    def test_gain_mute_solo_and_pan(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            for name, level in (("a", 0.5), ("b", 0.25)):
                with tr.WavWriter(f"{tmp}/{name}.wav", RATE) as w:
                    w.write(np.full((L, 2), level, np.float32))
                ev = eng.load(name, f"{tmp}/{name}.wav")
                self.assertEqual(ev["ev"], "loaded")
            eng.set_loop(L)
            eng.play(0)
            origin = eng.origin

            def level_at(frame):
                run_steps(eng, 3)
                return float(io.ring[(origin + frame) % len(io.ring), 0]), float(io.ring[(origin + frame) % len(io.ring), 1])

            run_steps(eng, 4)
            self.assertAlmostEqual(level_at(100)[0], 0.75, places=5)
            eng.mix("a", gain_db=-6.0206)
            f = io.played - origin + 600
            self.assertAlmostEqual(level_at(f)[0], 0.5, places=4)
            eng.mix("a", mute=True)
            f = io.played - origin + 600
            self.assertAlmostEqual(level_at(f)[0], 0.25, places=5)
            eng.mix("a", mute=False, solo=True, pan=1.0)
            f = io.played - origin + 600
            lft, rgt = level_at(f)
            self.assertAlmostEqual(lft, 0.0, places=5)
            self.assertAlmostEqual(rgt, 0.25, places=4)              # a alone, still at -6 dB, hard right
            eng.unload("a")
            f = io.played - origin + 600
            self.assertAlmostEqual(level_at(f)[0], 0.25, places=5)
            pos = [e for e in events if e.get("ev") == "pos"]
            self.assertTrue(pos and pos[-1]["playing"] and pos[-1]["out"][1] > 0)
            finish(eng)

    def test_handle_dispatch_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, io, events = make(tmp)
            eng.handle({"cmd": "loop", "frames": L})
            self.assertEqual(eng.loop_frames, L)
            eng.handle({"cmd": "load", "id": "x", "path": f"{tmp}/missing.wav"})
            self.assertEqual(events[-1]["ev"], "error")
            eng.handle({"cmd": "nonsense"})
            self.assertIn("unknown command", events[-1]["msg"])
            eng.handle({"cmd": "links", "ports": [11, 12]})
            self.assertEqual((events[-1]["ev"], events[-1]["n"]), ("links", 2))
            self.assertEqual(io.links, [11, 12])
            eng.handle({"cmd": "quit"})
            self.assertFalse(eng.running)


if __name__ == "__main__":
    unittest.main()


class QueuedWriter(unittest.TestCase):
    def test_blocks_reach_the_file_in_order(self):
        import tempfile
        import numpy as np
        import tracks as tr
        import tracks_engine as te
        d = Path(tempfile.mkdtemp(prefix="soundjam-qw-"))
        w = te.QueuedWavWriter(d / "take.wav", 48000)
        blocks = [np.full((256, 2), i / 10.0, np.float32) for i in range(1, 6)]
        for b in blocks:
            w.write(b)
        frames = w.close()
        self.assertEqual(frames, 5 * 256)
        data, rate = tr.read_wav(d / "take.wav")
        self.assertEqual((len(data), rate), (1280, 48000))
        self.assertAlmostEqual(float(data[0, 0]), 0.1, places=5)
        self.assertAlmostEqual(float(data[-1, 1]), 0.5, places=5)

