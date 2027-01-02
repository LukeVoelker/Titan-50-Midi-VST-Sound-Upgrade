"""tracks_client.py: the audio clock and the client API against an in-process engine in virtual time."""
import os
import sys
import tempfile
import threading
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
import tracks_client as tc  # noqa: E402

RATE = 48000


class Clock(unittest.TestCase):
    def test_identity_until_locked_then_follows_frames(self):
        c = tc.AudioClock(RATE)
        self.assertFalse(c.locked)
        self.assertAlmostEqual(c.from_mono(123.0), 123.0)
        self.assertAlmostEqual(c.to_mono(123.0), 123.0)
        c.update(mono=100.0, frame=48000)            # at mono 100 s, playback frame 48000 is at the output
        self.assertTrue(c.locked)
        self.assertAlmostEqual(c.from_mono(100.0), 100.0)          # base chosen so the clock continues seamlessly
        self.assertAlmostEqual(c.from_mono(101.0), 101.0)
        self.assertAlmostEqual(c.of_frame(96000), 101.0)
        self.assertEqual(c.frame_at(101.5), 120000)
        self.assertAlmostEqual(c.to_mono(c.from_mono(105.25)), 105.25)
        # the stream runs 1 % slow: a later anchor shows fewer frames than wall time predicts
        c.update(mono=110.0, frame=48000 + int(9.9 * RATE))
        self.assertAlmostEqual(c.from_mono(110.0), 109.9, places=6)
        self.assertAlmostEqual(c.from_mono(111.0), 110.9, places=6)

    def test_now_never_goes_backwards(self):
        c = tc.AudioClock(RATE)
        c.update(time.monotonic(), 1_000_000)
        a = c.now()
        c.update(time.monotonic(), 1_000_000 - 4800)             # an anchor that would jump 0.1 s back
        self.assertGreaterEqual(c.now(), a)

    def test_a_stalled_stream_does_not_freeze_the_clock(self):
        """The capture stream stops for two seconds (its links gone while a preset restarts) and comes back with
        its frame count two seconds short: the clock used to stand still until wall time caught up - the looper's
        beats froze. Now it runs on from where it was."""
        c = tc.AudioClock(RATE)
        c.update(mono=100.0, frame=0)
        c.update(mono=101.0, frame=RATE)
        self.assertAlmostEqual(c.from_mono(101.0), 101.0)
        c.update(mono=103.0, frame=RATE + 4800)                  # two seconds later, only 0.1 s of frames arrived
        self.assertEqual(c.jumps, 1)
        self.assertAlmostEqual(c.from_mono(103.0), 103.0, places=6, msg="the clock runs on, no two-second freeze")
        self.assertAlmostEqual(c.from_mono(104.0), 104.0, places=6)
        self.assertAlmostEqual(c.to_mono(c.from_mono(104.5)), 104.5, places=6)
        # small drift is still followed, not re-based
        c.update(mono=105.0, frame=RATE + 4800 + int(1.99 * RATE))
        self.assertEqual(c.jumps, 1)
        self.assertAlmostEqual(c.from_mono(105.0), 104.99, places=6)


@unittest.skipUnless(np is not None, "numpy not installed")
class InProcess(unittest.TestCase):
    def test_flow_through_the_client_api(self):
        import tracks_engine as te
        events = []
        ev_lock = threading.Lock()

        def on_event(ev):
            with ev_lock:
                events.append(ev)

        with tempfile.TemporaryDirectory() as tmp:
            io = te.FakeIO(RATE, round_trip=5000, realtime=False)
            client = tc.TracksClient(RATE, on_event=on_event)
            self.assertTrue(client.start(in_process_io=io, realtime=False))
            self.assertTrue(client.ready)
            self.assertEqual(client.backend, "fake")
            client.calibrate()
            for _ in range(400):
                client.pump()
                if client.rt is not None:
                    break
            self.assertEqual((client.rt, client.rt_measured), (5000, True))
            L = 24000
            client.set_loop(L)
            # a first take: impulse at a capture frame a little ahead; the client is told the clock time of it
            c_hit = io.captured + 3000
            io.source = lambda c0, n: (np.pad(np.zeros((0, 2), np.float32), ((0, n), (0, 0))) if False else
                                       (lambda out: (out.__setitem__(c_hit - c0, 1.0) or out) if c0 <= c_hit < c0 + n else None)(np.zeros((n, 2), np.float32)))
            while io.captured < c_hit + 1000:
                client.pump()
            client.pump()
            self.assertTrue(client.record("t1", f"{tmp}/t1.wav", 0, L, at=client.clock.from_mono(c_hit / RATE)))
            for _ in range(800):
                client.pump()
                with ev_lock:
                    done = [e for e in events if e.get("ev") == "recorded"]
                if done:
                    break
            self.assertTrue(done, events[-2:])
            rec = done[0]
            self.assertEqual((rec["id"], rec["frames"], rec["offset"]), ("t1", L, 0))
            data, _ = tr.read_wav(rec["path"])
            self.assertEqual(float(data[0, 0]), 1.0)
            del data
            self.assertTrue(client.playing)
            self.assertIsNotNone(client.position())
            self.assertGreaterEqual(client.cycle, 0)
            self.assertTrue(client.stop())
            client.pump(3)
            self.assertFalse(client.playing)
            self.assertTrue(client.load("t1", rec["path"], gain_db=-6, pan=0.2))
            self.assertTrue(client.mix("t1", mute=True))
            self.assertTrue(client.unload("t1"))
            self.assertTrue(client.play(0))
            client.pump(3)
            self.assertTrue(client.playing)
            client.shutdown()
            self.assertFalse(client.alive)
            kinds = {e.get("ev") for e in events}
            self.assertTrue({"ready", "calibrated", "pos", "recording", "recorded", "playing"} <= kinds, kinds)

    def test_engine_available_reports_missing_tools(self):
        ok, why = tc.engine_available()
        self.assertIsInstance(ok, bool)
        if not ok:
            self.assertTrue(why)


if __name__ == "__main__":
    unittest.main()
