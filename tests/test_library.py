"""app/library.py: the SoundJam Library folder - new folders are detected, settled, imported, removed."""
import json
import os
import struct
import sys
import tempfile
import time
import unittest
import wave
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import library  # noqa: E402

OLD = time.time() - 3600


def wav(path: Path, seconds: float = 0.01) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        n = int(48000 * seconds)
        w.writeframes(struct.pack("<" + "h" * n, *([0] * n)))
    os.utime(path, (OLD, OLD))


def settle(folder: Path) -> None:
    """Pretend every file was written an hour ago (a copy that has finished)."""
    for p in folder.rglob("*"):
        os.utime(p, (OLD, OLD))
    os.utime(folder, (OLD, OLD))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "lib"
        library.ensure_layout(self.root)
        self.kits = Path(self.tmp.name) / "kits.json"
        self.kits.write_text(json.dumps({"kits": [{"name": "GM Studio Kit", "engine": "fluidsynth", "path": "x.sf2"}],
                                         "keys": []}), encoding="utf-8")
        self.state = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def pad(self, kind="Keys", name="Arctic Pad"):
        d = self.root / kind / name
        for n in ("C3", "E3", "G3", "C4"):
            wav(d / f"pad_{n}.wav")
        settle(d)
        return d

    def two_pass(self, force=False, run=None):
        """Two scans a 'long' time apart, like the watcher does: the second one imports."""
        first = library.scan(self.root, now=time.time())
        kw = dict(kits_file=self.kits, state_file=self.state, log_fn=lambda *_: None, force=force)
        if run is not None:
            kw["run"] = run
        return library.sync(self.root, previous=first, previous_time=time.time() - 60, **kw)

    def kits_doc(self):
        return json.loads(self.kits.read_text(encoding="utf-8"))


class Layout(Base):
    def test_layout_and_readme(self):
        for k in library.KINDS:
            self.assertTrue((self.root / k).is_dir())
        self.assertIn("Drums/", (self.root / "README.txt").read_text(encoding="utf-8"))

    def test_scan_ignores_junk_loose_files_and_hidden(self):
        self.pad()
        wav(self.root / "Keys" / "loose.wav")              # a loose sample is not a library
        (self.root / "Keys" / ".DS_Store").write_text("x")
        (self.root / "Keys" / "._hidden").mkdir()
        (self.root / "Drums" / "Thumbs.db").write_text("x")
        entries = library.scan(self.root)
        self.assertEqual(sorted(entries), ["Keys/Arctic Pad"])
        e = entries["Keys/Arctic Pad"]
        self.assertEqual(e.nfiles, 4)
        self.assertFalse(e.busy)
        self.assertFalse(e.is_archive)

    def test_guitar_folder_is_one_entry(self):
        (self.root / "Guitar" / "NAM library").mkdir()
        (self.root / "Guitar" / "NAM library" / "TS808.nam").write_text("{}")
        (self.root / "Guitar" / "cab.wav").write_bytes(b"RIFF")
        settle(self.root / "Guitar")
        entries = library.scan(self.root)
        self.assertEqual(list(entries), ["Guitar/*"])
        res = library.import_entry(entries["Guitar/*"], kits_file=self.kits)
        self.assertEqual(res["result"], "ok")
        self.assertEqual((res["nam"], res["irs"]), (1, 1))
        self.assertIn("presets", res)
        # a Guitar folder that an older version only counted (no presets in its record) is imported again, unchanged
        e = entries["Guitar/*"]
        old_state = {e.key: {"digest": e.digest, "result": "ok", "nam": 1, "irs": 1}}
        todo, _waiting = library.pending(entries, old_state, entries, 999.0)
        self.assertEqual([x.key for x in todo], ["Guitar/*"])
        new_state = {e.key: {"digest": e.digest, "result": "ok", "presets": ["x"]}}
        self.assertEqual(library.pending(entries, new_state, entries, 999.0)[0], [])

    def test_recent_files_mean_busy(self):
        d = self.pad()
        (d / "pad_D3.wav").write_bytes(b"RIFF")             # written just now: the copy is still running
        e = library.snapshot("Keys", d)
        self.assertTrue(e.busy)
        todo, waiting = library.pending({e.key: e}, {}, {e.key: e}, 100.0)
        self.assertEqual(todo, [])
        self.assertEqual(waiting, 1)

    def test_pending_needs_two_identical_looks(self):
        d = self.pad()
        e1 = library.snapshot("Keys", d)
        self.assertEqual(library.pending({e1.key: e1}, {}, None, 0.0), ([], 1))                 # first look
        self.assertEqual(library.pending({e1.key: e1}, {}, {e1.key: e1}, 2.0), ([], 1))         # too soon
        self.assertEqual(library.pending({e1.key: e1}, {}, {e1.key: e1}, 30.0)[0], [e1])        # stable
        wav(d / "pad_D3.wav")
        e2 = library.snapshot("Keys", d)
        self.assertNotEqual(e1.digest, e2.digest)
        self.assertEqual(library.pending({e2.key: e2}, {}, {e1.key: e1}, 30.0), ([], 1))        # changed in between
        self.assertEqual(library.pending({e2.key: e2}, {e2.key: {"digest": e2.digest}}, {e2.key: e2}, 30.0), ([], 0))


class Importing(Base):
    def test_keys_folder_becomes_an_sfz_preset_in_place(self):
        d = self.pad()
        results, snap, _, waiting = self.two_pass()
        self.assertEqual(waiting, 0)
        self.assertEqual([r["result"] for r in results], ["ok"], results)
        self.assertTrue(list(d.glob("*.sfz")), "SFZ written next to the samples")
        keys = self.kits_doc()["keys"]
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0]["engine"], "sfizz")
        self.assertTrue(os.path.exists(os.path.expanduser(keys[0]["path"])), keys[0]["path"])
        self.assertIn("SoundJam Library", keys[0]["hint"])
        # the state remembers the folder *with* the generated .sfz, so a third pass does nothing
        state = library.load_state(self.state)
        self.assertEqual(state["Keys/Arctic Pad"]["result"], "ok")
        results, _, _, waiting = self.two_pass()
        self.assertEqual((results, waiting), ([], 0))

    def test_folder_kind_wins_over_the_sample_names(self):
        self.pad(kind="Drums", name="Pitched Perc")       # looks pitched, but it sits in Drums/
        results, *_ = self.two_pass()
        self.assertEqual(results[0]["result"], "ok")
        doc = self.kits_doc()
        self.assertEqual([k["name"] for k in doc["keys"]], [])
        self.assertTrue(any("Pitched Perc" in k["name"] for k in doc["kits"]), doc["kits"])
        self.assertTrue(any(k["name"] == "GM Studio Kit" for k in doc["kits"]), "existing presets untouched")

    def test_zip_is_unpacked_then_imported(self):
        src = Path(self.tmp.name) / "src" / "Spooky Pad"
        for n in ("C2", "C3", "C4"):
            wav(src / f"{n}.wav")
        z = self.root / "Keys" / "Spooky Pad.zip"
        with zipfile.ZipFile(z, "w") as zf:
            for p in src.rglob("*.wav"):
                zf.write(p, f"Spooky Pad/{p.name}")
        os.utime(z, (OLD, OLD))
        results, *_ = self.two_pass()
        self.assertEqual([r["result"] for r in results], ["extracted"])
        self.assertTrue((self.root / "Keys" / "Spooky Pad" / "Spooky Pad" / "C3.wav").exists())
        settle(self.root / "Keys" / "Spooky Pad")
        results, *_ = self.two_pass()
        self.assertEqual([r["result"] for r in results], ["ok"], results)
        self.assertEqual(len(self.kits_doc()["keys"]), 1)
        results, _, _, waiting = self.two_pass()                       # zip + folder both remembered
        self.assertEqual((results, waiting), ([], 0))

    def test_zip_inside_zip_is_unpacked_too(self):
        src = Path(self.tmp.name) / "src" / "Kit"
        for n in ("C2", "C3", "C4"):
            wav(src / f"{n}.wav")
        inner = Path(self.tmp.name) / "Kit DrumKit.zip"
        with zipfile.ZipFile(inner, "w") as zf:
            for p in src.rglob("*.wav"):
                zf.write(p, f"Kit/{p.name}")
        outer = self.root / "Keys" / "1234_Kit_download.zip"
        with zipfile.ZipFile(outer, "w") as zf:
            zf.write(inner, "Kit DrumKit.zip")
            zf.writestr("ReadMe.txt", "hello")
            zf.writestr("Kit demo.mp4", b"\x00" * 10)
        os.utime(outer, (OLD, OLD))
        results, *_ = self.two_pass()
        self.assertEqual([r["result"] for r in results], ["extracted"])
        unpacked = self.root / "Keys" / "1234_Kit_download"
        self.assertTrue((unpacked / "Kit DrumKit" / "Kit" / "C3.wav").exists(), list(unpacked.rglob("*")))
        self.assertFalse((unpacked / "Kit DrumKit.zip").exists(), "the inner zip is removed after unpacking")

    def test_second_copy_of_the_same_samples_is_skipped(self):
        self.pad(name="Arctic Pad")
        self.pad(name="3862_ArcticPad_enzalla_20211023-110648")
        results, *_ = self.two_pass()
        by = {r["key"]: r["result"] for r in results}
        self.assertEqual(by["Keys/3862_ArcticPad_enzalla_20211023-110648"], "ok")     # alphabetical: imported first
        self.assertEqual(by["Keys/Arctic Pad"], "duplicate", results)
        self.assertEqual(len(self.kits_doc()["keys"]), 1)
        state = library.load_state(self.state)
        self.assertEqual(state["Keys/Arctic Pad"]["fp"], state["Keys/3862_ArcticPad_enzalla_20211023-110648"]["fp"])

    def test_plugin_folder_runs_the_vendor_installer(self):
        d = self.root / "Plugins" / "Omni-84-2.2.0"
        d.mkdir()
        (d / "install.sh").write_text("#!/bin/sh\n")
        settle(d)
        calls = []

        class CP:
            returncode = 0
            stdout = "==> Omni-84-2.2.0: running its install.sh\n"
            stderr = ""

        def fake_run(argv, **kw):
            calls.append(argv)
            return CP()
        results, *_ = self.two_pass(run=fake_run)
        self.assertEqual(results[0]["result"], "ok", results)
        self.assertEqual(calls[0][-2:], ["--vendor", str(d)])
        self.assertTrue(calls[0][1].endswith("get-kits.sh"))

    def test_failed_install_is_reported_once(self):
        d = self.root / "Plugins" / "Broken"
        d.mkdir()
        (d / "x.vst3").mkdir()
        settle(d)

        class CP:
            returncode = 1
            stdout = ""
            stderr = "nothing installable"

        results, *_ = self.two_pass(run=lambda *a, **k: CP())
        self.assertEqual(results[0]["result"], "error")
        results, _, _, waiting = self.two_pass(run=lambda *a, **k: CP())
        self.assertEqual((results, waiting), ([], 0), "an error is remembered, not retried every minute")
        results, *_ = self.two_pass(force=True, run=lambda *a, **k: CP())
        self.assertEqual(results[0]["result"], "error", "--force tries again")

    def test_deleting_the_folder_removes_its_presets(self):
        d = self.pad()
        self.two_pass()
        self.assertEqual(len(self.kits_doc()["keys"]), 1)
        import shutil
        shutil.rmtree(d)
        results, *_ = self.two_pass()
        self.assertEqual([r["result"] for r in results], ["removed"], results)
        self.assertEqual(self.kits_doc()["keys"], [])
        self.assertEqual(len(self.kits_doc()["kits"]), 1)
        self.assertNotIn("Keys/Arctic Pad", library.load_state(self.state))

    def test_cli_sync_and_list(self):
        self.pad()
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            rc = library.main(["--root", str(self.root), "--kits", str(self.kits), "--wait", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("ok:", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            library.main(["--root", str(self.root), "--kits", str(self.kits), "--list"])
        self.assertIn("Keys/Arctic Pad", out.getvalue())


class Watcher(Base):
    def test_watcher_imports_and_signals(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        self.pad()
        w = library.LibraryWatcher(self.root, kits_file=self.kits, state_file=self.state)
        got = []
        w.imported.connect(lambda items: got.extend(items))
        old = library.MIN_STABLE_SECONDS
        library.MIN_STABLE_SECONDS = 0.2
        try:
            w.rescan()
            deadline = time.time() + 15
            while time.time() < deadline and not got:
                app.processEvents()
                time.sleep(0.05)
        finally:
            library.MIN_STABLE_SECONDS = old
        self.assertTrue(got, "the watcher imported the new folder and said so")
        self.assertIn("Keys", got[0])
        self.assertEqual(len(self.kits_doc()["keys"]), 1)

    def test_network_summary(self):
        s = library.network_summary()
        self.assertIn(".local", s)
        self.assertIn("\\\\", s)
        self.assertIn(library.SHARE_NAME, s)


if __name__ == "__main__":
    unittest.main()


class Dialog(unittest.TestCase):
    """Settings -> Update / Import USB stick run a command as a background Job; the JobDialog shows its output
    and a verdict and stays usable after the job ends."""

    def _wait(self, app, job, seconds: float) -> None:
        deadline = time.time() + seconds
        while job.exit_code is None and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()

    def test_command_dialog_runs_and_reports(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        import main as ui
        ui.D = ui.Dim(800, 480)
        job = ui.Job("update", "Test", [sys.executable, "-c", "print('hello from the helper'); raise SystemExit(3)"],
                     {0: "done", 3: "Already up to date.", -1: "failed"})
        d = ui.JobDialog(None, job)
        self._wait(app, job, 20)
        self.assertEqual(job.exit_code, 3)
        self.assertEqual(d.status.text(), "Already up to date.")
        self.assertIn("hello from the helper", d.out.toPlainText())
        self.assertTrue(d.close_btn.isEnabled())
        self.assertEqual(d.close_btn.text(), "Done")

    def test_command_dialog_missing_program(self):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        import main as ui
        ui.D = ui.Dim(800, 480)
        job = ui.Job("usb", "Test", ["/no/such/soundjam-helper"], {0: "done", -1: "could not start"})
        d = ui.JobDialog(None, job)
        self._wait(app, job, 10)
        self.assertEqual(job.exit_code, -1)
        self.assertEqual(d.status.text(), "could not start")
        self.assertIn("could not run", d.out.toPlainText())
