"""Chord naming and the master FX chain builder."""
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-fx-"))

import fxchain  # noqa: E402
import theory  # noqa: E402


class Chords(unittest.TestCase):
    def test_triads(self):
        self.assertEqual(theory.chord_name({60, 64, 67}), "C maj")
        self.assertEqual(theory.chord_name({57, 60, 64}), "A min")
        self.assertEqual(theory.chord_name({59, 62, 65}), "B dim")
        self.assertEqual(theory.chord_name({60, 64, 68}), "C aug")
        self.assertEqual(theory.chord_name({62, 67, 69}), "D sus4")

    def test_inversions_and_sevenths(self):
        self.assertEqual(theory.chord_name({64, 67, 72}), "C maj/E")
        self.assertEqual(theory.chord_name({55, 59, 62, 65}), "G 7")
        self.assertEqual(theory.chord_name({57, 60, 64, 67}), "A min7")
        self.assertEqual(theory.chord_name({60, 64, 67, 71}), "C maj7")
        self.assertEqual(theory.chord_name({60, 64, 67, 69}), "C 6")          # bass root wins over A min7
        self.assertEqual(theory.chord_name({60, 67}), "C 5")

    def test_single_and_unknown(self):
        self.assertEqual(theory.chord_name({60}), "C4")
        self.assertEqual(theory.chord_name({60, 72}), "C octave")
        self.assertEqual(theory.chord_name(set()), "")
        self.assertTrue(theory.chord_name({60, 61, 62}).startswith("C ?"))
        self.assertEqual(theory.note_list({64, 60, 67}), "C4 E4 G4")


URIS = [
    "http://calf.sourceforge.net/plugins/VintageDelay",
    "http://calf.sourceforge.net/plugins/Reverb",
    "urn:dragonfly:hall", "urn:dragonfly:room", "urn:dragonfly:plate", "urn:dragonfly:early",
    "http://guitarix.sourceforge.net/plugins/gx_zita_rev1_stereo#_zita_rev1_stereo",
]


class MasterChain(unittest.TestCase):
    def build(self, master, uris=URIS):
        out = Path(tempfile.mkdtemp(prefix="soundjam-master-"))
        path, note = fxchain.build_master_chain({"master": master}, out_dir=out, uris=uris)
        return path, note

    def params_of(self, path):
        root = ET.parse(path).getroot()
        plugins = []
        for pl in root.findall("Plugin"):
            uri = pl.findtext("Info/URI")
            params = {p.findtext("Symbol"): float(p.findtext("Value")) for p in pl.findall("Data/Parameter")}
            plugins.append((uri, params))
        return plugins

    def test_tape_echo_plus_hall(self):
        path, note = self.build({"echo": "tape", "echo_time_ms": 380, "echo_feedback": 40, "echo_mix": 30,
                                 "reverb": "hall", "reverb_decay": 2.5, "reverb_size": 50, "reverb_mix": 25})
        self.assertIsNotNone(path, note)
        plugins = self.params_of(path)
        self.assertEqual([u for u, _ in plugins], ["http://calf.sourceforge.net/plugins/VintageDelay", "urn:dragonfly:hall"])
        delay = plugins[0][1]
        self.assertEqual(delay["medium"], 2)                         # tape medium
        self.assertAlmostEqual(delay["feedback"], 0.4)
        # delay = time_l * (60/bpm) * (4/16) s  ->  must come out as ~380 ms
        secs = delay["time_l"] * (60.0 / delay["bpm"]) * (4.0 / delay["subdiv"])
        self.assertAlmostEqual(secs, 0.380, places=2)
        self.assertTrue(30 <= delay["bpm"] <= 300)
        hall = plugins[1][1]
        self.assertEqual(hall["decay"], 2.5)
        self.assertEqual(hall["late_level"], 25)
        self.assertEqual(hall["dry_level"], 100)

    def test_mute_keeps_the_plugin_but_inactive(self):
        base = {"echo": "tape", "echo_time_ms": 300, "echo_feedback": 40, "echo_mix": 30, "reverb": "hall",
                "reverb_decay": 2.0, "reverb_size": 50, "reverb_mix": 20, "echo_mute": True}
        path, _ = self.build(base)
        text = path.read_text()
        self.assertNotIn("<Active>No</Active>", text)          # inactive = silence in a Carla rack, not a bypass
        self.assertIn("<DryWet>0.0</DryWet>", text)
        self.assertIn("<DryWet>1.0</DryWet>", text)
        chain, notes = fxchain.stages(fxchain.master_settings({"master": base}), URIS)
        self.assertEqual([c[3] for c in chain], [False, True])
        self.assertIn("(muted)", fxchain.describe_master({"master": base}))

    def test_lv2info_parse_and_osc(self):
        text = """
Port 0:
	Type:        http://lv2plug.in/ns/lv2core#AudioPort
	             http://lv2plug.in/ns/lv2core#InputPort
	Symbol:      in_l
Port 1:
	Type:        http://lv2plug.in/ns/lv2core#ControlPort
	             http://lv2plug.in/ns/lv2core#InputPort
	Symbol:      bypass
Port 2:
	Type:        http://lv2plug.in/ns/lv2core#ControlPort
	             http://lv2plug.in/ns/lv2core#OutputPort
	Symbol:      meter
Port 3:
	Type:        http://lv2plug.in/ns/lv2core#ControlPort
	             http://lv2plug.in/ns/lv2core#InputPort
	Symbol:      feedback
"""
        idx = fxchain.parse_lv2info(text)
        self.assertEqual(idx, {"bypass": 0, "meter": 1, "feedback": 2})
        msg = fxchain.osc_message("/Carla/0/set_parameter_value", [2, 0.5])
        self.assertEqual(msg[:28], b"/Carla/0/set_parameter_value")
        self.assertIn(b",if\x00", msg)
        self.assertEqual(len(msg) % 4, 0)
        self.assertEqual(msg[-8:], b"\x00\x00\x00\x02" + b"\x3f\x00\x00\x00")

    def test_echo_wash_above_100_percent(self):
        """100 % = unity loop (repeats forever); 101-120 % keeps the loop at unity and raises the echo level."""
        base = {"echo": "digital", "echo_time_ms": 300, "echo_mix": 30, "reverb": "off"}
        forever = self.params_of(self.build({**base, "echo_feedback": 100})[0])[0][1]
        wash = self.params_of(self.build({**base, "echo_feedback": 120})[0])[0][1]
        self.assertAlmostEqual(forever["feedback"], 1.0)
        self.assertAlmostEqual(wash["feedback"], 1.0)
        self.assertGreater(wash["amount"], forever["amount"])
        self.assertLessEqual(wash["amount"], 4.0)

    def test_long_echo_times_stay_in_bpm_range(self):
        for ms in (60, 120, 500, 900, 1400):
            path, _ = self.build({"echo": "digital", "echo_time_ms": ms, "reverb": "off"})
            delay = self.params_of(path)[0][1]
            secs = delay["time_l"] * (60.0 / delay["bpm"]) * (4.0 / delay["subdiv"])
            self.assertAlmostEqual(secs, ms / 1000.0, places=2, msg=f"{ms} ms")
            self.assertTrue(30 <= delay["bpm"] <= 300, f"{ms} ms -> bpm {delay['bpm']}")

    def test_reverb_only_variants(self):
        for kind, uri in (("room", "urn:dragonfly:room"), ("spring", "urn:dragonfly:room"), ("plate", "urn:dragonfly:plate"),
                          ("ambience", "urn:dragonfly:early"), ("cathedral", "urn:dragonfly:hall")):
            path, note = self.build({"echo": "off", "reverb": kind})
            self.assertIsNotNone(path, f"{kind}: {note}")
            plugins = self.params_of(path)
            self.assertEqual(len(plugins), 1)
            self.assertEqual(plugins[0][0], uri, kind)
        cat = self.params_of(self.build({"reverb": "cathedral", "reverb_decay": 1.0})[0])[0][1]
        self.assertGreaterEqual(cat["decay"], 4.0)

    def test_fallback_to_calf_reverb_and_pingpong(self):
        path, _ = self.build({"echo": "pingpong", "reverb": "hall"},
                             uris=["http://calf.sourceforge.net/plugins/VintageDelay", "http://calf.sourceforge.net/plugins/Reverb"])
        plugins = self.params_of(path)
        self.assertEqual(plugins[0][1]["mix_mode"], 1)
        self.assertEqual(plugins[1][0], "http://calf.sourceforge.net/plugins/Reverb")
        self.assertIn("decay_time", plugins[1][1])

    def test_off_and_missing_plugins(self):
        path, note = self.build({"echo": "off", "reverb": "off"})
        self.assertIsNone(path)
        self.assertEqual(note, "off")
        path, note = self.build({"echo": "tape", "reverb": "hall"}, uris=[])
        self.assertIsNone(path)
        self.assertIn("no plugin", note)
        self.assertEqual(fxchain.describe_master({"master": {"echo": "tape", "reverb": "hall"}}), "Tape + Hall")
        self.assertEqual(fxchain.describe_master({}), "off")


if __name__ == "__main__":
    unittest.main()
