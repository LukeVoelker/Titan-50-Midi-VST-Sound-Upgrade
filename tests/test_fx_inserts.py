"""tracks.py insert effects: chorus / flanger / phaser / EQ / compressor as a chain, block by block without seams."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")

import numpy as np  # noqa: E402

import tracks as tr  # noqa: E402

RATE = 48000


def tone(frames: int, hz: float = 220.0, amp: float = 0.5, phase: int = 0):
    t = (np.arange(frames) + phase) / RATE
    x = (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)
    return np.stack([x, x * 0.8], axis=1)


class CleanAndDescribe(unittest.TestCase):
    def test_clean_fx(self):
        items = tr.clean_fx([{"type": "chorus", "rate": 99, "depth": -5}, {"type": "nope"}, {"type": "comp", "kind": "wild", "on": False},
                             {"type": "eq", "low": 40}, "junk"])
        self.assertEqual([i["type"] for i in items], ["chorus", "comp", "eq"])
        self.assertEqual(items[0]["rate"], 5.0)
        self.assertEqual(items[0]["depth"], 0.0)
        self.assertEqual(items[0]["mix"], 40.0)
        self.assertEqual(items[1]["kind"], "medium")
        self.assertFalse(items[1]["on"])
        self.assertEqual(items[2]["low"], 12.0)
        self.assertEqual(tr.describe_fx(items), "Chorus · Compressor (off) · EQ")
        self.assertEqual(len(tr.clean_fx([{"type": "eq"}] * 20)), tr.MAX_FX)

    def test_track_round_trip_and_defaults(self):
        t = tr.Track.from_dict({"id": "a", "name": "A", "file": "a.wav", "fx": [{"type": "phaser", "rate": 1.0}]})
        self.assertEqual(t.fx[0]["type"], "phaser")
        d = t.to_dict()
        self.assertEqual(tr.Track.from_dict(d).fx, t.fx)
        s1, s2 = tr.default_master(), tr.default_master()
        s1["fx"].append({"type": "eq"})
        self.assertEqual(s2["fx"], [], "every song gets its own chain list")
        b = tr.default_buses()
        b["a"]["fx"].append({"type": "eq"})
        self.assertEqual(b["b"]["fx"], [])


class Seams(unittest.TestCase):
    """Processing a signal in one go and in two halves must give the same samples: the units keep their state."""

    def check_seamless(self, make):
        x = tone(4096)
        whole = make().process(x.copy())
        u = make()
        halves = np.concatenate([u.process(x[:2048].copy()), u.process(x[2048:].copy())])
        self.assertEqual(whole.shape, (4096, 2))
        np.testing.assert_allclose(whole, halves, atol=2e-4)
        return whole

    def test_chorus_flanger_phaser_eq_comp(self):
        chorus = self.check_seamless(lambda: tr.ModDelay(RATE, "chorus", {"rate": 1.0, "depth": 60, "mix": 50}))
        flanger = self.check_seamless(lambda: tr.ModDelay(RATE, "flanger", {"rate": 0.5, "depth": 70, "feedback": 50, "mix": 50}))
        phaser = self.check_seamless(lambda: tr.Phaser(RATE, {"rate": 0.7, "depth": 80, "mix": 50}))
        self.check_seamless(lambda: tr.EqInsert(RATE, {"low": 6, "mid": -3, "high": 2}))
        self.check_seamless(lambda: tr.Compressor("medium", RATE))
        x = tone(4096)
        for y in (chorus, flanger, phaser):
            self.assertFalse(np.allclose(y, x, atol=1e-3), "the effect did something")
            self.assertTrue(np.all(np.isfinite(y)))
            self.assertLess(float(np.abs(y).max()), 1.5, "no runaway feedback")

    def test_mix_zero_is_dry_and_flat_eq_is_identity(self):
        x = tone(2048)
        for unit in (tr.ModDelay(RATE, "chorus", {"mix": 0}), tr.ModDelay(RATE, "flanger", {"mix": 0, "feedback": 80}),
                     tr.Phaser(RATE, {"mix": 0}), tr.EqInsert(RATE, {"low": 0, "mid": 0, "high": 0})):
            np.testing.assert_allclose(unit.process(x.copy()), x, atol=1e-6)


class Chain(unittest.TestCase):
    def test_chain_order_update_and_bypass(self):
        chain = tr.FxChain([{"type": "eq", "low": 6}, {"type": "chorus"}, {"type": "comp", "kind": "hard", "on": False}], RATE)
        self.assertTrue(chain.active)
        self.assertEqual([type(u).__name__ for u in chain.units], ["EqInsert", "ModDelay", "Compressor"])
        x = tone(2048)
        y = chain.process(x.copy())
        self.assertEqual(y.shape, x.shape)
        units = list(chain.units)
        chain.update([{"type": "eq", "low": 3}, {"type": "chorus", "rate": 2.0}, {"type": "comp", "kind": "hard", "on": False}])
        self.assertIs(chain.units[1], units[1], "a parameter change keeps the unit (its sweep goes on)")
        self.assertIs(chain.units[2], units[2])
        chain.update([{"type": "eq", "low": 3}, {"type": "chorus"}, {"type": "comp", "kind": "gentle"}])
        self.assertIsNot(chain.units[2], units[2], "a new compressor type is a new unit")
        chain.update([{"type": "phaser"}])
        self.assertEqual([type(u).__name__ for u in chain.units], ["Phaser"])
        chain.update([{"type": "phaser", "on": False}])
        self.assertFalse(chain.active)
        np.testing.assert_allclose(chain.process(x.copy()), x)

    def test_mixer_runs_chains_everywhere(self):
        mx = tr.Mixer(RATE)
        t = tr.Track.from_dict({"id": "t1", "name": "T", "file": "t.wav", "bus": "a", "fx": [{"type": "flanger"}]})
        mx.set_track("t1", t)
        mx.set_buses({"a": {"name": "Bus A", "fx": [{"type": "eq", "high": 4}]}})
        mx.set_master({"fx": [{"type": "phaser"}]})
        self.assertTrue(mx.active)
        x = tone(1024)
        y = mx.process({"t1": x}, 1024)
        self.assertEqual(y.shape, (1024, 2))
        self.assertTrue(np.all(np.isfinite(y)))
        self.assertFalse(np.allclose(y, x, atol=1e-3))
        self.assertIn("chain: Phaser", tr.describe_master(mx.master))
        stem = mx.stem("t1", x)
        self.assertEqual(stem.shape, (1024, 2))


if __name__ == "__main__":
    unittest.main()
