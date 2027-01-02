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


class BuildingRigs(unittest.TestCase):
    """Rigs built from files: the blocks, the mono body, and the plugin's state wrapper learned from a saved rig."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="soundjam-t3k-"))
        self.nam = self.tmp / "My Drive.nam"
        self.nam.write_text(json.dumps({"version": "0.7.0", "metadata": {"gear_type": "pedal", "name": "My Drive"}, "weights": [0.0] * 20}), encoding="utf-8")

    def test_block_and_body_read_back(self):
        blk = t3k.make_block("nam", self.nam.read_bytes(), "My Drive", gear="pedal")
        self.assertEqual(blk.props["type"], "nam")
        self.assertEqual(blk.props["slimSize"], 1.0, "Lite by default")
        self.assertGreater(blk.props["toneId"], 1_000_000_000, "a tone id of our own, far above the server's")
        self.assertEqual(blk.child("ModelCache").children[0].props["modelId"], blk.props["activeModelId"])
        tj = json.loads(blk.props["toneJson"])
        self.assertEqual(tj["id"], blk.props["toneId"])
        self.assertEqual([m["id"] for m in tj["models"]], [blk.props["activeModelId"]], "the plugin looks the active model up here")
        self.assertEqual(tj["models"][0]["tone_id"], tj["id"])
        self.assertEqual((tj["format"], tj["gear"]), ("nam", "pedal"))
        for key in ("user", "makes", "tags", "models_count", "a2_models_count", "irs_count", "license"):
            self.assertIn(key, tj)
        ir = t3k.make_block("ir", b"RIFF....WAVEfmt ", "Cab", gear="cab")
        tji = json.loads(ir.props["toneJson"])
        self.assertEqual((tji["format"], tji["gear"], tji["irs_count"], tji["models"][0]["architecture_version"]), ("ir", "cab", 1, None))
        self.assertEqual(t3k.block_info(t3k.make_block("nam", self.nam.read_bytes(), "Rig", gear="rig"))["kind"], "amp", "amp-cab reads as an amp")
        body = t3k.build_body("Test rig", [blk])
        again, _ = t3k.read_tree(t3k.write_tree(body))
        blocks = t3k.chain_blocks(again)
        self.assertEqual([(b["kind"], b["name"], b["lane"]) for b in blocks], [("pedal", "My Drive", "main")])
        snap = again.child("ChainSnapshot")
        self.assertEqual(snap.props, {"stereoEnabled": False})
        self.assertEqual([len(l.children) for l in snap.children], [5, 5], "five slots a lane, empty ones are inserts")
        self.assertEqual(len(again.child("Params").children), 28)

    def test_state_without_a_saved_rig_is_the_binarys_own_format(self):
        custom = t3k.custom_data_for_spec({"name": "Built", "blocks": [{"kind": "nam", "file": str(self.nam), "title": "My Drive"}]}, t3k.StateTemplate())
        ctype, key, value = custom[0]
        self.assertEqual((ctype, key), (t3k.STATE_TYPE_STRING, "https://www.tone3000.com/plugin:StateString"))
        blob = base64.b64decode(value)
        self.assertTrue(blob.startswith(b"T3KB"), "the plugin's state container, not the preset file's T3KH")
        tree, end = t3k.read_tree(blob, 4)
        self.assertEqual((tree.name, end), ("T3KPreset", len(blob)))
        self.assertEqual([b["name"] for b in t3k.chain_from_bytes(blob)], ["My Drive"])
        again = t3k.replace_body(blob, t3k.build_body("second", []))
        self.assertTrue(again.startswith(b"T3KB"))
        self.assertEqual(t3k.find_tree(again, "T3KPreset").props["name"], "second")

    def test_replace_body_inside_any_wrapper(self):
        old = t3k.build_body("old", [])
        new = t3k.build_body("new", [t3k.make_block("nam", self.nam.read_bytes(), "My Drive")])
        raw = t3k.write_tree(old)
        self.assertEqual(t3k.replace_body(raw, new), t3k.write_tree(new))
        as_child = t3k.write_tree(t3k.Tree("State", {"version": 2}, [t3k.Tree("Other", {"x": 1}), old]))
        out = t3k.replace_body(as_child, new)
        tree, end = t3k.read_tree(out)
        self.assertEqual(end, len(out))
        self.assertEqual(tree.name, "State")
        self.assertEqual(tree.child("T3KPreset").props["name"], "new")
        as_blob = t3k.write_tree(t3k.Tree("Wrap", {"blob": raw, "n": 1}))
        out = t3k.replace_body(as_blob, new)
        tree, end = t3k.read_tree(out)
        self.assertEqual(end, len(out), "the binary property's length was rewritten")
        self.assertEqual(t3k.find_tree(tree.props["blob"], "T3KPreset").props["name"], "new")
        spliced = t3k.replace_body(b"junk" + raw + b"tail", new)
        self.assertTrue(spliced.startswith(b"junk") and spliced.endswith(b"tail"))
        self.assertEqual(t3k.find_tree(spliced, "T3KPreset").props["name"], "new")

    def test_template_learned_from_a_saved_state_file(self):
        local = t3k.make_block("nam", b'{"version":"0.7.0","metadata":{"name":"Saved local"}}', "Saved local")
        local.props["toneId"] = -1
        saved = t3k.Tree("PluginState", {"v": 1}, [t3k.build_body("saved rig", [local])])
        blob = t3k.write_tree(saved)
        carxs = self.tmp / "TONE3000.carxs"
        carxs.write_text("<?xml version='1.0'?><CARLA-PRESET VERSION='2.0'><Info><Type>LV2</Type></Info><Data>"
                         "<CustomData><Type>http://lv2plug.in/ns/ext/atom#Chunk</Type><Key>urn:juce:stateBinary</Key>"
                         f"<Value>{base64.b64encode(blob).decode()}</Value></CustomData></Data></CARLA-PRESET>", encoding="utf-8")
        tpl = t3k.learn_from_carxs(carxs)
        self.assertIsNotNone(tpl)
        self.assertEqual(tpl.custom_key, "urn:juce:stateBinary")
        self.assertEqual(tpl.wrapper, blob)
        self.assertIsNotNone(tpl.local_block)
        self.assertEqual(tpl.local_block.props["toneId"], -1)
        custom = t3k.custom_data_for_spec({"name": "Built", "blocks": [{"kind": "nam", "file": str(self.nam), "title": "My Drive"}]}, tpl)
        ctype, key, value = custom[0]
        self.assertEqual((ctype, key), ("http://lv2plug.in/ns/ext/atom#Chunk", "urn:juce:stateBinary"))
        out = base64.b64decode(value)
        tree, end = t3k.read_tree(out)
        self.assertEqual((tree.name, end), ("PluginState", len(out)), "the saved state's wrapper, kept")
        blocks = t3k.chain_from_bytes(out)
        self.assertEqual([b["name"] for b in blocks], ["My Drive"])
        blk = t3k.find_tree(out, "ChainBlock")
        tj = json.loads(blk.props["toneJson"])
        self.assertEqual((blk.props["toneId"], [m["id"] for m in tj["models"]]), (tj["id"], [blk.props["activeModelId"]]),
                         "tone id, description and model list agree even when a saved rig's block was the template")
        state_dir = self.tmp / "states"
        (state_dir / "kit-a").mkdir(parents=True)
        (state_dir / "kit-a" / "SoundJam_Sampler.carxs").write_text(carxs.read_text(encoding="utf-8"), encoding="utf-8")
        (state_dir / "kit-b").mkdir()
        (state_dir / "kit-b" / "SoundJam_Sampler.carxs").write_text("<!-- SoundJam-generated abc -->" + carxs.read_text(encoding="utf-8"), encoding="utf-8")
        learned = t3k.learn_template(state_dir)
        self.assertEqual(learned.source, str(state_dir / "kit-a" / "SoundJam_Sampler.carxs"), "a generated file is never the template")

    @unittest.skipUnless(FACTORY.is_dir(), "TONE3000 factory presets not on this machine")
    def test_factory_rig_as_template_keeps_its_parameters(self):
        body = t3k.read_preset((FACTORY / "Marshall Bluesbreaker.t3kpreset").read_bytes())[1]
        built = t3k.build_body("from factory", [t3k.make_block("nam", self.nam.read_bytes(), "My Drive")], body)
        params = {p.props["id"]: p.props["value"] for p in built.child("Params").children}
        self.assertEqual(len(params), 28)
        self.assertEqual(params["outputBalance"], 0.5600000023841858)
        data = t3k.write_preset(built)
        self.assertEqual(t3k.chain_blocks(t3k.read_preset(data)[1])[0]["name"], "My Drive")


if __name__ == "__main__":
    unittest.main()
