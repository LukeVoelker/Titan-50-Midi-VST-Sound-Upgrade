"""app/reports.py: crash reports to the developer - scrubbing, the device-login code, capture, outbox, upload
(a fake remote folder stands in for GitHub), crash evidence and the automatic path."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ["SOUNDJAM_CONFIG_DIR"] = tempfile.mkdtemp(prefix="soundjam-repcfg-")
FAKE = tempfile.mkdtemp(prefix="soundjam-fakeremote-")
os.environ["SOUNDJAM_REPORTS_FAKE_REMOTE"] = FAKE

import reports  # noqa: E402


class Scrub(unittest.TestCase):
    def test_addresses_and_secrets_go_times_and_code_lines_stay(self):
        text = ("addr 192.168.4.29/24 gw 10.0.0.1 lo 127.0.0.1 mac 3c:97:0e:aa:bb:cc v6 fe80::1a2b:3c4d 2001:db8:0:1:2:3:4:5\n"
                "2027-01-01 22:28:35,539 soundjam.midi INFO route table updated\n"
                "00:00:08.766 [INFO] [xwayland/server.c:107] Starting Xwayland on :0\n"
                "cage: xwayland/xwm.c:592: xwayland_surface_destroy: Assertion failed\n"
                "psk: \"hunter2\"  password=secret123  token: ghp_abc\n")
        out = reports.scrub(text)
        self.assertNotIn("192.168.4.29", out)
        self.assertNotIn("10.0.0.1", out)
        self.assertIn("127.0.0.1", out)
        self.assertNotIn("3c:97:0e", out)
        self.assertNotIn("fe80::1a2b", out)
        self.assertNotIn("2001:db8", out)
        self.assertIn("22:28:35,539", out)
        self.assertIn("00:00:08.766", out)
        self.assertIn("server.c:107", out)
        self.assertIn("xwm.c:592: xwayland_surface_destroy", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("secret123", out)
        self.assertNotIn("ghp_abc", out)
        self.assertIn("<hidden>", out)


class DeviceCode(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(reports.parse_device_code("! First copy your one-time code: \x1b[1mA1B2-C3D4\x1b[0m"), "A1B2-C3D4")
        self.assertEqual(reports.parse_device_code("First copy your one-time code: wxyz-1234"), "WXYZ-1234")
        self.assertIsNone(reports.parse_device_code("Open this URL to continue in your web browser: https://github.com/login/device"))

    def test_classify(self):
        self.assertEqual(reports.classify_error("error connecting to api.github.com: dial tcp: lookup api.github.com: no such host"), "offline")
        self.assertEqual(reports.classify_error("HTTP 401: Bad credentials (https://api.github.com/...)"), "auth")
        self.assertEqual(reports.classify_error("HTTP 404: Not Found"), "missing")
        self.assertEqual(reports.classify_error('HTTP 422: Invalid request. "sha" wasn\'t supplied.'), "exists")
        self.assertEqual(reports.classify_error("something else"), "other")

    def test_report_name(self):
        name = reports.report_name("Crash Loop!", 0)
        self.assertRegex(name, r"^\d{4}-\d\d-\d\d_\d{6}-crash-loop\.txt$")


class CaptureAndSend(unittest.TestCase):
    def setUp(self):
        import shutil
        reports.FAKE_REMOTE = FAKE                                 # other suites point it at their own folders
        os.environ["SOUNDJAM_REPORTS_FAKE_REMOTE"] = FAKE
        reports.save_state({"login": "demo", "repo": "demo/soundjam-reports", "connected": True})
        for p in list(reports.OUTBOX.glob("*")) + list(reports.SENT.glob("*")) + list(Path(FAKE).glob("*")):
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        self._upload = reports._upload

    def tearDown(self):
        reports._upload = self._upload

    def test_capture_writes_the_whole_story(self):
        p = reports.capture({}, "manual", "the keys page froze", "a tap on Share")
        self.assertEqual(p.parent, reports.OUTBOX)
        self.assertTrue(p.is_dir())
        text = (p / "report.txt").read_text(encoding="utf-8")
        self.assertIn("kind: manual", text.splitlines()[0])
        self.assertIn("note from the player: the keys page froze", text)
        self.assertIn("why now: a tap on Share", text)
        for title in ("==== Crash report", "==== System check", "==== settings.json", "==== Log: this boot", "==== Kernel log", "==== Last taps"):
            self.assertIn(title, text)
        self.assertLess(len(text.encode("utf-8")), reports.MAX_REPORT_BYTES + 200)

    def test_send_goes_to_the_remote_and_remembers(self):
        ok, msg = reports.send({}, "manual", "hello")
        self.assertTrue(ok, msg)
        self.assertTrue(msg.startswith("Shared as reports/"), msg)
        name = msg.split("reports/", 1)[1].split("/")[0]
        self.assertTrue((Path(FAKE) / name / "report.txt").exists())
        self.assertTrue((reports.SENT / name / "report.txt").exists())
        self.assertEqual(list(reports.OUTBOX.iterdir()), [])
        st = reports.status()
        self.assertTrue(st["connected"])
        self.assertEqual(st["last_path"], f"reports/{name}/")
        self.assertIn("demo", reports.describe(st))
        self.assertIn("last ", reports.describe(st))

    def test_offline_keeps_the_report_and_sends_it_later(self):
        reports._upload = lambda p, st, rel=None: (False, "error connecting to api.github.com: dial tcp: i/o timeout")
        ok, msg = reports.send({}, "crash")
        self.assertFalse(ok)
        self.assertIn("offline", msg)
        waiting = [d for d in reports.OUTBOX.iterdir() if d.name.endswith("-crash")]
        self.assertEqual(len(waiting), 1)
        self.assertIn("1 waiting", reports.describe(reports.status()))
        reports._upload = self._upload
        sent, error = reports.flush()
        self.assertEqual(sent, [waiting[0].name])
        self.assertEqual(error, "")
        self.assertTrue((Path(FAKE) / waiting[0].name / "report.txt").exists())

    def test_revoked_login_is_noticed_and_connect_fixes_it(self):
        reports._upload = lambda p, st, rel=None: (False, "HTTP 401: Bad credentials")
        ok, msg = reports.send({}, "manual")
        self.assertFalse(ok)
        self.assertIn("connect again", msg)
        self.assertFalse(reports.status()["connected"])
        self.assertIn("not connected", reports.describe(reports.status()))
        lines: list[str] = []
        ok, _why = reports.connect(lines.append)
        self.assertTrue(ok)
        self.assertTrue(any("DEMO-1234" in ln and ln.startswith("PROGRESS") for ln in lines), lines)
        self.assertTrue(reports.status()["connected"])
        reports._upload = self._upload
        sent, _err = reports.flush()
        self.assertEqual(len(sent), 1)

    def test_share_by_link_and_connect_transcript(self):
        reports.save_state({})
        ok, msg = reports.share_link({}, "manual", "by link please")
        self.assertTrue(ok, msg)
        self.assertIn("Shared by link: https://fake.link/report.txt", msg)
        self.assertTrue((Path(FAKE) / "link-report.txt").exists())
        self.assertTrue(any(d.is_dir() and d.name.endswith("-manual") for d in reports.SENT.iterdir()))
        st = reports.status()
        self.assertTrue(st["last_link"].startswith("https://fake.link/"))
        self.assertIn("link: fake.link/", reports.describe(st))
        lines: list[str] = []
        ok, why = reports.connect(lines.append)
        self.assertTrue(ok)
        self.assertEqual(why, "connected")
        self.assertTrue(reports.CONNECT_LOG.exists())
        self.assertIn("DEMO-1234", reports.CONNECT_LOG.read_text(encoding="utf-8"))
        self.assertEqual(reports.status()["connect_error"], "")

    def test_not_connected_send_says_so(self):
        reports.save_state({})
        os.environ.pop("SOUNDJAM_REPORTS_FAKE_REMOTE", None)
        fake, reports.FAKE_REMOTE = reports.FAKE_REMOTE, None
        try:
            ok, msg = reports.send({}, "manual")
            self.assertFalse(ok)
            self.assertIn("Not connected", msg)
            self.assertEqual(list(reports.OUTBOX.iterdir()), [])
        finally:
            reports.FAKE_REMOTE = fake
            os.environ["SOUNDJAM_REPORTS_FAKE_REMOTE"] = fake


RECORD = ("when: 2027-01-01 22:28:38\nwhat: the screen stopped after 2 starts in 10 minutes (2 of them crashes; screen system: cage)\n"
          "action: login screen shown on tty1\nreason (last log lines):\n  cage: xwayland/xwm.c:592: Assertion failed\n")
CLEAN = ("2027-01-01T22:20:00+0000 soundjam systemd[1]: soundjam-kiosk.service: Main process exited, code=exited, status=0/SUCCESS\n"
         "2027-01-01T22:20:01+0000 soundjam soundjam-kiosk[2042]: 2027-01-01 22:20:01,000 soundjam.ui INFO started\n")
BAD = CLEAN + "2027-01-01T22:28:35+0000 soundjam systemd[1]: soundjam-kiosk.service: Main process exited, code=dumped, status=6/ABRT\n"
TB = CLEAN + "2027-01-01T22:30:00+0000 soundjam soundjam-kiosk[2042]: Traceback (most recent call last):\n"


class Evidence(unittest.TestCase):
    def setUp(self):
        self.t_record = time.mktime(time.strptime("2027-01-01 22:28:38", "%Y-%m-%d %H:%M:%S"))
        reports.FAKE_REMOTE = FAKE
        os.environ["SOUNDJAM_REPORTS_FAKE_REMOTE"] = FAKE

    def test_record_counts_only_when_new(self):
        self.assertIn("crash handler 2027-01-01 22:28:38", reports.crash_evidence(self.t_record - 60, record=RECORD, journal=""))
        self.assertEqual(reports.crash_evidence(self.t_record + 60, record=RECORD, journal=""), "")

    def test_journal_bad_exit_traceback_and_clean(self):
        self.assertEqual(reports.crash_evidence(0, record="", journal=CLEAN), "")
        self.assertIn("exited badly", reports.crash_evidence(0, record="", journal=BAD))
        self.assertIn("traceback", reports.crash_evidence(0, record="", journal=TB))
        self.assertIn("did not end cleanly", reports.crash_evidence(0, unclean_start=True, record="", journal=CLEAN))

    def test_auto_capture_rate_limit(self):
        reports.mark_auto("test")
        due, why = reports.auto_capture_due(unclean_start=True)
        self.assertFalse(due)
        try:
            reports.AUTO_MARK.unlink()
        except OSError:
            pass
        orig = reports.crash_evidence
        reports.crash_evidence = lambda since, unclean_start=False, record=None, journal=None: "a test crash"
        try:
            due, why = reports.auto_capture_due()
        finally:
            reports.crash_evidence = orig
        self.assertTrue(due)
        self.assertEqual(why, "a test crash")

    def test_auto_send_forced_sends_a_crash_loop_report(self):
        reports.save_state({"login": "demo", "repo": "demo/soundjam-reports", "connected": True})
        for p in Path(FAKE).glob("*"):
            p.unlink()
        ok, msg = reports.auto_send({}, False, "crash-loop", force=True)
        self.assertTrue(ok, msg)
        self.assertTrue(list(Path(FAKE).glob("*-crash-loop/report.txt")))
        text = next(Path(FAKE).glob("*-crash-loop/report.txt")).read_text(encoding="utf-8")
        self.assertIn("sent by: the instrument itself", text)
        self.assertIn("why now:", text)


if __name__ == "__main__":
    unittest.main()
