"""app/recovery.py and the crash handler's rounds: the recovery log, safe mode, the watchdog maths, the display
watch, engine back-off, the exception hook; kiosk/soundjam-kiosk-failed in dry-run mode (bash)."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ["SOUNDJAM_CONFIG_DIR"] = tempfile.mkdtemp(prefix="soundjam-reccfg-")
STATE = tempfile.mkdtemp(prefix="soundjam-recstate-")
os.environ["SOUNDJAM_STATE_DIR"] = STATE
DRM = tempfile.mkdtemp(prefix="soundjam-drm-")
os.environ["SOUNDJAM_DRM_DIR"] = DRM

import recovery  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
HANDLER = REPO / "kiosk" / "soundjam-kiosk-failed"
BASH = shutil.which("bash")


def _connector(name: str, status: str, enabled: bool = True) -> None:
    d = Path(DRM) / f"card1-{name}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "status").write_text(status + "\n")
    (d / "enabled").write_text(("enabled" if enabled else "disabled") + "\n")


class LogAndSafeMode(unittest.TestCase):
    def setUp(self):
        for p in Path(STATE).glob("*"):
            p.unlink()

    def test_note_and_recent_and_cap(self):
        for i in range(recovery.LOG_KEEP + 20):
            recovery.note("test", f"line {i}")
        lines = recovery.recent(5)
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[-1].endswith(f"test: line {recovery.LOG_KEEP + 19}"))
        self.assertLessEqual(len((Path(STATE) / recovery.LOG_NAME).read_text().splitlines()), recovery.LOG_KEEP)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  test: ")

    def test_safe_mode_round_trip(self):
        self.assertIsNone(recovery.safe_mode())
        self.assertFalse(recovery.leave_safe_mode())
        (Path(STATE) / recovery.SAFE_MODE_FILE).write_text("since=2027-01-01 22:31:05\nround=1\nreason=cage: Assertion failed\n")
        (Path(STATE) / recovery.ROUNDS_FILE).write_text("1\n")
        sm = recovery.safe_mode()
        self.assertEqual(sm["round"], 1)
        self.assertIn("Assertion", sm["reason"])
        self.assertEqual(recovery.rounds(), 1)
        self.assertIn("safe mode since 22:31 (round 1", recovery.describe_safe_mode(sm))
        self.assertTrue(recovery.mark_healthy())
        self.assertIsNone(recovery.safe_mode())
        self.assertEqual(recovery.rounds(), 0)
        self.assertTrue(any("safe mode: ended" in ln for ln in recovery.recent()))

    def test_watchdog_maths(self):
        old = dict(os.environ)
        try:
            os.environ.pop("NOTIFY_SOCKET", None)
            os.environ["WATCHDOG_USEC"] = "180000000"
            self.assertEqual(recovery.watchdog_usec(), 0)          # no socket: not started by systemd
            self.assertEqual(recovery.watchdog_interval_ms(), 0)
            os.environ["NOTIFY_SOCKET"] = "/run/systemd/notify"
            self.assertEqual(recovery.watchdog_usec(), 180000000)
            self.assertEqual(recovery.watchdog_interval_ms(), 60000)
        finally:
            os.environ.clear()
            os.environ.update(old)

    @unittest.skipUnless(sys.platform.startswith("linux"), "unix datagram sockets")
    def test_sd_notify_reaches_the_socket(self):
        import socket
        path = os.path.join(tempfile.mkdtemp(), "notify")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        srv.bind(path)
        srv.settimeout(2)
        old = os.environ.get("NOTIFY_SOCKET")
        os.environ["NOTIFY_SOCKET"] = path
        try:
            self.assertTrue(recovery.sd_notify("WATCHDOG=1"))
            self.assertEqual(srv.recv(64), b"WATCHDOG=1")
        finally:
            srv.close()
            if old is None:
                os.environ.pop("NOTIFY_SOCKET", None)
            else:
                os.environ["NOTIFY_SOCKET"] = old

    def test_engine_backoff(self):
        self.assertEqual([recovery.engine_retry_delay(n) for n in (1, 2, 3, 4, 5, 6, 7, 12)],
                         [1.5, 1.5, 1.5, 30.0, 120.0, 300.0, 600.0, 600.0])

    def test_excepthook_logs_and_notes(self):
        seen = []
        recovery.install_excepthook(seen.append)
        try:
            raise ValueError("boom in a slot")
        except ValueError:
            sys.excepthook(*sys.exc_info())
        self.assertEqual(seen, ["ValueError: boom in a slot"])
        self.assertTrue(any("unhandled error: ValueError: boom in a slot" in ln for ln in recovery.recent()))
        self.assertGreaterEqual(recovery.error_count(), 1)


class Display(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(DRM, ignore_errors=True)
        Path(DRM).mkdir()
        recovery.DRM_DIR = Path(DRM)                   # recovery may have been imported (by midi_router) before our env var

    def test_connectors_read_sysfs(self):
        _connector("HDMI-A-1", "connected", True)
        _connector("DP-1", "disconnected", False)
        (Path(DRM) / "card1").mkdir()                    # the card itself has no status file: skipped
        (Path(DRM) / "renderD128").mkdir()
        conns = recovery.connectors()
        self.assertEqual([(c["name"], c["status"], c["enabled"]) for c in conns],
                         [("DP-1", "disconnected", False), ("HDMI-A-1", "connected", True)])

    def test_watch_resets_after_two_misses_and_is_bounded(self):
        base = [{"name": "HDMI-A-1", "status": "connected", "enabled": True}, {"name": "DP-1", "status": "disconnected", "enabled": False}]
        w = recovery.DisplayWatch(base, per_hour=2)
        gone = [{"name": "HDMI-A-1", "status": "disconnected", "enabled": True}]
        back = [{"name": "HDMI-A-1", "status": "connected", "enabled": True}]
        t = 1000.0
        self.assertIsNone(w.observe(gone, t))              # one miss: wait
        self.assertEqual(w.observe(gone, t + 10), "reset HDMI-A-1")
        self.assertIsNone(w.observe(gone, t + 20))          # counting again after a reset
        self.assertEqual(w.observe(back, t + 30), "back HDMI-A-1")
        self.assertIsNone(w.observe(back, t + 40))
        self.assertIsNone(w.observe(gone, t + 50))
        self.assertEqual(w.observe(gone, t + 60), "reset HDMI-A-1")
        self.assertIsNone(w.observe(gone, t + 70))
        self.assertIsNone(w.observe(gone, t + 80), "two per hour: the third is held back")
        self.assertEqual(w.observe(gone, t + 3700), "reset HDMI-A-1")
        # DP-1 was never connected: never watched
        self.assertIsNone(w.observe([{"name": "DP-1", "status": "disconnected", "enabled": False}] * 1, t + 5000))


@unittest.skipUnless(BASH and HANDLER.exists(), "bash + the handler script")
class HandlerRounds(unittest.TestCase):
    """kiosk/soundjam-kiosk-failed in dry-run mode: round 1 safe mode, round 2 rollback after a fresh update
    (otherwise retry), round 3+ login screen with a retry timer, 30 min from round 6."""

    def run_handler(self, state: Path, prev: Path | None = None, last_update: str | None = None) -> str:
        env = dict(os.environ, SJ_DRY_RUN="1", SJ_STATE_DIR=str(state), SJ_RECORD_FILE=str(state / "last-crash.txt"),
                   SJ_ISSUE_FILE=str(state / "issue"), SJ_PREV_DIR=str(prev or state / "no-prev"),
                   SJ_LAST_UPDATE_FILE=str(state / "last-update"), SJ_CONF=str(state / "kiosk.conf"), SJ_USER="tester",
                   SJ_LOG_TEXT="cage: xwayland/xwm.c:592: xwayland_surface_destroy: Assertion failed\n(EE) failed to read Wayland events")
        if last_update is not None:
            (state / "last-update").write_text(last_update)
        r = subprocess.run([BASH, str(HANDLER)], capture_output=True, text=True, env=env, timeout=60, cwd=str(REPO))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_rounds(self):
        state = Path(tempfile.mkdtemp(prefix="soundjam-handler-"))
        out = self.run_handler(state)
        self.assertIn("decision: safe (round 1)", out)
        self.assertIn("would run: systemctl start soundjam-kiosk.service", out)
        self.assertEqual((state / "rounds").read_text().strip(), "1")
        sm = (state / "safe-mode").read_text()
        self.assertIn("round=1", sm)
        self.assertIn("reason=cage: xwayland/xwm.c:592", sm)
        rec = (state / "last-crash.txt").read_text()
        self.assertIn("recovery: round 1", rec)
        self.assertIn("action: round 1: safe mode", rec)
        self.assertIn("handler: round 1", (state / "recovery.log").read_text())
        # round 2 without a fresh update: straight to the login screen + retry in 5 min
        out = self.run_handler(state)
        self.assertIn("decision: retry (round 2)", out)
        self.assertIn("--on-active=300", out)
        self.assertIn("would run: systemctl start getty@tty1.service", out)
        self.assertIn("tries again by itself in 5 minutes (round 2)", (state / "issue").read_text())
        # round 2 with an update from an hour ago and its predecessor kept: rollback
        state2 = Path(tempfile.mkdtemp(prefix="soundjam-handler-"))
        (state2 / "rounds").write_text("1")
        prev = state2 / "prev"
        (prev / "app").mkdir(parents=True)
        out = self.run_handler(state2, prev=prev, last_update=str(int(time.time()) - 3600))
        self.assertIn("decision: rollback (round 2)", out)
        self.assertIn("would run: soundjam-update --rollback --no-restart", out)
        self.assertIn("round=2", (state2 / "safe-mode").read_text())
        # an update older than a day is not undone
        state3 = Path(tempfile.mkdtemp(prefix="soundjam-handler-"))
        (state3 / "rounds").write_text("1")
        out = self.run_handler(state3, prev=prev, last_update=str(int(time.time()) - 90000))
        self.assertIn("decision: retry (round 2)", out)
        # round 6: half an hour between tries
        (state / "rounds").write_text("5")
        out = self.run_handler(state)
        self.assertIn("decision: retry (round 6)", out)
        self.assertIn("--on-active=1800", out)


if __name__ == "__main__":
    unittest.main()
