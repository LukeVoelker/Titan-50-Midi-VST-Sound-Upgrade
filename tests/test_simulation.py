"""
End-to-end simulation of the engine manager against a fake PipeWire + fake
engines (tests/sim). Exercises the real subprocess code paths: kill & swap,
port discovery by PID, pw-link patching, sink hot-plug, crashes, timeouts,
restart-audio and rapid kit switching.

Scenarios that depend on POSIX process groups (SIGTERM ignored -> SIGKILL)
are skipped on Windows; run `scripts/run-tests.sh` on the NUC for those.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.path.join(HERE, "sim")
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, SIM)

STATE = os.path.join(tempfile.mkdtemp(prefix="soundjam-sim-"), "state.json")
os.environ["SOUNDJAM_SIM_STATE"] = STATE
os.environ["SOUNDJAM_SIM_TOOLS"] = os.path.join(SIM, "pwsim.py")
os.environ["SOUNDJAM_SIM_ENGINES"] = os.path.join(SIM, "fake_engine.py")
os.environ["SOUNDJAM_CONFIG_DIR"] = tempfile.mkdtemp(prefix="soundjam-simcfg-")
os.environ.pop("SOUNDJAM_DEMO", None)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import config  # noqa: E402
import engine_manager as em  # noqa: E402
import pipewire as pw  # noqa: E402
import pwsim  # noqa: E402

try:
    import psutil  # type: ignore
except ImportError:
    psutil = None

# the other test modules may have imported with SOUNDJAM_DEMO=1; force the real paths here,
# and put the flags back afterwards (test_tuner and friends rely on demo mode under `discover`)
_DEMO_BEFORE = (config.DEMO, pw.DEMO, em.DEMO)
pw.SIM_TOOLS = os.environ["SOUNDJAM_SIM_TOOLS"]
em.SIM_ENGINES = os.environ["SOUNDJAM_SIM_ENGINES"]


def setUpModule():
    config.DEMO = pw.DEMO = em.DEMO = False


def tearDownModule():
    config.DEMO, pw.DEMO, em.DEMO = _DEMO_BEFORE

POSIX = os.name == "posix"


FILES = tempfile.mkdtemp(prefix="soundjam-simfiles-")


def fake_file(name: str) -> str:
    """Kit files must exist (the manager checks before spawning); content is irrelevant."""
    path = os.path.join(FILES, name)
    if not os.path.exists(path):
        with open(path, "w") as fh:
            fh.write("fake")
    return path


def kit(name="Kit A", engine="sfizz", path="a.sfz", **extra):
    if path and "://" not in str(path):
        path = fake_file(os.path.basename(path))
    k = {"id": name.lower().replace(" ", "-"), "name": name, "engine": engine, "path": path,
         "extra_args": [], "midi_map": {}, "env": {}}
    if engine == "drumgizmo":
        k["midimap"] = fake_file("midimap.xml")
    if engine == "custom":
        k["command"] = ["custom_engine", "--foo"]
    k.update(extra)
    return k


def settings(**over):
    """Fresh defaults for every test (and reset the settings file so nothing leaks)."""
    s = config.deep_merge(config.DEFAULT_SETTINGS, {})
    s["engine_load_timeout_s"] = 6
    s["audio_output"] = "titan"          # the simulation's "stage" uses the Titan as output
    s.update(over)
    config.save_settings(s)
    return s


def family(engine: em.EngineManager, pid: int | None) -> list[int]:
    """The engine pid plus its children (on Windows a venv python.exe is a launcher stub)."""
    return engine._pid_family(pid) if pid else []


def pump(engine: em.EngineManager, seconds: float, tick_every: float = 0.35):
    """Run the Qt event loop and the health timer like the GUI would."""
    end = time.monotonic() + seconds
    nxt = 0.0
    while time.monotonic() < end:
        _app.processEvents()
        if time.monotonic() >= nxt:
            engine.health_tick()
            nxt = time.monotonic() + tick_every
        time.sleep(0.03)


def wait_state(engine: em.EngineManager, wanted, timeout: float = 8.0, tick_every: float = 0.35) -> bool:
    if not isinstance(wanted, (list, tuple, set)):
        wanted = (wanted,)
    end = time.monotonic() + timeout
    nxt = 0.0
    while time.monotonic() < end:
        _app.processEvents()
        if engine.status.state in wanted:
            return True
        if time.monotonic() >= nxt:
            engine.health_tick()
            nxt = time.monotonic() + tick_every
        time.sleep(0.03)
    return engine.status.state in wanted


def wait_for(pred, timeout: float = 8.0, engine: em.EngineManager | None = None) -> bool:
    end = time.monotonic() + timeout
    nxt = 0.0
    while time.monotonic() < end:
        _app.processEvents()
        if pred():
            return True
        if engine is not None and time.monotonic() >= nxt:
            engine.health_tick()
            nxt = time.monotonic() + 0.35
        time.sleep(0.03)
    return pred()


def pid_alive(pid: int) -> bool:
    return psutil is not None and psutil.pid_exists(pid)


class SimBase(unittest.TestCase):
    def setUp(self):
        pwsim.reset(STATE)
        for k in ("SIM_LOAD_DELAY", "SIM_FAIL_LOAD", "SIM_CRASH_AFTER", "SIM_IGNORE_SIGTERM", "SIM_PORTS"):
            os.environ.pop(k, None)
        os.environ["SIM_LOAD_DELAY"] = "0.4"
        self.settings = settings()
        self.engine = em.EngineManager(self.settings)
        self.engine.GRACE_TERM = 1.5
        self.spawned: list[int] = []
        # The tracker is a closure over a list, never a method of the test: a test case is not a QObject, so Qt
        # could not drop a bound-method connection when the test went away, and a status queued from a worker
        # thread landed in a dead test (an access violation that took the whole run down).
        spawned = self.spawned
        self.engine.status_changed.connect(lambda st: spawned.append(st.pid) if st.pid and st.pid not in spawned else None)

    def tearDown(self):
        self.engine.shutdown()
        # nothing we started may survive
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(pid_alive(p) for p in self.spawned):
            time.sleep(0.05)
        leftovers = [p for p in self.spawned if pid_alive(p)]
        for p in leftovers:
            try:
                psutil.Process(p).kill()
            except Exception:
                pass
        self.assertEqual(leftovers, [], "engine processes survived shutdown()")


class StartStopSwap(SimBase):
    def test_start_links_midi_and_stereo_audio_to_titan(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING), self.engine.status.detail)
        links = pwsim.describe_links(STATE)
        self.assertIn(("router:SoundJam_MIDI_Out", "SoundJam_sfizz:input"), links)
        self.assertIn(("SoundJam_sfizz:output_left", "titan:playback_FL"), links)
        self.assertIn(("SoundJam_sfizz:output_right", "titan:playback_FR"), links)
        self.assertEqual(len(links), 3)
        self.assertEqual(pwsim.load_state(STATE)["default_sink"], "titan")
        self.assertIn("Titan 50", self.engine.status.detail)
        self.assertEqual(self.engine.status.warning, "")
        self.assertEqual(self.settings["last_kit"], "kit-a")
        # PIPEWIRE_LATENCY reached the engine
        self.assertTrue(any("PIPEWIRE_LATENCY=128/48000" in ln for ln in self.engine.recent_log()))

    def test_switch_kit_terminates_previous_engine(self):
        self.engine.start_kit(kit("Kit A"))
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pid_a = self.engine.status.pid
        self.engine.start_kit(kit("Kit B", engine="fluidsynth", path="b.sf2"))
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pid_b = self.engine.status.pid
        self.assertNotEqual(pid_a, pid_b)
        self.assertFalse(pid_alive(pid_a), "previous engine still running")
        registered = pwsim.engine_pids(STATE)
        self.assertEqual(len(registered), 1)
        self.assertIn(registered[0], family(self.engine, pid_b))
        links = pwsim.describe_links(STATE)
        self.assertIn(("SoundJam_Sampler:left", "titan:playback_FL"), links)
        self.assertEqual(len(links), 3)

    def test_rapid_switching_leaves_exactly_one_engine(self):
        kits = [kit("Kit A"), kit("Kit B", engine="fluidsynth", path="b.sf2"),
                kit("Kit C", engine="carla", path="http://x/y#z")]
        for i in range(7):
            self.engine.start_kit(kits[i % 3])
            pump(self.engine, 0.12)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12))
        self.assertEqual(self.engine.status.kit_id, kits[6 % 3]["id"])
        pump(self.engine, 1.5)      # let stragglers die
        alive = [p for p in self.spawned if pid_alive(p)]
        self.assertEqual(alive, [self.engine.status.pid])
        registered = pwsim.engine_pids(STATE)
        self.assertEqual(len(registered), 1)
        self.assertIn(registered[0], family(self.engine, self.engine.status.pid))
        self.assertEqual(len(pwsim.describe_links(STATE)), 3)

    def test_stop_and_shutdown(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pid = self.engine.status.pid
        self.engine.stop()
        self.assertEqual(self.engine.status.state, em.EngineState.IDLE)
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 3))
        self.assertEqual(pwsim.engine_pids(STATE), [])


class HotSwap(SimBase):
    def test_same_engine_file_is_reused(self):
        piano = kit("Grand Piano", engine="fluidsynth", path="gm.sf2", midi_map={"program": 0, "bank": 0})
        organ = kit("Rock Organ", engine="fluidsynth", path="gm.sf2", midi_map={"program": 18, "bank": 0})
        self.assertFalse(self.engine.start_kit(piano))
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pid = self.engine.status.pid
        self.assertTrue(self.engine.start_kit(organ), "same soundfont should be hot-swapped")
        self.assertEqual(self.engine.status.state, em.EngineState.RUNNING)
        self.assertEqual(self.engine.status.pid, pid)
        self.assertEqual(self.engine.status.kit_name, "Rock Organ")
        self.assertEqual(self.settings["last_kit"], "rock-organ")
        pump(self.engine, 0.8)
        self.assertTrue(pid_alive(pid))
        # a different file does restart
        other = kit("Other", engine="fluidsynth", path="other.sf2")
        self.assertFalse(self.engine.start_kit(other))
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertNotEqual(self.engine.status.pid, pid)

    def test_carla_presets_never_hot_swap(self):
        a = kit("A", engine="carla", path="http://x/y#a")
        b = kit("B", engine="carla", path="http://x/y#a")
        self.assertFalse(em.EngineManager.same_process(a, b))


class Failures(SimBase):
    def test_load_failure_reports_engine_output(self):
        os.environ["SIM_FAIL_LOAD"] = "1"
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.FAILED))
        self.assertIn("exited with code 3", self.engine.status.detail)
        self.assertIn("could not load", self.engine.status.detail)
        self.assertLess(len(self.engine.status.detail), 260)

    def test_missing_binary(self):
        em.SIM_ENGINES = None
        try:
            self.engine.start_kit(kit(path="x.sfz", engine="sfizz"))
            self.assertTrue(wait_state(self.engine, em.EngineState.FAILED))
            self.assertIn("not installed", self.engine.status.detail)
        finally:
            em.SIM_ENGINES = os.environ["SOUNDJAM_SIM_ENGINES"]

    def test_load_timeout_kills_engine(self):
        os.environ["SIM_LOAD_DELAY"] = "20"
        self.settings["engine_load_timeout_s"] = 1.5
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.FAILED, timeout=10))
        self.assertIn("timed out", self.engine.status.detail)
        pid = self.spawned[-1]
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 4))

    def test_crash_triggers_auto_restart(self):
        os.environ["SIM_CRASH_AFTER"] = "2.0"      # after RUNNING even on Windows, where each sim tool is a slow python spawn
        seen = []
        self.engine.status_changed.connect(lambda st: seen.append((st.state, st.detail)))
        self.engine.start_kit(kit(), show_ui=True)         # with its plugin window open
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertTrue(self.engine.ui_shown)
        first_pid = self.engine.status.pid
        # wait for the crash to be noticed and a new engine to come up
        self.assertTrue(wait_for(lambda: self.engine.status.state == em.EngineState.RUNNING
                                 and self.engine.status.pid != first_pid, timeout=12, engine=self.engine))
        self.assertTrue(any(s == em.EngineState.FAILED and "crashed" in d for s, d in seen))
        self.assertFalse(self.engine.ui_shown)             # the window never pops back up by itself

    def test_crash_budget_exhausted_ends_in_failed(self):
        os.environ["SIM_CRASH_AFTER"] = "2.0"      # well after RUNNING (sim tools are slow on Windows)
        restarts = []
        self.engine.status_changed.connect(lambda st: restarts.append(st.detail) if "restarting" in st.detail else None)
        self.engine.start_kit(kit())
        # up to 3 restarts per minute, then it stays FAILED
        self.assertTrue(wait_for(lambda: self.engine.status.state == em.EngineState.FAILED
                                 and "restarting" not in self.engine.status.detail, timeout=90, engine=self.engine),
                        self.engine.status.detail)
        pump(self.engine, 1.0)
        self.assertEqual(self.engine.status.state, em.EngineState.FAILED)
        self.assertEqual(len(restarts), 3, restarts)
        self.assertIn("restarting (3)", restarts[-1])          # the third quick restart; the next waits 30 s (recovery back-off)

    def test_missing_file_is_reported_before_spawn(self):
        em.SIM_ENGINES = None
        try:
            # engine "exists" only if sfizz_jack is installed; so check the path error path via custom
            k = kit(engine="custom", path=None)
            k["command"] = ["definitely-not-a-real-binary-xyz"]
            self.engine.start_kit(k)
            self.assertTrue(wait_state(self.engine, em.EngineState.FAILED))
            self.assertIn("not installed", self.engine.status.detail)
        finally:
            em.SIM_ENGINES = os.environ["SOUNDJAM_SIM_ENGINES"]

    @unittest.skipUnless(POSIX, "needs POSIX signals / process groups")
    def test_engine_ignoring_sigterm_gets_sigkilled(self):
        os.environ["SIM_IGNORE_SIGTERM"] = "1"
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pid = self.engine.status.pid
        t0 = time.monotonic()
        self.engine.stop()
        self.assertTrue(wait_for(lambda: not pid_alive(pid), 5))
        self.assertGreaterEqual(time.monotonic() - t0, self.engine.GRACE_TERM * 0.9)


class Routing(SimBase):
    def test_titan_hotplug_relinks_from_fallback(self):
        pwsim.set_knob("titan_present", False, STATE)
        pwsim.set_knob("default_sink", "analog", STATE)
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertIn("Titan 50 USB audio not found", self.engine.status.warning)
        links = pwsim.describe_links(STATE)
        self.assertIn(("SoundJam_sfizz:output_left", "analog:playback_FL"), links)
        # the drummer plugs the Titan in
        pwsim.set_knob("titan_present", True, STATE)
        self.assertTrue(wait_for(lambda: ("SoundJam_sfizz:output_left", "titan:playback_FL") in pwsim.describe_links(STATE),
                                 timeout=8, engine=self.engine))
        links = pwsim.describe_links(STATE)
        self.assertNotIn(("SoundJam_sfizz:output_left", "analog:playback_FL"), links)
        self.assertTrue(wait_for(lambda: self.engine.status.warning == "", 4, self.engine))
        self.assertEqual(pwsim.load_state(STATE)["default_sink"], "titan")

    def test_titan_unplug_falls_back_then_returns(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        pwsim.set_knob("titan_present", False, STATE)
        self.assertTrue(wait_for(lambda: ("SoundJam_sfizz:output_left", "analog:playback_FL") in pwsim.describe_links(STATE),
                                 timeout=8, engine=self.engine))
        self.assertTrue(wait_for(lambda: "not found" in self.engine.status.warning, 4, self.engine))
        pwsim.set_knob("titan_present", True, STATE)
        self.assertTrue(wait_for(lambda: ("SoundJam_sfizz:output_left", "titan:playback_FL") in pwsim.describe_links(STATE),
                                 timeout=8, engine=self.engine))

    def test_output_toggle_moves_links(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.engine.set_audio_output("analog")
        self.assertTrue(wait_for(lambda: ("SoundJam_sfizz:output_right", "analog:playback_FR") in pwsim.describe_links(STATE),
                                 timeout=6, engine=self.engine))
        links = pwsim.describe_links(STATE)
        self.assertNotIn(("SoundJam_sfizz:output_right", "titan:playback_FR"), links)
        self.assertEqual(len([l for l in links if l[0].startswith("SoundJam_sfizz:output")]), 2)
        self.assertTrue(wait_for(lambda: pwsim.load_state(STATE)["default_sink"] == "analog", 4, self.engine))
        self.engine.set_audio_output("titan")
        self.assertTrue(wait_for(lambda: ("SoundJam_sfizz:output_right", "titan:playback_FR") in pwsim.describe_links(STATE),
                                 timeout=6, engine=self.engine))

    def test_drumgizmo_multichannel_mixdown(self):
        self.engine.start_kit(kit("DRS", engine="drumgizmo", path="DRSKit.xml"))
        # 16 channels = 16 pw-link calls; each one is a python spawn in the simulator (slow on Windows)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=30), self.engine.status.detail)
        links = pwsim.describe_links(STATE)
        self.assertIn(("DrumGizmo:AmbL", "titan:playback_FL"), links)
        self.assertNotIn(("DrumGizmo:AmbL", "titan:playback_FR"), links)
        self.assertIn(("DrumGizmo:AmbR", "titan:playback_FR"), links)
        self.assertIn(("DrumGizmo:OHL", "titan:playback_FL"), links)
        self.assertIn(("DrumGizmo:Snare_top", "titan:playback_FL"), links)
        self.assertIn(("DrumGizmo:Snare_top", "titan:playback_FR"), links)
        self.assertIn(("DrumGizmo:Tom1", "titan:playback_FR"), links)
        self.assertIn("14 engine channels summed", self.engine.status.warning)
        # the command line is what DrumGizmo expects
        cmd = self.engine.recent_log()[0]
        self.assertIn(f"-i jackmidi -I midimap={fake_file('midimap.xml')} -o jackaudio -s -S limit=1536M,chunk_size=2048", cmd)

    def test_router_port_appearing_late_is_linked_by_health_check(self):
        pwsim.set_knob("router_port", False, STATE)
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertIn("MIDI port not visible", self.engine.status.warning)
        pwsim.set_knob("router_port", True, STATE)
        self.assertTrue(wait_for(lambda: ("router:SoundJam_MIDI_Out", "SoundJam_sfizz:input") in pwsim.describe_links(STATE),
                                 timeout=8, engine=self.engine))

    def test_carla_lv2_command_and_state_dir(self):
        k = kit("AVL", engine="carla", path="http://gareus.org/oss/lv2/avldrums#BlackPearl")
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        log = "\n".join(self.engine.recent_log())
        self.assertIn("carla-single native lv2 http://gareus.org/oss/lv2/avldrums#BlackPearl", log)
        self.assertIn(os.path.join("carla", "avl"), log)      # cwd = per-kit state dir
        if hasattr(__import__("signal"), "SIGUSR1"):
            self.assertTrue(self.engine.save_plugin_state())
        else:
            self.assertFalse(self.engine.save_plugin_state())

    def test_carla_vst3_preset_gets_initial_state_file(self):
        """Omni-84 style preset: a *.carxs with the plugin's "mode" is generated before the first start."""
        import carla_state
        k = kit("Omni-84 Chords", engine="carla", path="~/.vst3/Omni-84.vst3", plugin_format="vst3",
                carla_state={"name": "Omni-84", "juce_params": {"mode": 2}})
        state_dir = config.carla_state_dir(k)
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        log = "\n".join(self.engine.recent_log())
        self.assertIn("carla-single native vst3", log)
        files = sorted(p.name for p in state_dir.glob("*.carxs"))
        self.assertEqual(files, ["Omni-84.carxs", "SoundJam_Sampler.carxs"])
        text = (state_dir / "SoundJam_Sampler.carxs").read_text(encoding="utf-8")
        self.assertIn("<Type>VST3</Type>", text)
        self.assertIn("<Chunk>", text)
        b64 = "".join(text.split("<Chunk>")[1].split("</Chunk>")[0].split())
        xml = carla_state.juce_xml_from_binary(__import__("base64").b64decode(b64))
        self.assertEqual(xml, '<PARAMS><PARAM id="mode" value="2.0"/></PARAMS>')
        # a state the user saved from the plugin window is never overwritten
        (state_dir / "SoundJam_Sampler.carxs").write_text("<CARLA-PRESET>saved by the plugin</CARLA-PRESET>", encoding="utf-8")
        self.engine.start_kit(k, force=True)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertIn("saved by the plugin", (state_dir / "SoundJam_Sampler.carxs").read_text(encoding="utf-8"))
        # Reset deletes them; the next start regenerates the initial state
        self.assertEqual(self.engine.reset_plugin_state(), 2)
        self.engine.start_kit(k, force=True)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        self.assertIn("SoundJam-generated", (state_dir / "SoundJam_Sampler.carxs").read_text(encoding="utf-8"))


class ChainsAndGuitar(SimBase):
    def chain_file(self, name="hall-reverb"):
        d = os.path.join(FILES, "chains")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{name}.carxp")
        with open(path, "w") as fh:
            fh.write("<?xml version='1.0'?><!DOCTYPE CARLA-PROJECT><CARLA-PROJECT VERSION='2.5'></CARLA-PROJECT>")
        return path

    def test_fx_chain_inserted_between_engine_and_sink(self):
        k = kit("Piano Hall", engine="fluidsynth", path="gm.sf2", fx=self.chain_file())
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12), self.engine.status.detail)
        links = pwsim.describe_links(STATE)
        self.assertIn(("router:SoundJam_MIDI_Out", "SoundJam_Sampler:midi_00"), links)
        self.assertIn(("SoundJam_Sampler:left", "Carla:audio-in1"), links)
        self.assertIn(("SoundJam_Sampler:right", "Carla:audio-in2"), links)
        self.assertIn(("Carla:audio-out1", "titan:playback_FL"), links)
        self.assertIn(("Carla:audio-out2", "titan:playback_FR"), links)
        self.assertNotIn(("SoundJam_Sampler:left", "titan:playback_FL"), links)
        self.assertEqual(len(links), 5)
        self.assertIn("+hall-reverb", self.engine.status.detail)
        self.assertEqual(self.engine.status.fx, "hall-reverb")
        self.assertEqual(len([p for p in self.spawned if pid_alive(p)]), 1)   # status.pid = engine only
        procs = [m.pid for m in self.engine._procs]
        self.assertEqual(len(procs), 2)
        self.engine.stop()
        self.assertTrue(wait_for(lambda: not any(pid_alive(p) for p in procs), 4))

    def test_fx_chain_crash_restarts_whole_preset(self):
        k = kit("Piano Hall", engine="fluidsynth", path="gm.sf2", fx=self.chain_file())
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12))
        fx_pid = self.engine._procs[1].pid
        eng_pid = self.engine._procs[0].pid
        for pid in family(self.engine, fx_pid):
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass
        self.assertTrue(wait_for(lambda: self.engine.status.state == em.EngineState.RUNNING
                                 and self.engine._procs and self.engine._procs[0].pid != eng_pid,
                                 timeout=15, engine=self.engine), self.engine.status.detail)
        self.assertFalse(pid_alive(eng_pid))

    def test_guitar_chain_routes_interface_input(self):
        pwsim.set_knob("guitar_present", True, STATE)
        k = kit("Crunch", engine="carla-rack", path=self.chain_file("crunch"), audio_in="guitar")
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12), self.engine.status.detail)
        links = pwsim.describe_links(STATE)
        self.assertIn(("guitar:capture_FL", "Carla:audio-in1"), links)
        self.assertIn(("guitar:capture_FR", "Carla:audio-in2"), links)
        self.assertIn(("Carla:audio-out1", "titan:playback_FL"), links)
        self.assertFalse(any(l[0].startswith("router:") for l in links), "guitar chains need no MIDI link")
        self.assertEqual(self.engine.status.warning, "")
        cmd = self.engine.recent_log()[0]
        self.assertIn("carla-rack -n", cmd)

    def test_guitar_interface_missing_is_reported_and_hotplugged(self):
        k = kit("Crunch", engine="carla-rack", path=self.chain_file("crunch"), audio_in="guitar")
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12))
        self.assertIn("guitar interface input not found", self.engine.status.warning)
        pwsim.set_knob("guitar_present", True, STATE)
        self.assertTrue(wait_for(lambda: ("guitar:capture_FL", "Carla:audio-in1") in pwsim.describe_links(STATE),
                                 timeout=8, engine=self.engine))
        self.assertTrue(wait_for(lambda: self.engine.status.warning == "", 4, self.engine))

    def test_master_fx_swaps_live_without_restarting_engine(self):
        hall = self.chain_file("fx-hall")
        self.chain_file("fx-tape-echo")
        import config as cfg
        cfg.CHAINS_DIR = Path(hall).parent
        try:
            self.engine.start_kit(kit("Piano", engine="fluidsynth", path="gm.sf2"))
            self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=12))
            eng_pid = self.engine._procs[0].pid
            self.assertIn(("SoundJam_Sampler:left", "titan:playback_FL"), pwsim.describe_links(STATE))
            # turn the master FX on: an fx process appears, engine keeps its pid, dry link disappears
            self.engine.set_master_fx("fx-hall")
            # the dry link goes away right after the path through the effects exists (same linking pass, a moment
            # later): wait for both, not for the first alone
            self.assertTrue(wait_for(lambda: ("Carla:audio-out1", "titan:playback_FL") in pwsim.describe_links(STATE)
                                     and ("SoundJam_Sampler:left", "titan:playback_FL") not in pwsim.describe_links(STATE),
                                     timeout=12, engine=self.engine), self.engine.status.detail)
            links = pwsim.describe_links(STATE)
            self.assertIn(("SoundJam_Sampler:left", "Carla:audio-in1"), links)
            self.assertNotIn(("SoundJam_Sampler:left", "titan:playback_FL"), links)
            self.assertEqual(self.engine._procs[0].pid, eng_pid)
            self.assertEqual(len(self.engine._procs), 2)
            self.assertEqual(self.engine.status.fx, "fx-hall")
            self.assertIn("+fx-hall", self.engine.status.detail)
            fx_pid = self.engine._procs[1].pid
            # swap to another chain: old fx process dies, engine untouched
            self.engine.set_master_fx("fx-tape-echo")
            self.assertTrue(wait_for(lambda: len(self.engine._procs) == 2 and self.engine._procs[1].pid != fx_pid
                                     and self.engine.status.fx == "fx-tape-echo"
                                     and ("Carla:audio-out1", "titan:playback_FL") in pwsim.describe_links(STATE),
                                     timeout=12, engine=self.engine))
            self.assertTrue(wait_for(lambda: not pid_alive(fx_pid), 4))
            self.assertEqual(self.engine._procs[0].pid, eng_pid)
            # off: back to a direct engine -> sink link
            self.engine.set_master_fx("off")
            self.assertTrue(wait_for(lambda: ("SoundJam_Sampler:left", "titan:playback_FL") in pwsim.describe_links(STATE)
                                     and len(self.engine._procs) == 1 and self.engine.status.fx == "", timeout=10, engine=self.engine))
            self.assertEqual(self.engine.status.fx, "")
            self.assertEqual(self.settings["master_fx"], "off")
        finally:
            cfg.CHAINS_DIR = Path(os.environ["SOUNDJAM_CONFIG_DIR"]) / "chains"

    def test_missing_chain_name_is_a_clear_error(self):
        k = kit("Nope", engine="carla-rack", path=None)
        k["path"] = "no-such-chain"
        self.engine.start_kit(k)
        self.assertTrue(wait_state(self.engine, em.EngineState.FAILED))
        self.assertIn("chain 'no-such-chain' not found", self.engine.status.detail)


class AudioRestart(SimBase):
    def test_restart_audio_reloads_kit_and_relinks(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        old_pid = self.engine.status.pid
        self.engine.restart_audio()
        self.assertTrue(wait_for(lambda: self.engine.status.state == em.EngineState.RUNNING
                                 and self.engine.status.pid != old_pid, timeout=15, engine=self.engine),
                        self.engine.status.detail)
        self.assertFalse(pid_alive(old_pid))
        st = pwsim.load_state(STATE)
        self.assertEqual(st["restarts"], 1)
        self.assertEqual(st["metadata"].get("clock.force-quantum"), "128")
        self.assertEqual(len(pwsim.describe_links(STATE)), 3)

    def test_latency_change_restarts_engine_with_new_quantum(self):
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING))
        old_pid = self.engine.status.pid
        self.engine.set_latency(64)
        self.assertTrue(wait_for(lambda: self.engine.status.state == em.EngineState.RUNNING
                                 and self.engine.status.pid != old_pid, timeout=10, engine=self.engine))
        self.assertEqual(pwsim.load_state(STATE)["metadata"].get("clock.force-quantum"), "64")
        self.assertTrue(any("PIPEWIRE_LATENCY=64/48000" in ln for ln in self.engine.recent_log()))

    def test_pipewire_down_during_start_waits(self):
        pwsim.set_knob("down_until", time.time() + 1.5, STATE)
        self.engine.start_kit(kit())
        self.assertTrue(wait_state(self.engine, em.EngineState.RUNNING, timeout=10), self.engine.status.detail)


class VolumeAndTools(unittest.TestCase):
    def setUp(self):
        pwsim.reset(STATE)

    def test_volume_roundtrip(self):
        pw.set_volume(0.42)
        self.assertEqual(pw.get_volume(), (0.42, False))
        pw.set_mute(True)
        self.assertEqual(pw.get_volume()[1], True)
        pw.set_mute(False)
        pw.set_volume(1.7)                       # clamped
        self.assertEqual(pw.get_volume()[0], 1.0)

    def test_dump_and_link_errors(self):
        g = pw.dump()
        self.assertEqual(len(g.sinks()), 2)
        self.assertFalse(pw.link(9999, 41))      # unknown port
        self.assertTrue(pw.link(61, 41))
        self.assertTrue(pw.link(61, 41))         # "File exists" counts as success


if __name__ == "__main__":
    unittest.main(verbosity=2)
