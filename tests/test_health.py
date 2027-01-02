"""app/health.py: the crash report and its journal parsing."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-healthcfg-"))

import health  # noqa: E402

J = [
    "2027-01-01T19:09:40+0000 soundjam soundjam-kiosk[1234]: 2027-01-01 19:09:40,001 soundjam.engine WARNING effects off: no ports after 30s",
    "2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]: Traceback (most recent call last):",
    '2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]:   File "/opt/soundjam/app/main.py", line 2400, in open_plugin_window',
    "2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]:     how = self.plugin_window.open(kit, minutes)",
    '2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]:   File "/opt/soundjam/app/plugin_window.py", line 80, in open',
    "2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]:     self._start_bar(kit['name'])",
    "2027-01-01T19:10:01+0000 soundjam soundjam-kiosk[1234]: AttributeError: 'NoneType' object has no attribute 'state'",
    "2027-01-01T19:10:02+0000 soundjam soundjam-kiosk[1234]: 2027-01-01 19:10:02,500 soundjam.engine ERROR engine died (code -11): carla-single",
]


class CrashReport(unittest.TestCase):
    def test_traceback_blocks(self):
        blocks = health._tracebacks(J)
        self.assertEqual(len(blocks), 1)
        b = blocks[0]
        self.assertTrue(b[0].endswith("Traceback (most recent call last):"))
        self.assertIn("2027-01-01 19:10", b[0])
        self.assertTrue(b[-1].startswith("AttributeError"))
        self.assertTrue(any(ln.startswith('File "/opt/soundjam/app/plugin_window.py"') for ln in b))

    def test_strip_and_grep(self):
        self.assertEqual(health._strip_journal_prefix(J[0]), "soundjam.engine WARNING effects off: no ports after 30s")
        hits = health._grep(J, r"died|effects off")
        self.assertEqual(len(hits), 2)
        self.assertTrue(health._fmt(hits[-1]).startswith("2027-01-01 19:10  "), health._fmt(hits[-1]))

    def test_wrap(self):
        long = "x" * 200
        parts = health._wrap(long, 96)
        self.assertTrue(all(len(p) <= 98 for p in parts))
        self.assertEqual("".join(p.strip() for p in parts), long)

    def test_seq_clients_parse(self):
        import re as _re
        text = ("Client info\n  cur  clients : 5\n  peak clients : 190\n  max  clients : 192\n\n"
                "Client   0 : \"System\" [Kernel]\n  Port   0 : \"Timer\" (Rwe-)\nClient  14 : \"Midi Through\" [Kernel]\n"
                "Client 128 : \"SoundJam_scan\" [User Legacy]\nClient 129 : \"SoundJam_scan\" [User Legacy]\nClient 130 : \"SoundJam\" [User Legacy]\n")
        cur = int(_re.search(r"cur\s+clients\s*:\s*(\d+)", text).group(1))
        self.assertEqual(cur, 5)
        names = {}
        for m in _re.finditer(r"^Client\s+\d+\s*:\s*\"([^\"]*)\"", text, _re.M):
            names[m.group(1)] = names.get(m.group(1), 0) + 1
        self.assertEqual(names["SoundJam_scan"], 2)

    def test_report_has_header(self):
        text = health.crash_report({})
        self.assertTrue(text.startswith("SoundJam crash report"))


class CpuClass(unittest.TestCase):
    def test_cpu_info_reads_a_small_cpu(self):
        text = ("processor\t: 0\nmodel name\t: Intel(R) Celeron(R) CPU  N2830  @ 2.16GHz\nflags\t\t: fpu vme sse4_2 movbe popcnt\n\n"
                "processor\t: 1\nmodel name\t: Intel(R) Celeron(R) CPU  N2830  @ 2.16GHz\nflags\t\t: fpu vme sse4_2 movbe popcnt\n")
        self.assertEqual(health.cpu_info(text), {"model": "Intel Celeron N2830", "cores": 2, "avx2": False})
        big = health.cpu_info("processor\t: 0\nmodel name\t: AMD Ryzen 7 5800X 8-Core Processor\nflags\t\t: fpu avx2 fma\n")
        self.assertEqual((big["cores"], big["avx2"]), (1, True))
        self.assertEqual(health.cpu_info("")["model"], "")

    def test_check_cpu_reports_the_preset_load(self):
        eng = type("E", (), {"cpu_pct": 92.0})()
        rows = [c for c in health.check_cpu({"engine": eng}) if "preset uses" in c.title]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("92 %", rows[0].title)
        eng.cpu_pct = 0.0
        self.assertFalse([c for c in health.check_cpu({"engine": eng}) if "preset uses" in c.title])


if __name__ == "__main__":
    unittest.main()
