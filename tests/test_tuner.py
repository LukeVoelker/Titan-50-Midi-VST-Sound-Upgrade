"""app/tuner.py: pitch math, jalv line parsing, demo readings."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")

import tuner  # noqa: E402


class Pitch(unittest.TestCase):
    def test_freq_to_note(self):
        self.assertEqual(tuner.freq_to_note(440.0), (69, 0.0))
        note, cents = tuner.freq_to_note(82.41)
        self.assertEqual(tuner.note_label(note), "E2")
        self.assertLess(abs(cents), 1.0)
        note, cents = tuner.freq_to_note(110.0 * 2 ** (20 / 1200))     # A2 + 20 cents
        self.assertEqual(tuner.note_label(note), "A2")
        self.assertAlmostEqual(cents, 20.0, places=3)
        note, cents = tuner.freq_to_note(110.0 * 2 ** (-40 / 1200))
        self.assertEqual((tuner.note_label(note), round(cents)), ("A2", -40))
        self.assertEqual(tuner.freq_to_note(0), (0, 0.0))

    def test_nearest_string(self):
        self.assertEqual(tuner.nearest_string(84.0), "E")
        self.assertEqual(tuner.nearest_string(200.0), "G")
        self.assertEqual(tuner.nearest_string(330.0), "e")
        self.assertEqual(tuner.nearest_string(0), "")

    def test_detect_pitch_on_strings(self):
        import numpy as np
        rate = 48000
        t = np.arange(4096) / rate
        for name, f0 in tuner.GUITAR_STRINGS:
            # a plucked-string-like tone: fundamental plus weaker harmonics, a little noise
            x = (np.sin(2 * np.pi * f0 * t) + 0.5 * np.sin(2 * np.pi * 2 * f0 * t) + 0.3 * np.sin(2 * np.pi * 3 * f0 * t)
                 + 0.01 * np.random.default_rng(1).standard_normal(t.size)) * 0.1
            got = tuner.detect_pitch(x, rate)
            self.assertLess(abs(1200 * np.log2(got / f0)), 3.0, f"{name}: {got:.2f} Hz for {f0}")
        self.assertEqual(tuner.detect_pitch(np.zeros(4096), rate), 0.0, "silence")
        self.assertEqual(tuner.detect_pitch(0.0005 * np.random.default_rng(2).standard_normal(4096), rate), 0.0, "noise floor")
        loud_second = 0.1 * (0.4 * np.sin(2 * np.pi * 110 * t) + np.sin(2 * np.pi * 220 * t))
        got = tuner.detect_pitch(loud_second, rate)
        self.assertLess(abs(1200 * np.log2(got / 110.0)), 5.0, "a louder second harmonic still reads as the fundamental")

    def test_reading(self):
        r = tuner.Reading(246.94, 1.0)
        self.assertTrue(r.valid)
        self.assertEqual(r.label(), "B3")
        self.assertFalse(tuner.Reading().valid)
        self.assertEqual(tuner.Reading().label(), "--")


class Demo(unittest.TestCase):
    def test_demo_tuner_runs_without_jalv(self):
        t = tuner.Tuner({})
        self.assertTrue(t.available)
        self.assertTrue(t.start())
        self.assertTrue(t.running)
        r = t.reading()
        self.assertTrue(r.valid)
        self.assertIn(tuner.nearest_string(r.freq), "EADGBe")
        t.stop()
        self.assertFalse(t.running)


if __name__ == "__main__":
    unittest.main()
