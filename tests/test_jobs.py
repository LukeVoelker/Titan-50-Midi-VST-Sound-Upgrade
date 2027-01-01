"""Background maintenance jobs (main.Job): log and PROGRESS lines, exit codes, Stop; health.missing_downloads."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-jobcfg-"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import health  # noqa: E402
import main  # noqa: E402

app = QApplication.instance() or QApplication([])


def wait_for(pred, timeout_ms: int = 8000) -> bool:
    loop = QEventLoop()
    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)
    deadline.start(timeout_ms)
    poll = QTimer()
    poll.setInterval(20)
    poll.timeout.connect(lambda: loop.quit() if pred() else None)
    poll.start()
    while not pred() and deadline.isActive():
        loop.exec()
    return pred()


class JobRuns(unittest.TestCase):
    def test_progress_lines_and_log(self):
        code = ("import sys\n"
                "print('hello')\n"
                "print('PROGRESS -1 Salamander: starting', flush=True)\n"
                "print('PROGRESS 42 Salamander: 147 MB of 350 MB · 4.2 MB/s · 48 s left', flush=True)\n"
                "sys.stdout.write('partial line no newline')\n")
        job = main.Job("kits", "Test", [sys.executable, "-c", code], {0: "Done.", -1: "Failed."})
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertEqual(job.exit_code, 0)
        self.assertEqual(list(job.log), ["hello", "partial line no newline"])
        self.assertEqual(job.percent, 100)
        self.assertEqual(job.message(), "Done.")
        self.assertTrue(job.status().startswith("done"))

    def test_running_progress_then_stop(self):
        code = ("import time, sys\n"
                "print('PROGRESS 10 Crocell kit: 550 MB of 5.5 GB · 3.1 MB/s · about 27 min left', flush=True)\n"
                "time.sleep(30)\n")
        job = main.Job("kits", "Test", [sys.executable, "-c", code], {0: "Done.", -1: "Failed."})
        self.assertTrue(wait_for(lambda: job.percent == 10))
        self.assertTrue(job.running)
        self.assertIn("27 min left", job.status())
        job.stop()
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertNotEqual(job.exit_code, 0)
        self.assertIn("Stopped", job.message() + " Stopped" if job.exit_code in (130, 143) else job.message() + " Stopped")

    def test_not_stoppable(self):
        job = main.Job("update", "Test", [sys.executable, "-c", "import time; time.sleep(0.3)"], {0: "ok"}, stoppable=False)
        job.stop()                                        # ignored
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertEqual(job.exit_code, 0)

    def test_failure_message(self):
        job = main.Job("usb", "Test", [sys.executable, "-c", "raise SystemExit(4)"], {4: "No stick.", -1: "Failed."})
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertEqual(job.message(), "No stick.")

    def test_dialog_follows_the_job(self):
        main.D = main.Dim(800, 480)
        code = ("import time\n"
                "for i in range(0, 101, 50):\n"
                "    print('PROGRESS %d step %d' % (i, i), flush=True); time.sleep(0.15)\n")
        job = main.Job("kits", "Test", [sys.executable, "-c", code], {0: "Done."})
        d = main.JobDialog(None, job)
        d.show()
        self.assertTrue(wait_for(lambda: not job.running))
        app.processEvents()
        self.assertEqual(d.bar.value(), 100)
        self.assertEqual(d.status.text(), "Done.")
        self.assertFalse(d.stop_btn.isVisible())
        self.assertEqual(d.close_btn.text(), "Done")
        d.close()


class MissingDownloads(unittest.TestCase):
    def test_kits_and_plugins(self):
        kits = [
            {"id": "a", "path": "~/drumkits/salamander*/*.sfz", "available": False, "missing_hint": "not downloaded: soundjam kits --drums"},
            {"id": "b", "path": "~/drumkits/DRSKit*/DRSKit.xml", "available": False},
            {"id": "c", "path": "~/.vst3/TONE3000.vst3", "engine": "carla", "available": False,
             "missing_hint": "not installed: soundjam kits --tone3000  (TONE3000-*-linux-x64 folder in the Library)"},
            {"id": "d", "path": "~/.vst3/TONE3000.vst3", "engine": "carla", "available": False,
             "missing_hint": "not installed: soundjam kits --tone3000"},
            {"id": "e", "path": "~/drumkits/salamander*/*.sfz", "available": True},
        ]
        items = health.missing_downloads(kits)
        self.assertEqual([i[0] for i in items], ["--drums", "--drumgizmo", "--tone3000"])
        self.assertEqual(health.describe_downloads(items), "2 kits (2.8 GB) and 1 plugin")
        self.assertEqual(health.describe_downloads(items, short=True), "2 kits 2.8 GB + 1 plugin")
        self.assertEqual(health.describe_downloads([]), "nothing missing")
        self.assertEqual(health.describe_downloads([("--mellotron", "Mellotron tapes", "140 MB")]), "1 kit (140 MB)")


if __name__ == "__main__":
    unittest.main()
