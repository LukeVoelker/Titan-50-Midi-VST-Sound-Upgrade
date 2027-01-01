#!/usr/bin/env python3
"""
SoundJam plugin bar: the controls that stay reachable while a plugin's own window covers the screen.

Run by plugin_window.py as a separate process on X11 (QT_QPA_PLATFORM=xcb, i.e. XWayland under the Cage
kiosk). Its two windows bypass the window manager (override-redirect): the kiosk compositor treats those as
"unmanaged" surfaces, draws them above every normal window and routes touches to them, which is the one way to
keep anything of SoundJam's on screen over a plugin window. Top: [ − ]  kit name  [ + ].  Bottom left: Back.

Protocol (JSON lines):
  stdin   {"cmd": "title", "text": "...", "sub": "..."}      {"cmd": "quit"}
  stdout  {"event": "ready"}   {"event": "prev"}   {"event": "next"}   {"event": "back"}
Exits when stdin closes (SoundJam went away).
"""
import json
import os
import sys
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

BG, BAR, BORDER, ACCENT, ACCENT_LIGHT, TEXT, DIM = "#0b0b0b", "#141414", "#2e2e2e", "#e0a100", "#ffd166", "#f2f2f2", "#9a9a9a"

FLAGS = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
         | Qt.WindowType.X11BypassWindowManagerHint | Qt.WindowType.WindowDoesNotAcceptFocus)


def emit(event: str, **kw) -> None:
    kw["event"] = event
    sys.stdout.write(json.dumps(kw) + "\n")
    sys.stdout.flush()


class Stdin(QObject):
    line = Signal(str)
    closed = Signal()

    def start(self) -> None:
        threading.Thread(target=self._run, name="stdin", daemon=True).start()

    def _run(self) -> None:
        for raw in sys.stdin:
            self.line.emit(raw)
        self.closed.emit()


class Bar(QWidget):
    def __init__(self, s: float, screen_w: int, screen_h: int):
        super().__init__(None, FLAGS)
        px = lambda v: max(1, int(round(v * s)))  # noqa: E731
        self.setStyleSheet(f"""
            QWidget {{ background: {BAR}; color: {TEXT}; font-family: "DejaVu Sans", "Noto Sans", "Segoe UI", sans-serif; }}
            QLabel#name {{ font-size: {px(18)}px; font-weight: bold; color: {ACCENT_LIGHT}; }}
            QLabel#sub {{ font-size: {px(12)}px; color: {DIM}; }}
            QPushButton {{ background: #1e1e1e; border: 2px solid {BORDER}; border-radius: {px(9)}px;
                           min-width: {px(64)}px; min-height: {px(40)}px; font-size: {px(26)}px; font-weight: bold; color: {TEXT}; }}
            QPushButton:pressed {{ background: {ACCENT}; color: {BG}; border-color: {ACCENT_LIGHT}; }}
        """)
        self.setFixedSize(screen_w, px(52))
        self.move(0, 0)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(px(6), px(5), px(6), px(5))
        lay.setSpacing(px(8))
        self.prev = QPushButton("−")
        self.next = QPushButton("+")
        for b in (self.prev, self.next):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        mid = QVBoxLayout()
        mid.setSpacing(0)
        mid.setContentsMargins(0, 0, 0, 0)
        self.name = QLabel("…")
        self.name.setObjectName("name")
        self.name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub = QLabel("")
        self.sub.setObjectName("sub")
        self.sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mid.addWidget(self.name)
        mid.addWidget(self.sub)
        lay.addWidget(self.prev)
        lay.addLayout(mid, 1)
        lay.addWidget(self.next)

    def set_title(self, text: str, sub: str) -> None:
        fm = self.name.fontMetrics()
        self.name.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(50, self.name.width() - 8)))
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))


class BackButton(QWidget):
    def __init__(self, s: float, screen_w: int, screen_h: int):
        super().__init__(None, FLAGS)
        px = lambda v: max(1, int(round(v * s)))  # noqa: E731
        self.setStyleSheet(f"""
            QWidget {{ background: {BAR}; }}
            QPushButton {{ background: #1e1e1e; border: 2px solid {ACCENT}; border-radius: {px(9)}px; color: {ACCENT_LIGHT};
                           min-height: {px(40)}px; font-size: {px(17)}px; font-weight: bold; padding: 0 {px(14)}px; }}
            QPushButton:pressed {{ background: {ACCENT}; color: {BG}; }}
        """)
        w, h = px(150), px(52)
        self.setFixedSize(w, h)
        self.move(0, screen_h - h)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(px(6), px(5), px(6), px(5))
        self.back = QPushButton("◀  Back")
        self.back.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        lay.addWidget(self.back)


def main() -> int:
    os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")
    app = QApplication(sys.argv)
    geo = app.primaryScreen().geometry()
    s = geo.width() / 800.0
    bar = Bar(s, geo.width(), geo.height())
    back = BackButton(s, geo.width(), geo.height())
    bar.prev.clicked.connect(lambda: emit("prev"))
    bar.next.clicked.connect(lambda: emit("next"))
    back.back.clicked.connect(lambda: emit("back"))

    def on_line(raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        cmd = msg.get("cmd")
        if cmd == "title":
            bar.set_title(str(msg.get("text", "")), str(msg.get("sub", "")))
            bar.raise_()
            back.raise_()
        elif cmd == "quit":
            app.quit()

    stdin = Stdin()
    stdin.line.connect(on_line)
    stdin.closed.connect(app.quit)
    stdin.start()
    bar.show()
    back.show()
    # X11 stacking: a plugin window mapped after us lands above us; unmanaged windows may raise themselves,
    # so we do, twice a second (cheap, and the window manager does not interfere with override-redirect windows)
    keep_up = QTimer()
    keep_up.setInterval(500)
    keep_up.timeout.connect(lambda: (bar.raise_(), back.raise_()))
    keep_up.start()
    bar.set_title(" ".join(sys.argv[1:]) or "Plugin window", "")
    emit("ready", w=geo.width(), h=geo.height())
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
