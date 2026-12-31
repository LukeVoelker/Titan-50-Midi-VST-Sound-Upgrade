"""app/updates.py: version string and the over-the-air update check against a local git origin."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import updates  # noqa: E402

GIT = shutil.which("git")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


class Conf(unittest.TestCase):
    def test_read_conf(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "kiosk.conf"
            p.write_text('# comment\nBACKEND=cage\nAPP_DIR=/opt/soundjam\nSRC_DIR="/home/luke/SoundJam"\n', encoding="utf-8")
            self.assertEqual(updates.read_conf(p), {"BACKEND": "cage", "APP_DIR": "/opt/soundjam", "SRC_DIR": "/home/luke/SoundJam"})

    def test_version_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "VERSION").write_text("build 44 · 56cb8ab · 2026-12-31\n", encoding="utf-8")
            self.assertEqual(updates.version_string(Path(d)), "build 44 · 56cb8ab · 2026-12-31")

    def test_describe(self):
        self.assertEqual(updates.describe(None), "not checked yet")
        self.assertIn("up to date", updates.describe({"ok": True, "behind": 0, "when": 0}))
        self.assertIn("3 new changes", updates.describe({"ok": True, "behind": 3, "when": 0}))
        self.assertIn("offline", updates.describe({"ok": False, "error": "", "when": 0}))


@unittest.skipUnless(GIT, "git not installed")
class Check(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "--bare", "-q", "-b", "main", str(self.origin))
        self.work = root / "work"
        git(root, "clone", "-q", str(self.origin), str(self.work))
        (self.work / "a.txt").write_text("1", encoding="utf-8")
        git(self.work, "add", "a.txt")
        git(self.work, "commit", "-q", "-m", "first")
        git(self.work, "push", "-q", "-u", "origin", "main")
        self.nuc = root / "nuc"
        git(root, "clone", "-q", str(self.origin), str(self.nuc))

    def tearDown(self):
        self.tmp.cleanup()

    def test_up_to_date_then_behind(self):
        res = updates.check(self.nuc)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["behind"], 0)
        self.assertEqual(res["branch"], "main")
        (self.work / "a.txt").write_text("2", encoding="utf-8")
        git(self.work, "commit", "-q", "-am", "UI: speaker icon")
        (self.work / "a.txt").write_text("3", encoding="utf-8")
        git(self.work, "commit", "-q", "-am", "Importer: GM beats EX")
        git(self.work, "push", "-q")
        res = updates.check(self.nuc)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["behind"], 2)
        self.assertEqual(res["subjects"], ["Importer: GM beats EX", "UI: speaker icon"])
        self.assertIn("2 new changes", updates.describe(res))

    def test_no_checkout_or_broken_remote(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(updates.check(Path(d))["ok"])
        git(self.nuc, "remote", "set-url", "origin", str(Path(self.tmp.name) / "missing.git"))
        res = updates.check(self.nuc, timeout=15)
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])

    def test_version_from_git(self):
        os.environ["SOUNDJAM_SRC_DIR"] = str(self.nuc)
        try:
            v = updates.version_string(Path(self.tmp.name) / "nowhere")
        finally:
            os.environ.pop("SOUNDJAM_SRC_DIR", None)
        self.assertRegex(v, r"^build 1 · [0-9a-f]{7,} · \d{4}-\d{2}-\d{2}$")


if __name__ == "__main__":
    unittest.main()
