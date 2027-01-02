"""Every button does its job AND the screen shows it: an end-to-end pass over the UI's actions in demo mode
(offscreen Qt, a temp library, the in-process audio engine). Written after a night of 'I tapped it and nothing
happened' reports."""
import os
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["SOUNDJAM_CONFIG_DIR"] = tempfile.mkdtemp(prefix="soundjam-actcfg-")
os.environ["SOUNDJAM_LIBRARY_DIR"] = tempfile.mkdtemp(prefix="soundjam-actlib-")

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import config  # noqa: E402
import fxchain  # noqa: E402
import main  # noqa: E402
import tracks as tr  # noqa: E402
import tracks_session  # noqa: E402
import tracks_ui  # noqa: E402

app = QApplication.instance() or QApplication([])


def pump(ms: int = 50) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for(pred, timeout: float = 6.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        pump(20)
    return pred()


def add_layer(session, name="Drums 1", seconds=1):
    import numpy as np
    song = session.song
    frames = 48000 * seconds
    t = song.add_track(name, song.new_track_file(name), "drums", frames=frames)
    with tr.WavWriter(song.path_of(t)) as w:
        w.write(np.zeros((frames, 2), np.float32))
    song.save()
    session._apply_song(song)
    return t


class Actions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.D = main.Dim(800, 480)
        app.setStyleSheet(main.build_style(main.D))
        cls.win = main.MainWindow(config.load_settings(), windowed=True, splash=False)
        cls.win.resize(800, 480)
        cls.win.settings["share_auto"] = False          # the automatic report timer must not race these tests
        cls.win.show()
        pump(300)
        if cls.win._wizard is not None:
            cls.win._wizard._finish(None)
        cls.win.tracks.start()

    @classmethod
    def tearDownClass(cls):
        cls.win.plugin_window.shutdown()
        cls.win.tracks.shutdown()
        cls.win.engine.stop()
        cls.win.close()

    # ---- crash reports to the developer ---------------------------------------
    def test_share_report_connects_once_then_sends(self):
        """A fresh device: Share in the crash report runs the one-time GitHub connection (a job whose log shows the
        code), then the report goes out by itself and the dialog and the Settings row say so."""
        import reports
        win = self.win
        fake = tempfile.mkdtemp(prefix="soundjam-fakeremote-")
        os.environ["SOUNDJAM_CONFIG_DIR"] = str(reports.REPORTS_DIR.parent)   # the connect job (a child process) must
        os.environ["SOUNDJAM_REPORTS_FAKE_REMOTE"] = fake                      # write the state where this process reads it
        reports.save_state({})
        reports.FAKE_REMOTE = None
        win.show_page("settings")
        pump(100)
        win.settings_page.refresh()                    # the page may already be up (no showEvent): read the state now
        self.assertIn("not connected", win.settings_page.r_share._value)
        d = tracks_ui.CrashReportDialog(win)
        d.show()
        self.assertTrue(wait_for(lambda: "lines" in d._status, 20), d._status)
        seen: dict = {}

        def let_it_run():
            dlg = win.findChild(main.JobDialog)
            if dlg is None:
                ask = win.findChild(main.ListDialog)         # "GitHub or a public link?": take GitHub
                if ask is not None and ask.isVisible():
                    ask._pick("gh")
                QTimer.singleShot(100, let_it_run)
                return
            seen["title"] = dlg.job.title
            reports.FAKE_REMOTE = fake                 # the upload goes to a folder instead of GitHub
            dlg.accept()                               # Close keeps the job running in the background
        QTimer.singleShot(300, let_it_run)
        d._share()                                     # blocks while the job dialog is up
        self.assertEqual(seen.get("title"), "Connect GitHub for crash reports")
        self.assertTrue(wait_for(lambda: d._status.startswith("Shared as reports/"), 40), d._status)
        self.assertTrue(any("DEMO-1234" in ln for ln in win.job.log), list(win.job.log))
        files = list(pathlib.Path(fake).glob("*-manual/report.txt"))
        self.assertEqual(len(files), 1)
        self.assertIn("==== Crash report", files[0].read_text(encoding="utf-8"))
        self.assertIn("==== Engine log (last 200 lines)", files[0].read_text(encoding="utf-8"))
        win.show_page("settings")
        pump(100)
        win.settings_page.refresh()
        self.assertIn("demo", win.settings_page.r_share._value,
                      f"state {reports.STATE_FILE}: {reports.load_state()} fake={reports.FAKE_REMOTE} log={list(win.job.log)[-3:]}")
        d.accept()
        pump(50)

    # ---- effect chains -----------------------------------------------------------
    def test_chain_dialog_adds_moves_mutes_removes(self):
        """The + box adds effects in order, the footer moves / mutes / removes them, knobs apply live and save on
        release, and the track / bus / master dialogs open it."""
        win, s = self.win, self.win.tracks
        song = s.new_song("loop", "Chain take")
        add_layer(s, "Keys")
        applied: list = []
        d = tracks_ui.ChainDialog(win, win, "Keys: effects", [], lambda items, save=True: applied.append((items, save)))
        orig = main.ListDialog.pick
        try:
            main.ListDialog.pick = staticmethod(lambda *a, **k: "chorus")
            d._add()
            main.ListDialog.pick = staticmethod(lambda *a, **k: "eq")
            d._add()
            main.ListDialog.pick = staticmethod(lambda *a, **k: "phaser")
            d._add()
        finally:
            main.ListDialog.pick = orig
        self.assertEqual([i["type"] for i in d.items], ["chorus", "eq", "phaser"])
        self.assertEqual(d.sel, 2)
        self.assertTrue(d._rows, "the phaser's knobs are shown")
        d._set_param("mix", 80, save=False)
        self.assertEqual(applied[-1][1], False)
        self.assertEqual(applied[-1][0][2]["mix"], 80.0)
        d._move(-1)
        self.assertEqual([i["type"] for i in d.items], ["chorus", "phaser", "eq"])
        self.assertEqual(d.sel, 1)
        d._mute()
        self.assertFalse(d.items[1]["on"])
        self.assertEqual(d.mute_btn.text(), "Unmute")
        d._remove()
        self.assertEqual([i["type"] for i in d.items], ["chorus", "eq"])
        self.assertTrue(applied[-1][1])
        d.close()
        # the real thing: the track's chain reaches the session and the engine's mix
        tid = song.tracks[0].id
        s.set_track(tid, fx=[{"type": "flanger", "mix": 60}])
        self.assertEqual(s.song.get(tid).fx[0]["type"], "flanger")
        self.assertIn("fx", tracks_session._mix_kwargs(s.song.get(tid)))
        s.set_bus("a", fx=[{"type": "eq", "low": 3}])
        self.assertEqual(s.song.buses["a"]["fx"][0]["low"], 3.0)
        s.set_master(fx=[{"type": "phaser"}])
        self.assertIn("chain: Phaser", tr.describe_master(s.song.master))
        td = tracks_ui.TrackDialog(win, win, s, tid)
        self.assertTrue(any(b.text() == "Effects" for b in td.findChildren(main.QPushButton)))
        td.close()
        md = tracks_ui.MasterDialog(win, win, s)
        self.assertTrue(any(b.text() == "Chain" for b in md.findChildren(main.QPushButton)))
        md.close()
        bd = tracks_ui.BusDialog(win, win, s, "a")
        self.assertTrue(any(b.text() == "Effects" for b in bd.findChildren(main.QPushButton)))
        bd.close()

    # ---- demos ---------------------------------------------------------------
    def test_demos_delete_rename_star_and_list(self):
        win, s = self.win, self.win.tracks
        a = s.new_song("loop", "Alpha take")
        add_layer(s)
        b = s.new_song("loop", "Beta take")
        add_layer(s)
        win.show_page("demos")
        pump(100)
        page = win.demos_page
        titles = lambda: [sg.title for sg in s.songs() if sg.tracks]  # noqa: E731
        self.assertIn("Alpha take", titles())
        self.assertIn("Beta take", titles())
        # delete a piece that is not open: gone from disk and from the list
        self.assertTrue(s.delete_song(a))
        page.refresh()
        self.assertNotIn("Alpha take", titles())
        self.assertFalse(a.folder.exists())
        # delete the open piece: gone too, and no look-alike 'Demo N' takes its place
        before = {sg.folder.name for sg in s.songs()}
        self.assertTrue(s.delete_song(b))
        page.refresh()
        after = {sg.folder.name for sg in s.songs()}
        self.assertNotIn(b.folder.name, after)
        self.assertEqual(after - before, set(), "deleting must not create a new piece")
        self.assertIsNone(s.song)
        # the Loop page gets a piece again when shown
        win.show_page("loop")
        pump(100)
        self.assertIsNotNone(s.song)
        # rename and star show up in the list
        c = s.song
        add_layer(s)
        s.rename("Gamma", c)
        s.star(c, True)
        page.refresh()
        row_texts = [w.text() for w in page.findChildren(main.QPushButton) if "Gamma" in w.text()]
        self.assertTrue(row_texts, "renamed piece is listed")
        self.assertTrue(s.songs()[0].starred, "starred pieces come first")
        # an empty default-named piece is not listed
        s.new_song("loop")
        page.refresh()
        listed = [w.text().split("\n")[0] for w in page.findChildren(main.QPushButton) if "\n" in w.text()]
        self.assertFalse(any(t.startswith("Demo ") for t in listed), listed)

    def test_undo_and_new_on_the_loop_page(self):
        win, s = self.win, self.win.tracks
        s.new_song("loop", "Undo me")
        add_layer(s, "L1")
        add_layer(s, "L2")
        win.show_page("loop")
        pump(100)
        page = win.loop_page
        self.assertEqual(len(s.song.tracks), 2)
        page.undo()
        pump(50)
        self.assertEqual(len(s.song.tracks), 1)
        self.assertEqual(s.song.tracks[0].name, "L1")
        page.refresh()
        self.assertIn("1 layer", page.state_lbl.text())
        page._new()
        pump(50)
        self.assertEqual(len(s.song.tracks), 0)
        self.assertEqual(page.state_lbl.text(), "Ready")

    def test_options_dialog_changes_persist(self):
        win = self.win
        win.tracks.new_song("loop", "Opts")
        win.show_page("loop")
        pump(50)
        d = tracks_ui.OptionsDialog(win, win.loop_page)
        d.show()
        pump(50)
        d._count_in_bars(2)
        d._tone()
        win.looper.set_option("click_volume", 1.0)      # a known start (another suite may have moved it)
        d._click_volume(-2)
        d._ts(3, 4)
        d._measures(3)
        d._bpm(+5)
        cfg = win.looper.cfg
        self.assertEqual(cfg.count_in_bars, 2)
        self.assertNotEqual(cfg.click_tone, "woodblock")
        self.assertAlmostEqual(cfg.click_volume, 0.9, places=2)
        self.assertEqual((cfg.beats_per_bar, cfg.beat_unit), (3, 4))
        self.assertEqual(cfg.measures, 3)
        saved = win.settings.get("looper", {})
        self.assertEqual(saved.get("count_in_bars"), 2)
        self.assertEqual(saved.get("measures"), 3)
        self.assertIn("3 bars", win.loop_page.sub_lbl.text() if (win.loop_page.refresh() or True) else "")
        self.assertTrue(d.ci_btns[2].is_on())
        d.close()

    def test_mix_dialog_remove_last_and_mute(self):
        win, s = self.win, self.win.tracks
        s.new_song("loop", "Mix me")
        add_layer(s, "A")
        add_layer(s, "B")
        win.show_page("loop")
        pump(50)
        d = tracks_ui.MixDialog(win, win.loop_page)
        d.show()
        pump(50)
        rows = d.findChildren(tracks_ui.LayerRow)
        self.assertEqual(len(rows), 2)
        rows[0].mute.click()
        pump(30)
        self.assertTrue(s.song.tracks[0].mute)
        d._undo()
        pump(50)
        self.assertEqual(len(s.song.tracks), 1)
        self.assertEqual(len(d.findChildren(tracks_ui.LayerRow)), 1, "the list follows the removal")
        d.close()

    # ---- settings --------------------------------------------------------------
    def test_settings_toggles_and_choosers(self):
        win = self.win
        page = win.settings_page
        win.show_page("settings")
        pump(50)
        before = bool(win.settings.get("hide_cursor", True))
        page.r_cursor.click()
        pump(30)
        self.assertEqual(bool(win.settings.get("hide_cursor")), not before)
        self.assertEqual(page.r_cursor.val.text(), "OFF" if before else "ON")
        page.r_cursor.click()
        pump(30)
        # choosers: patch the list dialog to answer at once
        orig = main.ListDialog.pick
        try:
            main.ListDialog.pick = staticmethod(lambda *a, **k: "256")
            page.r_lat_keys.click()
            pump(50)
            self.assertEqual(win.settings["latency_by_type"]["keys"], 256)
            self.assertIn("256", page.r_lat_keys.val.text())
            self.assertIn("auto", page.r_lat_drums.val.text(), "the other instruments keep their own row")
            main.ListDialog.pick = staticmethod(lambda *a, **k: "auto")
            page.r_lat_keys.click()
            pump(50)
            self.assertEqual(win.settings["latency_by_type"]["keys"], "auto")
            main.ListDialog.pick = staticmethod(lambda *a, **k: "titan")
            page.r_output.click()
            pump(50)
            self.assertEqual(win.settings.get("audio_output"), "titan")
            self.assertIn("Titan", page.r_output.val.text())
            main.ListDialog.pick = staticmethod(lambda *a, **k: "analog")
            page.r_output.click()
            pump(50)
        finally:
            main.ListDialog.pick = orig
        win.settings["plugin_ui_auto"] = False          # another suite may have left it on in the shared settings file
        page.r_plugin_auto.click()
        pump(30)
        self.assertTrue(win.settings.get("plugin_ui_auto"))
        page.r_plugin_auto.click()
        pump(30)
        self.assertFalse(win.settings.get("plugin_ui_auto"))

    # ---- fx page -----------------------------------------------------------------
    def test_fx_page_types_mute_and_both_off(self):
        win = self.win
        win.show_page("fx")
        pump(50)
        fx = win.fx_page
        fx.echo_type.setCurrentIndex(max(0, fx.echo_type.findData("tape")))
        fx.rev_type.setCurrentIndex(max(0, fx.rev_type.findData("hall")))
        fx.apply()
        pump(50)
        m = win.settings["master"]
        self.assertEqual((m["echo"], m["reverb"]), ("tape", "hall"))
        self.assertIn("Tape", fxchain.describe_master(win.settings))
        fx._mutes["echo"] = False                      # a known start (another suite may have left it muted)
        fx.echo_mute.set_muted(False)
        fx._toggle_mute("ECHO")
        fx.apply()
        self.assertTrue(win.settings["master"]["echo_mute"])
        self.assertIn("(muted)", fxchain.describe_master(win.settings))
        self.assertTrue(fx.echo_mute.muted)
        fx._all_off()
        pump(50)
        self.assertEqual(win.settings["master"]["echo"], "off")
        self.assertEqual(fxchain.describe_master(win.settings), "off")
        self.assertEqual(win.fx_btn.text(), "FX")

    # ---- kits / favourites / volume ---------------------------------------------------
    def test_favourite_star_and_volume_mute(self):
        win = self.win
        kit = next(k for k in win.kits if k.get("available", True) and not k.get("hidden"))
        win.settings["favourites"] = []
        win.toggle_favourite(kit)
        self.assertIn(kit["id"], win.settings["favourites"])
        win.toggle_favourite(kit)
        self.assertNotIn(kit["id"], win.settings["favourites"])
        win._muted = False
        win.toggle_mute()
        self.assertTrue(win._muted)
        win.slider.setValue(min(100, win.slider.value() + 1))       # moving the slider unmutes
        pump(30)
        self.assertFalse(win._muted)

    # ---- tabs remember their sound, pad mapping saves, held buttons repeat -------------------
    def test_tab_recalls_last_sound(self):
        win = self.win
        drums = [k for k in win.kits if k.get("type", "drums") == "drums" and k.get("available", True) and not k.get("hidden")]
        keys = [k for k in win.kits if k.get("type") == "keys" and k.get("available", True) and not k.get("hidden")]
        self.assertTrue(drums and keys)
        calls = []
        orig = win.engine.start_kit
        win.status = main.EngineStatus()                  # not "busy" from an earlier test's reload
        win.engine.start_kit = lambda kit, show_ui=False, force=False: calls.append(kit["id"]) or False
        try:
            win.select_kit(drums[0], user_tap=True)
            win.select_kit(keys[0], user_tap=True)
            self.assertEqual(win.settings["last_kit_by_type"]["drums"], drums[0]["id"])
            win.engine._kit = keys[0]
            calls.clear()
            win.set_mode("drums")                    # back on the Drums tab: the drum kit loads again
            self.assertEqual(calls, [drums[0]["id"]])
            self.assertEqual(win.mode, "drums")
            self.assertTrue(win.mode_btns["drums"].is_on())
        finally:
            win.engine.start_kit = orig

    def test_monitor_pad_mapping_saves(self):
        win = self.win
        kit = next(k for k in win.kits if k.get("type", "drums") == "drums" and k.get("available", True) and not k.get("hidden"))
        win.engine._kit = kit
        win.show_page("monitor")
        pump(50)
        mon = win.monitor_page
        mon._pick(38)
        mon._nudge(+2)
        self.assertEqual((mon.map_in, mon.map_out), (38, 40))
        self.assertIn("Pad note 38", mon.map_in_lbl.text())
        mon._save()
        pump(30)
        self.assertEqual(kit["midi_map"]["notes"]["38"], 40)
        saved = next(k for k in config.load_kits() if k["id"] == kit["id"])
        self.assertEqual(saved["midi_map"]["notes"]["38"], 40, "kits.json carries the mapping")
        mon._reset()
        pump(30)
        saved = next(k for k in config.load_kits() if k["id"] == kit["id"])
        self.assertNotIn("38", (saved.get("midi_map") or {}).get("notes", {}))

    def test_repeat_button_repeats_while_held(self):
        steps = []
        b = main.RepeatButton("+", lambda d: steps.append(d), +1)
        b.show()
        b.setDown(True)
        b._down()
        self.assertEqual(steps, [])
        b._tick()
        b._tick()
        self.assertEqual(steps, [1, 1])
        b.setDown(False)
        b._up()
        b._click()
        self.assertEqual(steps, [1, 1], "a held button does not step once more on release")
        b._down()
        b._up()
        b._click()
        self.assertEqual(steps, [1, 1, 1], "a plain tap steps once")

    # ---- the core flow: record a loop take from the page, see it become a layer ---------------
    def test_record_a_take_from_the_loop_page(self):
        win, s, lp = self.win, self.win.tracks, self.win.looper
        if not s.active:
            self.skipTest("audio layers not active in this environment")
        s.new_song("loop", "Take test")
        lp.set_bpm(240)
        lp.set_time_signature(4, 4)
        lp.set_measures(1)                                  # one bar at 240 BPM = 1 s
        lp.set_option("count_in", False)
        lp.set_option("start_trigger", "any")
        win.show_page("loop")
        pump(100)
        page = win.loop_page
        page.refresh()
        self.assertTrue(page.go_btn.text().startswith("● RECORD"), page.go_btn.text())
        page._go()                                          # arm
        pump(30)
        self.assertIn(lp.state.name, ("ARMED", "RECORDING"))   # a demo-mode note may already have started the take
        page.refresh()
        self.assertTrue("Cancel" in page.go_btn.text() or "Done" in page.go_btn.text(), page.go_btn.text())
        win.router._route([0x99, 36, 100], "Simmons Titan 50")   # first hit starts bar 1
        self.assertTrue(wait_for(lambda: lp.state.name == "RECORDING", 3), lp.state)
        page.refresh()
        self.assertIn("Recording", page.state_lbl.text())
        self.assertTrue(wait_for(lambda: lp.state.name == "PLAYING", 8), lp.state)
        self.assertTrue(wait_for(lambda: len(s.song.tracks) == 1, 8), "the take became layer 1")
        page.refresh()
        self.assertIn("RECORD MORE", page.go_btn.text())
        self.assertTrue(page.play_btn.isVisible())
        page._play_stop()                                   # stop
        pump(50)
        self.assertEqual(lp.state.name, "STOPPED")
        page.refresh()
        self.assertIn("1 layer", page.state_lbl.text())

    # ---- health ---------------------------------------------------------------------
    def test_health_page_runs_and_clears(self):
        win = self.win
        win.show_page("health")
        self.assertTrue(wait_for(lambda: bool(win.health_page.checks), 20), "checks arrive")
        n = len(win.health_page.checks)
        self.assertGreater(n, 5)
        win.health_page._clear_crashes()          # first tap arms
        self.assertEqual(win.health_page.clear_btn.text(), "Sure?")
        win.health_page._clear_crashes()          # second tap clears and re-runs
        self.assertTrue(wait_for(lambda: win.health_page.clear_btn.text() == "Clear crashes", 5))

    # ---- the top bar: Tuner tab instead of ★, the MIDI socket, the Wi-Fi signal ------------------
    def test_no_star_tab_and_tuner_tab(self):
        win = self.win
        self.assertNotIn("live", win.mode_btns)
        self.assertEqual(list(win.mode_btns), ["drums", "keys", "guitar"])
        self.assertEqual(win.tuner_btn.text(), "Tuner")
        win.tuner_btn.click()
        pump(80)
        self.assertEqual(win.pages.currentIndex(), win.page_index["tuner"])
        self.assertTrue(win.tuner_btn.is_on())
        self.assertTrue(win.tuner.running, "the tuner runs while its page is on screen")
        self.assertFalse(win.tuner_page.done_btn.isVisible())
        self.assertFalse(any(b.is_on() for b in win.tab_btns.values()))
        win.tuner_btn.click()                                  # a second tap goes back to the kits
        pump(80)
        self.assertEqual(win.pages.currentIndex(), win.page_index["kits"])
        self.assertFalse(win.tuner.running, "leaving the page stops what it started")
        self.assertFalse(win.tuner_btn.is_on())
        win.show_page("tuner")
        win.set_mode("keys")                                   # a library tab leaves the tuner page too
        self.assertEqual(win.pages.currentIndex(), win.page_index["kits"])
        self.assertFalse(win.tuner.running)
        # favourites still work without their tab
        kit = next(k for k in win.kits if k.get("available", True) and not k.get("hidden"))
        win.settings["favourites"] = [kit["id"]]
        self.assertEqual([k["id"] for k in win.favourite_kits()], [kit["id"]])
        win.settings["favourites"] = []

    def test_midi_icon_blinks_until_connected(self):
        win = self.win
        icon = win.midi_icon
        win.router._inputs = {}
        win.update_top()
        self.assertFalse(icon.connected)
        self.assertTrue(icon.blinking)
        phase = icon._phase
        self.assertTrue(wait_for(lambda: icon._phase != phase, 2), "the socket blinks")
        self.assertNotIn("MIDI", win.status_lbl.text(), "the text is gone; the socket says it")
        win.router._inputs = {"Simmons Titan 50:Titan MIDI 1 24:0": object()}
        win.update_top()
        self.assertTrue(icon.connected)
        self.assertFalse(icon.blinking, "solid once a device is connected")
        self.assertTrue(icon._phase)
        icon.on_tap()
        self.assertIn("Simmons Titan 50", win.toast_lbl.text())
        win.router._inputs = {}
        win.update_top()
        self.assertTrue(icon.blinking)
        icon.on_tap()
        self.assertIn("Looking for a MIDI device", win.toast_lbl.text())

    def test_wifi_row_icon_and_chooser(self):
        import wifi
        win = self.win
        win.show_page("settings")
        win._apply_wifi(wifi.quick_status())
        row = win.settings_page.r_wifi
        self.assertEqual(row.lbl.text(), "Wi-Fi")
        self.assertIn("SoundJam Demo", row._value)
        self.assertIn("72 %", row._value)
        self.assertTrue(win.wifi_icon.isVisible())
        self.assertEqual(win.wifi_icon.bars, 3)
        win.wifi_icon.set_state({"kind": "wifi", "ssid": "", "signal": None})
        self.assertEqual(win.wifi_icon.bars, 0)
        win.wifi_icon.set_state({"kind": "none"})
        self.assertFalse(win.wifi_icon.isVisible())
        win.wifi_icon.set_state(wifi.quick_status())
        d = main.WifiDialog(win)
        d.show()
        self.assertTrue(wait_for(lambda: bool(d.networks), 5), "the scan fills the list")
        names = [r.lbl.text() for r in d.findChildren(main.SettingRow)]
        self.assertEqual(names[0], "SoundJam Demo")
        self.assertIn("Cafe Free", names)
        self.assertTrue(d.forget_btn.isVisible(), "joined: Forget is offered")
        self.assertIn("3 in range", d.status.text())
        d.close()
        # joining an open network runs the join job and the row follows
        win.join_wifi("Cafe Free", "", show=False)
        self.assertTrue(wait_for(lambda: win.job is not None and not win.job.running, 20))
        self.assertEqual(win.job.exit_code, 0, list(win.job.log))
        self.assertTrue(wait_for(lambda: "Cafe Free" in win.settings_page.r_wifi._value, 5), win.settings_page.r_wifi._value)
        wifi._demo_joined["ssid"] = wifi.DEMO_SSID
        win._apply_wifi(wifi.quick_status())

    def test_keyboard_symbols_layer(self):
        d = tracks_ui.TextDialog(self.win, "Password", "", limit=8)
        d._key("a")
        d._toggle_symbols()
        self.assertEqual(d.sym_btn.text(), "abc")
        keys = {str(b.property("ch")) for row in d.keys for b in row}
        for ch in "!@#$%^&*()_+=.,?/:;":
            self.assertIn(ch, keys, ch)
        d.keys[1][0].click()                                    # "!" on the second row
        d._toggle_symbols()
        self.assertEqual(d.sym_btn.text(), "#+=")
        d.keys[1][0].click()                                    # back to "q"
        self.assertEqual(d.text, "A!q")                         # ⇧ is on for the first letter
        for _ in range(10):
            d._key("x")
        self.assertEqual(len(d.text), 8, "the limit holds")
        d.close()


if __name__ == "__main__":
    unittest.main()
