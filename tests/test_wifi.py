"""app/wifi.py: parsing `iw` output (scan, link), /proc/net/wireless, the Settings line; the demo join command."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-wificfg-"))

import wifi  # noqa: E402

IW_SCAN = """BSS a4:2b:8c:11:22:33(on wlan0) -- associated
\tTSF: 1234 usec (0d, 00:00:01)
\tfreq: 5180
\tsignal: -52.00 dBm
\tSSID: Home Net 5G
\tRSN:\t * Version: 1
\t\t * Group cipher: CCMP
BSS a4:2b:8c:11:22:34(on wlan0)
\tfreq: 2437
\tsignal: -71.00 dBm
\tSSID: Home Net 5G
\tRSN:\t * Version: 1
BSS 10:20:30:40:50:60(on wlan0)
\tfreq: 2412
\tsignal: -80.50 dBm
\tSSID: 
\tRSN:\t * Version: 1
BSS 10:20:30:40:50:61(on wlan0)
\tfreq: 2462
\tsignal: -66.00 dBm
\tSSID: Cafe Free
\tcapability: ESS (0x0401)
BSS 10:20:30:40:50:62(on wlan0)
\tsignal: -60.00 dBm
\tSSID: Caf\\xc3\\xa9 Neighbour
\tWPA:\t * Version: 1
"""

IW_LINK = """Connected to a4:2b:8c:11:22:33 (on wlan0)
\tSSID: Home Net 5G
\tfreq: 5180
\tRX: 123456 bytes (789 packets)
\tsignal: -54 dBm
\trx bitrate: 866.7 MBit/s
"""

PROC = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   58.  -52.  -256        0      0      0      0      0        0
"""


class Parsing(unittest.TestCase):
    def test_scan_dedupes_sorts_and_skips_hidden(self):
        nets = wifi.parse_scan(IW_SCAN)
        names = [n["name"] for n in nets]
        self.assertEqual(names, ["Home Net 5G", "Café Neighbour", "Cafe Free"])      # strongest first, one per name
        home = nets[0]
        self.assertEqual(home["signal"], 96)                                          # -52 dBm, the stronger of the two
        self.assertTrue(home["secured"])
        self.assertFalse(nets[2]["secured"])                                          # no RSN/WPA block: open
        self.assertFalse(any(n["name"] == "" for n in nets))

    def test_iwlist_fallback(self):
        text = ('          Cell 01 - Address: 00:11:22:33:44:55\n                    ESSID:"Shed"\n'
                '                    Quality=50/70  Signal level=-60 dBm\n                    Encryption key:on\n')
        nets = wifi.parse_scan(text)
        self.assertEqual([(n["name"], n["signal"], n["secured"]) for n in nets], [("Shed", 80, True)])

    def test_link_status(self):
        st = wifi.parse_status(IW_LINK)
        self.assertEqual(st, {"ssid": "Home Net 5G", "signal": 92})
        self.assertIsNone(wifi.parse_status("Not connected.\n"))
        self.assertIsNone(wifi.parse_status(""))

    def test_proc_wireless(self):
        self.assertEqual(wifi.parse_proc_wireless(PROC), {"wlan0": 83})
        self.assertEqual(wifi.percent_from_dbm(-100), 0)
        self.assertEqual(wifi.percent_from_dbm(-50), 100)
        self.assertEqual(wifi.percent_from_dbm(-30), 100)

    def test_describe(self):
        self.assertEqual(wifi.describe({}), "checking…")
        self.assertEqual(wifi.describe({"kind": "none", "wired": True}), "no Wi-Fi adapter · wired")
        self.assertEqual(wifi.describe({"kind": "wired"}), "wired (no Wi-Fi adapter)")
        self.assertEqual(wifi.describe({"kind": "wifi", "ssid": "Home", "signal": 72}), "Home · 72 %")
        self.assertTrue(wifi.describe({"kind": "wifi", "ssid": "", "signal": None}).startswith("not connected"))

    def test_demo_status_scan_and_join(self):
        st = wifi.quick_status()
        self.assertEqual(st["kind"], "wifi")
        self.assertEqual(st["ssid"], wifi.DEMO_SSID)
        nets, why = wifi.scan()
        self.assertEqual(why, "")
        self.assertEqual(nets[0]["name"], wifi.DEMO_SSID)
        argv = wifi.join_argv("Cafe Free", "")
        self.assertEqual(argv[0], sys.executable)
        import subprocess
        r = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("PROGRESS", r.stdout)
        self.assertEqual(wifi.quick_status()["ssid"], "Cafe Free")
        r = subprocess.run(wifi.join_argv("Cafe Free", "wrong"), capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)
        ok, _msg = wifi.forget()
        self.assertTrue(ok)
        self.assertEqual(wifi.quick_status()["ssid"], "")
        wifi._demo_joined["ssid"] = wifi.DEMO_SSID


if __name__ == "__main__":
    unittest.main()
