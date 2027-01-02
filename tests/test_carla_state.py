"""Generated Carla *.carxs state files (Omni-84 mode selection and friends)."""
import base64
import os
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-test-"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import carla_state as cs  # noqa: E402
import config  # noqa: E402
import engine_manager as em  # noqa: E402


class JuceState(unittest.TestCase):
    def test_apvts_xml(self):
        xml = cs.juce_apvts_xml({"mode": 2, "masterOutput": -3.5, "seqSyncDaw": False, "x&y": "a\"b"})
        root = ET.fromstring(xml)
        self.assertEqual(root.tag, "PARAMS")
        vals = {p.get("id"): p.get("value") for p in root}
        self.assertEqual(vals, {"mode": "2.0", "masterOutput": "-3.5", "seqSyncDaw": "0.0", "x&y": 'a"b'})

    def test_binary_header_roundtrip(self):
        xml = cs.juce_apvts_xml({"mode": 6})
        blob = cs.juce_binary_from_xml(xml)
        magic, length = struct.unpack("<II", blob[:8])
        self.assertEqual(magic, 0x21324356)                 # AudioProcessor::copyXmlToBinary
        self.assertEqual(length, len(xml.encode()))
        self.assertEqual(blob[-1:], b"\0")
        self.assertEqual(cs.juce_xml_from_binary(blob), xml)
        self.assertIsNone(cs.juce_xml_from_binary(b"short"))
        self.assertIsNone(cs.juce_xml_from_binary(b"\0" * 12))

    def test_chunk_sources(self):
        self.assertEqual(cs.juce_xml_from_binary(cs.chunk_bytes({"juce_params": {"mode": 1}})),
                         '<PARAMS><PARAM id="mode" value="1.0"/></PARAMS>')
        self.assertEqual(cs.juce_xml_from_binary(cs.chunk_bytes({"chunk_xml": "<S a='1'/>"})), "<S a='1'/>")
        raw = base64.b64encode(b"opaque").decode()
        self.assertEqual(cs.chunk_bytes({"chunk_b64": raw[:4] + "\n " + raw[4:]}), b"opaque")
        self.assertIsNone(cs.chunk_bytes({}))


class CarxsDocument(unittest.TestCase):
    def test_document_shape(self):
        chunk = cs.juce_binary_from_xml("<PARAMS/>")
        text = cs.carxs_text("vst3", "/home/u/.vst3/Omni-84.vst3", "Omni-84", chunk=chunk,
                             params={"0": {"name": "Mode", "value": 2}, "3": 0.5}, marker="SoundJam-generated abc")
        self.assertTrue(text.startswith("<?xml version='1.0' encoding='UTF-8'?>\n<!DOCTYPE CARLA-PRESET>"))
        self.assertIn("<!-- SoundJam-generated abc -->", text)
        body = text.split("\n", 2)[2].replace("<!-- SoundJam-generated abc -->\n", "")
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "CARLA-PRESET")
        self.assertEqual(root.get("VERSION"), "2.0")
        self.assertEqual(root.find("Info/Type").text, "VST3")
        self.assertEqual(root.find("Info/Binary").text, "/home/u/.vst3/Omni-84.vst3")
        self.assertEqual(root.find("Info/Name").text, "Omni-84")
        self.assertEqual(root.find("Data/Active").text, "Yes")
        self.assertEqual(root.find("Data/Options").text, "0x3f8")   # chunks + MIDI CC/pitchbend kept on
        params = root.findall("Data/Parameter")
        self.assertEqual([(p.find("Index").text, p.find("Value").text) for p in params], [("0", "2.0"), ("3", "0.5")])
        self.assertEqual(params[0].find("Name").text, "Mode")
        b64 = "".join(root.find("Data/Chunk").text.split())
        self.assertEqual(base64.b64decode(b64), chunk)

    def test_lv2_uri_and_long_chunk_wrapping(self):
        text = cs.carxs_text("lv2", "http://x.org/plug#a", "Plug", chunk=b"\xff" * 400)
        self.assertIn("<URI>http://x.org/plug#a</URI>", text)
        self.assertIn("<Type>LV2</Type>", text)
        lines = [ln.strip() for ln in text.split("<Chunk>")[1].split("</Chunk>")[0].strip().splitlines()]
        self.assertTrue(all(len(ln) <= 120 for ln in lines) and len(lines) > 1)
        self.assertEqual(base64.b64decode("".join(lines)), b"\xff" * 400)


class EnsureFiles(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="carxs-"))
        self.kit = {"id": "omni-84-chords", "name": "Omni-84 Chords", "engine": "carla",
                    "carla_state": {"name": "Omni-84", "juce_params": {"mode": 2}}}

    def test_written_once_for_both_names(self):
        written = cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p/Omni-84.vst3", "vst3")
        self.assertEqual(sorted(p.name for p in written), ["Omni-84.carxs", "SoundJam_Sampler.carxs"])
        self.assertEqual(cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p/Omni-84.vst3", "vst3"), [])
        self.assertTrue(cs.is_generated(self.dir / "Omni-84.carxs"))

    def test_user_saved_state_wins(self):
        (self.dir / "SoundJam_Sampler.carxs").write_text("<CARLA-PRESET>from the plugin</CARLA-PRESET>")
        self.assertEqual(cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p", "vst3"), [])
        self.assertFalse((self.dir / "Omni-84.carxs").exists())

    def test_regenerated_when_description_changes(self):
        cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p", "vst3")
        self.kit["carla_state"]["juce_params"]["mode"] = 5
        written = cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p", "vst3")
        self.assertEqual(len(written), 2)
        text = (self.dir / "SoundJam_Sampler.carxs").read_text()
        b64 = "".join(text.split("<Chunk>")[1].split("</Chunk>")[0].split())
        self.assertIn('value="5.0"', cs.juce_xml_from_binary(base64.b64decode(b64)))

    def test_empty_spec_writes_nothing(self):
        self.assertEqual(cs.ensure_state_files({"id": "x", "name": "x", "carla_state": {"name": "x"}}, self.dir, "C", "/p", "vst3"), [])
        self.assertEqual(cs.ensure_state_files({"id": "x", "name": "x"}, self.dir, "C", "/p", "vst3"), [])
        self.assertEqual(cs.reset_state_files({"id": "x"}, self.dir, "C"), 0)

    def test_reset(self):
        cs.ensure_state_files(self.kit, self.dir, "SoundJam_Sampler", "/p", "vst3")
        self.assertEqual(cs.reset_state_files(self.kit, self.dir, "SoundJam_Sampler"), 2)
        self.assertEqual(list(self.dir.glob("*.carxs")), [])


class ThroughBuildCommand(unittest.TestCase):
    def test_sample_presets_generate_state_on_build(self):
        kits = config.load_kits()
        chords = next(k for k in kits if k["name"] == "Omni-84 Chords")
        argv, env, cwd = em.build_command(chords, dict(config.DEFAULT_SETTINGS))
        self.assertEqual(argv[:3], ["carla-single", "native", "vst3"])
        self.assertTrue(argv[3].endswith("Omni-84.vst3"))
        self.assertEqual(env["CARLA_CLIENT_NAME"], "SoundJam_Sampler")
        state = Path(cwd) / "SoundJam_Sampler.carxs"
        self.assertTrue(state.exists())
        text = state.read_text(encoding="utf-8")
        b64 = "".join(text.split("<Chunk>")[1].split("</Chunk>")[0].split())
        self.assertEqual(cs.juce_xml_from_binary(base64.b64decode(b64)), '<PARAMS><PARAM id="mode" value="2.0"/></PARAMS>')
        modes = {k["name"]: k["carla_state"]["juce_params"]["mode"] for k in kits if k.get("carla_state")}
        self.assertEqual(modes, {"Omni-84 Chords": 2, "Omni-84 Chords (Looped)": 1, "Omni-84 SonicStrings": 6,
                                 "Omni-84 AutoStrum": 5, "Omni-84 Keyboard": 4, "Omni-84 Bass": 0,
                                 "Omni-84 Rhythm Box": 3})


class Tone3000Spec(unittest.TestCase):
    def test_rig_spec_becomes_lv2_state_entries(self):
        import base64
        import json
        import tempfile
        import tone3000 as t3k
        import carla_state
        tmp = Path(tempfile.mkdtemp(prefix="soundjam-cs-"))
        nam = tmp / "Amp.nam"
        nam.write_text(json.dumps({"version": "0.7.0", "metadata": {"gear_type": "amp", "name": "Amp"}, "weights": [0.0] * 8}), encoding="utf-8")
        kit = {"id": "nam-amp", "name": "Amp rig", "engine": "carla", "plugin_format": "lv2", "path": t3k.TONE3000_URI,
               "carla_state": {"name": "TONE3000", "tone3000": {"name": "Amp rig", "blocks": [{"kind": "nam", "file": str(nam), "title": "Amp"}]}}}
        written = carla_state.ensure_state_files(kit, tmp / "state", "SoundJam_Sampler", t3k.TONE3000_URI, "lv2")
        self.assertEqual(sorted(p.name for p in written), ["SoundJam_Sampler.carxs", "TONE3000.carxs"])
        text = written[0].read_text(encoding="utf-8")
        self.assertIn("<CustomData>", text)
        self.assertIn(f"<Key>{t3k.STATE_KEY_DEFAULT}</Key>", text)
        self.assertIn("atom#String", text)
        self.assertIn("SoundJam-generated", text[:600])
        self.assertEqual([b["name"] for b in t3k.chain_from_carxs(written[0])], ["Amp"])
        self.assertEqual(carla_state.ensure_state_files(kit, tmp / "state", "SoundJam_Sampler", t3k.TONE3000_URI, "lv2"), [], "up to date")
        nam.write_text(nam.read_text(encoding="utf-8") + " ", encoding="utf-8")        # the capture changed: regenerated
        import os
        os.utime(nam, (os.path.getmtime(nam) + 5, os.path.getmtime(nam) + 5))
        self.assertEqual(len(carla_state.ensure_state_files(kit, tmp / "state", "SoundJam_Sampler", t3k.TONE3000_URI, "lv2")), 2)


if __name__ == "__main__":
    unittest.main()
