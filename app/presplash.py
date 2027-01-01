#!/usr/bin/env python3
"""
The picture on screen while SoundJam itself starts: a tiny Qt program the kiosk launcher starts first, so the
compositor shows the SoundJam splash within a second instead of a black screen for the time the real app needs
to import its libraries and build its pages. The app ends it once its own window is up (SOUNDJAM_PRESPLASH_PID);
it also leaves by itself after 90 s, on SIGTERM, or when its stdin closes.
"""
import os
import signal
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget


class Splash(QWidget):
    def __init__(self, pix: QPixmap):
        super().__init__(None, Qt.WindowType.FramelessWindowHint)
        self.pix = pix
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setCursor(Qt.CursorShape.BlankCursor)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0a0a0a"))
        if not self.pix.isNull():
            scaled = self.pix.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            p.drawPixmap((self.width() - scaled.width()) // 2, (self.height() - scaled.height()) // 2, scaled)
        p.end()


def main() -> int:
    os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")
    app = QApplication(sys.argv)
    app.setOverrideCursor(Qt.CursorShape.BlankCursor)
    geo = app.primaryScreen().geometry()
    pix = QPixmap(str(Path(__file__).with_name("assets") / "splash.png"))
    w = Splash(pix)
    w.resize(geo.width(), geo.height())
    w.show()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: app.quit())
    QTimer.singleShot(90_000, app.quit)
    # a Python signal handler only runs while the interpreter is awake: keep a slow timer ticking
    tick = QTimer()
    tick.setInterval(200)
    tick.timeout.connect(lambda: None)
    tick.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
