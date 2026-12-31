"""
Performance checks for minimal hardware.

Prints a small report and asserts generous ceilings:
    - MIDI routing cost per message (the only hot path): must stay in the µs range
    - pw-dump parsing of a big graph: a few ms, it runs every ~6 s and while loading
    - stereo classification of a 16-channel DrumGizmo kit
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])

import engine_manager as em  # noqa: E402
import midi_router as mr  # noqa: E402
import pipewire as pw  # noqa: E402

REPORT: dict[str, str] = {}


class NullOut:
    def send_message(self, msg):
        pass


class MidiRoutingCost(unittest.TestCase):
    def _bench(self, midi_map, n=100_000):
        r = mr.MidiRouter({"midi_input_pattern": "x"})
        r._midi_out = NullOut()
        r.set_map(midi_map)
        msgs = [[0x99, 38, 100], [0x89, 38, 0], [0xB9, 4, 90], [0x99, 46, 110], [0x89, 46, 0], [0xA9, 49, 127]]
        t0 = time.perf_counter()
        for i in range(n):
            r._route(msgs[i % 6])
        dt = time.perf_counter() - t0
        return dt / n * 1e6

    def test_identity_route_is_microseconds(self):
        us = self._bench(None)
        REPORT["route identity"] = f"{us:.2f} µs/msg"
        self.assertLess(us, 60, "routing too slow")

    def test_full_map_route_is_microseconds(self):
        mm = {"notes": {"38": 40, "46": 26}, "force_channel": 10, "velocity": {"curve": "soft"},
              "hihat": {"pad_notes": [46], "cc": 4, "mode": "both", "pedal_note_from_cc": True},
              "choke": {"mode": "noteoff"}}
        us = self._bench(mm)
        REPORT["route full map"] = f"{us:.2f} µs/msg"
        self.assertLess(us, 80, "routing too slow")

    def test_monitor_ring_buffer_is_bounded(self):
        r = mr.MidiRouter({"midi_input_pattern": "x"})
        r._midi_out = NullOut()
        for _ in range(5000):
            r._route([0x99, 38, 100])
        self.assertLessEqual(len(r._events), 200)


class GraphParsing(unittest.TestCase):
    def test_parse_large_graph(self):
        objs = []
        for n in range(120):                       # 120 nodes x 10 ports = 1200 ports + 400 links
            nid = 1000 + n * 20
            objs.append({"id": nid, "type": "PipeWire:Interface:Node", "info": {"props": {
                "node.name": f"node{n}", "media.class": "Audio/Sink" if n % 7 == 0 else "Stream/Output/Audio"}}})
            for p in range(10):
                objs.append({"id": nid + 1 + p, "type": "PipeWire:Interface:Port", "info": {
                    "direction": "input" if p % 2 else "output",
                    "props": {"node.id": nid, "port.name": f"port_{p}", "format.dsp": "32 bit float mono audio",
                              "audio.channel": "FL" if p == 1 else "FR"}}})
        for i in range(400):
            objs.append({"id": 50000 + i, "type": "PipeWire:Interface:Link",
                         "info": {"output-port-id": 1001 + (i * 20) % 2400, "input-port-id": 1002 + (i * 20) % 2400}})
        raw = json.dumps(objs)
        t0 = time.perf_counter()
        for _ in range(20):
            g = pw._parse_dump(json.loads(raw))
        ms = (time.perf_counter() - t0) / 20 * 1000
        REPORT["pw-dump parse (1.3k objects)"] = f"{ms:.1f} ms"
        self.assertEqual(len(g.nodes), 120)
        self.assertLess(ms, 100)

    def test_classify_16_channels(self):
        names = ["AmbL", "AmbR", "Kdrum_back", "Kdrum_front", "Hihat", "OHL", "OHR", "Ride",
                 "Snare_bottom", "Snare_top", "Tom1", "Tom2", "Tom3", "Tom4", "RideL", "RideR"]
        ports = [pw.Port(i, 1, n, "", "out", False) for i, n in enumerate(names)]
        t0 = time.perf_counter()
        for _ in range(500):
            l, r = em.classify_stereo(ports)
        us = (time.perf_counter() - t0) / 500 * 1e6
        REPORT["classify 16 ch"] = f"{us:.0f} µs"
        self.assertEqual(len(l), len(r))


def tearDownModule():
    print("\n--- SoundJam performance report ---")
    for k, v in REPORT.items():
        print(f"  {k:32s} {v}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
