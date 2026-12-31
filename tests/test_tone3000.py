"""app/tone3000.py: TONE3000 rig files (JUCE ValueTree binaries) read, written and turned into a signal chain."""
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import tone3000 as t3k  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FACTORY = ROOT / "vendor" / "Plugins" / "TONE3000-v0.0.14-linux-x64" / "factory-presets"


def block(btype, title, gear="", enabled=True, model_json=None):
    props = {"id": os.urandom(16).hex(), "type": btype, "enabled": enabled, "normalize": True, "slimSize": 1.0,
             "inputGain": 0.5, "outputGain": 0.5, "mix": 1.0}
    if title:
        props["toneId"] = 42
        props["toneJson"] = json.dumps({"id": 42, "title": title, "gear_type": gear})
    kids = []
    if model_json is not None:
        kids.append(t3k.Tree("ModelCache", {}, [t3k.Tree("CachedModel", {"modelId": 7, "data": json.dumps(model_json).encode()})]))
    return t3k.Tree("ChainBlock", props, kids)


def rig(*blocks, right=()):
    snap = t3k.Tree("ChainSnapshot", {"stereoEnabled": bool(right)},
                    [t3k.Tree("ChainBlocks", {}, list(blocks))] + ([t3k.Tree("RightChainBlocks", {}, list(right))] if right else []))
    return t3k.Tree("T3KPreset", {"schemaVersion": 1, "name": "Test rig", "id": "abc"}, [snap, t3k.Tree("Params", {}, [])])


class Binary(unittest.TestCase):
    def test_compressed_int_roundtrip(self):
        for v in (0, 1, 83, 255, 256, 70000, 2**31 - 1, -5, -300):
            b = t3k.write_compressed_int(v)
            self.assertEqual(t3k.read_compressed_int(b, 0), (v, len(b)), v)

    def test_tree_roundtrip_all_types(self):
        t = t3k.Tree("Root", {"i": 5, "neg": -3, "big": 2**40, "t": True, "f": False, "d": 0.25, "s": "héllo",
                               "b": b"\x00\x01binary", "n": None}, [t3k.Tree("Kid", {"x": 1}, [])])
        data = t3k.write_tree(t)
        back, end = t3k.read_tree(data)
        self.assertEqual(end, len(data))
        self.assertEqual(back.name, "Root")
        self.assertEqual(back.props, t.props)
        self.assertEqual(back.children[0].props, {"x": 1})
        self.assertEqual(t3k.write_tree(back), data)

    def test_preset_file_roundtrip(self):
        data = t3k.write_preset(rig(block("nam", "TS808", "pedal")), name="My rig", preset_id="0123")
        self.assertEqual(data[:4], b"T3KH")
        header, body = t3k.read_preset(data)
        self.assertEqual(header.props, {"id": "0123", "name": "My rig"})
        self.assertEqual(body.props["name"], "My rig")
        self.assertEqual(struct.unpack("<I", data[4:8])[0], len(t3k.write_tree(header)))


class Chain(unittest.TestCase):
    def test_blocks_in_order_with_kinds(self):
        r = rig(block("nam", "Klon Centaur", "pedal"), block("nam", "Marshall JCM800", "amp"),
                block("ir", "4x12 V30 cab", ""), block("insert", ""),
                right=[block("nam", "Fender Twin", "amp")])
        blocks = t3k.chain_blocks(r)
        self.assertEqual([(b["kind"], b["name"], b["lane"]) for b in blocks],
                         [("pedal", "Klon Centaur", "main"), ("amp", "Marshall JCM800", "main"),
                          ("cab", "4x12 V30 cab", "main"), ("amp", "Fender Twin", "right")])
        self.assertEqual(t3k.describe(blocks[1]), "Head: Marshall JCM800")

    def test_amp_guessed_from_name_and_model_metadata(self):
        no_gear = block("nam", "Dumble ODS clean", "")
        self.assertEqual(t3k.block_info(no_gear)["kind"], "amp")
        from_model = block("nam", "", model_json={"version": "0.7.0", "metadata": {"name": "APP-SD1-Boost-I", "gear_type": "pedal"}})
        info = t3k.block_info(from_model)
        self.assertEqual((info["kind"], info["name"]), ("pedal", "APP-SD1-Boost-I"))
        self.assertIsNone(t3k.block_info(block("insert", "")))

    def test_chain_found_inside_a_carla_state_file(self):
        body = t3k.write_tree(rig(block("nam", "TS808", "pedal"), block("ir", "Greenback", "")))
        b64 = base64.b64encode(b"\x00\x00junk" + body).decode()
        lines = "\n".join(b64[i:i + 120] for i in range(0, len(b64), 120))
        xml = f"<?xml version='1.0'?><CARLA-PRESET VERSION='2.0'><Data><Chunk>\n{lines}\n</Chunk></Data></CARLA-PRESET>"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "SoundJam_Sampler.carxs"
            p.write_text(xml, encoding="utf-8")
            blocks = t3k.chain_from_carxs(p)
        self.assertEqual([b["name"] for b in blocks], ["TS808", "Greenback"])
        self.assertEqual(blocks[1]["kind"], "cab")

    def test_base64_text_state_is_decoded_too(self):
        data = t3k.write_preset(rig(block("nam", "Big Muff", "pedal")))
        wrapped = b"<state key='TONE3000State'>" + base64.b64encode(data) + b"</state>"
        self.assertEqual([b["name"] for b in t3k.chain_from_bytes(wrapped)], ["Big Muff"])

    def test_rig_for_kit_falls_back_to_generic_path(self):
        os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="sj-t3k-"))
        blocks, note = t3k.rig_for_kit({"id": "tone3000-nam-rig", "name": "TONE3000 NAM Rig", "engine": "carla"})
        self.assertEqual([k for k, _ in blocks], ["pedal", "amp", "cab"])
        self.assertIn("Save state", note)


@unittest.skipUnless(FACTORY.is_dir(), "TONE3000 factory presets not on this machine")
class FactoryPresets(unittest.TestCase):
    def test_every_factory_preset_reads_writes_identically(self):
        files = sorted(FACTORY.glob("*.t3kpreset"))
        self.assertTrue(files)
        for f in files:
            data = f.read_bytes()
            header, body = t3k.read_preset(data)
            self.assertEqual(header.props["name"], f.stem)
            self.assertEqual(t3k.write_preset(body, header.props["name"], header.props["id"]), data, f.name)

    def test_factory_chains_make_sense(self):
        chains = {f.stem: t3k.chain_blocks(t3k.read_preset(f.read_bytes())[1]) for f in FACTORY.glob("*.t3kpreset")}
        ampeg = chains["Ampeg Bass Drive"]
        self.assertEqual([b["type"] for b in ampeg], ["nam", "nam", "ir"])
        self.assertEqual(ampeg[-1]["kind"], "cab")
        self.assertTrue(all(b["name"] for c in chains.values() for b in c))
        stereo = chains["Stereo Crunch Verb"]
        self.assertIn("head", [b["lane"] for b in stereo])
        self.assertIn("right", [b["lane"] for b in stereo])


if __name__ == "__main__":
    unittest.main()
