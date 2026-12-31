"""make-sfz.py must turn a folder of pitch-named samples into a playable SFZ."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "make-sfz.py")


def make_files(folder: Path, names: list[str]) -> None:
    for n in names:
        (folder / n).write_bytes(b"RIFF fake")


class MakeSfz(unittest.TestCase):
    def test_pitched_samples_get_key_ranges_layers_and_round_robins(self):
        d = Path(tempfile.mkdtemp(prefix="sj-sfz-"))
        make_files(d, ["omni_C3.wav", "omni_G3.wav", "omni_C4_rr1.wav", "omni_C4_rr2.wav",
                       "omni_C4_f_rr1.wav", "omni_C4_f_rr2.wav", "omni_E4.flac", "readme.txt"])
        res = subprocess.run([sys.executable, SCRIPT, str(d), "--name", "Omni Test"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        sfz = (d / "omni-test.sfz").read_text()
        self.assertIn("pitch_keycenter=48", sfz)            # C3
        self.assertIn("pitch_keycenter=55", sfz)            # G3
        self.assertIn("pitch_keycenter=60", sfz)
        self.assertIn("pitch_keycenter=64", sfz)
        self.assertIn("seq_length=2 seq_position=1", sfz)   # round robins
        self.assertIn("seq_length=2 seq_position=2", sfz)
        self.assertIn("lovel=", sfz)                        # two velocity layers at C4
        self.assertNotIn("readme", sfz)
        # key ranges tile the keyboard without gaps: lowest region starts at lokey 21
        self.assertIn("lokey=21", sfz)
        self.assertIn("hikey=108", sfz)

    def test_unpitched_one_shots_go_chromatic(self):
        d = Path(tempfile.mkdtemp(prefix="sj-sfz-"))
        make_files(d, ["Cmaj.wav", "Dmin.wav", "Emin.wav"])
        res = subprocess.run([sys.executable, SCRIPT, str(d), "--one-shot", "-o", str(d / "chords.sfz")],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        sfz = (d / "chords.sfz").read_text()
        self.assertIn("loop_mode=one_shot", sfz)
        self.assertIn("pitch_keycenter=36 lokey=36 hikey=36", sfz)
        self.assertIn("pitch_keycenter=38 lokey=38 hikey=38", sfz)

    def test_empty_folder_fails(self):
        d = Path(tempfile.mkdtemp(prefix="sj-sfz-"))
        res = subprocess.run([sys.executable, SCRIPT, str(d)], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)


class Ds2Sfz(unittest.TestCase):
    def test_decent_sampler_preset_converts(self):
        d = Path(tempfile.mkdtemp(prefix="sj-ds-"))
        (d / "Samples").mkdir()
        preset = d / "Keyboard.dspreset"
        preset.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<DecentSampler minVersion="1.0.0">
  <groups attack="0.000" decay="0" sustain="1.0" release="0.1" volume="1" ampVelTrack="0">
    <group tags="monophonic">
      <sample loNote="36" hiNote="36" rootNote="36" path="Samples/Keyboard_1C.wav" pitchKeyTrack="0"
              end="564074" loopEnabled="1" loopCrossfade="10" loopEnd="564030" loopStart="445" />
      <sample loNote="37" hiNote="38" rootNote="C#2" path="Samples/Keyboard_1Cs.wav" loVel="1" hiVel="64" />
    </group>
  </groups>
</DecentSampler>""")
        script = os.path.join(HERE, "..", "scripts", "ds2sfz.py")
        res = subprocess.run([sys.executable, script, str(preset)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        sfz = (d / "Keyboard.sfz").read_text()
        self.assertIn("ampeg_release=0.100", sfz)
        self.assertIn("amp_veltrack=0", sfz)
        self.assertIn("polyphony=1", sfz)
        self.assertIn("sample=Samples/Keyboard_1C.wav", sfz)
        self.assertIn("pitch_keycenter=36 lokey=36 hikey=36", sfz)
        self.assertIn("loop_mode=loop_continuous", sfz)
        self.assertIn("loop_start=445", sfz)
        self.assertIn("loop_crossfade=0.010", sfz)
        self.assertIn("pitch_keycenter=37 lokey=37 hikey=38", sfz)   # C#2 = 37
        self.assertIn("lovel=1 hivel=64", sfz)


if __name__ == "__main__":
    unittest.main()
