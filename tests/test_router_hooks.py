"""midi_router hooks used by the looper and the favourites: intercept, output listener, send_raw, program_hook."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import midi_router as mr  # noqa: E402


class Hooks(unittest.TestCase):
    def setUp(self):
        self.r = mr.MidiRouter({"midi_input_pattern": "."})
        self.out = []
        self.r.add_output_listener(lambda msg, t: self.out.append((list(msg), t)))

    def test_output_listener_sees_routed_messages_with_a_time(self):
        self.r._route([0x99, 38, 100])
        self.r._route([0x89, 38, 0])
        self.r._route([0xB0, 64, 127])
        self.assertEqual([m for m, _ in self.out], [[0x99, 38, 100], [0x89, 38, 0], [0xB0, 64, 127]])
        self.assertTrue(all(isinstance(t, float) and t > 0 for _, t in self.out))

    def test_send_raw_bypasses_listeners(self):
        self.r.send_raw([0x99, 36, 90])
        self.assertEqual(self.out, [])

    def test_intercept_can_swallow(self):
        seen = []

        def hook(msg, t):
            seen.append(list(msg))
            return msg[1] == 49          # the control pad

        self.r.intercept = hook
        self.r._route([0x99, 49, 100])
        self.r._route([0x99, 36, 100])
        self.assertEqual(seen, [[0x99, 49, 100], [0x99, 36, 100]])
        self.assertEqual([m for m, _ in self.out], [[0x99, 36, 100]], "the swallowed hit never reaches the engine")

    def test_program_hook_consumes_or_forwards(self):
        got = []
        self.r.program_hook = lambda program, ch: got.append((program, ch)) or program < 2
        self.r._route([0xC0, 1])          # handled (favourite 2)
        self.r._route([0xC0, 7])          # not a favourite: forwarded to the engine
        self.assertEqual(got, [(1, 0), (7, 0)])
        self.assertEqual([m for m, _ in self.out], [[0xC0, 7]])
        self.assertEqual([e.kind for e in self.r.recent(2)], ["pc", "pc"])

    def test_hooks_that_raise_do_not_break_routing(self):
        self.r.intercept = lambda msg, t: 1 / 0
        self.r.program_hook = lambda p, c: 1 / 0
        self.r._route([0x99, 38, 100])
        self.r._route([0xC0, 3])
        self.assertEqual([m for m, _ in self.out], [[0x99, 38, 100], [0xC0, 3]])


if __name__ == "__main__":
    unittest.main()
