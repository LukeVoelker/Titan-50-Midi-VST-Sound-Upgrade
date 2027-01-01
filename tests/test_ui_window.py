"""MainWindow behaviour that needs the real widgets (offscreen, demo mode): the plugin window with its way back."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-uicfg-"))
os.environ.setdefault("SOUNDJAM_LIBRARY_DIR", tempfile.mkdtemp(prefix="soundjam-uilib-"))

from PySide6.QtWidgets import QApplication  # noqa: E402

import config  # noqa: E402
import engine_manager as em  # noqa: E402
import main  # noqa: E402
import plugin_window  # noqa: E402

app = QApplication.instance() or QApplication([])
HELPER = os.path.join(os.path.dirname(__file__), "..", "app", "plugin_bar.py")


def wait(ms: int) -> None:
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class PluginBarHelper(unittest.TestCase):
    def test_protocol(self):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUNBUFFERED="1")
        p = subprocess.Popen([sys.executable, HELPER, "AVL Red Zeppelin"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            line = p.stdout.readline()
            msg = json.loads(line)
            self.assertEqual(msg["event"], "ready")
            self.assertGreater(msg["w"], 0)
            p.stdin.write(json.dumps({"cmd": "title", "text": "Another kit", "sub": "2 of 9"}) + "\n")
            p.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            p.stdin.flush()
            p.stdin.close()
            self.assertEqual(p.wait(timeout=10), 0, p.stderr.read())
        finally:
            if p.poll() is None:
                p.kill()
            for f in (p.stdout, p.stderr):
                f.close()


class PluginWindowFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.D = main.Dim(800, 480)
        app.setStyleSheet(main.build_style(main.D))
        cls.win = main.MainWindow(config.load_settings(), windowed=True, splash=False)

    @classmethod
    def tearDownClass(cls):
        cls.win.plugin_window.shutdown()
        cls.win.tracks.shutdown()
        cls.win.engine.stop()

    def setUp(self):
        self.calls = []
        win = self.win
        self.kits = [
            {"id": "avl", "name": "AVL Red Zeppelin", "engine": "carla", "path": "http://x#RedZeppelin",
             "plugin_format": "lv2", "type": "drums"},
            {"id": "sal", "name": "Salamander", "engine": "sfizz", "path": "x.sfz", "type": "drums"},
            {"id": "mt", "name": "MT Power Drum Kit", "engine": "carla", "path": "mt.vst3", "type": "drums"},
            {"id": "ep", "name": "Rhodes", "engine": "sfizz", "path": "ep.sfz", "type": "keys"},
            {"id": "ds", "name": "Decent Sampler", "engine": "carla", "path": "ds.vst3", "type": "drums", "hidden": True},
        ]
        win.kits = self.kits
        win.engine._kit = self.kits[0]
        win.engine.status.state = em.EngineState.RUNNING
        win.engine._show_ui = False
        win.plugin_window.kit = None
        win.plugin_window.timer.stop()
        win.settings["plugin_ui_auto"] = False
        self._bar_possible = plugin_window.bar_possible
        plugin_window.bar_possible = lambda: False

        def fake_start(kit, show_ui=False, force=False):
            self.calls.append((kit["id"], show_ui, force))
            win.engine._kit = kit
            win.engine._show_ui = show_ui
            return False
        win.engine.start_kit = fake_start

    def tearDown(self):
        plugin_window.bar_possible = self._bar_possible
        self.win.plugin_window.release()

    def test_open_is_timed_and_close_restarts_headless(self):
        win = self.win
        win.open_plugin_window(minutes=5)
        self.assertEqual(self.calls, [("avl", True, False)])
        self.assertTrue(win.plugin_window_open())
        self.assertTrue(win.plugin_window.timer.isActive())
        self.assertEqual(win.plugin_window.timer.interval(), 5 * 60_000)
        win.close_plugin_window()
        wait(600)                                          # the headless restart is deferred for the state file
        self.assertEqual(self.calls[-1], ("avl", False, True))
        self.assertFalse(win.plugin_window.timer.isActive())
        self.assertFalse(win.engine.ui_shown)

    def test_not_a_plugin_preset(self):
        self.win.engine._kit = self.kits[1]
        self.win.open_plugin_window(minutes=2)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.win.plugin_window.timer.isActive())

    def test_window_closed_elsewhere_stops_the_timer(self):
        win = self.win
        win.open_plugin_window(minutes=2)
        self.assertTrue(win.plugin_window.timer.isActive())
        win.engine._show_ui = False                        # watchdog restarted the preset without its window
        st = em.EngineStatus()
        st.state = em.EngineState.RUNNING
        st.kit_id = "avl"
        win.on_engine_status(st)
        self.assertFalse(win.plugin_window.timer.isActive())
        self.assertIsNone(win.plugin_window.kit)

    def test_auto_open_setting_and_step_kit(self):
        win = self.win
        win.settings["plugin_ui_auto"] = True
        os.environ.setdefault("DISPLAY", ":0")
        win.unclean_start = False
        win.select_kit(self.kits[0], user_tap=False)        # an automatic load never opens a window
        self.assertEqual(self.calls[-1], ("avl", False, False))
        win.select_kit(self.kits[0], user_tap=True)         # a tap of yours does
        self.assertEqual(self.calls[-1], ("avl", True, False))
        self.assertTrue(win.plugin_window.active)
        win.step_kit(+1)                                    # Salamander: no window, SoundJam visible again
        self.assertEqual(self.calls[-1], ("sal", False, False))
        self.assertFalse(win.plugin_window.active)
        win.step_kit(+1)                                    # MT Power: a window again
        self.assertEqual(self.calls[-1], ("mt", True, False))
        win.step_kit(+1)                                    # wraps to the first drum preset; keys and hidden entries skipped
        self.assertEqual(self.calls[-1], ("avl", True, False))
        self.assertNotIn("ds", [c[0] for c in self.calls])
        win.settings["plugin_ui_auto"] = False
        win.select_kit(self.kits[2], user_tap=True)         # setting off: plain load, bar released
        self.assertEqual(self.calls[-1], ("mt", False, False))
        self.assertFalse(win.plugin_window.active)
        win.settings["plugin_ui_auto"] = True
        win.unclean_start = True                            # after a crash: stays closed even for a tap
        win.select_kit(self.kits[0], user_tap=True)
        self.assertEqual(self.calls[-1], ("avl", False, False))
        win.unclean_start = False

    def test_bar_process_when_possible(self):
        win = self.win
        plugin_window.bar_possible = lambda: True            # offscreen helper stands in for X11
        how = win.plugin_window.open(self.kits[0], 5, sub="1 of 3")
        self.assertEqual(how, "bar")
        self.assertTrue(win.plugin_window.bar_up)
        self.assertEqual(win.plugin_window.timer.interval(), plugin_window.BAR_SAFETY_MINUTES * 60_000)
        win.plugin_window.close("test")
        self.assertFalse(win.plugin_window.bar_up)

    def test_speaker_icon_mutes_and_slider_geometry(self):
        win = self.win
        win._muted = False
        win.vol_icon.on_tap()
        self.assertTrue(win._muted)
        self.assertEqual(win.vol_lbl.text(), "MUTE")
        win.vol_icon.on_tap()
        self.assertFalse(win._muted)
        sl = win.slider
        sl.resize(200, 40)
        sl.setValue(sl.maximum())
        handle, groove = sl._rects()
        self.assertEqual(handle.right(), groove.right(), "at the maximum the knob ends where the track ends")
        sl.setValue(sl.minimum())
        handle, groove = sl._rects()
        self.assertEqual(handle.left(), groove.left())
        self.assertEqual(sl._value_at(sl.width() - 1), sl.maximum())
        self.assertEqual(sl._value_at(0), sl.minimum())

    def test_crash_report_dialog_fills_in(self):
        import tracks_ui
        d = tracks_ui.CrashReportDialog(self.win)
        d.show()
        deadline = time.time() + 15
        while d.status_lbl.text().startswith("reading") and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        self.assertTrue(d.text.toPlainText().startswith("SoundJam crash report"), d.status_lbl.text())
        self.assertIn("sections", d.status_lbl.text())
        d.close()

    def test_raise_window_never_recreates_the_surface(self):
        """Re-creating the kiosk window (hide + show) has crashed the compositor: raise_window must only raise."""
        win = self.win
        win.show()
        win._windowed = False
        hidden = []
        orig = win.hide
        win.hide = lambda: hidden.append(True) or orig()
        try:
            win.raise_window()
        finally:
            win._windowed = True
            win.hide = orig
        self.assertEqual(hidden, [])
        self.assertTrue(win.isVisible())


if __name__ == "__main__":
    unittest.main()
