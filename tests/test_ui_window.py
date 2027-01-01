"""app/main.py MainWindow behaviour that needs the real widgets (offscreen, demo mode): the timed plugin window."""
import os
import sys
import tempfile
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

app = QApplication.instance() or QApplication([])


class PluginWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.D = main.Dim(800, 480)
        app.setStyleSheet(main.build_style(main.D))
        cls.win = main.MainWindow(config.load_settings(), windowed=True, splash=False)

    @classmethod
    def tearDownClass(cls):
        cls.win.tracks.shutdown()
        cls.win.engine.stop()

    def setUp(self):
        self.calls = []
        win = self.win
        self.kit = {"id": "avl", "name": "AVL Red Zeppelin", "engine": "carla", "path": "http://x#RedZeppelin",
                    "plugin_format": "lv2", "type": "drums"}
        win.engine._kit = self.kit
        win.engine.status.state = em.EngineState.RUNNING

        def fake_start(kit, show_ui=False, force=False):
            self.calls.append((kit["id"], show_ui, force))
            win.engine._show_ui = show_ui
            return False
        win.engine.start_kit = fake_start

    def test_open_is_timed_and_close_restarts_headless(self):
        win = self.win
        win.open_plugin_window(minutes=5)
        self.assertEqual(self.calls, [("avl", True, False)])
        self.assertTrue(win.plugin_window_open())
        self.assertTrue(win._plugin_window_timer.isActive())
        self.assertEqual(win._plugin_window_timer.interval(), 5 * 60_000)
        win.close_plugin_window()
        self.assertEqual(self.calls[-1], ("avl", False, True))
        self.assertFalse(win._plugin_window_timer.isActive())
        self.assertFalse(win.engine.ui_shown)

    def test_not_a_plugin_preset(self):
        self.win.engine._kit = {"id": "sf", "name": "Salamander", "engine": "sfizz", "path": "x.sfz"}
        self.win.open_plugin_window(minutes=2)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.win._plugin_window_timer.isActive())

    def test_window_closed_elsewhere_stops_the_timer(self):
        win = self.win
        win.open_plugin_window(minutes=2)
        self.assertTrue(win._plugin_window_timer.isActive())
        # the watchdog restarted the preset without its window (crash, or the window was closed on X11)
        win.engine._show_ui = False
        st = em.EngineStatus()
        st.state = em.EngineState.RUNNING
        st.kit_id = "avl"
        win.on_engine_status(st)
        self.assertFalse(win._plugin_window_timer.isActive())

    def test_raise_window_survives_hide_show(self):
        win = self.win
        win._windowed = False
        try:
            win.raise_window()
        finally:
            win._windowed = True
        self.assertTrue(win.isVisible() or not app.platformName())   # offscreen: visible again after show()


if __name__ == "__main__":
    unittest.main()
