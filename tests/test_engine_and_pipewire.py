"""Tests for pw-dump parsing, stereo classification and engine command lines."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-test-"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import config  # noqa: E402
import engine_manager as em  # noqa: E402
import pipewire as pw  # noqa: E402


def port(pid, node, name, direction="output", fmt="32 bit float mono audio", channel=None, alias=None):
    props = {"node.id": node, "port.name": name, "format.dsp": fmt}
    if channel:
        props["audio.channel"] = channel
    if alias:
        props["port.alias"] = alias
    return {"id": pid, "type": "PipeWire:Interface:Port", "info": {"direction": direction, "props": props}}


SAMPLE_DUMP = [
    {"id": 1, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
     "metadata": [{"subject": 0, "key": "default.audio.sink", "type": "Spa:String:JSON",
                   "value": {"name": "alsa_output.pci-0000_00_1f.3.analog-stereo"}}]},
    {"id": 10, "type": "PipeWire:Interface:Client", "info": {"props": {"pipewire.sec.pid": 4242,
                                                                        "application.name": "drumgizmo"}}},
    {"id": 20, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "DrumGizmo", "client.id": 10}}},
    port(21, 20, "drumgizmo_midiin", "input", "8 bit raw midi"),
    port(22, 20, "AmbL"), port(23, 20, "AmbR"), port(24, 20, "Kdrum_back"), port(25, 20, "OHL"),
    port(26, 20, "OHR"), port(27, 20, "Snare_top"),
    {"id": 30, "type": "PipeWire:Interface:Node", "info": {"props": {
        "node.name": "alsa_output.usb-Simmons_Titan_50-00.analog-stereo", "node.description": "Titan 50",
        "media.class": "Audio/Sink"}}},
    port(31, 30, "playback_FL", "input", channel="FL"), port(32, 30, "playback_FR", "input", channel="FR"),
    {"id": 40, "type": "PipeWire:Interface:Node", "info": {"props": {
        "node.name": "alsa_output.pci-0000_00_1f.3.analog-stereo", "node.description": "Built-in Audio",
        "media.class": "Audio/Sink"}}},
    port(41, 40, "playback_FL", "input", channel="FL"), port(42, 40, "playback_FR", "input", channel="FR"),
    {"id": 50, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "Midi-Bridge"}}},
    port(51, 50, "SoundJam:(capture_0) SoundJam_MIDI_Out", "output", "8 bit raw midi", alias="SoundJam:SoundJam_MIDI_Out"),
    {"id": 60, "type": "PipeWire:Interface:Link", "info": {"output-port-id": 22, "input-port-id": 41}},
    {"id": 99, "type": "PipeWire:Interface:Node"},  # object without props must not crash the parser
]


class ParseDump(unittest.TestCase):
    def setUp(self):
        self.g = pw._parse_dump(SAMPLE_DUMP)

    def test_pid_matching(self):
        nodes = self.g.nodes_for_pids([4242])
        self.assertEqual([n.name for n in nodes], ["DrumGizmo"])
        self.assertEqual(len(nodes[0].midi_inputs()), 1)
        self.assertEqual(len(nodes[0].audio_outputs()), 6)

    def test_sinks_and_default(self):
        self.assertEqual(len(self.g.sinks()), 2)
        self.assertEqual(self.g.default_sink().description, "Built-in Audio")
        titan = self.g.find_sink(r"simmons|titan")
        self.assertIsNotNone(titan)
        l, r = pw.sink_stereo_inputs(titan)
        self.assertEqual((l.name, r.name), ("playback_FL", "playback_FR"))

    def test_router_port_lookup(self):
        ports = self.g.ports_matching(config.MIDI_PORT_NAME, direction="out", midi=True)
        self.assertEqual([p.id for p in ports], [51])

    def test_links(self):
        self.assertTrue(self.g.has_link(22, 41))
        self.assertFalse(self.g.has_link(22, 31))
        self.assertEqual(self.g.links_from(22)[0].id, 60)


class StereoClassification(unittest.TestCase):
    def ports(self, names):
        return [pw.Port(i, 1, n, "", "out", False) for i, n in enumerate(names)]

    def test_plain_stereo(self):
        l, r = em.classify_stereo(self.ports(["output_left", "output_right"]))
        self.assertEqual(([p.name for p in l], [p.name for p in r]), (["output_left"], ["output_right"]))

    def test_numbered_stereo(self):
        l, r = em.classify_stereo(self.ports(["audio-out2", "audio-out1"]))
        self.assertEqual(([p.name for p in l], [p.name for p in r]), (["audio-out1"], ["audio-out2"]))

    def test_fluidsynth_names(self):
        l, r = em.classify_stereo(self.ports(["left", "right"]))
        self.assertEqual(([p.name for p in l], [p.name for p in r]), (["left"], ["right"]))

    def test_drumgizmo_multichannel(self):
        names = ["AmbL", "AmbR", "Kdrum_back", "Kdrum_front", "Hihat", "OHL", "OHR", "Ride",
                 "Snare_bottom", "Snare_top", "Tom1", "Tom2", "Tom3", "Tom4", "Bell"]
        l, r = em.classify_stereo(self.ports(names))
        ln, rn = [p.name for p in l], [p.name for p in r]
        self.assertIn("AmbL", ln)
        self.assertNotIn("AmbL", rn)
        self.assertIn("AmbR", rn)
        self.assertNotIn("AmbR", ln)
        self.assertIn("OHL", ln)
        self.assertIn("OHR", rn)
        for mono in ("Kdrum_back", "Hihat", "Ride", "Snare_top", "Tom1", "Bell"):
            self.assertIn(mono, ln)
            self.assertIn(mono, rn)
        self.assertEqual(len(ln), len(rn))

    def test_mono(self):
        l, r = em.classify_stereo(self.ports(["out"]))
        self.assertEqual(l, r)

    def test_override(self):
        l, r = em.classify_stereo(self.ports(["A", "B", "C"]), {"left": ["A", "C"], "right": ["B"]})
        self.assertEqual([p.name for p in l], ["A", "C"])
        self.assertEqual([p.name for p in r], ["B"])


class Commands(unittest.TestCase):
    settings = config.DEFAULT_SETTINGS

    def test_sfizz(self):
        kit = {"id": "k", "name": "k", "engine": "sfizz", "path": "~/kits/a.sfz", "extra_args": ["--oversampling", "2"]}
        argv, env, cwd = em.build_command(kit, self.settings)
        self.assertEqual(argv[0], "sfizz_jack")
        self.assertIn("--client_name", argv)
        self.assertIn("--preload_size", argv)
        self.assertEqual(argv[-1], os.path.expanduser("~/kits/a.sfz"))
        self.assertEqual(env["PIPEWIRE_LATENCY"], "128/48000")
        self.assertNotIn("DISPLAY", env)
        self.assertEqual(argv[-3:-1], ["--oversampling", "2"])

    def test_fluidsynth(self):
        kit = {"id": "k", "name": "k", "engine": "fluidsynth", "path": "/x.sf2", "extra_args": []}
        argv, env, cwd = em.build_command(kit, self.settings)
        self.assertEqual(argv[:5], ["fluidsynth", "-a", "jack", "-m", "jack"])
        self.assertNotIn("-i", argv)
        self.assertIn("audio.jack.id=SoundJam_Sampler", argv)

    def test_drumgizmo_with_explicit_midimap_and_streaming(self):
        kit = {"id": "k", "name": "k", "engine": "drumgizmo", "path": "/kits/DRSKit/DRSKit.xml",
               "midimap": "/kits/DRSKit/Midimap.xml", "extra_args": []}
        argv, env, cwd = em.build_command(kit, self.settings)
        self.assertEqual(argv[:7], ["drumgizmo", "-i", "jackmidi", "-I", "midimap=/kits/DRSKit/Midimap.xml", "-o", "jackaudio"])
        self.assertIn("-s", argv)
        self.assertEqual(argv[argv.index("-S") + 1], "limit=1536M,chunk_size=2048")
        self.assertEqual(argv[-1], "/kits/DRSKit/DRSKit.xml")

    def test_drumgizmo_autodetects_midimap(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "Kit.xml").write_text("<drumkit/>")
            Path(d, "Kit_midimap.xml").write_text("<midimap/>")
            kit = {"id": "k", "name": "k", "engine": "drumgizmo", "path": str(Path(d, "Kit.xml")), "extra_args": []}
            argv, env, cwd = em.build_command(kit, self.settings)
            self.assertIn(f"midimap={Path(d, 'Kit_midimap.xml')}", argv)

    def test_drumgizmo_missing_midimap_raises(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "Kit.xml").write_text("<drumkit/>")
            kit = {"id": "k", "name": "k", "engine": "drumgizmo", "path": str(Path(d, "Kit.xml")), "extra_args": []}
            with self.assertRaises(em.KitError):
                em.build_command(kit, self.settings)

    def test_carla_lv2_uri(self):
        kit = {"id": "avl", "name": "AVL", "engine": "carla", "path": "http://gareus.org/oss/lv2/avldrums#BlackPearl",
               "extra_args": []}
        argv, env, cwd = em.build_command(kit, self.settings)
        self.assertEqual(argv, ["carla-single", "native", "lv2", "http://gareus.org/oss/lv2/avldrums#BlackPearl"])
        self.assertEqual(env["CARLA_CLIENT_NAME"], "SoundJam_Sampler")
        self.assertTrue(Path(cwd).is_dir())

    def test_carla_vst3_guess_and_show_ui(self):
        os.environ["DISPLAY"] = ":0"
        kit = {"id": "v", "name": "V", "engine": "carla", "path": "~/.vst3/yabridge/X.vst3", "extra_args": []}
        argv, env, cwd = em.build_command(kit, self.settings, show_ui=True)
        self.assertEqual(argv[2], "vst3")
        self.assertEqual(env.get("DISPLAY"), ":0")
        argv, env, cwd = em.build_command(kit, self.settings, show_ui=False)
        self.assertNotIn("DISPLAY", env)

    def test_custom(self):
        kit = {"id": "c", "name": "c", "engine": "custom", "command": ["drumkv1_jack", "~/k.drumkv1"], "extra_args": []}
        argv, env, cwd = em.build_command(kit, self.settings)
        self.assertEqual(argv, ["drumkv1_jack", os.path.expanduser("~/k.drumkv1")])

    def test_guess_format(self):
        self.assertEqual(em.guess_plugin_format("/a/b.so"), "vst2")
        self.assertEqual(em.guess_plugin_format("/a/b.clap"), "clap")
        self.assertEqual(em.guess_plugin_format("urn:foo"), "lv2")


class FxLive(unittest.TestCase):
    def test_udp_port_parse(self):
        text = ("State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
                "UNCONN 0      0      0.0.0.0:5353      0.0.0.0:*    users:((\"avahi-daemon\",pid=700,fd=12))\n"
                "UNCONN 0      0      0.0.0.0:22770     0.0.0.0:*    users:((\"python3\",pid=4242,fd=19))\n"
                "UNCONN 0      0      [::]:22771        [::]:*       users:((\"python3\",pid=4242,fd=20))\n")
        self.assertEqual(em.parse_udp_ports(text, 4242), [22770, 22771])
        self.assertEqual(em.parse_udp_ports(text, 1), [])

    def test_fx_env_names_the_client_and_config(self):
        kit = {"id": "k", "name": "K", "engine": "sfizz", "path": "x.sfz", "type": "drums", "fx": "master"}
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "master.carxp")
            open(p, "w").write("<x/>")
            kit["fx"] = p
            argv, env, cwd = em.build_fx_command(kit, {"latency_frames": 128, "sample_rate": 48000})
            self.assertEqual(argv[:2], ["carla-rack", "-n"])
            self.assertEqual(env.get("CARLA_CLIENT_NAME"), em.FX_CLIENT_NAME)
            self.assertTrue(env.get("XDG_CONFIG_HOME", "").endswith("carla-fx-config"))


class KitsFile(unittest.TestCase):
    def test_sample_kits_load_and_remap_persists(self):
        kits = config.load_kits()
        self.assertGreaterEqual(len(kits), 5)
        ids = [k["id"] for k in kits]
        self.assertEqual(len(ids), len(set(ids)))
        kid = kits[0]["id"]
        self.assertTrue(config.update_kit_midi_notes(kid, 38, 40))
        again = config.load_kits()
        self.assertEqual(again[0]["midi_map"]["notes"]["38"], 40)
        self.assertTrue(config.update_kit_midi_notes(kid, 38, None))
        self.assertNotIn("38", config.load_kits()[0]["midi_map"].get("notes", {}))

    def test_keys_presets_load_with_type(self):
        kits = config.load_kits()
        types = {k["type"] for k in kits}
        self.assertEqual(types, {"drums", "keys", "guitar"})
        piano = next(k for k in kits if k["name"] == "Grand Piano")
        self.assertEqual(piano["type"], "keys")
        self.assertEqual(piano["midi_map"]["program"], 0)
        self.assertTrue(all(k["type"] == "drums" for k in kits if k["engine"] == "drumgizmo"))

    def test_availability_and_download_hints(self):
        kits = config.load_kits()
        gm = next(k for k in kits if k["name"] == "GM Studio Kit")
        sal = next(k for k in kits if k["name"] == "Salamander Kit")
        tron = next(k for k in kits if k["name"] == "Mellotron Flute")
        avl = next(k for k in kits if k["name"] == "AVL Black Pearl")
        self.assertEqual(sal["available"], False)
        self.assertIn("soundjam kits --drums", sal["missing_hint"])
        self.assertIn("soundjam kits --mellotron", tron["missing_hint"])
        self.assertTrue(avl["available"])                     # LV2 URI cannot be checked here
        self.assertEqual(gm["available"], os.path.exists("/usr/share/sounds/sf2/FluidR3_GM.sf2"))
        omni = next(k for k in kits if k["name"] == "Omnichord Strum (synth)")
        self.assertTrue(omni["available"], omni["missing_hint"])   # bundled SFZ resolves relative to the repo
        o84 = next(k for k in kits if k["name"] == "Omni-84 Chords")
        self.assertEqual(o84["type"], "keys")
        self.assertEqual(o84["carla_state"]["juce_params"]["mode"], 2)
        if not os.path.exists(os.path.expanduser("~/.vst3/Omni-84.vst3")):
            self.assertFalse(o84["available"])
            self.assertIn("soundjam kits --omni84", o84["missing_hint"])
        box = next(k for k in kits if k["name"] == "Omni-84 Rhythm Box")
        self.assertEqual(box["type"], "drums")
        self.assertEqual(box["midi_map"]["notes"]["38"], 43)       # Titan snare -> Omni-84 snare key
        # presets with their own "hint" / "requires"
        stein = next(k for k in kits if k["name"] == "Steinway Grand")
        if not os.path.exists(os.path.expanduser("~/instruments/steinway-grand")):
            self.assertFalse(stein["available"])
            self.assertIn("soundjam import", stein["missing_hint"])
        nam = next(k for k in kits if k["name"] == "TONE3000 NAM Rig")
        self.assertEqual(nam["type"], "guitar")
        if not os.path.exists(os.path.expanduser("~/.lv2/TONE3000.lv2")):
            self.assertFalse(nam["available"])                    # LV2 URI, but "requires" names the bundle
            self.assertIn("soundjam kits --tone3000", nam["missing_hint"])
        ds = next(k for k in kits if k["name"] == "Decent Sampler")
        if not os.path.exists(os.path.expanduser("~/.vst3/DecentSampler.vst3")):
            self.assertIn("soundjam kits --decentsampler", ds["missing_hint"])

    def test_save_kit_order(self):
        kits = [k for k in config.load_kits() if k["type"] == "keys"]
        ids = [k["id"] for k in kits]
        new_order = ids[::-1]
        self.assertTrue(config.save_kit_order("keys", new_order))
        again = [k["id"] for k in config.load_kits() if k["type"] == "keys"]
        self.assertEqual(again, new_order)
        self.assertTrue(config.save_kit_order("keys", ids))
        self.assertEqual([k["id"] for k in config.load_kits() if k["type"] == "keys"], ids)

    def test_short_titles(self):
        self.assertEqual(config.short_title("MT Power Drum Kit 2", "drums"), "MT Power")
        self.assertEqual(config.short_title("AVL Red Zeppelin", "drums"), "Red Zeppelin")
        self.assertEqual(config.short_title("Arctic Pad: Digitone Fjord", "keys"), "Digitone Fjord")
        self.assertEqual(config.short_title("Omnichord Sonic Strings (synth)", "keys"), "Synth Strings")
        self.assertEqual(config.short_title("Pianobook Dulcimer Dreams (SFZ)", "keys"), "Pianobook Dulcimer")
        self.assertEqual(config.short_title("Big Room Drums of Doom V2", "drums"), "Big Room")
        self.assertEqual(config.short_title("Grand Piano", "keys"), "Grand Piano")
        self.assertLessEqual(len(config.short_title("An Extraordinarily Long Instrument Name Here", "keys")), 18)
        kits = [config._normalise_kit({"name": n, "engine": "sfizz", "path": "x.sfz"}, i, "keys") for i, n in
                enumerate(["Mellotron Strings", "Mellotron Strings (alt take)"])]
        self.assertEqual([k["short"] for k in kits], ["Mellotron Strings", "Mellotron Strings"])

    def test_settings_roundtrip(self):
        s = config.load_settings()
        s["latency_frames"] = 64
        config.save_settings(s)
        self.assertEqual(config.load_settings()["latency_frames"], 64)
        s["latency_frames"] = 128
        config.save_settings(s)


class OutputModes(unittest.TestCase):
    """auto: the jack when something is plugged in, else the screen's speakers; both: the combined output; hdmi."""

    @staticmethod
    def node(i, name, cls, **extra):
        props = {"node.name": name, "media.class": cls, **extra}
        return {"id": i, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": props}}

    @staticmethod
    def device(i, available):
        routes = [{"index": 0, "direction": "Output", "name": "analog-output-headphones", "description": "Headphones", "available": available},
                  {"index": 1, "direction": "Input", "name": "analog-input-mic", "description": "Microphone", "available": "no"}]
        return {"id": i, "type": "PipeWire:Interface:Device", "info": {"props": {"device.name": "alsa_card.pci-0000_00_1b.0"},
                                                                       "params": {"EnumRoute": routes, "Route": [routes[0]]}}}

    def graph(self, jack="yes", hdmi=True, both=False):
        import pipewire as pw
        objs = [self.device(5, jack),
                self.node(10, "alsa_output.pci-0000_00_1b.0.analog-stereo", "Audio/Sink", **{"device.id": 5, "node.description": "Built-in Audio Analog Stereo"})]
        if hdmi:
            objs.append(self.node(11, "alsa_output.pci-0000_00_03.0.hdmi-stereo", "Audio/Sink", **{"node.description": "HDMI / DisplayPort"}))
        if both:
            objs.append(self.node(12, "soundjam_both", "Audio/Sink", **{"node.description": "Jack + screen speakers"}))
        return pw._parse_dump(objs)

    def manager(self, output):
        from engine_manager import EngineManager
        import config
        s = config.load_settings()
        s["audio_output"] = output
        return EngineManager(s)

    def test_routes_and_jack_sense_are_read(self):
        import pipewire as pw
        g = self.graph("no")
        analog = g.nodes[10]
        self.assertEqual([r["name"] for r in g.output_routes(analog)], ["analog-output-headphones"])
        self.assertTrue(g.output_routes(analog)[0]["active"])
        self.assertEqual(g.jack_state(analog), "unplugged")
        self.assertEqual(self.graph("yes").jack_state(analog), "plugged")
        self.assertEqual(self.graph("unknown").jack_state(analog), "unknown")
        self.assertIn("jack: unplugged", pw.routes_text(g))

    def test_auto_follows_the_jack(self):
        em = self.manager("auto")
        self.assertEqual(em._resolve_sink(self.graph("yes"), {})[0].id, 10, "plugged: the jack")
        self.assertEqual(em._resolve_sink(self.graph("no"), {})[0].id, 11, "nothing in the jack: the screen's speakers")
        self.assertEqual(em._resolve_sink(self.graph("unknown"), {})[0].id, 10, "no jack sense: the jack")
        self.assertEqual(em._resolve_sink(self.graph("no", hdmi=False), {})[0].id, 10, "no screen audio: the jack")

    def test_both_hdmi_and_analog_modes(self):
        self.assertEqual(self.manager("both")._resolve_sink(self.graph(both=True), {})[0].id, 12)
        sink, note = self.manager("both")._resolve_sink(self.graph(), {})
        self.assertEqual(sink.id, 10)
        self.assertIn("not there yet", note)
        em = self.manager("auto")
        em.settings["sink_patterns"] = {"titan": r"simmons|titan"}          # an old settings file without the analog patterns
        sink, note = em._resolve_sink(self.graph("unknown", hdmi=False), {})
        self.assertEqual((sink.id, note), (10, ""), "the NUC's own card plays without a banner")
        self.assertEqual(self.manager("hdmi")._resolve_sink(self.graph(), {})[0].id, 11)
        self.assertEqual(self.manager("analog")._resolve_sink(self.graph("no"), {})[0].id, 10, "analog never drifts to HDMI")

    def test_the_jack_is_the_default_and_the_auto_move_is_undone_once(self):
        import config
        s = config.load_settings()
        s["audio_output"], s["audio_output_auto_once"], s["audio_output_auto_undone"] = "auto", True, False
        config.save_settings(s)
        self.assertEqual(config.load_settings()["audio_output"], "analog", "the earlier move to auto is put back")
        s = config.load_settings()
        s["audio_output"] = "auto"                        # chosen on purpose now: stays
        config.save_settings(s)
        self.assertEqual(config.load_settings()["audio_output"], "auto")
        s["audio_output"] = "analog"
        config.save_settings(s)
        self.assertEqual(config.DEFAULT_SETTINGS["audio_output"], "analog")

    def test_jack_sense_follows_the_playing_route_only(self):
        import pipewire as pw
        routes = [{"index": 0, "direction": "Output", "name": "analog-output-headphones", "description": "Headphones", "available": "no"},
                  {"index": 1, "direction": "Output", "name": "analog-output-lineout", "description": "Line Out", "available": "unknown"}]
        dev = {"id": 5, "type": "PipeWire:Interface:Device", "info": {"props": {}, "params": {"EnumRoute": routes, "Route": [routes[1]]}}}
        g = pw._parse_dump([dev, self.node(10, "alsa_output.pci-0000_00_1b.0.analog-stereo", "Audio/Sink", **{"device.id": 5})])
        self.assertEqual(g.jack_state(g.nodes[10]), "unknown", "the line-out is playing and has no sense: not unplugged")
        self.assertEqual(self.manager("auto")._resolve_sink(g, {})[0].id, 10)


class PerPresetLatency(unittest.TestCase):
    """A preset's own block-size floor, the global setting and a remembered step-up; every guitar preset at 256+."""

    def test_floor_global_and_step_ups(self):
        from engine_manager import effective_latency, build_command
        import config
        s = config.load_settings()
        s["latency_frames"], s["latency_by_kit"] = 128, {}
        rig = {"name": "Clean Amp", "engine": "custom", "command": ["sleep", "1"], "latency": 256}
        drums = {"name": "Drums", "engine": "fluidsynth"}
        self.assertEqual(effective_latency(rig, s), 256, "the preset's floor")
        self.assertEqual(effective_latency(drums, s), 128)
        s["latency_frames"] = 512
        self.assertEqual(effective_latency(rig, s), 512, "the global setting when it is higher")
        s["latency_frames"] = 128
        s["latency_by_kit"] = {"Clean Amp": 512}
        self.assertEqual(effective_latency(rig, s), 512, "a step-up remembered for this preset")
        self.assertEqual(effective_latency(drums, s), 128, "drums keep the global setting")
        self.assertEqual(effective_latency({"name": "x", "latency": 300}, s), 512, "snapped up to a real block size")
        argv, env, cwd = build_command(rig, s)
        self.assertEqual(env["PIPEWIRE_LATENCY"], "512/48000")

    def test_block_size_per_instrument_auto_and_explicit(self):
        from engine_manager import effective_latency, kit_kind
        import config
        s = config.load_settings()
        s["latency_frames"], s["latency_by_kit"] = 128, {}
        s["latency_by_type"] = {"drums": "auto", "keys": "auto", "guitar": "auto"}
        rig = {"name": "TONE3000 NAM Rig", "engine": "carla", "audio_in": "guitar", "type": "guitar"}
        piano = {"name": "Piano", "engine": "sfizz", "type": "keys"}
        drums = {"name": "Drums", "engine": "fluidsynth", "type": "drums"}
        self.assertEqual([kit_kind(k) for k in (rig, piano, drums, None)], ["guitar", "keys", "drums", "drums"])
        real = config.cpu_info
        try:
            config.cpu_info = lambda text=None: {"model": "Intel Celeron N2830", "cores": 2, "avx2": False}
            self.assertEqual(effective_latency(rig, s), 256, "auto on a small CPU: 256 for the guitar")
            self.assertEqual(effective_latency(piano, s), 256, "and for keys")
            self.assertEqual(effective_latency(drums, s), 128, "drums stay tight")
            s["latency_by_type"]["guitar"] = 64
            self.assertEqual(effective_latency(rig, s), 64, "the user's own choice wins, down as well as up")
            s["latency_by_type"]["keys"] = 1024
            self.assertEqual(effective_latency(piano, s), 1024)
            s["latency_by_kit"] = {"TONE3000 NAM Rig": 128}
            self.assertEqual(effective_latency(rig, s), 128, "a step-up still raises it")
            s["latency_by_type"] = {"drums": "auto", "keys": "auto", "guitar": "auto"}
            s["latency_by_kit"] = {}
            config.cpu_info = lambda text=None: {"model": "AMD Ryzen 7 5800X", "cores": 16, "avx2": True}
            self.assertEqual([effective_latency(k, s) for k in (rig, piano, drums)], [128, 128, 128], "a big CPU: the base latency")
            config.cpu_info = lambda text=None: {"model": "", "cores": 0, "avx2": True}
            self.assertEqual(effective_latency(rig, s), 128, "unknown hardware is not small")
        finally:
            config.cpu_info = real
        s = config.load_settings()
        s["latency_by_type"] = {"guitar": 300, "keys": 512, "drums": "bad"}
        config.save_settings(s)
        self.assertEqual(config.load_settings()["latency_by_type"], {"drums": "auto", "keys": 512, "guitar": "auto"}, "only real block sizes or auto")
        s["latency_by_type"] = {"drums": "auto", "keys": "auto", "guitar": "auto"}
        config.save_settings(s)
        s["latency_by_kit"] = {"A": 512, "B": 300, "C": "bad"}
        config.save_settings(s)
        self.assertEqual(config.load_settings()["latency_by_kit"], {"A": 512})
        s["latency_by_kit"] = {}
        config.save_settings(s)


class CpuWatch(unittest.TestCase):
    """A preset above 85 % of a core for half a minute: said once, noted, and the block size steps up for that
    preset only; a light preset is left alone; Settings -> Latency forgets the step-ups."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        from engine_manager import EngineManager, EngineState
        import config
        settings = config.load_settings()
        settings["latency_frames"], settings["latency_by_kit"], settings["latency_auto"] = 128, {}, True
        em = EngineManager(settings)
        em._kit = {"name": "NAM Rig", "engine": "carla", "audio_in": "guitar", "latency": 256}
        em.status.state = EngineState.RUNNING
        em._run_since = 900.0                             # the test clock: monotonic seconds, well past the start grace
        em._last_latency_bump = 0.0
        return em, settings

    def run_load(self, em, per_two_seconds: float, ticks: int, now: float = 1000.0):
        secs = [0.0]
        em.cpu_sampler = lambda: secs[0]
        em._watch_cpu(now)
        for _ in range(ticks):
            now += 2.0
            secs[0] += per_two_seconds
            em._watch_cpu(now)
        return now

    def test_heavy_rig_steps_up_once_for_that_preset(self):
        em, settings = self.make()
        self.run_load(em, 1.9, 20)                        # 40 s at 95 %
        self.assertGreater(em.cpu_pct, 90)
        self.assertIn("too heavy", em.status.warning or "")
        self.assertEqual(settings["latency_by_kit"]["NAM Rig"], 512, "256 is the rig's floor: one step, for this preset")
        self.assertEqual(em.effective_latency(), 512)
        self.assertEqual(em.effective_latency({"name": "Drums", "engine": "fluidsynth"}), 128)
        warned = em.status.warning
        self.run_load(em, 1.9, 20, now=1100.0)
        self.assertEqual(em.status.warning, warned, "said once")
        em._kit = None                                    # no engine to restart in a unit test
        em.set_latency(128)
        self.assertEqual(settings["latency_by_kit"], {}, "Settings -> Latency forgets the step-ups")

    def test_light_rig_is_left_alone(self):
        em, settings = self.make()
        self.run_load(em, 0.6, 30)                        # 60 s at 30 %
        self.assertLess(em.cpu_pct, 40)
        self.assertFalse(em.status.warning)
        self.assertEqual(settings["latency_by_kit"], {})


if __name__ == "__main__":
    unittest.main()


class PwTop(unittest.TestCase):
    def test_parse_pw_top(self):
        import pipewire as pw
        text = ("S   ID  QUANT   RATE    WAIT    BUSY   W/Q   B/Q  ERR FORMAT           NAME\n"
                "S   28      0      0    ---     ---   ---   ---    0                  Dummy-Driver\n"
                "R   46    128  48000  22.3us  48.2us  0.01  0.02    3    S32LE 2 48000 alsa_output.pci-0000_00_1f.3.analog-stereo\n"
                "R   58    128  48000  15.0us 1.02ms   0.01  0.38    2    F32LE 2 48000  + SoundJam_Sampler\n"
                "I   61      0      0    ---     ---   ---   ---    0                   + SoundJam Tracks\n")
        counts = pw.parse_pw_top(text)
        self.assertEqual(counts["alsa_output.pci-0000_00_1f.3.analog-stereo"], 3)
        self.assertEqual(counts["SoundJam_Sampler"], 2)
        self.assertEqual(counts["SoundJam Tracks"], 0)
        self.assertEqual(counts["Dummy-Driver"], 0)
        self.assertEqual(sum(counts.values()), 5)


class BoxedInterfaceOutputs(unittest.TestCase):
    """The jacks built into the USB input interfaces sit inside the box: the app never plays through them - not
    for the guitar, not as a fallback, not from a saved choice - while a USB DAC (no input) and a deliberate
    'titan' choice still work."""

    @staticmethod
    def node(i, name, cls, **extra):
        props = {"node.name": name, "media.class": cls, **extra}
        return {"id": i, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": props}}

    def setUp(self):
        import pipewire as pw
        self.pw = pw
        self.analog = self.node(10, "alsa_output.pci-0000_00_1f.3.analog-stereo", "Audio/Sink", **{"node.driver": True})
        self.nuc_mic = self.node(11, "alsa_input.pci-0000_00_1f.3.analog-stereo", "Audio/Source")
        self.gtr_in = self.node(20, "alsa_input.usb-BEHRINGER_UMC22-00.analog-stereo", "Audio/Source", **{"api.alsa.card": 3})
        self.gtr_out = self.node(30, "alsa_output.usb-BEHRINGER_UMC22-00.analog-stereo", "Audio/Sink", **{"api.alsa.card": 3, "node.description": "UMC22 Analog Stereo"})
        self.dac = self.node(40, "alsa_output.usb-Generic_DAC-00.analog-stereo", "Audio/Sink")
        self.titan_out = self.node(50, "alsa_output.usb-Simmons_Titan_50-00.analog-stereo", "Audio/Sink")
        self.titan_in = self.node(51, "alsa_input.usb-Simmons_Titan_50-00.analog-stereo", "Audio/Source")

    def graph(self, *objs):
        return self.pw._parse_dump(list(objs))

    def manager(self, output="analog"):
        from engine_manager import EngineManager
        import config
        settings = config.load_settings()
        settings["audio_output"] = output
        return EngineManager(settings)

    def test_graph_knows_the_boxed_jacks(self):
        g = self.graph(self.analog, self.nuc_mic, self.gtr_in, self.gtr_out, self.dac, self.titan_out, self.titan_in)
        self.assertEqual(g.nodes[20].device_key, g.nodes[30].device_key)
        self.assertEqual(sorted(n.id for n in g.input_device_sinks()), [30, 50], "USB outputs whose device also records")
        self.assertEqual(sorted(n.id for n in g.playable_sinks()), [10, 40], "the NUC's jack (its mic input does not count) and the DAC")

    def test_guitar_and_drums_play_through_the_chosen_output(self):
        g = self.graph(self.analog, self.gtr_in, self.gtr_out)
        em = self.manager()
        self.assertEqual(em._resolve_sink(g, {"audio_in": "guitar"})[0].id, 10)
        self.assertEqual(em._resolve_sink(g, {})[0].id, 10)

    def test_never_a_fallback_even_as_pipewire_default(self):
        g = self.graph(self.gtr_in, self.gtr_out)
        g.default_sink_name = "alsa_output.usb-BEHRINGER_UMC22-00.analog-stereo"
        sink, note = self.manager()._resolve_sink(g, {"audio_in": "guitar"})
        self.assertIsNone(sink, note)
        self.assertIn("no audio output available", note)
        g = self.graph(self.gtr_in, self.gtr_out, self.dac)
        g.default_sink_name = "alsa_output.usb-BEHRINGER_UMC22-00.analog-stereo"
        sink, note = self.manager()._resolve_sink(g, {})
        self.assertEqual(sink.id, 40, "a USB DAC has no input: an ordinary output")
        self.assertIn("3.5 mm jack not found - using", note)

    def test_a_saved_choice_of_the_boxed_jack_is_not_honoured(self):
        g = self.graph(self.analog, self.gtr_in, self.gtr_out)
        sink, note = self.manager("alsa_output.usb-BEHRINGER_UMC22-00.analog-stereo")._resolve_sink(g, {})
        self.assertEqual(sink.id, 10)
        self.assertIn("never used", note)

    def test_titan_stays_a_deliberate_choice(self):
        g = self.graph(self.analog, self.titan_out, self.titan_in)
        self.assertEqual(self.manager("titan")._resolve_sink(g, {})[0].id, 50)
        self.assertEqual(self.manager("analog")._resolve_sink(g, {})[0].id, 10)
        g = self.graph(self.titan_out, self.titan_in)
        sink, note = self.manager("analog")._resolve_sink(g, {})
        self.assertIsNone(sink, "without the NUC's card the Titan's USB playback is not picked by itself")


class Prewarm(unittest.TestCase):
    def test_budget_walk_and_kit_paths(self):
        import tempfile
        import prewarm
        import engine_manager as em
        d = Path(tempfile.mkdtemp(prefix="soundjam-warm-"))
        for i in range(5):
            (d / f"s{i}.wav").write_bytes(b"x" * 1000)
        (d / "kit.sfz").write_text("<region> sample=s0.wav")
        prewarm._done.clear()
        files, total = prewarm.warm([d], budget=3500)
        self.assertEqual((files, total), (4, 3022), "stops at the budget (kit.sfz sorts first: 22 + 3 x 1000)")
        prewarm._done.clear()
        files, total = prewarm.warm([d], budget=10**9)
        self.assertEqual(files, 6)
        files2, _t = prewarm.warm([d], budget=10**9)
        self.assertEqual(files2, 0, "not the same folder twice in an hour")
        self.assertEqual(prewarm.kit_paths({"path": str(d / "kit.sfz")}), [d])
        self.assertEqual(prewarm.kit_paths({"path": "https://example/plugin", "requires": str(d)}), [d])
        self.assertEqual(em.folder_size_mb(d), 0)
        self.assertFalse(em.kit_fits_in_ram(d, 1400), "an empty / unknown size is streamed")
        em._SIZE_CACHE[str(d)] = (em.time.monotonic(), 900)
        self.assertTrue(em.kit_fits_in_ram(d, 1400) in (True, False))   # depends on free memory; must not raise
        em._SIZE_CACHE[str(d)] = (em.time.monotonic(), 2000)
        self.assertFalse(em.kit_fits_in_ram(d, 1400))

