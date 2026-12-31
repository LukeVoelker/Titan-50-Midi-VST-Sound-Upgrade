"""scripts/import-library.py: libraries of WAV files become SFZ presets and kits.json entries."""
import importlib.util
import json
import os
import re
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("import_library", ROOT / "scripts" / "import-library.py")
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)

USER_LIBS = Path(r"C:/Users/lukev/OneDrive/Documents/Audio Plugins")


def wav(path: Path, seconds: float = 0.01, channels: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(48000)
        n = int(48000 * seconds)
        w.writeframes(struct.pack("<" + "h" * (n * channels), *([0] * n * channels)))


def sfz_regions(text: str) -> list[dict]:
    """Parse every <region> (one line or several) into an opcode dict; sample paths may contain spaces."""
    out = []
    text = re.sub(r"//[^\n]*", "", text)
    for block in re.split(r"<region>", text)[1:]:
        block = re.split(r"<(?:group|global|control|master)>", block)[0]
        pairs = re.findall(r"([a-z_0-9]+)=(.*?)(?=\s+[a-z_0-9]+=|\s*$)", block, re.S)
        out.append({k: v.strip() for k, v in pairs})
    return out


def check_samples(sfz: Path) -> list[str]:
    text = sfz.read_text(encoding="utf-8")
    dp = re.search(r"default_path=(.*)", text).group(1).strip()
    base = sfz.parent if not dp else (Path(dp) if Path(dp).is_absolute() else sfz.parent / dp)
    return [r["sample"] for r in sfz_regions(text) if not (base / r["sample"]).exists()]


class Discovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="implib-"))

    def test_nested_kontakt_library_plugin_and_variant_folders(self):
        lib = self.root / "Keys" / "3832_Steinway_JonMeyer_KONTAKT" / "Steinway" / "Steinway Grand PIANOBOOK"
        (lib / "Steinway Grand 1.1.nki").parent.mkdir(parents=True)
        (lib / "Steinway Grand 1.1.nki").write_bytes(b"nki")
        wav(lib / "Steinway Samples" / "Steinway_C4_Dyn1_RR1.wav")
        wav(lib.parent / "__Steinway Samples NO NR" / "Steinway_C4_Dyn1_RR1.wav")      # variant copy
        (self.root / "Keys" / "3832_Steinway_JonMeyer_KONTAKT" / "__MACOSX" / "x").mkdir(parents=True)
        wav(self.root / "Keys" / "3832_Steinway_JonMeyer_KONTAKT" / "__MACOSX" / "x" / "._Steinway_C4_Dyn1_RR1.wav")
        plug = self.root / "Keys" / "Omni-84-2.2.0"
        plug.mkdir()
        (plug / "install.sh").write_text("#!/bin/sh\n")
        wav(plug / "samples" / "x.wav")
        ds = self.root / "Decent_Sampler-1.49.0-Linux-Static-x86_64"
        (ds / "DecentSampler.vst3" / "Contents").mkdir(parents=True)
        (ds / "DecentSampler.so").write_bytes(b"\x7fELF")
        libs, plugins = imp.find_libraries(self.root)
        self.assertEqual([l.name for l in libs], ["Steinway Grand PIANOBOOK"])
        self.assertEqual(sorted(p.name for p in plugins), ["Decent_Sampler-1.49.0-Linux-Static-x86_64", "Omni-84-2.2.0"])
        self.assertEqual(imp.clean_name(libs[0]), "Steinway Grand")

    def test_samples_folder_only_and_instrument_without_audio(self):
        lib = self.root / "DK Cassette Drums"
        (lib / "Instruments" / "Kontakt 5").mkdir(parents=True)
        (lib / "Instruments" / "Kontakt 5" / "DK Cassette Drums.nki").write_bytes(b"nki")
        wav(lib / "Samples" / "CassetteDrums_Kick_L1_RR1.wav")
        libs, _ = imp.find_libraries(self.root)
        self.assertEqual([l.name for l in libs], ["DK Cassette Drums"])
        self.assertEqual(imp.classify(libs[0], imp.audio_files(libs[0])), "drums")

    def test_slug_and_names(self):
        self.assertEqual(imp.slugify("Matt's Fender Rhodes"), "matts-fender-rhodes")
        self.assertEqual(imp.slugify("Lorenzo's Drums V1"), "lorenzos-drums-v1")
        self.assertEqual(imp.clean_name(Path("3862_ArcticPad_enzalla_20211023-110648")), "ArcticPad enzalla")


class DrumKits(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="impdrum-"))

    def test_single_mic_kit_with_layers_and_round_robins(self):
        lib = self.root / "DK Cassette Drums"
        names = ["Kick_L1_RR1", "Kick_L1_RR2", "Kick_L2_RR1", "Kick_L2_RR2", "Snare_L1_RR1", "Snare_L2_RR1", "Snare_L3_RR1",
                 "Cross-stick_L1_RR1", "HatsClosed_L1_RR1", "HatsOpen_L1_RR1", "T1_L1_RR1", "T2_L1_RR1", "Crash_L1_RR1",
                 "Ride_RR1", "Ride-Edge_RR1", "Splash-Edge_RR1", "Snare Flam_RR1", "Snare Long Press_RR1"]
        for n in names:
            wav(lib / "Samples" / f"CassetteDrums_{n}.wav")
        files = imp.audio_files(lib)
        self.assertEqual(imp.classify(lib, files), "drums")
        text, stats = imp.build_drum_kit(lib, files, "DK Cassette Drums", lib)
        pieces = stats["pieces"]
        self.assertEqual(pieces["kick"], [35, 36])
        self.assertEqual(pieces["snare"], [38])
        self.assertEqual(pieces["xstick"], [37])
        self.assertEqual(pieces["flam"], [40])
        self.assertEqual(pieces["press"], [39])
        self.assertEqual(pieces["hat"], [42, 44])
        self.assertEqual(pieces["hat_open"], [46])
        self.assertEqual(pieces["tom1"], [50, 48, 47])
        self.assertEqual(pieces["tom2"], [45, 43, 41])
        self.assertEqual(pieces["crash1"], [49, 57])
        self.assertEqual(pieces["ride"], [51, 53])
        self.assertEqual(pieces["ride_edge"], [59])
        self.assertEqual(pieces["splash"], [55])
        regs = sfz_regions(text)
        kick36 = [r for r in regs if r["key"] == "36"]
        self.assertEqual(len(kick36), 4)
        self.assertEqual({(r["lovel"], r["hivel"]) for r in kick36}, {("1", "64"), ("65", "127")})
        self.assertEqual({r["seq_position"] for r in kick36}, {"1", "2"})
        snare = [r for r in regs if r["key"] == "38"]
        self.assertEqual([(r["lovel"], r["hivel"]) for r in snare], [("1", "42"), ("43", "85"), ("86", "127")])
        self.assertIn("<group> // hat group=1", text)
        self.assertIn("<group> // hat_open group=2 off_by=1", text)
        self.assertTrue(all((lib / r["sample"]).exists() for r in regs))

    def test_multi_mic_kit_openness_levels_and_folder_round_robins(self):
        lib = self.root / "Lorenzo's Drums V1" / "Samples"
        base = self.root / "Lorenzo's Drums V1"
        for mic, tag in (("Kick Mic", "KK"), ("Overhead Mic", "OH"), ("Snare Mic", "SN")):
            wav(lib / mic / f"Kick ({tag})" / f"Kick RR1 ({tag})" / "Kick f RR1.wav")
            wav(lib / mic / f"Kick ({tag})" / f"Kick RR2 ({tag})" / "Kick f RR2.wav")
            wav(lib / mic / f"Snare ({tag})" / "RR1" / "Snare mf RR1.wav")
            wav(lib / mic / f"Cymbals ({tag})" / "CrashL f RR1.wav")
            wav(lib / mic / f"Cymbals ({tag})" / "CrashR f RR1.wav")
            wav(lib / mic / f"Cymbals ({tag})" / "Ridebell f RR1.wav")
            wav(lib / mic / f"Hat ({tag})" / "RR1" / "Hat p RR1.wav")
            wav(lib / mic / f"Hat ({tag})" / "Hat o2.wav")
            wav(lib / mic / f"Hat Open ({tag})" / "Hat Open f RR1.wav")
            wav(lib / mic / f"Toms ({tag})" / "Tom 1 f RR1.wav")
            wav(lib / mic / f"Toms ({tag})" / "Tom3 f RR1.wav")
        files = imp.audio_files(base)
        self.assertEqual(imp.mic_folders(base, files), ["Kick Mic", "Overhead Mic", "Snare Mic"])
        text, stats = imp.build_drum_kit(base, files, "Lorenzo", base)
        p = stats["pieces"]
        self.assertEqual(stats["mics"], 3)
        self.assertEqual(p["crash1"], [49])
        self.assertEqual(p["crash2"], [57])
        self.assertEqual(p["ridebell"], [53])
        self.assertEqual(p["tom1"], [50, 48, 47])
        self.assertEqual(p["tom3"], [45, 43, 41])
        self.assertEqual(p["hat_open2"], [46])
        regs = sfz_regions(text)
        kick = [r for r in regs if r["key"] == "36"]
        self.assertEqual(len(kick), 6)                                   # 3 mics x 2 RR, one velocity layer
        self.assertTrue(all(r["seq_length"] == "2" for r in kick))
        self.assertNotIn("lovel", kick[0])
        self.assertIn("volume=-9.5", text)                               # three mics summed
        # the snare mic folder name must not turn a hat sample into a snare
        self.assertEqual(len([r for r in regs if r["key"] == "38"]), 3)
        groups = [ln for ln in text.splitlines() if ln.startswith("<group>")]
        self.assertIn("<group> // hat_open2 group=2 off_by=1 locc4=64 hicc4=127", groups)
        self.assertIn("<group> // hat_open group=2 off_by=1 locc4=0 hicc4=63", groups)
        self.assertEqual(check_samples_text(text, base), [])


def check_samples_text(text: str, base: Path) -> list[str]:
    return [r["sample"] for r in sfz_regions(text) if not (base / r["sample"]).exists()]


class Pitched(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="imppitch-"))

    def test_dynamics_round_robins_release_and_ranges(self):
        lib = self.root / "Steinway Grand PIANOBOOK"
        for note in ("C0", "G0", "D1", "A1", "E2", "B2", "F#3", "C#4", "G#4", "D#5", "A#5", "F6"):
            for dyn in (1, 2, 3, 4):
                for rr in (1, 2):
                    wav(lib / "Steinway Samples" / f"Steinway_{note}_Dyn{dyn}_RR{rr}.wav")
            wav(lib / "Steinway Samples" / f"Steinway_Release_{note}.wav")
        wav(lib / "Steinway Samples" / "Steinway_Wild.wav")
        files = imp.audio_files(lib)
        self.assertEqual(imp.classify(lib, files), "pitched")
        res = imp.build_pitched(lib, files, "Steinway Grand", lib, loop=False, piano=True)
        self.assertEqual(len(res), 1)
        name, text, stats = res[0]
        self.assertEqual((stats["pitches"], stats["release_samples"]), (12, 12))
        regs = sfz_regions(text)
        self.assertEqual(len(regs), 12 * 8 + 12)
        c4 = [r for r in regs if r["pitch_keycenter"] == "61" and "seq_position" in r]
        self.assertEqual(len(c4), 8)
        self.assertEqual({(r["lovel"], r["hivel"]) for r in c4}, {("1", "32"), ("33", "64"), ("65", "95"), ("96", "127")})
        self.assertEqual(regs[0]["lokey"], "0")                 # lowest sample covers down to 0
        self.assertEqual(max(int(r["hikey"]) for r in regs), 127)
        self.assertIn("<group> trigger=release rt_decay=6", text)
        self.assertIn("ampeg_release=0.600", text)
        self.assertNotIn("Wild", text)
        self.assertEqual(check_samples_text(text, lib), [])

    def test_two_instruments_in_one_folder_and_loop_hint(self):
        lib = self.root / "Arctic Pad"
        for pre in ("TB_Digitone_Fjord", "TB_Op1_Antartide"):
            for note in ("C2", "G2", "C3", "G3", "C4"):
                wav(lib / "Arctic Pad Samples" / f"{pre}_{note}_FRK.wav")
        (lib / "Arctic Pad.nki").write_bytes(b"nki")
        files = imp.audio_files(lib)
        res = imp.build_pitched(lib, files, "Arctic Pad", lib, loop=True, piano=False)
        self.assertEqual([r[0] for r in res], ["Arctic Pad: Digitone Fjord", "Arctic Pad: Op1 Antartide"])
        self.assertIn("loop_mode=loop_continuous", res[0][1])
        self.assertEqual(len(sfz_regions(res[1][1])), 5)

    def test_rhodes_style_names(self):
        lib = self.root / "Matt's Fender Rhodes"
        for note in ("A0", "A#0", "B0", "C1"):
            for dyn in ("p", "mp", "mf", "f"):
                wav(lib / "samples" / "original" / f"{note}-{dyn}.wav")
        files = imp.audio_files(lib)
        name, text, stats = imp.build_pitched(lib, files, "Matt's Fender Rhodes", lib, loop=False, piano=True)[0]
        regs = sfz_regions(text)
        self.assertEqual(stats["pitches"], 4)
        a0 = [r for r in regs if r["pitch_keycenter"] == "21"]
        self.assertEqual([(r["sample"].split("/")[-1], r["lovel"]) for r in a0],
                         [("A0-p.wav", "1"), ("A0-mp.wav", "33"), ("A0-mf.wav", "65"), ("A0-f.wav", "96")])


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="impe2e-"))
        self.home = Path(tempfile.mkdtemp(prefix="imphome-"))

    def _mk_libs(self):
        wav(self.root / "Drums" / "Tiny Kit" / "Samples" / "Kick_v1.wav")
        wav(self.root / "Drums" / "Tiny Kit" / "Samples" / "Snare_v1.wav")
        for n in ("C3", "G3", "C4"):
            wav(self.root / "Keys" / "Toy Piano" / f"toy_{n}.wav")
        ds = self.root / "Keys" / "Spooky Organ"
        wav(ds / "Samples" / "Spooky - C2.wav")
        (ds / "Spooky Organ.dspreset").write_text(
            '<?xml version="1.0"?><DecentSampler><groups attack="0.3"><group name="a">'
            '<sample path="Samples/Spooky - C2.wav" rootNote="36" loNote="24" hiNote="48"/></group></groups></DecentSampler>')
        wav(self.root / "Misc" / "Noises" / "boom.wav")
        wav(self.root / "Misc" / "Noises" / "crackle.wav")

    def test_copy_mode_and_kits_merge(self):
        self._mk_libs()
        kits = self.home / "kits.json"
        kits.write_text(json.dumps({"kits": [{"name": "Tiny Kit", "engine": "sfizz", "path": "~/drumkits/tiny-kit/*.sfz", "hint": "soundjam import"}],
                                    "keys": [{"name": "Grand Piano", "engine": "fluidsynth", "path": "/x.sf2"}], "guitar": []}))
        logs = []
        entries = imp.import_root(self.root, mode="copy", out_dir=None, dest_drums=self.home / "drumkits",
                                  dest_keys=self.home / "instruments", kits_file=kits, hint="soundjam import X",
                                  dry_run=False, log=logs.append)
        kinds = {e["name"]: k for k, e in entries}
        self.assertEqual(kinds, {"Tiny Kit": "drums", "Toy Piano": "keys", "Spooky Organ": "keys", "Noises": "keys"})
        self.assertTrue((self.home / "drumkits" / "tiny-kit" / "tiny-kit.sfz").exists())
        self.assertTrue((self.home / "instruments" / "toy-piano" / "toy-piano.sfz").exists())
        self.assertTrue((self.home / "instruments" / "spooky-organ" / "Spooky Organ.sfz").exists())
        noises = (self.home / "instruments" / "noises" / "noises.sfz").read_text()
        self.assertIn("key=36", noises)
        self.assertIn("key=37", noises)
        doc = json.loads(kits.read_text())
        names_d = [k["name"] for k in doc["kits"]]
        names_k = [k["name"] for k in doc["keys"]]
        self.assertEqual(names_d, ["Tiny Kit"])                                   # updated in place, not duplicated
        self.assertTrue(doc["kits"][0]["path"].endswith("tiny-kit/tiny-kit.sfz"))
        self.assertEqual(names_k, ["Grand Piano", "Noises", "Spooky Organ", "Toy Piano"])   # imports are alphabetical
        self.assertEqual(doc["keys"][3]["midi_map"], {"force_channel": 1})
        # second run is idempotent
        entries2 = imp.import_root(self.root, mode="copy", out_dir=None, dest_drums=self.home / "drumkits",
                                   dest_keys=self.home / "instruments", kits_file=kits, hint="h", dry_run=False, log=logs.append)
        self.assertEqual(len(entries2), 4)
        self.assertEqual([k["name"] for k in json.loads(kits.read_text())["keys"]], names_k)

    def test_out_mode_uses_absolute_default_path(self):
        self._mk_libs()
        out = self.home / "sfz"
        entries = imp.import_root(self.root, mode="out", out_dir=out, dest_drums=self.home / "d", dest_keys=self.home / "k",
                                  kits_file=None, hint="h", dry_run=False, log=lambda *_: None)
        tiny = out / "tiny-kit" / "tiny-kit.sfz"
        self.assertTrue(tiny.exists())
        self.assertEqual(check_samples(tiny), [])
        self.assertIn("default_path=" + (self.root / "Drums" / "Tiny Kit").resolve().as_posix() + "/", tiny.read_text())
        self.assertFalse(any((self.root / "Drums" / "Tiny Kit").rglob("*.sfz")))   # originals untouched

    def test_list_mode_writes_nothing(self):
        self._mk_libs()
        logs = []
        entries = imp.import_root(self.root, mode="copy", out_dir=None, dest_drums=self.home / "d", dest_keys=self.home / "k",
                                  kits_file=None, hint="h", dry_run=True, log=logs.append)
        self.assertEqual(entries, [])
        self.assertFalse((self.home / "d").exists())
        self.assertTrue(any("Tiny Kit" in ln for ln in logs))


@unittest.skipUnless(USER_LIBS.exists(), "the user's library folder is only on the dev PC")
class GenericFolders(unittest.TestCase):
    def test_gm_version_in_generic_folders_gets_the_brand_name_and_beats_ex(self):
        root = Path(tempfile.mkdtemp(prefix="impgen-"))
        for ver in ("EX Versions", "GM Versions"):
            d = root / "Drums" / "Brand Kit" / "SFZ Format" / ver
            for n in ("k1", "s1", "h1"):
                wav(d / "Samples" / f"{n}.wav")
            (d / f"Brand Kit {ver[:2]}.sfz").write_text("<region> sample=Samples/k1.wav key=36\n", encoding="utf-8")
        wav(root / "Keys" / "Pad Thing" / "Samples" / "C3.wav")
        wav(root / "Keys" / "Pad Thing" / "Samples" / "G3.wav")
        out = root / "out"
        entries = imp.import_root(root, mode="out", out_dir=out, dest_drums=out / "d", dest_keys=out / "k",
                                  kits_file=None, hint="h", dry_run=False, log=lambda *_: None)
        names = sorted(e["name"] for _, e in entries)
        self.assertEqual(names, ["Brand Kit GM", "Pad Thing"])          # EX = same samples, skipped; "Samples" is not a name
        self.assertEqual(imp.clean_name(root / "Drums" / "Brand Kit" / "SFZ Format" / "EX Versions", root), "Brand Kit EX")
        self.assertEqual(imp.clean_name(root / "Keys" / "Pad Thing" / "Samples", root), "Pad Thing")
        self.assertEqual(imp.clean_name(root / "Keys" / "Pad Thing" / "Samples", root / "Keys" / "Pad Thing"), "Pad Thing")


class MessyDownloadFolder(unittest.TestCase):
    """A Drums folder with a kit unzipped loose at the top (its .sfz + GM folders), kits in subfolders, a Decent
    Sampler .dslibrary, and an ARIA-style bank with Programs/ + Samples/."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="impmessy-"))
        d = self.root / "Drums"
        # loose kit at the top level
        for piece in ("GM Kick", "GM Snare"):
            wav(d / piece / f"{piece[3:]} 01.wav")
        (d / "Dry and Dirty Donut Stick-GM.sfz").write_text("<region> sample=GM Kick/Kick 01.wav key=36\n<region> sample=GM Snare/Snare 01.wav key=38\n", encoding="utf-8")
        # a normal kit in its own folder (Kontakt only: built from names)
        wav(d / "Cassette Kit" / "Kick_L1.wav")
        wav(d / "Cassette Kit" / "Snare_L1.wav")
        wav(d / "Cassette Kit" / "HiHat_Closed_L1.wav")
        (d / "Cassette Kit" / "Cassette Kit.nki").write_bytes(b"\x00")
        # an ARIA/sforzando bank: Programs/*.sfz with includes in keymaps/, samples in Samples/
        bank = d / "Virtuosity Drums"
        wav(bank / "Samples" / "kick" / "k1.wav")
        (bank / "Programs" / "keymaps").mkdir(parents=True)
        (bank / "Programs" / "keymaps" / "keymap.sfz").write_text("<control> default_path=../Samples/\n", encoding="utf-8")
        for prog in ("01-basic-kit", "02-full-kit", "03-kick-mic", "05-oh-mic"):
            (bank / "Programs" / f"{prog}.sfz").write_text("#include \"keymaps/keymap.sfz\"\n<region> sample=kick/k1.wav key=36\n", encoding="utf-8")
        (bank / "Virtuosity Drums.bank.xml").write_text("<AriaBank/>", encoding="utf-8")
        # a Decent Sampler library container
        import zipfile
        src = Path(tempfile.mkdtemp(prefix="impmessy-src-")) / "ds"      # outside the import root
        wav(src / "Samples" / "snare.wav")
        (src / "API Drums.dspreset").write_text(
            '<?xml version="1.0"?><DecentSampler><groups><group><sample path="Samples/snare.wav" rootNote="38" loNote="38" hiNote="38"/></group></groups></DecentSampler>',
            encoding="utf-8")
        ssf = d / "SSF 02 API Drums v1.3"
        ssf.mkdir()
        with zipfile.ZipFile(ssf / "SSF 02 API Drums 1.2.dslibrary", "w") as z:
            for p in src.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(src).as_posix())
        (ssf / "Read Me.rtf").write_text("x", encoding="utf-8")
        # a Linux VST3 dropped into the same folder must not turn Drums/ into a "plugin"
        (d / "MT-PowerDrumKit.vst3" / "Contents" / "x86_64-linux").mkdir(parents=True)
        (d / "MT-PowerDrumKit.vst3" / "Contents" / "x86_64-linux" / "MT-PowerDrumKit.so").write_bytes(b"\x7fELF")

    def test_everything_is_found_once_with_good_names(self):
        out = self.root / "out"
        entries = imp.import_root(self.root, mode="out", out_dir=out, dest_drums=out / "d", dest_keys=out / "k",
                                  kits_file=None, hint="h", dry_run=False, log=lambda *_: None)
        names = sorted(e["name"] for _, e in entries)
        self.assertEqual(names, ["Cassette Kit", "Dry and Dirty Donut Stick-GM", "SSF 02 API Drums",
                                 "Virtuosity Drums: Basic Kit", "Virtuosity Drums: Full Kit"])
        for kind, e in entries:
            self.assertEqual(kind, "drums", e["name"])
            self.assertTrue(os.path.exists(os.path.expanduser(e["path"])), e["path"])
        self.assertFalse((self.root / "Drums" / "SSF 02 API Drums v1.3" / "SSF 02 API Drums 1.2").exists(),
                         "mode out never writes into the source folder")
        libs, plugins = imp.find_libraries(self.root)
        self.assertEqual([p.name for p in plugins], ["MT-PowerDrumKit.vst3"])

    def test_in_place_unpacks_the_dslibrary_next_to_itself(self):
        entries = imp.import_root(self.root / "Drums" / "SSF 02 API Drums v1.3", mode="in-place", out_dir=None,
                                  dest_drums=self.root, dest_keys=self.root, kits_file=None, hint="h", dry_run=False,
                                  log=lambda *_: None, force_kind="drums")
        self.assertEqual([e["name"] for _, e in entries], ["SSF 02 API Drums"])
        self.assertTrue((self.root / "Drums" / "SSF 02 API Drums v1.3" / "SSF 02 API Drums 1.2" / "API Drums.dspreset").exists())

    def test_program_helpers(self):
        self.assertEqual(imp.program_name("02-full-kit"), "Full Kit")
        self.assertEqual(imp.program_name("08-vintage-mic"), "Vintage Mic")
        self.assertEqual(imp.program_name("GM Kit"), "GM Kit")


class RealLibraries(unittest.TestCase):
    def test_every_generated_sfz_points_at_existing_samples(self):
        out = Path(tempfile.mkdtemp(prefix="impreal-"))
        entries = imp.import_root(USER_LIBS, mode="out", out_dir=out, dest_drums=out / "d", dest_keys=out / "k",
                                  kits_file=None, hint="h", dry_run=False, log=lambda *_: None)
        names = sorted(e["name"] for _, e in entries)
        for must in ("Arctic Pad: Digitone Fjord", "Arctic Pad: Op1 Antartide", "DK Cassette Drums",
                     "Lorenzo's Drums V1", "Matt's Fender Rhodes", "Spooky Organ", "Steinway Grand"):
            self.assertIn(must, names)
        self.assertEqual(len(names), len(set(names)), "preset names must be unique")
        for n in names:
            self.assertFalse(imp.GENERIC_DIR_RX.match(n), f"generic preset name {n!r}")
        if (USER_LIBS / "Drums" / "Larry Seyer Acoustic Drums Aircraft Mallet").exists():
            self.assertIn("Larry Seyer Acoustic Drums Aircraft Mallet GM", names)
            self.assertNotIn("Larry Seyer Acoustic Drums Aircraft Mallet EX", names, "same samples as GM: skipped")
        if (USER_LIBS / "Drums" / "Dry and Dirty Donut Stick-GM.sfz").exists():
            self.assertIn("Dry and Dirty Donut Stick-GM", names, "a kit unzipped loose at the top of Drums/")
            self.assertNotIn("GM Kick", names)
        if (USER_LIBS / "Drums" / "SSF 02 API Drums v1.3").exists():
            self.assertTrue(any("API Drums" in n for n in names), names)
        self.assertLess(len(names), 40, "a bank's include files must not become presets")
        for sfz in out.rglob("*.sfz"):
            self.assertEqual(check_samples(sfz), [], sfz.name)


if __name__ == "__main__":
    unittest.main()
