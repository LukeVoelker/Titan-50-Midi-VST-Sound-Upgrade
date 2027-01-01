"""Every button label and single-line label on every page must fit its widget at the panel's size (800x480, and
the 7-inch 1024x600). Runs offscreen in demo mode; on the device `soundjam test` uses the real DejaVu fonts, on a
PC set QT_QPA_FONTDIR to a folder with DejaVuSans*.ttf for the same widths."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("SOUNDJAM_CONFIG_DIR", tempfile.mkdtemp(prefix="soundjam-fitcfg-"))
os.environ.setdefault("SOUNDJAM_LIBRARY_DIR", tempfile.mkdtemp(prefix="soundjam-fitlib-"))

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QWidget  # noqa: E402

import config  # noqa: E402
import main  # noqa: E402

app = QApplication.instance() or QApplication([])
PAGES = ("kits", "fx", "monitor", "settings", "loop", "record", "demos", "health", "tuner")
# horizontal padding + border the stylesheet gives each button kind (see main.build_style)
PAD = {"flat": 8, "small": 8, "row": 0, "icon": 0, "mode": 4}


def pump(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def on_screen(w: QWidget) -> bool:
    p = w
    while p is not None:
        if not p.isVisible():
            return False
        p = p.parentWidget()
    return True


def overflows(win, page: str) -> list[str]:
    out = []
    for w in win.findChildren(QWidget):
        if not on_screen(w) or w.width() <= 0:
            continue
        if isinstance(w, QAbstractButton):
            text = w.text()
            kind = w.property("kind")
            if kind in ("kit", "row") or w.property("fit") == "elide":
                continue                                 # these elide their own text
            pad = 2 * (main.D.px(PAD.get(kind, 10)) + 2)
        elif isinstance(w, QLabel):
            text = w.text()
            if w.wordWrap() or not text or text.startswith("<") or w.property("fit") == "elide":
                continue
            pad = 0
        else:
            continue
        if not text:
            continue
        fm = w.fontMetrics()
        need = max(fm.horizontalAdvance(line.replace("&&", "&")) for line in text.split("\n")) + pad
        if need > w.width():
            out.append(f"{page}: {type(w).__name__}[{w.objectName() or w.property('kind') or ''}] {text[:40]!r} "
                       f"width {w.width()} needs {need}")
    return out


class TextFits(unittest.TestCase):
    def _run(self, w: int, h: int) -> list[str]:
        main.D = main.Dim(w, h)
        app.setStyleSheet(main.build_style(main.D))
        win = main.MainWindow(config.load_settings(), windowed=True, splash=False)
        win.resize(w, h)
        win.show()
        bad = []
        try:
            for name in PAGES:
                win.show_page(name)
                pump(250)
                bad += overflows(win, name)
            for mode in ("keys", "guitar"):
                win.mode = mode
                win.apply_mode(save=False)
                for name in ("kits", "fx"):
                    win.show_page(name)
                    pump(150)
                    bad += overflows(win, f"{name}/{mode}")
        finally:
            win.plugin_window.shutdown()
            win.tracks.shutdown()
            win.engine.stop()
            win.close()
        return sorted(set(bad))

    def test_800x480(self):
        bad = self._run(800, 480)
        self.assertEqual(bad, [], "\n".join(bad))

    def test_1024x600(self):
        bad = self._run(1024, 600)
        self.assertEqual(bad, [], "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
