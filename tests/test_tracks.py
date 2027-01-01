"""tracks.py: WAV files, the song model and library, EQ/pan/gain, master effects, mixdown and export."""
import json
import math
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("SOUNDJAM_DEMO", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

import tracks as tr  # noqa: E402

HAVE_SCIPY = tr.sosfilt is not None


def sine(hz, frames, rate=48000, amp=0.5):
    t = np.arange(frames) / rate
    x = (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)
    return np.stack([x, x], axis=1)


def rms(x):
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64))))


class TempLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get("SOUNDJAM_LIBRARY_DIR")
        os.environ["SOUNDJAM_LIBRARY_DIR"] = self.tmp.name

    def tearDown(self):
        if self._env is None:
            os.environ.pop("SOUNDJAM_LIBRARY_DIR", None)
        else:
            os.environ["SOUNDJAM_LIBRARY_DIR"] = self._env
        self.tmp.cleanup()


@unittest.skipUnless(np is not None, "numpy not installed")
class WavIO(TempLibrary):
    def test_float32_roundtrip_is_memory_mapped(self):
        p = Path(self.tmp.name) / "a.wav"
        data = (np.random.RandomState(1).rand(1000, 2).astype(np.float32) - 0.5)
        with tr.WavWriter(p) as w:
            w.write(data[:300])
            w.write(data[300:])
        info = tr.wav_info(p)
        self.assertEqual((info["rate"], info["channels"], info["frames"], info["bits"], info["float"]), (48000, 2, 1000, 32, True))
        back, rate = tr.read_wav(p)
        self.assertIsInstance(back, np.memmap)
        self.assertEqual(rate, 48000)
        np.testing.assert_array_equal(np.asarray(back), data)

    def test_mono_input_is_written_as_stereo(self):
        p = Path(self.tmp.name) / "m.wav"
        with tr.WavWriter(p) as w:
            w.write(np.linspace(-1, 1, 50, dtype=np.float32))
        back, _ = tr.read_wav(p)
        self.assertEqual(back.shape, (50, 2))
        np.testing.assert_array_equal(back[:, 0], back[:, 1])

    def test_pcm24_and_pcm16_decode(self):
        p24 = Path(self.tmp.name) / "p24.wav"
        data = np.array([[0.5, -0.5], [0.999, -1.0], [0.0, 0.25]], dtype=np.float32)
        tr.write_pcm24(p24, [data])
        info = tr.wav_info(p24)
        self.assertEqual((info["bits"], info["float"], info["frames"]), (24, False, 3))
        back, _ = tr.read_wav(p24)
        np.testing.assert_allclose(back, data, atol=2e-7)
        # a 16-bit file made by hand (what a DAW or a phone would hand us)
        p16 = Path(self.tmp.name) / "p16.wav"
        ints = np.array([[16384, -16384], [32767, -32768]], dtype="<i2")
        p16.write_bytes(tr.wav_header(44100, 2, 2, float_fmt=False, bits=16) + ints.tobytes())
        back, rate = tr.read_wav(p16)
        self.assertEqual(rate, 44100)
        np.testing.assert_allclose(back, ints.astype(np.float32) / 32768.0)

    def test_not_a_wav(self):
        p = Path(self.tmp.name) / "x.wav"
        p.write_bytes(b"hello world, not a wav")
        with self.assertRaises(ValueError):
            tr.wav_info(p)


class Model(TempLibrary):
    def test_new_song_list_star_rename_delete(self):
        s1 = tr.new_song({}, None, mode="loop", bpm=100)
        s2 = tr.new_song({}, "My Jam", mode="song", bpm=90, beats_per_bar=3)
        s2.updated = "2999-01-01T00:00:00.000"      # unmistakably the newer one
        s2.save()
        self.assertEqual(s1.title, "Demo 1")
        self.assertTrue((s1.folder / "song.json").exists())
        self.assertTrue(s2.folder.name.endswith("-my-jam"))
        songs = tr.list_songs({})
        self.assertEqual([s.title for s in songs], ["My Jam", "Demo 1"])          # newest first
        s1.starred = True
        s1.save()
        self.assertEqual([s.title for s in tr.list_songs({})], ["Demo 1", "My Jam"])   # starred first
        s2.title = "Renamed"
        s2.save()
        self.assertEqual(tr.Song.load(s2.folder).title, "Renamed")
        tr.delete_song(s2)
        self.assertEqual([s.title for s in tr.list_songs({})], ["Demo 1"])

    def test_tracks_naming_limit_and_persistence(self):
        s = tr.new_song({}, "T")
        a = s.add_track(None, s.new_track_file("Drums 1"), "drums", "instrument", frames=10)
        b = s.add_track(None, s.new_track_file("Drums 2"), "drums", frames=20)
        c = s.add_track(None, s.new_track_file("Keys 1"), "keys", frames=30)
        self.assertEqual([t.name for t in s.tracks], ["Drums 1", "Drums 2", "Keys 1"])
        self.assertEqual(a.file, "01-drums-1.wav")
        self.assertEqual(c.file, "03-keys-1.wav")
        for i in range(tr.MAX_TRACKS - 3):
            s.add_track(None, s.new_track_file(f"x{i}"), "line")
        with self.assertRaises(tr.TracksFull):
            s.add_track(None, "zz.wav")
        a.gain_db, a.pan, a.eq = -6.0, 0.5, tr.EQ(low=3, mid=-2, high=0)
        a.mute = True
        s.save()
        back = tr.Song.load(s.folder)
        ta = back.get(a.id)
        self.assertEqual((ta.gain_db, ta.pan, ta.eq.low, ta.eq.mid, ta.mute), (-6.0, 0.5, 3.0, -2.0, True))
        self.assertTrue(back.remove_track(b.id, delete_file=False))
        self.assertEqual(len(back.tracks), tr.MAX_TRACKS - 1)
        back.move_track(c.id, -1)
        self.assertEqual(back.tracks[0].id, c.id)

    def test_timeline_maths(self):
        self.assertEqual(tr.loop_frames(100, 4, 2), 230400)
        self.assertEqual(tr.loop_frames(120, 3, 1), 72000)
        s = tr.Song(Path(self.tmp.name) / "s", "s", mode="loop", bpm=100, measures=2)
        self.assertEqual(s.cycle_frames, 230400)
        self.assertEqual(s.length(), 230400)
        s.mode = "song"
        s.tracks = [tr.Track("a", "A", "a.wav", offset=0, frames=48000 * 10), tr.Track("b", "B", "b.wav", offset=48000 * 5, frames=48000 * 8)]
        self.assertEqual(s.length(), 48000 * 13)
        s.start, s.end = 48000, 48000 * 12
        self.assertEqual(s.length(), 48000 * 11)
        self.assertEqual(s.duration(), "0:11")
        self.assertEqual(tr.fmt_duration(48000 * 125), "2:05")

    def test_solo_and_mute(self):
        s = tr.Song(Path(self.tmp.name) / "s", "s")
        a, b = tr.Track("a", "A", "a.wav"), tr.Track("b", "B", "b.wav")
        s.tracks = [a, b]
        self.assertTrue(s.audible(a) and s.audible(b))
        b.solo = True
        self.assertFalse(s.audible(a))
        self.assertTrue(s.audible(b))
        b.mute = True
        self.assertFalse(s.audible(b))

    def test_load_is_tolerant(self):
        f = Path(self.tmp.name) / "weird"
        f.mkdir()
        (f / "song.json").write_text(json.dumps({"title": "W", "mode": "nonsense", "tracks": [{"name": "only a name"}],
                                                 "master": {"reverb": "hall"}}), encoding="utf-8")
        s = tr.Song.load(f)
        self.assertEqual((s.mode, s.bpm, s.tracks[0].name, s.master["reverb"], s.master["echo"]), ("loop", 100.0, "only a name", "hall", "off"))
        self.assertEqual(tr.describe_master(s.master), "Hall 25%")
        self.assertEqual(tr.describe_master({}), "no master effects")
        self.assertEqual(tr.EQ.from_dict({"low": 40}).low, 12.0)
        self.assertEqual(tr.EQ(low=2).describe(), "Lo +2")


@unittest.skipUnless(np is not None, "numpy not installed")
class DSP(unittest.TestCase):
    def test_pan_and_gain(self):
        self.assertEqual(tr.pan_gains(0), (1.0, 1.0))
        self.assertEqual(tr.pan_gains(-1), (1.0, 0.0))
        self.assertEqual(tr.pan_gains(1), (0.0, 1.0))
        self.assertAlmostEqual(tr.pan_gains(0.5)[0], 0.5)
        d = tr.TrackDSP(tr.Track("a", "A", "a.wav", gain_db=-6.0206, pan=-1.0))
        y = d.process(np.ones((10, 2), np.float32))
        self.assertAlmostEqual(float(y[0, 0]), 0.5, places=3)
        self.assertEqual(float(y[0, 1]), 0.0)

    @unittest.skipUnless(HAVE_SCIPY, "scipy not installed")
    def test_eq_bands_do_what_the_labels_say(self):
        n = 48000
        for eq, hz_boosted, hz_flat in ((tr.EQ(low=12), 60, 8000), (tr.EQ(high=12), 12000, 100), (tr.EQ(mid=12), 1200, 60)):
            d = tr.TrackDSP(tr.Track("a", "A", "a.wav", eq=eq))
            boosted = d.process(sine(hz_boosted, n))[n // 2:]
            d = tr.TrackDSP(tr.Track("a", "A", "a.wav", eq=eq))
            flat = d.process(sine(hz_flat, n))[n // 2:]
            ref = rms(sine(hz_flat, n)[n // 2:])
            self.assertGreater(20 * math.log10(rms(boosted) / ref), 9.0, eq)
            self.assertLess(abs(20 * math.log10(rms(flat) / ref)), 1.5, eq)
        self.assertIsNone(tr.eq_sos(tr.EQ()))

    def test_block_reads_pad_and_wrap(self):
        data = np.stack([np.arange(100, dtype=np.float32)] * 2, axis=1)
        t = tr.Track("a", "A", "a.wav", offset=0, frames=100)
        np.testing.assert_array_equal(tr.read_span(data, -3, 5)[:, 0], [0, 0, 0, 0, 1])
        np.testing.assert_array_equal(tr.read_span(data, 98, 4)[:, 0], [98, 99, 0, 0])
        blk = tr.track_block(t, data, 95, 10, cycle=100)
        np.testing.assert_array_equal(blk[:, 0], [95, 96, 97, 98, 99, 0, 1, 2, 3, 4])
        t.offset = 10                                   # song mode: the file starts at timeline frame 10
        np.testing.assert_array_equal(tr.track_block(t, data, 8, 4)[:, 0], [0, 0, 0, 1])


@unittest.skipUnless(np is not None, "numpy not installed")
class Effects(unittest.TestCase):
    def test_compressor_squashes_loud_and_leaves_quiet(self):
        c = tr.Compressor("hard")
        loud = c.process(sine(440, 24000, amp=1.0))
        self.assertLess(float(np.abs(loud[-4000:]).max()), 0.4)
        c = tr.Compressor("hard")
        quiet = c.process(sine(440, 24000, amp=0.01))
        self.assertAlmostEqual(float(np.abs(quiet[-4000:]).max()) / 0.01, tr.db_to_gain(6.0), places=1)

    def test_echo_repeats_an_impulse(self):
        e = tr.Echo("digital", 100, 50, 100)
        x = np.zeros((48000, 2), np.float32)
        x[0] = 1.0
        y = e.process(x)
        self.assertEqual(float(y[0, 0]), 1.0)
        self.assertAlmostEqual(float(y[4800, 0]), 1.0, places=5)
        self.assertAlmostEqual(float(y[9600, 0]), 0.5, places=5)
        self.assertGreater(e.tail, 4800)
        p = tr.Echo("pingpong", 100, 50, 100)
        x[0] = [1.0, 0.0]
        y = p.process(x)
        self.assertAlmostEqual(float(y[4800, 0]), 1.0, places=5)   # the first repeat is the dry-delayed copy
        self.assertAlmostEqual(float(y[9600, 1]), 0.5, places=5)   # the feedback crosses to the other side

    def test_reverb_has_a_decaying_tail(self):
        for kind in ("room", "hall", "spring"):
            r = tr.Reverb(kind, 2.0, 50)
            x = np.zeros((48000 * 2, 2), np.float32)
            x[100] = 1.0
            y = r.process(x[:48000])
            y2 = r.process(x[48000:])
            self.assertFalse(np.isnan(y).any() or np.isnan(y2).any())
            self.assertLess(float(np.abs(y).max()), 2.0)
            early, late, later = rms(y[4800:24000]), rms(y[24000:48000]), rms(y2)
            self.assertGreater(early, 0.0, kind)
            self.assertGreater(early, late, kind)
            self.assertGreater(late, later, kind)
            self.assertGreater(r.tail, 48000)

    def test_master_chain_from_dict(self):
        m = tr.MasterChain({"compressor": "gentle", "echo": "tape", "reverb": "plate", "gain_db": -3})
        self.assertEqual([type(s).__name__ for s in m.stages], ["Compressor", "Echo", "Reverb"])
        y = m.process(sine(440, 4096))
        self.assertEqual(y.shape, (4096, 2))
        self.assertFalse(tr.MasterChain({}).active)


@unittest.skipUnless(np is not None, "numpy not installed")
class Render(TempLibrary):
    def make_song(self, mode="loop"):
        s = tr.new_song({}, "R", mode=mode, bpm=120, beats_per_bar=4, measures=1)   # one cycle = 96000 frames
        cyc = s.cycle_frames
        a = s.add_track("A", "a.wav", "drums", frames=cyc)
        with tr.WavWriter(s.path_of(a)) as w:
            w.write(np.full((cyc, 2), 0.25, np.float32))
        b = s.add_track("B", "b.wav", "keys", frames=cyc // 2)
        with tr.WavWriter(s.path_of(b)) as w:
            w.write(np.full((cyc // 2, 2), 0.25, np.float32))
        s.save()
        return s, a, b

    def test_loop_mix_repeats_and_respects_mute(self):
        s, a, b = self.make_song()
        res = tr.render_song(s, s.folder / "mix.wav", with_master=False, loop_repeats=2)
        self.assertEqual(res["frames"], 2 * s.cycle_frames)
        data, _ = tr.read_wav(res["path"])
        self.assertAlmostEqual(float(data[10, 0]), 0.5, places=5)                       # both tracks
        self.assertAlmostEqual(float(data[s.cycle_frames // 2 + 10, 0]), 0.25, places=5)  # B is only half a cycle long
        self.assertAlmostEqual(float(data[s.cycle_frames + 10, 1]), 0.5, places=5)      # second repeat
        b.mute = True
        res = tr.render_song(s, s.folder / "mix2.wav", with_master=False, loop_repeats=1)
        data, _ = tr.read_wav(res["path"])
        self.assertAlmostEqual(float(data[10, 0]), 0.25, places=5)
        self.assertAlmostEqual(res["peak"], 0.25, places=5)

    def test_song_mode_trim_and_tail(self):
        s, a, b = self.make_song("song")
        b.offset = 48000
        s.start, s.end = 24000, 24000 + 60000
        s.save()
        res = tr.render_song(s, s.folder / "mix.wav", with_master=False)
        self.assertEqual(res["frames"], 60000)
        data, _ = tr.read_wav(res["path"])
        self.assertAlmostEqual(float(data[0, 0]), 0.25, places=5)          # only A before B starts at 48000
        self.assertAlmostEqual(float(data[48000 - 24000 + 5, 0]), 0.5, places=5)
        s.master["echo"], s.master["echo_mix"] = "digital", 50
        res = tr.render_song(s, s.folder / "mix-echo.wav", with_master=True)
        self.assertGreater(res["frames"], 60000)                           # the echo tail is rendered

    def test_export_writes_24bit_mix_and_stems(self):
        s, a, b = self.make_song()
        a.gain_db = 12.0                                                   # 0.25 * 4 = 1.0 plus B -> clips
        s.save()
        out = tr.export_song(s, fmt="wav", stems=True, loop_repeats=1)
        names = sorted(p.name for p in out["files"])
        self.assertEqual(names, ["r - 01 a.wav", "r - 02 b.wav", "r - mix.wav"])
        info = tr.wav_info(s.folder / "Export" / "r - mix.wav")
        self.assertEqual((info["bits"], info["float"], info["frames"]), (24, False, s.cycle_frames))
        mix, _ = tr.read_wav(s.folder / "Export" / "r - mix.wav")
        self.assertLessEqual(float(np.abs(mix).max()), 0.9901)
        self.assertTrue(any("over full scale" in n for n in out["notes"]))
        self.assertTrue((s.folder / "Export" / "README.txt").exists())
        stem, _ = tr.read_wav(s.folder / "Export" / "r - 02 b.wav")
        self.assertAlmostEqual(float(stem[5, 0]), 0.25, places=5)
        self.assertEqual(len(stem), s.cycle_frames)

    def test_flac_without_ffmpeg_falls_back_to_wav(self):
        s, *_ = self.make_song()
        real = tr.shutil.which
        tr.shutil.which = lambda name: None
        try:
            out = tr.export_song(s, fmt="flac", stems=False)
        finally:
            tr.shutil.which = real
        self.assertTrue(out["files"][0].name.endswith(".wav"))
        self.assertTrue(any("FLAC needs ffmpeg" in n for n in out["notes"]))




@unittest.skipUnless(np is not None, "numpy not installed")
class MixerBuses(unittest.TestCase):
    def test_tracks_buses_sends_and_master(self):
        m = tr.Mixer()
        a = tr.Track("a", "A", "a.wav", gain_db=0, bus="a")
        b = tr.Track("b", "B", "b.wav", gain_db=-6.0206, bus="master")
        m.set_track("a", a)
        m.set_track("b", b)
        x = np.full((1024, 2), 0.2, np.float32)
        out = m.process({"a": x, "b": x}, 1024)
        self.assertAlmostEqual(float(out[500, 0]), 0.2 + 0.1, places=4)
        m.set_buses({"a": {"gain_db": -6.0206}})
        out = m.process({"a": x, "b": x}, 1024)
        self.assertAlmostEqual(float(out[500, 0]), 0.1 + 0.1, places=4)
        # an echo send: the repeat of an impulse shows up D frames later, only from the sending track
        m = tr.Mixer()
        m.set_master({"echo": "digital", "echo_time_ms": 100, "echo_feedback": 0, "echo_mix": 0})
        m.set_track("a", tr.Track("a", "A", "a.wav", send_echo=100))
        m.set_track("b", tr.Track("b", "B", "b.wav", send_echo=0))
        imp = np.zeros((9600, 2), np.float32)
        imp[0] = 1.0
        out = m.process({"a": imp, "b": imp}, 9600)
        self.assertAlmostEqual(float(out[0, 0]), 2.0, places=5)
        self.assertAlmostEqual(float(out[4800, 0]), 1.0, places=5)       # one echo (track a's), not two
        self.assertGreaterEqual(m.tail, 4800)
        # a master compressor squashes, bypass_master removes everything after the buses
        m.set_master({"compressor": "hard", "echo": "off"})
        loud = np.full((24000, 2), 1.0, np.float32)
        y = m.process({"a": loud}, 24000)
        self.assertLess(float(np.abs(y[-2000:]).max()), 0.5)
        m.bypass_master = True
        y = m.process({"a": loud}, 24000)
        self.assertAlmostEqual(float(y[-1, 0]), 1.0, places=5)
        self.assertFalse(m.active)
        # a track compressor is an insert: stem() keeps it, sends do not
        m = tr.Mixer()
        m.set_track("a", tr.Track("a", "A", "a.wav", comp="limit"))
        st = m.stem("a", loud)
        self.assertLess(float(np.abs(st[-2000:]).max()), 0.7)
        m.set_track("a", tr.Track("a", "A", "a.wav", comp="off"))
        self.assertIsNone(m.tracks["a"]["comp"])

    def test_track_block_rotates_loops_and_allows_negative_offsets(self):
        data = np.stack([np.arange(100, dtype=np.float32)] * 2, axis=1)
        t = tr.Track("a", "A", "a.wav", offset=10, frames=100)
        np.testing.assert_array_equal(tr.track_block(t, data, 0, 5, cycle=100)[:, 0], [90, 91, 92, 93, 94])
        t.offset = -10
        np.testing.assert_array_equal(tr.track_block(t, data, 0, 3, cycle=100)[:, 0], [10, 11, 12])
        short = data[:50]
        t.offset = 0
        blk = tr.track_block(t, short, 45, 10, cycle=100)
        np.testing.assert_array_equal(blk[:, 0], [45, 46, 47, 48, 49, 0, 0, 0, 0, 0])

    def test_song_round_trips_buses_and_track_sends(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SOUNDJAM_LIBRARY_DIR"] = tmp
            try:
                s = tr.new_song({}, "B")
                t = s.add_track("V", "v.wav", "mic")
                t.comp, t.send_reverb, t.bus = "gentle", 40, "b"
                s.buses["b"].update({"name": "Vocals", "comp": "medium", "send_echo": 10})
                s.save()
                back = tr.Song.load(s.folder)
                tb = back.tracks[0]
                self.assertEqual((tb.comp, tb.send_reverb, tb.bus), ("gentle", 40.0, "b"))
                self.assertEqual((back.buses["b"]["name"], back.buses["b"]["comp"], back.buses["a"]["name"]), ("Vocals", "medium", "Bus A"))
                self.assertEqual(tr.Track.from_dict({"bus": "zz", "comp": "nope"}).bus, "master")
            finally:
                os.environ.pop("SOUNDJAM_LIBRARY_DIR", None)


class UsbSticks(unittest.TestCase):
    def test_lsblk_parse(self):
        import usbdrive
        data = {"blockdevices": [
            {"name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "tran": "nvme", "rm": False, "hotplug": False,
             "children": [{"name": "nvme0n1p2", "path": "/dev/nvme0n1p2", "type": "part", "fstype": "ext4", "label": None,
                           "size": "465G", "mountpoint": "/"}]},
            {"name": "sdb", "path": "/dev/sdb", "type": "disk", "tran": "usb", "rm": True, "hotplug": True,
             "children": [{"name": "sdb1", "path": "/dev/sdb1", "type": "part", "fstype": "vfat", "label": "LUKE",
                           "size": "14.9G", "mountpoint": None},
                          {"name": "sdb2", "path": "/dev/sdb2", "type": "part", "fstype": None, "label": None,
                           "size": "1M", "mountpoint": None}]},
        ]}
        sticks = usbdrive.parse_lsblk(data)
        self.assertEqual([s["path"] for s in sticks], ["/dev/sdb1"])
        self.assertEqual(sticks[0]["label"], "LUKE")
        self.assertIn("LUKE", usbdrive.describe(sticks[0]))
        self.assertEqual(sticks[0]["mountpoint"], "")


if __name__ == "__main__":
    unittest.main()
