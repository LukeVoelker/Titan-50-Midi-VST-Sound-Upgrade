"""tracks_session.py with a fake client: takes become tracks, re-record, discard, song mode, sources."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("SOUNDJAM_DEMO", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

import looper as lp  # noqa: E402
import tracks as tr  # noqa: E402
import tracks_session as ts  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    def from_mono(self, m):
        return m


class FakeClient:
    """Records every command; the test fires the engine's events by hand."""

    def __init__(self):
        self.calls = []
        self.ready = True
        self.alive = True
        self.rt = 5000
        self.rt_measured = True
        self.clock = FakeClock()
        self.on_event = None

    def _c(self, _name, *a, **kw):
        self.calls.append((_name, a, kw))
        return True

    def start(self, *a, **kw): return True
    def shutdown(self): self.alive = False
    def calibrate(self, *a, **kw): return self._c("calibrate")
    def links(self, ports): return self._c("links", ports)
    def load(self, tid, path, **kw): return self._c("load", tid, str(path), **kw)
    def unload(self, tid): return self._c("unload", tid)
    def mix(self, tid, **kw): return self._c("mix", tid, **kw)
    def set_loop(self, frames): return self._c("set_loop", frames)
    def buses(self, buses): return self._c("buses", buses)
    def master(self, master): return self._c("master", master)
    def set_region(self, s, e): return self._c("set_region", s, e)
    def play(self, frm=0, at=None): return self._c("play", frm, at)
    def stop(self): return self._c("stop")
    def record(self, tid, path, frm=0, frames=0, at=None): return self._c("record", tid, str(path), frm, frames, at)
    def record_stop(self): return self._c("record_stop")

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class FakeEngineManager:
    def __init__(self, kind="drums"):
        self.current_kit = {"type": kind, "name": "x"}

    def output_ports(self):
        return {"left": [101], "right": [102]}


_CONFIG_BEFORE: dict = {}


def make_session(tmp, mode="loop"):
    import config
    _CONFIG_BEFORE.setdefault("dir", config.CONFIG_DIR)           # put back by restore_config() (other test modules
    _CONFIG_BEFORE.setdefault("env", os.environ.get("SOUNDJAM_CONFIG_DIR"))   # start child processes from it)
    os.environ["SOUNDJAM_LIBRARY_DIR"] = tmp
    os.environ["SOUNDJAM_CONFIG_DIR"] = str(Path(tmp) / "cfg")
    config.CONFIG_DIR = Path(tmp) / "cfg"
    settings = {"looper": {"bpm": 120, "measures": 1, "beats_per_bar": 4}}
    click = type("C", (), {"beat": lambda *a, **k: None, "stop": lambda *a: None})()
    L = lp.Looper(None, click, settings)
    L._save = lambda: None
    L._ensure_thread = lambda: None
    msgs = []
    sess = ts.TracksSession(settings, L, FakeEngineManager(), fake=True, on_message=msgs.append)
    client = FakeClient()
    sess.client = client
    sess.started = True
    sess.available = True
    L.audio = sess
    L.clock = client.clock.now
    L.mono_to_clock = client.clock.from_mono
    sess._open_current()
    if mode != "loop":
        sess.set_mode(mode)
    return sess, L, client, msgs, settings


def tearDownModule():
    """Leave config as the other test modules found it."""
    import config
    if _CONFIG_BEFORE:
        config.CONFIG_DIR = _CONFIG_BEFORE["dir"]
        if _CONFIG_BEFORE["env"] is None:
            os.environ.pop("SOUNDJAM_CONFIG_DIR", None)
        else:
            os.environ["SOUNDJAM_CONFIG_DIR"] = _CONFIG_BEFORE["env"]


def write_take(path, frames):
    with tr.WavWriter(path, tr.RATE) as w:
        w.write(np.full((frames, 2), 0.1, np.float32))


@unittest.skipUnless(np is not None, "numpy not installed")
class LoopTakes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = self.tmpdir.name
        self._env = {k: os.environ.get(k) for k in ("SOUNDJAM_LIBRARY_DIR", "SOUNDJAM_CONFIG_DIR")}

    def tearDown(self):
        for k, v in self._env.items():                 # put back what other test modules rely on
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmpdir.cleanup()

    def test_count_in_take_becomes_a_track_and_the_song_is_saved(self):
        sess, L, client, msgs, settings = make_session(self.tmp)
        song = sess.song
        self.assertTrue(song.is_loop)
        self.assertEqual(song.cycle_frames, 96000)
        self.assertEqual([c[0] for c in client.calls][:4], ["set_loop", "set_region", "buses", "master"])
        L.record()                                      # count-in: the take starts one bar later
        self.assertEqual(L.state, lp.LoopState.COUNT_IN)
        rec = client.named("record")
        self.assertEqual(len(rec), 1)
        tid, path, frm, frames, at = rec[0][1]
        self.assertEqual((frm, frames), (0, 96000))
        self.assertAlmostEqual(at, 1000.0 + L.bar_len)
        self.assertIn(tid, sess.pending)
        # the engine finishes the take
        write_take(path, 96000)
        client.clock.t += 5
        sess._on_event({"ev": "recorded", "id": tid, "path": path, "frames": 96000, "offset": 0})
        self.assertEqual(len(song.tracks), 1)
        t = song.tracks[0]
        self.assertEqual((t.id, t.name, t.instrument, t.frames, t.source), (tid, "Drums 1", "drums", 96000, "instrument"))
        self.assertTrue(tr.Song.load(song.folder).tracks)
        self.assertTrue(L.has_loop)
        self.assertEqual(client.named("mix")[-1][1][0], tid)
        self.assertEqual(settings["tracks"]["current"], song.id)
        # tempo locked now, a second layer snaps to the cycle (from 0, frames = cycle)
        self.assertFalse(L.set_measures(2))
        L.stop()
        L.record()
        tid2 = client.named("record")[-1][1][0]
        self.assertNotEqual(tid2, tid)
        write_take(client.named("record")[-1][1][1], 96000)
        sess._on_event({"ev": "recorded", "id": tid2, "path": client.named("record")[-1][1][1], "frames": 96000, "offset": 0})
        self.assertEqual([t.name for t in song.tracks], ["Drums 1", "Drums 2"])

    def test_rerecord_replaces_audio_and_keeps_settings(self):
        sess, L, client, msgs, _ = make_session(self.tmp)
        L.record()
        tid, path = client.named("record")[-1][1][:2]
        write_take(path, 96000)
        sess._on_event({"ev": "recorded", "id": tid, "path": path, "frames": 96000, "offset": 0})
        sess.set_track(tid, name="Kick pattern", gain_db=-3, pan=0.5, eq={"low": 2})
        t = sess.song.get(tid)
        self.assertEqual((t.name, t.gain_db, t.pan, t.eq.low), ("Kick pattern", -3.0, 0.5, 2.0))
        mix = client.named("mix")[-1][2]
        self.assertEqual((mix["gain_db"], mix["eq"]["low"], mix["name"]), (-3.0, 2.0, "Kick pattern"))
        L.stop()
        sess.rerecord(tid)
        L.record()
        rec = client.named("record")[-1][1]
        self.assertEqual(rec[0], tid, "the same engine id: the new audio replaces the old")
        self.assertNotEqual(rec[1], path)
        write_take(rec[1], 96000)
        sess._on_event({"ev": "recorded", "id": tid, "path": rec[1], "frames": 96000, "offset": 0})
        t = sess.song.get(tid)
        self.assertEqual((t.name, t.gain_db, t.file), ("Kick pattern", -3.0, Path(rec[1]).name))
        self.assertFalse(Path(path).exists(), "the old take is deleted")
        self.assertEqual(len(sess.song.tracks), 1)
        sess.set_track(tid, bus="a", comp="gentle", send_reverb=35)
        sess.set_bus("a", name="Drums bus", comp="medium", gain_db=-2)
        self.assertEqual(client.named("buses")[-1][1][0]["a"]["comp"], "medium")
        self.assertEqual((t.bus, t.comp, t.send_reverb), ("a", "gentle", 35.0))
        sess.nudge(tid, 10)
        self.assertEqual(t.offset, 480)
        sess.nudge(tid, -20)
        self.assertEqual(t.offset, -480, "a loop track rotates: small negative offsets stay small")
        self.assertEqual(client.named("mix")[-1][2]["offset"], -480)
        sess.set_master(reverb="plate")
        self.assertEqual(client.named("master")[-1][1][0]["reverb"], "plate")

    def test_stopping_a_loop_take_early_discards_it(self):
        sess, L, client, msgs, _ = make_session(self.tmp)
        L.set_option("count_in", False)
        L.record()
        tid, path = client.named("record")[-1][1][:2]
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        L.stop()
        self.assertTrue(client.named("record_stop"))
        write_take(path, 3000)
        sess._on_event({"ev": "recorded", "id": tid, "path": path, "frames": 3000, "offset": 0})
        self.assertEqual(sess.song.tracks, [])
        self.assertFalse(Path(path).exists())
        self.assertEqual(client.named("unload")[-1][1][0], tid)
        self.assertEqual(L.state, lp.LoopState.IDLE)

    def test_limit_remove_clear_and_mode_switch(self):
        sess, L, client, msgs, _ = make_session(self.tmp)
        song = sess.song
        for i in range(tr.MAX_TRACKS):
            t = song.add_track(None, song.new_track_file(f"t{i}"), "keys", frames=10)
            write_take(song.path_of(t), 10)
        song.save()
        L.layers_changed()
        self.assertFalse(sess.start_take(1000.0, first=False))
        self.assertIn("maximum", msgs[-1])
        sess.remove_track(song.tracks[0].id)
        self.assertEqual(len(song.tracks), tr.MAX_TRACKS - 1)
        self.assertFalse(sess.set_mode("song"))
        self.assertIn("new one", msgs[-1])
        old_file = song.path_of(song.tracks[0])
        L.clear()
        self.assertFalse(old_file.exists(), "the layers are gone")
        self.assertIsNot(sess.song, song)
        self.assertEqual(sess.song.tracks, [])
        self.assertTrue((sess.song.folder / tr.SONG_FILE).exists())
        self.assertTrue(sess.set_mode("song"))
        self.assertTrue(L.free)

    def test_no_capture_links_is_retried_then_said(self):
        """A record stream with nothing linked to it records silence: the engine's answer to the link command is
        read, retried while the instrument's ports come up, and told after that."""
        s, L, fc, msgs, settings = make_session(self.tmp)
        for n in range(1, 4):
            s._on_event({"ev": "links", "n": 0, "note": "nothing to record from"})
            self.assertEqual(s._link_retries, n)
        self.assertEqual(s.link_count, 0)
        self.assertIn("input not connected", s.status_text)
        self.assertEqual(msgs, [])
        s._on_event({"ev": "links", "n": 0, "note": "nothing to record from"})
        self.assertTrue(msgs and "Nothing to record from" in msgs[-1], msgs)
        s._on_event({"ev": "links", "n": 2, "note": "2 links"})
        self.assertEqual((s.link_count, s._link_retries), (2, 0))
        self.assertIn("input 2 links", s.status_text)
        s._on_event({"ev": "stall", "seconds": 0.7, "n": 1})
        self.assertIn("1 input stall", s.status_text)
        time.sleep(0.05)

    def test_source_selection_and_links(self):
        sess, L, client, msgs, settings = make_session(self.tmp)
        srcs = sess.sources()
        self.assertEqual(srcs[0]["key"], "instrument")
        sess.apply_links()
        self.assertEqual(client.named("links")[-1][1][0], {"left": [101], "right": [102]})
        sess.set_source("nonexistent|0")
        self.assertEqual(sess.source_key, "instrument")
        self.assertTrue(any("not found" in m for m in msgs))
        if len(srcs) > 1:
            sess.set_source(srcs[1]["key"])
            self.assertEqual(client.named("links")[-1][1][0], {"left": srcs[1]["left"], "right": srcs[1]["right"]})
            self.assertEqual(sess._take_instrument()[0], "line")
            self.assertEqual(settings["tracks"]["source"], srcs[1]["key"])


@unittest.skipUnless(np is not None, "numpy not installed")
class SongTakes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = self.tmpdir.name
        self._env = {k: os.environ.get(k) for k in ("SOUNDJAM_LIBRARY_DIR", "SOUNDJAM_CONFIG_DIR")}

    def tearDown(self):
        for k, v in self._env.items():                 # put back what other test modules rely on
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmpdir.cleanup()

    def test_free_take_overdub_trim_and_end(self):
        sess, L, client, msgs, _ = make_session(self.tmp, mode="song")
        song = sess.song
        self.assertFalse(song.is_loop)
        self.assertEqual(client.named("set_loop")[-1][1][0], 0)
        L.set_option("count_in", False)
        L.record()
        tid, path, frm, frames, at = client.named("record")[-1][1]
        self.assertEqual((frm, frames), (0, 0))
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        client.clock.t += 10
        self.assertEqual(L.position()[0], 6, "bar 6 after 10 s at 120 BPM (4/4): no wrap in song mode")
        L.stop()
        self.assertTrue(client.named("record_stop"))
        write_take(path, 480000)
        sess._on_event({"ev": "recorded", "id": tid, "path": path, "frames": 480000, "offset": 0})
        self.assertEqual(song.length(), 480000)
        self.assertAlmostEqual(L.song_end, 10.0)
        self.assertEqual(L.state, lp.LoopState.STOPPED)
        # overdub: playback and recording start together at the count-in end
        L.set_option("count_in", True)
        L.record()
        play = client.named("play")[-1]
        rec = client.named("record")[-1][1]
        self.assertEqual(play[1][0], 0)
        self.assertAlmostEqual(play[1][1], rec[4])
        self.assertEqual(rec[2:4], (0, 0))
        L.stop()
        sess._on_event({"ev": "recorded", "id": rec[0], "path": rec[1], "frames": 0, "offset": 0})
        self.assertEqual(len(song.tracks), 1, "an empty overdub is dropped")
        # trim and play: the region goes to the engine, playback from the trim start
        sess.set_trim(start_s=1.0, end_s=6.0)
        self.assertEqual((song.start, song.end), (48000, 288000))
        self.assertEqual(client.named("set_region")[-1][1], (48000, 288000))
        self.assertAlmostEqual(L.play_from, 1.0)
        L.play()
        play = client.named("play")[-1]
        self.assertEqual(play[1][0], 48000)
        self.assertAlmostEqual(play[1][1], client.clock.t + lp.PLAY_DELAY)
        self.assertEqual(L.state, lp.LoopState.PLAYING)
        sess._on_event({"ev": "end", "pos": 288000})
        self.assertEqual(L.state, lp.LoopState.STOPPED)
        self.assertTrue(client.named("stop"))

    def test_library_ops_and_master(self):
        sess, L, client, msgs, _ = make_session(self.tmp, mode="song")
        first = sess.song
        sess.rename("My first demo")
        sess.set_master(reverb="hall", reverb_mix=30)
        self.assertEqual(tr.Song.load(first.folder).master["reverb"], "hall")
        second = sess.new_song(title="Second")
        self.assertIsNot(sess.song, first)
        self.assertEqual(sess.song.title, "Second")
        self.assertTrue(first.folder.exists(), "a renamed song is kept even when empty")
        sess.star(first, True)
        titles = [(s.title, s.starred) for s in sess.songs()]
        self.assertEqual(titles[0], ("My first demo", True))
        sess.open_song(first)
        self.assertEqual(sess.song.folder, first.folder)
        self.assertTrue(sess.delete_song(first))
        self.assertFalse(first.folder.exists())
        self.assertIsNone(sess.song, "deleting the open piece does not conjure a look-alike 'Demo N'")
        self.assertIsNotNone(sess.ensure_mode("loop"), "a page asks for one and gets a piece again")
        self.assertNotEqual(sess.song.folder, first.folder)


if __name__ == "__main__":
    unittest.main()
