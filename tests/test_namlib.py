"""app/namlib.py: NAM captures in the Library's Guitar folder -> presets (classification, grouping, recipes, rack
projects with the TONE3000 state embedded, kits.json sync, the Capture swap)."""
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-namcfg-"))

import config  # noqa: E402
import namlib  # noqa: E402
import tone3000 as t3k  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REAL = ROOT / "vendor" / "Guitar" / "NAM library"


def nam(folder: Path, name: str, meta: dict | None) -> Path:
    doc = {"version": "0.7.0", "architecture": "WaveNet", "config": {"layers": []}, "weights": [0.0] * 40}
    if meta is not None:
        doc["metadata"] = meta
    p = folder / f"{name}.nam"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def wav(folder: Path, name: str, frames: int, rate: int = 48000) -> Path:
    data = b"\x00\x00" * frames
    hdr = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(data))
    p = folder / f"{name}.wav"
    p.write_bytes(hdr + data)
    return p


def fake_library(folder: Path) -> None:
    nam(folder, "Fake Twin", {"gear_type": "amp", "gear_make": "Fender", "gear_model": "Fender Twin Reverb", "loudness": -12.0})
    for i, (v, loud) in enumerate((("I", -20.0), ("II", -15.0), ("III", -13.0))):
        nam(folder, f"SD-1 Drive {v}", {"gear_type": "pedal", "gear_make": "Boss", "gear_model": "Boss SD-1", "loudness": loud})
    nam(folder, "Bright 1 - SM57", None)
    nam(folder, "Bright 2 - SM57", None)
    nam(folder, "Tascam Porta Low Gain", {"gear_type": "studio", "gear_make": "Audient iD14", "gear_model": "Audient iD14", "tone_type": "lo-fi"})
    nam(folder, "Donner", {"gear_type": "pedal", "gear_make": "Echo square", "gear_model": "Echo square"})
    wav(folder, "cab", 4000)
    wav(folder, "room", 48000)


class Classification(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="soundjam-nam-"))
        fake_library(self.tmp)
        self.caps = namlib.scan(self.tmp)

    def test_kinds_families_and_groups(self):
        by = {c.stem: c for c in self.caps}
        self.assertEqual(by["Fake Twin"].kind, "amp")
        self.assertEqual(by["SD-1 Drive II"].kind, "pedal")
        self.assertEqual(by["SD-1 Drive II"].family, "drive")
        self.assertEqual(by["Bright 1 - SM57"].kind, "rig", "a mic in the name: amp and cabinet captured together")
        self.assertTrue(by["Bright 1 - SM57"].from_series)
        self.assertEqual(by["Tascam Porta Low Gain"].kind, "pedal")
        self.assertEqual(by["Tascam Porta Low Gain"].family, "lofi")
        self.assertEqual(by["Tascam Porta Low Gain"].model, "Tascam Porta", "the interface named in the metadata is not the gear")
        self.assertEqual(by["cab"].kind, "cab")
        self.assertEqual(by["room"].kind, "space")
        groups = namlib.groups(self.caps)
        self.assertEqual(len(groups), 7)
        sd1 = groups["pedal:Boss SD-1"]
        self.assertEqual(len(sd1), 3)
        self.assertEqual(namlib.representative(sd1).stem, "SD-1 Drive III", "the middle setting by name")
        self.assertEqual(by["Donner"].label, "Echo square (Donner)")
        self.assertEqual(by["SD-1 Drive II"].label, "Boss SD-1")
        self.assertEqual(by["Bright 1 - SM57"].label, "Rig: Bright")

    def test_series_key(self):
        self.assertEqual(namlib.series_key("Bright Thick 2 HH - SM57"), "Bright Thick")
        self.assertEqual(namlib.series_key("Girth 1 E-Tone - e906"), "Girth")
        self.assertEqual(namlib.series_key("Mode 3 Fuzz (9v) G5 B4 T6"), "Mode")
        self.assertEqual(namlib.series_key("Tascam Porta 03 MkII Mini Studio Preamp High Gain"), "Tascam Porta")

    def test_recipes_small_cpu(self):
        rs = {r.name: r for r in namlib.recipes(self.caps, small=True)}
        self.assertIn("Misch Clean", rs)
        self.assertIn("Misch Solo", rs)
        self.assertIn("Misch Lo-Fi", rs)
        clean = rs["Misch Clean"]
        self.assertEqual(clean.before, ["comp:clean"])
        self.assertEqual(clean.after, ["cab:twin", "chorus:subtle", "delay:slap", "verb:room"], "a head capture gets a Twin cab, then chorus, slap, a room")
        self.assertEqual([b["title"][:18] for b in clean.blocks], ["Fender Twin Reverb"])
        self.assertEqual(rs["Misch Solo"].before, ["comp:funk", "octave:pog", "ts:lead", "filter:solo"])
        self.assertGreater(rs["Misch Solo"].blocks[0]["input"], clean.blocks[0]["input"], "the solo board drives the Fender harder")
        sd1 = rs["SD-1"]
        self.assertEqual(sd1.after, ["amp:edge"], "a drive capture into an amp at the edge of breakup; the Guitarix amp has its own cabinet")
        self.assertEqual(sd1.blocks[0]["input"], 0.62, "drives are hit harder")
        self.assertFalse(rs["Bright"].is_rack, "a whole rig plays alone")
        self.assertEqual(rs["Porta"].before, ["amp:clean"])
        self.assertEqual(rs["Porta"].after, ["chorus:wow"])
        self.assertEqual(rs["Donner"].after, ["amp:clean", "delay:analog"], "a captured delay pedal gets a real echo after the amp")
        self.assertTrue(all(len(n.split()) <= 3 for n in rs), f"short names: {[n for n in rs if len(n.split()) > 3]}")
        self.assertTrue(all(sum(1 for b in r.blocks if b["kind"] == "nam") <= 1 for r in rs.values()), "one neural capture per preset")
        self.assertNotIn("cab", [r.slot for r in rs.values() if r.name.startswith("cab")], "impulses are not presets")

    def test_recipes_big_cpu_chain_captures(self):
        rs = {r.name: r for r in namlib.recipes(self.caps, small=False)}
        twin = rs["Twin"]
        self.assertFalse(twin.is_rack)
        self.assertEqual([b["kind"] for b in twin.blocks], ["nam", "ir"], "the head and the folder's cabinet IR in one rig")
        pedal = rs["SD-1"]
        self.assertEqual(len([b for b in pedal.blocks if b["kind"] == "nam"]), 2, "pedal capture into the clean rig capture")


class Writing(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="soundjam-nam-"))
        self.lib = self.tmp / "Guitar"
        self.lib.mkdir()
        fake_library(self.lib)
        self.kits = self.tmp / "kits.json"
        self.kits.write_text(json.dumps({"kits": [], "guitar": [{"name": "Own chain", "engine": "carla-rack", "path": "~/chains/x.carxp", "audio_in": "guitar"}]}), encoding="utf-8")
        self.chains = self.tmp / "chains"

    def test_rack_xml_carries_the_plugins_and_the_rig_state(self):
        caps = namlib.scan(self.lib)
        r = next(r for r in namlib.recipes(caps, small=True) if r.name == "Misch Clean")
        custom = t3k.custom_data_for_spec({"name": r.name, "blocks": r.blocks}, t3k.StateTemplate())
        xml, missing = namlib.rack_xml(r, namlib.default_uris(), custom)
        self.assertEqual(missing, [])
        root = ET.fromstring(xml)
        names = [p.findtext("Info/Name") for p in root.findall("Plugin")]
        self.assertEqual(names[0], "Compressor")
        self.assertTrue(names[1].startswith("TONE3000"))
        self.assertEqual(names[2:], ["Cabinet", "Chorus", "Slap Delay", "Reverb"])
        comp = {p.findtext("Symbol"): p.findtext("Value") for p in root.findall("Plugin")[0].findall("Data/Parameter")}
        self.assertEqual((comp["ratio"], comp["threshold"]), ("3.0", "0.1"), "knobs are set by symbol")
        funk = next(r for r in namlib.recipes(caps, small=True) if r.name == "Misch Funk")
        fx, _ = namlib.rack_xml(funk, namlib.default_uris(), custom)
        froot = ET.fromstring(fx)
        self.assertEqual([p.findtext("Info/Name") for p in froot.findall("Plugin")][:3], ["Compressor", "TS push", "Envelope Filter"])
        sd1 = next(r for r in namlib.recipes(caps, small=True) if r.name == "SD-1")
        sx, _ = namlib.rack_xml(sd1, namlib.default_uris(), custom)
        amp = [p for p in ET.fromstring(sx).findall("Plugin") if p.findtext("Info/Name") == "Edge Amp"][0]
        knobs = {p.findtext("Symbol"): p.findtext("Value") for p in amp.findall("Data/Parameter")}
        self.assertEqual(knobs["PreGain"], "4.0")
        cd = root.findall("Plugin")[1].find("Data/CustomData")
        self.assertEqual(cd.findtext("Key"), t3k.STATE_KEY_DEFAULT)
        blob = base64.b64decode(cd.findtext("Value"))
        blocks = t3k.chain_from_bytes(blob)
        self.assertEqual(len(blocks), 1)
        self.assertIn("Fender Twin Reverb", blocks[0]["name"])
        self.assertEqual(blocks[0]["kind"], "amp")
        solo = next(r for r in namlib.recipes(caps, small=True) if r.name == "Misch Solo")
        fewer = [u for u in namlib.default_uris() if "oc_2" not in u and "EnvelopeFilter" not in u]
        _xml, missing = namlib.rack_xml(solo, fewer, custom)
        self.assertEqual(missing, ["Octaver", "Envelope Filter"], "stages whose plugin is not installed are said, not faked")

    def test_sync_writes_presets_and_keeps_the_users_own(self):
        res = namlib.sync(self.kits, self.lib, small=True, uris=namlib.default_uris(), out_dir=self.chains)
        self.assertEqual(res["result"], "ok", res)
        doc = json.loads(self.kits.read_text(encoding="utf-8"))
        names = [k["name"] for k in doc["guitar"]]
        self.assertEqual(names[0], "Own chain")
        self.assertIn("Misch Clean", names)
        self.assertIn("Bright", names)
        gen = [k for k in doc["guitar"] if k.get("generated") == namlib.GENERATED]
        self.assertEqual(len(gen), len(names) - 1)
        rig = next(k for k in gen if k["name"] == "Bright")
        self.assertEqual(rig["engine"], "carla")
        self.assertEqual(rig["carla_state"]["tone3000"]["blocks"][0]["kind"], "nam")
        rack = next(k for k in gen if k["name"] == "Misch Clean")
        self.assertEqual(rack["engine"], "carla-rack")
        self.assertTrue(Path(rack["path"]).exists())
        self.assertTrue(all(k["type"] == "guitar" and k["audio_in"] == "guitar" for k in gen))
        namlib.sync(self.kits, self.lib, small=True, uris=namlib.default_uris(), out_dir=self.chains)
        doc2 = json.loads(self.kits.read_text(encoding="utf-8"))
        self.assertEqual(len(doc2["guitar"]), len(doc["guitar"]), "a second scan replaces, never duplicates")
        for f in self.lib.iterdir():
            f.unlink()
        res = namlib.sync(self.kits, self.lib, small=True, uris=namlib.default_uris(), out_dir=self.chains)
        self.assertEqual(res["result"], "empty")
        self.assertEqual([k["name"] for k in json.loads(self.kits.read_text(encoding="utf-8"))["guitar"]], ["Own chain"])
        self.assertEqual(list(self.chains.glob("*.carxp")), [])

    def test_capture_swap_on_a_rack_and_on_a_single_preset(self):
        namlib.sync(self.kits, self.lib, small=True, uris=namlib.default_uris(), out_dir=self.chains)
        caps = namlib.scan(self.lib)
        doc = json.loads(self.kits.read_text(encoding="utf-8"))
        sd1 = next(k for k in doc["guitar"] if k["name"] == "SD-1")
        choices = namlib.choices_for(sd1, caps)
        self.assertTrue(all(c.kind == "pedal" for c in choices))
        self.assertEqual(choices[0].model, "Boss SD-1", "its own gear first")
        other = next(c for c in choices if c.stem == "Donner")
        entry = namlib.swap_capture(self.kits, sd1["id"], other, uris=namlib.default_uris(), out_dir=self.chains)
        self.assertEqual(entry["nam"]["blocks"][0]["file"], str(other.path))
        self.assertIn("Echo square", Path(entry["path"]).read_text(encoding="utf-8"))
        rig = next(k for k in doc["guitar"] if k["name"] == "Bright")
        b2 = next(c for c in caps if c.stem == "Bright 2 - SM57")
        entry = namlib.swap_capture(self.kits, rig["id"], b2, uris=namlib.default_uris(), out_dir=self.chains)
        self.assertEqual(entry["carla_state"]["tone3000"]["blocks"][0]["file"], str(b2.path))
        self.assertEqual(namlib.current_title(entry), b2.title)


@unittest.skipUnless(REAL.is_dir(), "the NAM library is not on this machine")
class RealLibrary(unittest.TestCase):
    def test_the_real_folder_classifies_and_builds(self):
        caps = namlib.scan(REAL)
        self.assertGreater(len(caps), 100)
        by = {c.stem: c for c in caps}
        self.assertEqual(by["[homecrate] red_face_75_4vol"].model, "Fender Twin Reverb", "metadata at the tail of a container file")
        self.assertEqual(by["BOSS CE 1 Low Input Gain Max"].model, "Boss CE 1")
        self.assertEqual(by["Bright Thick 2 HH - SM57"].kind, "rig")
        self.assertEqual(by["Tascam Tape"].family, "lofi")
        rs = namlib.recipes(caps, small=True)
        names = [r.name for r in rs]
        self.assertIn("Misch Solo", names)
        self.assertIn("5150", names)
        self.assertIn("Donner", names)
        self.assertIn("Orange Burst", names)
        self.assertIn("Mistress", names)
        self.assertTrue(all(len(n.split()) <= 3 for n in names), [n for n in names if len(n.split()) > 3])
        by_name = {r.name: r for r in rs}
        self.assertEqual(by_name["CE-1"].after, ["amp:clean", "chorus:ce", "verb:touch"], "a captured chorus gets real movement")
        self.assertEqual(by_name["MF-101"].after, ["filter:funk", "amp:clean"], "the envelope filter sits between the Moog's drive and the amp")
        self.assertEqual(by_name["LadyBug"].after, ["amp:clean", "verb:spring"])
        self.assertTrue(all(sum(1 for b in r.blocks if b["kind"] == "nam") <= 1 for r in rs))
        groups = namlib.groups(caps)
        self.assertNotIn("pedal:Mode", groups, "the metadata-less Mode files join the maker's group")


if __name__ == "__main__":
    unittest.main()
