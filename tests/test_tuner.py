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

    def test_parse_jalv_lines(self):
        self.assertEqual(tuner.parse_line("freq_out = 329.631"), ("freq_out", 329.631))
        self.assertEqual(tuner.parse_line("cent = -12.5"), ("cent", -12.5))
        self.assertEqual(tuner.parse_line("strobe=1e-3"), ("strobe", 0.001))
        self.assertIsNone(tuner.parse_line("Plugin:       http://gareus.org/oss/lv2/tuna#one"))
        self.assertIsNone(tuner.parse_line(""))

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
