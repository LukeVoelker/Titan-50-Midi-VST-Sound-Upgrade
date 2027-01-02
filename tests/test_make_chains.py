"""The chain generator must produce well-formed Carla projects from whatever plugins exist."""
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "make-chains.py")

URIS_FULL = """
http://guitarix.sourceforge.net/plugins/gx_amp_stereo#GUITARIX_ST
http://guitarix.sourceforge.net/plugins/gx_amp#GUITARIX
http://guitarix.sourceforge.net/plugins/gx_cabinet#CABINET
http://guitarix.sourceforge.net/plugins/gxts9#ts9sim
http://guitarix.sourceforge.net/plugins/gx_distortion#_distortion
http://guitarix.sourceforge.net/plugins/gx_chorus_stereo#_chorus_stereo
http://guitarix.sourceforge.net/plugins/gx_delay_stereo#_delay_stereo
http://guitarix.sourceforge.net/plugins/gx_zita_rev1_stereo#_zita_rev1_stereo
http://guitarix.sourceforge.net/plugins/gx_compressor#_compressor
http://guitarix.sourceforge.net/plugins/gx_tremolo#_tremolo
urn:dragonfly:hall
urn:dragonfly:plate
urn:dragonfly:room
http://calf.sourceforge.net/plugins/Reverb
http://calf.sourceforge.net/plugins/Compressor
http://calf.sourceforge.net/plugins/Equalizer5Band
http://calf.sourceforge.net/plugins/Limiter
http://calf.sourceforge.net/plugins/MultiChorus
http://calf.sourceforge.net/plugins/VintageDelay
http://gareus.org/oss/lv2/dpl#stereo
"""
URIS_CALF_ONLY = """
http://calf.sourceforge.net/plugins/Reverb
http://calf.sourceforge.net/plugins/Compressor
"""


def run(uris: str, out: str, *extra: str) -> subprocess.CompletedProcess:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write(uris)
        uri_file = fh.name
    try:
        return subprocess.run([sys.executable, SCRIPT, "--uris", uri_file, "--out", out, *extra],
                              capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(uri_file)


class MakeChains(unittest.TestCase):
    def test_full_plugin_set_builds_every_chain(self):
        out = tempfile.mkdtemp(prefix="soundjam-chains-")
        res = run(URIS_FULL, out)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        files = sorted(f for f in os.listdir(out) if f.endswith(".carxp"))
        self.assertIn("guitar-crunch.carxp", files)
        self.assertIn("hall-reverb.carxp", files)
        self.assertGreaterEqual(len(files), 10)
        root = ET.parse(os.path.join(out, "guitar-crunch.carxp")).getroot()
        self.assertEqual(root.tag, "CARLA-PROJECT")
        plugins = root.findall("Plugin")
        self.assertEqual([p.find("Info/Type").text for p in plugins], ["LV2"] * len(plugins))
        uris = [p.find("Info/URI").text for p in plugins]
        self.assertEqual(len(uris), 2)                         # TS -> amp: the Guitarix amp carries its own cabinet
        self.assertIn("gxts9", uris[0])
        self.assertIn("gx_amp#", uris[1])                      # the mono amp: one channel, half the CPU
        self.assertNotIn("stereo", uris[1])
        knobs = {p.findtext("Symbol"): p.findtext("Value") for p in plugins[1].findall("Data/Parameter")}
        self.assertEqual((knobs["Distortion"], knobs["t_model"], knobs["c_model"]), ("55.0", "4.0", "8.0"), "crunch: gain up, JCM tonestack, Marshall cab")
        ts = {p.findtext("Symbol"): p.findtext("Value") for p in plugins[0].findall("Data/Parameter")}
        self.assertEqual(ts["fslider2_"], "0.6", "drive at two o'clock")
        self.assertIsNotNone(root.find("EngineSettings"))
        for p in plugins:
            self.assertEqual(p.find("Data/Active").text, "Yes")

    def test_missing_plugins_skip_optional_steps_and_required_chains(self):
        out = tempfile.mkdtemp(prefix="soundjam-chains-")
        res = run(URIS_CALF_ONLY, out)
        files = sorted(f for f in os.listdir(out) if f.endswith(".carxp"))
        self.assertIn("hall-reverb.carxp", files)             # Calf Reverb is an accepted fallback
        self.assertIn("compressor.carxp", files)
        self.assertNotIn("guitar-crunch.carxp", files)        # no amp -> no guitar chain
        self.assertIn("SKIP", res.stdout)

    def test_no_plugins_returns_nonzero(self):
        out = tempfile.mkdtemp(prefix="soundjam-chains-")
        res = run("# nothing installed\n", out)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual([f for f in os.listdir(out) if f.endswith(".carxp")], [])

    def test_chain_visualizer_reads_generated_file(self):
        sys.path.insert(0, os.path.join(HERE, "..", "app"))
        os.environ.setdefault("SOUNDJAM_DEMO", "1")
        from PySide6.QtWidgets import QApplication
        _ = QApplication.instance() or QApplication([])
        from visualizer import ChainVisualizer
        out = tempfile.mkdtemp(prefix="soundjam-chains-")
        run(URIS_FULL, out)
        blocks = ChainVisualizer.blocks_from_carxp(os.path.join(out, "guitar-lead.carxp"))
        self.assertEqual(blocks, ["Distortion", "Amp", "Delay"])   # lean: the amp's own cabinet, reverb from the FX page


if __name__ == "__main__":
    unittest.main()
