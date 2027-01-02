"""Unit tests for the MIDI remapping logic (pure Python, no hardware)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import midi_router as mr  # noqa: E402


class FakeOut:
    def __init__(self):
        self.sent = []

    def send_message(self, msg):
        self.sent.append(list(msg))


def make_router(midi_map):
    r = mr.MidiRouter({"midi_input_pattern": "titan"})
    r._midi_out = FakeOut()
    r.set_map(midi_map)
    return r, r._midi_out


class VelocityTable(unittest.TestCase):
    def test_linear_identity(self):
        t = mr.build_velocity_table({"curve": "linear"})
        self.assertEqual(t[0], 0)
        self.assertEqual(t[1], 1)
        self.assertEqual(t[64], 64)
        self.assertEqual(t[127], 127)

    def test_soft_boosts_quiet_hits(self):
        t = mr.build_velocity_table({"curve": "soft"})
        self.assertGreater(t[40], 40)
        self.assertEqual(t[127], 127)

    def test_hard_lowers_quiet_hits(self):
        t = mr.build_velocity_table({"curve": "hard"})
        self.assertLess(t[40], 40)

    def test_fixed_and_clamp(self):
        t = mr.build_velocity_table({"curve": "fixed", "fixed": 110})
        self.assertEqual(t[5], 110)
        t2 = mr.build_velocity_table({"gain": 2.0, "max": 120, "min": 10})
        self.assertEqual(t2[127], 120)
        self.assertEqual(t2[1], 10)


class Routing(unittest.TestCase):
    def test_drums_from_a_keyboard(self):
        """A drum kit from a keyboard gets the simple per-octave layout; drum controllers and the GM setting do not."""
        r, out = make_router(None)
        r.set_map(None, "drums")
        r._route([0x90, 60, 100], "Keystation 49:Keystation 49 MIDI 1 28:0")   # middle C -> kick
        self.assertEqual(out.sent[-1][:2], [0x90, 36])
        r._route([0x80, 60, 0], "Keystation 49:Keystation 49 MIDI 1 28:0")     # its note-off follows the remap
        self.assertEqual(out.sent[-1][:2], [0x80, 36])
        r._route([0x90, 74, 100], "Keystation 49:Keystation 49 MIDI 1 28:0")   # D two octaves up -> snare
        self.assertEqual(out.sent[-1][:2], [0x90, 38])
        r._route([0x90, 66, 100], "Keystation 49:Keystation 49 MIDI 1 28:0")   # F# -> crash
        self.assertEqual(out.sent[-1][:2], [0x90, 49])
        r._route([0x99, 60, 100], "Titan 50:Titan 50 MIDI 1 24:0")             # the Titan is never remapped
        self.assertEqual(out.sent[-1][:2], [0x99, 60])
        r.set_map(None, "keys")                                                # a piano: notes as played
        r._route([0x90, 60, 100], "Keystation 49:Keystation 49 MIDI 1 28:0")
        self.assertEqual(out.sent[-1][:2], [0x90, 60])
        r.set_map(None, "drums")
        r._settings["keyboard_drums"] = "gm"
        r._route([0x90, 60, 100], "Keystation 49:Keystation 49 MIDI 1 28:0")
        self.assertEqual(out.sent[-1][:2], [0x90, 60])

    def test_identity_passthrough(self):
        r, out = make_router(None)
        r._route([0x99, 38, 100])
        r._route([0x89, 38, 0])          # explicit note-off keeps its release velocity
        r._route([0x99, 38, 0])          # running-status style note-off (vel 0) -> 0x80 vel 64
        self.assertEqual(out.sent, [[0x99, 38, 100], [0x89, 38, 0], [0x89, 38, 64]])

    def test_note_remap_and_channel_force(self):
        r, out = make_router({"notes": {"38": 40}, "force_channel": 10})
        r._route([0x90, 38, 90])          # channel 1 in
        r._route([0x80, 38, 0])
        self.assertEqual(out.sent[0], [0x99, 40, 90])   # channel 10 out
        self.assertEqual(out.sent[1], [0x89, 40, 0])

    def test_note_off_follows_remapped_note_on(self):
        # hi-hat in "notes" mode: the on/off pair must agree even if the pedal moved
        r, out = make_router({"hihat": {"pad_notes": [46], "cc": 4, "mode": "notes",
                                        "closed_note": 42, "open_note": 46, "closed_threshold": 100}})
        r._route([0xB9, 4, 120])           # pedal closed
        r._route([0x99, 46, 100])          # pad hit -> closed hat
        r._route([0xB9, 4, 0])             # pedal opens before note off
        r._route([0x89, 46, 0])
        notes = [m for m in out.sent if m[0] & 0xF0 in (0x90, 0x80)]
        self.assertEqual(notes, [[0x99, 42, 100], [0x89, 42, 0]])
        # in "notes" mode the CC is not forwarded
        self.assertFalse(any(m[0] & 0xF0 == 0xB0 for m in out.sent))

    def test_hihat_half_open(self):
        r, out = make_router({"hihat": {"pad_notes": [46], "cc": 4, "mode": "both",
                                        "closed_note": 42, "half_note": 23, "open_note": 46,
                                        "closed_threshold": 100, "half_threshold": 60, "out_cc": 1}})
        r._route([0xB9, 4, 70])
        r._route([0x99, 46, 100])
        self.assertIn([0xB9, 1, 70], out.sent)        # CC translated to CC1
        self.assertIn([0x99, 23, 100], out.sent)      # half-open note chosen

    def test_hihat_invert(self):
        r, out = make_router({"hihat": {"pad_notes": [46], "cc": 4, "mode": "cc", "invert": True}})
        r._route([0xB9, 4, 27])
        self.assertEqual(out.sent[-1], [0xB9, 4, 100])

    def test_pedal_note_from_cc(self):
        r, out = make_router({"hihat": {"pad_notes": [46], "cc": 4, "mode": "cc",
                                        "pedal_note_from_cc": True, "pedal_note": 44}})
        r._route([0xB9, 4, 10])
        r._route([0xB9, 4, 120])
        ons = [m for m in out.sent if m[0] & 0xF0 == 0x90]
        self.assertEqual(len(ons), 1)
        self.assertEqual(ons[0][1], 44)

    def test_choke_noteoff(self):
        r, out = make_router({"choke": {"mode": "noteoff", "threshold": 64}})
        r._route([0x99, 49, 120])
        r._route([0xA9, 49, 127])
        self.assertEqual(out.sent[-1], [0x89, 49, 64])
        r._route([0xA9, 49, 10])           # below threshold: nothing more
        self.assertEqual(len(out.sent), 2)

    def test_choke_to_note(self):
        r, out = make_router({"choke": {"mode": "note", "to_note": {"49": 57}}})
        r._route([0xA9, 49, 127])
        self.assertEqual(out.sent, [[0x99, 57, 100], [0x89, 57, 64]])

    def test_choke_drop_and_passthrough(self):
        r, out = make_router({"choke": {"mode": "drop"}})
        r._route([0xA9, 49, 127])
        self.assertEqual(out.sent, [])
        r2, out2 = make_router({"choke": {"mode": "passthrough"}, "notes": {"49": 52}})
        r2._route([0xA9, 49, 127])
        self.assertEqual(out2.sent, [[0xA9, 52, 127]])

    def test_drop_program_change(self):
        r, out = make_router({"drop": ["program"]})
        r._route([0xC9, 5])
        self.assertEqual(out.sent, [])
        r._route([0xE9, 0, 64])
        self.assertEqual(out.sent, [[0xE9, 0, 64]])

    def test_monitor_records_events(self):
        r, out = make_router({"notes": {"38": 40}})
        r._route([0x99, 38, 77])
        r._route([0xB9, 4, 33])
        evs = r.recent()
        self.assertEqual(evs[0].kind, "cc")
        self.assertEqual(evs[1].kind, "on")
        self.assertIn("38", evs[1].describe())
        self.assertIn("40", evs[1].describe())
        self.assertEqual(r.last_note_on(), (38, 77))

    def test_listener_called(self):
        r, out = make_router(None)
        hits = []
        r.add_note_listener(lambda n, v, o: hits.append((n, v, o)))
        r._route([0x99, 36, 99])
        self.assertEqual(hits, [(36, 99, 36)])

    def test_system_realtime_passthrough(self):
        r, out = make_router({"force_channel": 10})
        r._route([0xF8])
        self.assertEqual(out.sent, [[0xF8]])

    def test_transpose_and_program_change(self):
        r, out = make_router({"transpose": -12, "force_channel": 1, "program": 18, "bank": 0})
        r._route([0x90, 60, 100])
        self.assertEqual(out.sent, [[0x90, 48, 100]])
        out.sent.clear()
        r.send_preset_change()
        self.assertEqual(out.sent, [[0xB0, 0, 0], [0xB0, 32, 0], [0xC0, 18]])
        self.assertEqual(mr.pitch_name(60), "C4")
        self.assertEqual(mr.pitch_name(61), "C#4")

    def test_event_listener_sees_on_off_cc_pb(self):
        r, out = make_router(None)
        seen = []
        r.add_event_listener(lambda k, a, b: seen.append((k, a, b)))
        r._route([0x90, 60, 90])
        r._route([0x80, 60, 0])
        r._route([0xB0, 64, 127])
        r._route([0xE0, 0, 96])
        self.assertEqual(seen, [("on", 60, 90), ("off", 60, 0), ("cc", 64, 127), ("pb", 96 * 128, 0)])

    def test_all_notes_off(self):
        r, out = make_router(None)
        r.all_notes_off()
        self.assertEqual(len(out.sent), 32)
        self.assertIn([0xB9, 123, 0], out.sent)

    def test_bad_mapping_ignored(self):
        t = mr.RouteTable({"notes": {"x": 1, "38": "abc", "40": 41}})
        self.assertEqual(t.note_out[40], 41)
        self.assertEqual(t.note_out[38], 38)


if __name__ == "__main__":
    unittest.main()
