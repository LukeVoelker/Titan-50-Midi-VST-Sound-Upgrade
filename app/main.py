#!/usr/bin/env python3
"""
SoundJam - fullscreen touch UI for a standalone instrument brain
(drums / keys / guitar), designed for a 5" 800x480 panel and scaling up.

    python3 main.py                  fullscreen kiosk (what the systemd unit runs)
    python3 main.py --windowed       800x480 window for development
    python3 main.py --demo           fake PipeWire/MIDI so it runs on any desktop
    python3 main.py --size 1024x600  pretend the screen has another size

Screens
    Kits      grid of preset buttons + live visualiser (drum pads / piano / chain)
    FX        master effects chain for everything (tape echo, delays, reverbs...)
    Monitor   last MIDI events, pad -> note mapping, engine log
    Settings  audio output, MIDI input, latency, options, restart audio
Bars
    Top       Drums/Keys/Guitar switch, status, RAM, CPU, latency, settings
    Bottom    volume, output toggle, FX, monitor, power
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QRectF, Qt, QTimer, Slot  # noqa: E402
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow,
    QPushButton, QSizePolicy, QSlider, QStackedWidget, QVBoxLayout, QWidget,
)

import config  # noqa: E402
import pipewire as pw  # noqa: E402
from engine_manager import EngineManager, EngineState, EngineStatus  # noqa: E402
from midi_router import MidiRouter, note_name  # noqa: E402
from visualizer import ChainVisualizer, DrumVisualizer, KeyboardVisualizer  # noqa: E402

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None

log = logging.getLogger("soundjam.ui")

ENGINE_LABELS = {
    "sfizz": "sfizz", "drumgizmo": "DrumGizmo", "fluidsynth": "FluidSynth",
    "carla": "Carla", "carla-rack": "chain", "custom": "custom",
}
MODE_LABELS = {"drums": "Drums", "keys": "Keys", "guitar": "Guitar"}
MODE_IDLE = {"drums": "Tap a kit to load it", "keys": "Tap a sound to load it", "guitar": "Tap a pedal chain to load it"}

BASE_W, BASE_H = 800, 480
SPLASH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "splash.png")

# SoundJam palette (from the loading screen: lime green on black, off-white ink)
ACCENT = "#5ad85a"
ACCENT_LIGHT = "#a0f070"
ACCENT_DIM = "#1d3d1d"
BG = "#060606"
BAR = "#0f0f0f"
PANEL = "#121212"
BORDER = "#262626"
TEXT = "#f0f0e0"
DIM = "#9a9a90"
DANGER = "#ff5c5c"
WARN = "#ffd166"
MONO = '"DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono", "Consolas", monospace'
SANS = '"DejaVu Sans", "Noto Sans", "Liberation Sans", "Segoe UI", "Arial", sans-serif'


# --------------------------------------------------------------------------- #
# scaling + style
# --------------------------------------------------------------------------- #

class Dim:
    """All sizes are designed for 800x480 and multiplied by `s` at runtime."""

    def __init__(self, width: int, height: int):
        self.s = max(0.75, min(width / BASE_W, height / BASE_H))

    def px(self, v: float) -> int:
        return max(1, int(round(v * self.s)))


D = Dim(BASE_W, BASE_H)   # replaced in main()


def build_style(d: Dim) -> str:
    p = d.px
    return f"""
* {{ font-family: {SANS}; }}
QMainWindow, QWidget#root, QWidget#page {{ background: {BG}; }}
QWidget {{ color: {TEXT}; font-size: {p(16)}px; }}
QFrame#topbar {{ background: {BAR}; border-bottom: 2px solid {ACCENT}; }}
QFrame#bottombar {{ background: {BAR}; border-top: 1px solid {BORDER}; }}
QFrame#panel {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: {p(10)}px; }}
QLabel#title {{ font-family: {MONO}; font-size: {p(20)}px; font-weight: bold; color: {ACCENT}; }}
QLabel#status {{ font-size: {p(15)}px; color: {TEXT}; }}
QLabel#stat {{ font-family: {MONO}; font-size: {p(13)}px; color: {DIM}; padding: 0 {p(4)}px; }}
QLabel#heading {{ font-family: {MONO}; font-size: {p(15)}px; font-weight: bold; color: {ACCENT_LIGHT}; }}
QLabel#banner {{ font-size: {p(14)}px; color: #ffb4a2; background: #2a1414; border: 1px solid #5a2a2a;
                border-radius: {p(8)}px; padding: {p(5)}px {p(10)}px; }}
QLabel#toast {{ font-family: {MONO}; font-size: {p(15)}px; font-weight: bold; color: {BG}; background: {ACCENT};
               border-radius: {p(8)}px; padding: {p(6)}px {p(12)}px; }}
QLabel#mono {{ font-family: {MONO}; font-size: {p(14)}px; color: {TEXT}; background: #090909;
              border: 1px solid {BORDER}; border-radius: {p(8)}px; padding: {p(8)}px {p(10)}px; }}
QPushButton {{ background: #161616; border: 2px solid #2e2e2e; border-radius: {p(9)}px;
              padding: {p(4)}px {p(10)}px; min-height: {p(40)}px; font-size: {p(16)}px; color: {TEXT}; }}
QPushButton:pressed {{ background: {ACCENT}; color: {BG}; border-color: {ACCENT_LIGHT};
                      padding-top: {p(7)}px; padding-left: {p(13)}px; padding-bottom: {p(1)}px; padding-right: {p(7)}px; }}
QPushButton:disabled {{ color: #555; border-color: #202020; }}
QPushButton[kind="kit"] {{ font-family: {MONO}; font-size: {p(18)}px; font-weight: bold; text-align: left;
                          padding: {p(10)}px {p(14)}px; background: #141414; }}
QPushButton[kind="kit"][active="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="kit"][failed="true"] {{ background: #2e1416; border-color: {DANGER}; }}
QPushButton[kind="kit"][loading="true"] {{ border-color: {WARN}; }}
QPushButton[kind="kit"]:pressed {{ background: {ACCENT}; color: {BG}; border-color: {ACCENT_LIGHT};
                                  padding: {p(13)}px {p(11)}px {p(7)}px {p(17)}px; }}
QPushButton[kind="icon"] {{ min-width: {p(46)}px; max-width: {p(46)}px; font-size: {p(22)}px; padding: 0; }}
QPushButton[kind="icon"]:pressed {{ padding: {p(3)}px 0 0 {p(3)}px; }}
QPushButton[kind="big"] {{ min-height: {p(54)}px; font-size: {p(16)}px; }}
QPushButton[kind="danger"] {{ background: #2a1214; border-color: #6e2b2f; min-height: {p(54)}px; }}
QPushButton[kind="danger"]:pressed {{ background: {DANGER}; color: {BG}; border-color: #ffb4a2; }}
QPushButton[kind="accent"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; }}
QPushButton[kind="toggle"] {{ font-size: {p(15)}px; }}
QPushButton[kind="toggle"][on="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="toggle"]:pressed {{ background: {ACCENT}; color: {BG}; }}
QPushButton[kind="small"] {{ min-height: {p(38)}px; padding: {p(2)}px {p(8)}px; font-size: {p(14)}px; }}
QPushButton[kind="small"][on="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="small"]:pressed {{ background: {ACCENT}; color: {BG}; }}
QPushButton[kind="mode"] {{ font-family: {MONO}; min-height: {p(32)}px; max-height: {p(32)}px; padding: 0 {p(4)}px;
                           font-size: {p(13)}px; border-radius: {p(7)}px; }}
QPushButton[kind="mode"][on="true"] {{ background: {ACCENT}; border-color: {ACCENT_LIGHT}; color: {BG}; font-weight: bold; }}
QPushButton[kind="mode"]:pressed {{ background: {ACCENT_LIGHT}; color: {BG}; }}
QPushButton[kind="fx"] {{ font-family: {MONO}; min-height: {p(44)}px; font-size: {p(15)}px; font-weight: bold; padding: {p(2)}px {p(6)}px; }}
QPushButton[kind="fx"][on="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="fx"]:pressed {{ background: {ACCENT}; color: {BG}; }}
QSlider::groove:horizontal {{ height: {p(14)}px; background: #1e1e1e; border-radius: {p(7)}px; border: 1px solid {BORDER}; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: {p(7)}px; }}
QSlider::handle:horizontal {{ width: {p(40)}px; height: {p(40)}px; margin: {-p(13)}px 0; background: {TEXT};
                             border: 3px solid {ACCENT}; border-radius: {p(20)}px; }}
QSlider::handle:horizontal:pressed {{ background: {ACCENT}; border-color: {TEXT}; }}
QDialog {{ background: {PANEL}; border: 2px solid {ACCENT}; border-radius: {p(12)}px; }}
"""


def refresh_style(w: QWidget) -> None:
    """Re-evaluate dynamic QSS properties after changing them."""
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


def mk_button(text: str, kind: str | None = None, slot=None, width: int | None = None) -> QPushButton:
    b = QPushButton(text)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if kind:
        b.setProperty("kind", kind)
    if width:
        b.setFixedWidth(D.px(width))
    if slot:
        b.clicked.connect(slot)
    return b


class ToggleButton(QPushButton):
    """Two-state button styled through the dynamic property `on` (Qt owns `checked`)."""

    def __init__(self, text: str, checked: bool = False, small: bool = False, kind: str | None = None):
        super().__init__(text)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", kind or ("small" if small else "toggle"))
        self._checked = checked
        self.setProperty("on", "true" if checked else "false")

    def is_on(self) -> bool:
        return self._checked

    def set_on(self, v: bool) -> None:
        self._checked = bool(v)
        self.setProperty("on", "true" if self._checked else "false")
        refresh_style(self)


# --------------------------------------------------------------------------- #
# splash / loading overlay
# --------------------------------------------------------------------------- #

class SplashOverlay(QWidget):
    """Full-window SoundJam loading screen with a progress bar; hides itself when startup is done."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._pix = QPixmap(SPLASH_FILE) if os.path.exists(SPLASH_FILE) else QPixmap()
        self.on_ready = None                      # callback when startup completes
        self._progress = 0.0
        self._target = 0.0
        self._text = "Starting SoundJam"
        self._done = False
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(lambda: self.set_progress(1.0, "Ready"))
        self._deadline.start(15000)

    def set_progress(self, value: float, text: str | None = None) -> None:
        self._target = max(self._target, min(1.0, value))
        if text:
            self._text = text
        if self._target >= 1.0 and not self._done:
            self._done = True
            QTimer.singleShot(650, self.finish)
            if self.on_ready is not None:
                self.on_ready()

    def finish(self) -> None:
        self._timer.stop()
        self.hide()
        self.deleteLater()

    def _tick(self) -> None:
        # ease towards the target, with a slow creep so the bar never looks frozen
        if self._progress < self._target:
            self._progress = min(self._target, self._progress + max(0.004, (self._target - self._progress) * 0.12))
        elif self._progress < 0.92 and not self._done:
            self._progress += 0.0008
        self.update()

    def paintEvent(self, _e) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(BG))
        if not self._pix.isNull():
            scaled = self._pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            p.drawPixmap((w - scaled.width()) // 2, (h - scaled.height()) // 2, scaled)
        else:
            f = QFont()
            f.setFamilies(["DejaVu Sans Mono", "Consolas", "monospace"])
            f.setPixelSize(D.px(64))
            f.setBold(True)
            p.setFont(f)
            p.setPen(QPen(QColor(ACCENT)))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "SoundJam")
        # progress bar over the lower part of the image
        bar_w = int(w * 0.6)
        bar_h = D.px(10)
        x = (w - bar_w) // 2
        y = int(h * 0.90)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor("#000000"), 3))
        p.setBrush(QColor("#1a1a1a"))
        p.drawRoundedRect(QRectF(x, y, bar_w, bar_h), bar_h / 2, bar_h / 2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(ACCENT))
        p.drawRoundedRect(QRectF(x, y, max(bar_h, bar_w * self._progress), bar_h), bar_h / 2, bar_h / 2)
        f = QFont()
        f.setFamilies(["DejaVu Sans Mono", "Consolas", "monospace"])
        f.setPixelSize(D.px(13))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(BG)))
        label = QRectF(x, y + bar_h + D.px(4), bar_w, D.px(18))
        p.fillRect(label.adjusted(-D.px(6), 0, D.px(6), 0), QColor(TEXT))
        p.drawText(label, Qt.AlignmentFlag.AlignCenter, f"{self._text}  {int(self._progress * 100)}%")
        p.end()


# --------------------------------------------------------------------------- #
# kit button with built-in spinner
# --------------------------------------------------------------------------- #

class KitButton(QPushButton):
    def __init__(self, kit: dict):
        super().__init__()
        self.kit = kit
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", "kit")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(D.px(90))
        self.loading = False
        self.angle = 0
        self.set_state("idle")

    def set_state(self, state: str) -> None:
        self.loading = state == "loading"
        self.setProperty("active", "true" if state == "active" else "false")
        self.setProperty("failed", "true" if state == "failed" else "false")
        self.setProperty("loading", "true" if self.loading else "false")
        engine = ENGINE_LABELS.get(self.kit["engine"], self.kit["engine"])
        suffix = {"active": "  ●  playing", "loading": "  loading...", "failed": "  ✕ failed"}.get(state, "")
        self.setText(f"{self.kit['name']}\n{engine}{suffix}")
        refresh_style(self)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.loading:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = D.px(13)
        rect = QRectF(self.width() - r * 2 - D.px(12), D.px(12), r * 2, r * 2)
        pen = QPen(QColor(WARN), D.px(4))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(rect, -self.angle * 16, 100 * 16)
        p.end()


# --------------------------------------------------------------------------- #
# kit grid with paging
# --------------------------------------------------------------------------- #

class KitGrid(QWidget):
    def __init__(self, on_select, per_page: int = 4, parent=None):
        super().__init__(parent)
        self.on_select = on_select
        self.per_page = max(2, per_page)
        self.kits: list[dict] = []
        self.page = 0
        self.buttons: dict[str, KitButton] = {}
        self.active_id: str | None = None
        self.loading_id: str | None = None
        self.failed_id: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(D.px(6))
        self.banner = QLabel("")
        self.banner.setObjectName("banner")
        self.banner.setWordWrap(True)
        self.banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.banner.hide()
        root.addWidget(self.banner)
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(D.px(8))
        root.addWidget(self.grid_host, 1)
        nav = QHBoxLayout()
        nav.setContentsMargins(0, 0, 0, 0)
        self.prev_btn = mk_button("‹  Prev", slot=lambda: self.goto(self.page - 1), width=120)
        self.next_btn = mk_button("Next  ›", slot=lambda: self.goto(self.page + 1), width=120)
        self.page_lbl = QLabel("")
        self.page_lbl.setObjectName("stat")
        self.page_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        nav.addWidget(self.prev_btn)
        nav.addWidget(self.page_lbl, 1)
        nav.addWidget(self.next_btn)
        self.nav_host = QWidget()
        self.nav_host.setLayout(nav)
        root.addWidget(self.nav_host)

        self.spin = QTimer(self)
        self.spin.setInterval(40)
        self.spin.timeout.connect(self._spin)

    def set_kits(self, kits: list[dict]) -> None:
        self.kits = kits
        self.page = 0
        self._rebuild()

    def goto(self, page: int) -> None:
        pages = max(1, (len(self.kits) + self.per_page - 1) // self.per_page)
        self.page = max(0, min(pages - 1, page))
        self._rebuild()

    def _rebuild(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.buttons.clear()
        start = self.page * self.per_page
        chunk = self.kits[start:start + self.per_page]
        cols = 2 if self.per_page <= 4 else 3
        if not chunk:
            lbl = QLabel("No presets in this library.\nEdit ~/.config/soundjam/kits.json,\nthen Settings → Reload kits.")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setObjectName("status")
            self.grid.addWidget(lbl, 0, 0)
        for i, kit in enumerate(chunk):
            b = KitButton(kit)
            b.clicked.connect(lambda _=False, k=kit: self.on_select(k))
            self.grid.addWidget(b, i // cols, i % cols)
            self.buttons[kit["id"]] = b
        rows = max(1, (len(chunk) + cols - 1) // cols)
        for r in range(rows):
            self.grid.setRowStretch(r, 1)
        for c in range(cols):
            self.grid.setColumnStretch(c, 1)
        pages = max(1, (len(self.kits) + self.per_page - 1) // self.per_page)
        self.nav_host.setVisible(pages > 1)
        self.page_lbl.setText(f"Page {self.page + 1} / {pages}")
        self.prev_btn.setEnabled(self.page > 0)
        self.next_btn.setEnabled(self.page < pages - 1)
        self._apply_states()

    def set_states(self, active: str | None, loading: str | None, failed: str | None) -> None:
        self.active_id, self.loading_id, self.failed_id = active, loading, failed
        self._apply_states()

    def _apply_states(self) -> None:
        for kid, b in self.buttons.items():
            if kid == self.loading_id:
                b.set_state("loading")
            elif kid == self.active_id:
                b.set_state("active")
            elif kid == self.failed_id:
                b.set_state("failed")
            else:
                b.set_state("idle")
        if self.loading_id and not self.spin.isActive():
            self.spin.start()
        elif not self.loading_id:
            self.spin.stop()

    def _spin(self) -> None:
        b = self.buttons.get(self.loading_id or "")
        if b is not None:
            b.angle = (b.angle + 12) % 360
            b.update()

    def show_banner(self, text: str) -> None:
        self.banner.setText(text)
        self.banner.setVisible(bool(text))


# --------------------------------------------------------------------------- #
# confirmation dialog
# --------------------------------------------------------------------------- #

class ConfirmDialog(QDialog):
    def __init__(self, title: str, message: str, buttons: list[tuple[str, str, str | None]], parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.result_key: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(D.px(24), D.px(20), D.px(24), D.px(20))
        lay.setSpacing(D.px(12))
        t = QLabel(title)
        t.setObjectName("heading")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        m = QLabel(message)
        m.setObjectName("status")
        m.setWordWrap(True)
        m.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t)
        lay.addWidget(m)
        row = QHBoxLayout()
        row.setSpacing(D.px(10))
        for label, key, kind in buttons:
            b = mk_button(label, kind or "big")
            b.setMinimumHeight(D.px(58))
            b.setMinimumWidth(D.px(130))
            b.clicked.connect(lambda _=False, k=key: self._pick(k))
            row.addWidget(b)
        lay.addLayout(row)
        self.setFixedWidth(D.px(520))

    def _pick(self, key: str) -> None:
        self.result_key = key
        self.accept()

    @staticmethod
    def ask(parent, title, message, buttons) -> str | None:
        d = ConfirmDialog(title, message, buttons, parent)
        d.exec()
        return d.result_key


# --------------------------------------------------------------------------- #
# FX page (master effects chain)
# --------------------------------------------------------------------------- #

class FXPage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(8))
        head = QHBoxLayout()
        title = QLabel("Master FX")
        title.setObjectName("heading")
        head.addWidget(title)
        head.addStretch(1)
        self.note = QLabel("")
        self.note.setObjectName("stat")
        head.addWidget(self.note)
        root.addLayout(head)
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(D.px(8))
        root.addWidget(self.grid_host, 1)
        foot = QHBoxLayout()
        foot.addWidget(mk_button("‹ Back", None, lambda: win.show_page("kits"), width=110))
        self.hint = QLabel("")
        self.hint.setObjectName("stat")
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        foot.addWidget(self.hint, 1)
        root.addLayout(foot)
        self.buttons: dict[str, ToggleButton] = {}

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.refresh()

    def refresh(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.buttons.clear()
        current = str(self.win.settings.get("master_fx", "off"))
        entries = [("off", "Off (dry)")] + config.list_fx_chains()
        if len(entries) == 1:
            self.note.setText("no chains yet: run `soundjam chains` on the device")
        else:
            self.note.setText(f"{len(entries) - 1} chains")
        cols = 4
        for i, (key, title) in enumerate(entries):
            b = ToggleButton(title, current == key, kind="fx")
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            b.clicked.connect(lambda _=False, k=key: self._pick(k))
            self.grid.addWidget(b, i // cols, i % cols)
            self.buttons[key] = b
        for c in range(cols):
            self.grid.setColumnStretch(c, 1)
        for r in range((len(entries) + cols - 1) // cols):
            self.grid.setRowStretch(r, 1)
        kit = self.win.engine.current_kit
        if kit and kit.get("fx"):
            self.hint.setText(f"'{kit['name']}' has its own chain ({kit['fx']}); master FX applies to the other presets.")
        else:
            self.hint.setText("Applies to everything you play. Switching takes a second; the sound keeps playing.")

    def _pick(self, key: str) -> None:
        self.win.engine.set_master_fx(key)
        for k, b in self.buttons.items():
            b.set_on(k == key)
        self.win.update_top()
        self.win.toast("FX off" if key == "off" else "FX: " + dict(config.list_fx_chains()).get(key, key))


# --------------------------------------------------------------------------- #
# monitor page
# --------------------------------------------------------------------------- #

class MonitorPage(QWidget):
    LINES = 9

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self.map_in: int | None = None
        self.map_out: int | None = None
        self.follow = True
        self.show_log = False

        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(8))

        head = QHBoxLayout()
        title = QLabel("MIDI Monitor")
        title.setObjectName("heading")
        head.addWidget(title)
        head.addStretch(1)
        self.input_lbl = QLabel("")
        self.input_lbl.setObjectName("stat")
        head.addWidget(self.input_lbl)
        root.addLayout(head)

        body = QHBoxLayout()
        body.setSpacing(D.px(10))
        self.events = QLabel("waiting for MIDI...")
        self.events.setObjectName("mono")
        self.events.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.events.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.events.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        body.addWidget(self.events, 5)

        panel = QFrame()
        panel.setObjectName("panel")
        panel.setFixedWidth(D.px(270))
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(D.px(12), D.px(10), D.px(12), D.px(10))
        pl.setSpacing(D.px(6))
        h = QLabel("Map a pad")
        h.setObjectName("heading")
        pl.addWidget(h)
        self.map_in_lbl = QLabel("Hit the pad to remap")
        self.map_in_lbl.setObjectName("status")
        self.map_in_lbl.setWordWrap(True)
        pl.addWidget(self.map_in_lbl)
        row = QHBoxLayout()
        row.setSpacing(D.px(6))
        self.minus = mk_button("−", "icon", lambda: self._nudge(-1))
        self.plus = mk_button("+", "icon", lambda: self._nudge(+1))
        self.map_out_lbl = QLabel("plays —")
        self.map_out_lbl.setObjectName("status")
        self.map_out_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.map_out_lbl.setWordWrap(True)
        row.addWidget(self.minus)
        row.addWidget(self.map_out_lbl, 1)
        row.addWidget(self.plus)
        pl.addLayout(row)
        row2 = QHBoxLayout()
        row2.setSpacing(D.px(6))
        self.save_btn = mk_button("Save", "accent", self._save)
        self.reset_btn = mk_button("Remove", None, self._reset)
        row2.addWidget(self.save_btn, 1)
        row2.addWidget(self.reset_btn, 1)
        pl.addLayout(row2)
        self.map_hint = QLabel("")
        self.map_hint.setObjectName("stat")
        self.map_hint.setWordWrap(True)
        pl.addWidget(self.map_hint)
        pl.addStretch(1)
        body.addWidget(panel)
        root.addLayout(body, 1)

        foot = QHBoxLayout()
        foot.setSpacing(D.px(8))
        foot.addWidget(mk_button("‹ Kits", None, lambda: win.show_page("kits"), width=110))
        foot.addWidget(mk_button("Clear", None, self._clear, width=100))
        foot.addWidget(mk_button("Test note", None, lambda: win.router.send_test_note(), width=130))
        self.log_btn = ToggleButton("Engine log", False)
        self.log_btn.setFixedWidth(D.px(140))
        self.log_btn.clicked.connect(self._toggle_log)
        foot.addWidget(self.log_btn)
        self.follow_btn = ToggleButton("Follow hits", True)
        self.follow_btn.setFixedWidth(D.px(140))
        self.follow_btn.clicked.connect(self._toggle_follow)
        foot.addWidget(self.follow_btn)
        foot.addStretch(1)
        root.addLayout(foot)

        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.timer.start()
        self.refresh()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self.timer.stop()

    def refresh(self) -> None:
        router = self.win.router
        name = router.input_name
        self.input_lbl.setText(("Input: " + name) if name else "Input: waiting for a MIDI device")
        if self.show_log:
            lines = self.win.engine.recent_log(self.LINES) or ["(engine printed nothing yet)"]
            self.events.setText("\n".join(ln[:70] for ln in lines))
        else:
            evs = router.recent(self.LINES)
            if not evs:
                self.events.setText("waiting for MIDI...\n\nHit a pad: note, velocity and the\nremapped output appear here.")
            else:
                now = time.monotonic()
                lines = [f"{min(99.9, max(0.0, now - e.t)):4.1f}s ch{e.channel:<2d} {e.describe()}" for e in evs]
                self.events.setText("\n".join(lines))
        last = router.last_note_on()
        if self.follow and last and last[0] != self.map_in:
            self._pick(last[0])

    def _pick(self, note: int) -> None:
        self.map_in = note
        kit = self.win.engine.current_kit
        current = (kit or {}).get("midi_map", {}).get("notes", {}).get(str(note)) if kit else None
        self.map_out = int(current) if current is not None else note
        self._update_labels()

    def _nudge(self, d: int) -> None:
        if self.map_in is None:
            last = self.win.router.last_note_on()
            if not last:
                return
            self._pick(last[0])
        self.follow = False
        self.follow_btn.set_on(False)
        self.map_out = max(0, min(127, (self.map_out if self.map_out is not None else self.map_in) + d))
        self._update_labels()

    def _update_labels(self) -> None:
        if self.map_in is None:
            self.map_in_lbl.setText("Hit the pad to remap")
            self.map_out_lbl.setText("plays —")
            return
        nm = note_name(self.map_in)
        self.map_in_lbl.setText(f"Pad note {self.map_in}" + (f" · {nm}" if nm else ""))
        nm2 = note_name(self.map_out) if self.map_out is not None else ""
        self.map_out_lbl.setText(f"plays {self.map_out}" + (f"\n{nm2}" if nm2 else ""))
        kit = self.win.engine.current_kit
        self.map_hint.setText(f"saves into: {kit['name']}" if kit else "load a kit to save")

    def _save(self) -> None:
        kit = self.win.engine.current_kit
        if kit is None or self.map_in is None or self.map_out is None:
            self.win.toast("Load a kit first")
            return
        if config.update_kit_midi_notes(kit["id"], self.map_in, self.map_out):
            kit.setdefault("midi_map", {}).setdefault("notes", {})[str(self.map_in)] = self.map_out
            self.win.router.set_map(kit["midi_map"])
            self.win.toast(f"Saved: {self.map_in} → {self.map_out}")
        else:
            self.win.toast("Could not write kits.json")

    def _reset(self) -> None:
        kit = self.win.engine.current_kit
        if kit is None or self.map_in is None:
            return
        if config.update_kit_midi_notes(kit["id"], self.map_in, None):
            kit.get("midi_map", {}).get("notes", {}).pop(str(self.map_in), None)
            self.win.router.set_map(kit.get("midi_map"))
            self.map_out = self.map_in
            self._update_labels()
            self.win.toast(f"Mapping for {self.map_in} removed")

    def _clear(self) -> None:
        self.win.router.clear_monitor()
        self.map_in = self.map_out = None
        self._update_labels()
        self.refresh()

    def _toggle_log(self) -> None:
        self.show_log = not self.show_log
        self.log_btn.set_on(self.show_log)
        self.refresh()

    def _toggle_follow(self) -> None:
        self.follow = not self.follow
        self.follow_btn.set_on(self.follow)


# --------------------------------------------------------------------------- #
# settings page
# --------------------------------------------------------------------------- #

class SettingsPage(QWidget):
    """Three compact columns so everything fits 800x480 without scrolling."""

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        s = win.settings
        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(8))

        cols = QHBoxLayout()
        cols.setSpacing(D.px(8))
        self.sink_panel, self.sink_box = self._panel("Audio output")
        cols.addWidget(self.sink_panel, 1)
        self.midi_panel, self.midi_box = self._panel("MIDI input")
        cols.addWidget(self.midi_panel, 1)

        right = QFrame()
        right.setObjectName("panel")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        rl.setSpacing(D.px(6))
        h2 = QLabel("Latency @ 48 kHz")
        h2.setObjectName("heading")
        rl.addWidget(h2)
        lrow = QHBoxLayout()
        lrow.setSpacing(D.px(6))
        self.lat_btns: dict[int, ToggleButton] = {}
        for frames in config.LATENCY_CHOICES:
            ms = frames / s.get("sample_rate", 48000) * 1000
            b = ToggleButton(f"{frames}\n{ms:.1f} ms", s["latency_frames"] == frames)
            b.setMinimumHeight(D.px(54))
            b.clicked.connect(lambda _=False, f=frames: self._set_latency(f))
            self.lat_btns[frames] = b
            lrow.addWidget(b)
        rl.addLayout(lrow)
        h4 = QLabel("Options")
        h4.setObjectName("heading")
        rl.addWidget(h4)
        orow = QHBoxLayout()
        orow.setSpacing(D.px(6))
        self.autoload = ToggleButton("Auto-load\nlast kit", s.get("autoload_last_kit", True))
        self.autoload.clicked.connect(lambda: self._flip("autoload_last_kit", self.autoload))
        self.cursor = ToggleButton("Hide\ncursor", s.get("hide_cursor", True))
        self.cursor.clicked.connect(lambda: (self._flip("hide_cursor", self.cursor), win.apply_cursor()))
        self.vis = ToggleButton("Drum\nvisual", s.get("show_visualizer", True))
        self.vis.clicked.connect(lambda: (self._flip("show_visualizer", self.vis), win.apply_visualizer()))
        for b in (self.autoload, self.cursor, self.vis):
            b.setMinimumHeight(D.px(54))
            orow.addWidget(b)
        rl.addLayout(orow)
        rl.addStretch(1)
        self.carla_save = mk_button("Save plugin state", "small", self._save_plugin)
        self.carla_ui = mk_button("Show plugin UI", "small", self._show_plugin_ui)
        rl.addWidget(self.carla_save)
        rl.addWidget(self.carla_ui)
        cols.addWidget(right, 1)
        root.addLayout(cols, 1)

        foot = QHBoxLayout()
        foot.setSpacing(D.px(8))
        foot.addWidget(mk_button("‹ Kits", None, lambda: win.show_page("kits"), width=110))
        foot.addWidget(mk_button("Reload kits.json", None, win.reload_kits, width=190))
        foot.addWidget(mk_button("Restart Audio", "danger", win.restart_audio, width=160))
        foot.addStretch(1)
        ver = QLabel(f"SoundJam · config: {config.CONFIG_DIR}")
        ver.setObjectName("stat")
        ver.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        ver.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        foot.addWidget(ver, 1)
        root.addLayout(foot)

    @staticmethod
    def _panel(title: str) -> tuple[QFrame, QVBoxLayout]:
        panel = QFrame()
        panel.setObjectName("panel")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        lay.setSpacing(D.px(6))
        h = QLabel(title)
        h.setObjectName("heading")
        lay.addWidget(h)
        box = QVBoxLayout()
        box.setSpacing(D.px(6))
        lay.addLayout(box)
        lay.addStretch(1)
        return panel, box

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.refresh()

    def refresh(self) -> None:
        s = self.win.settings
        _clear_layout(self.sink_box)
        current = s.get("audio_output", "titan")
        entries = [("titan", "Titan 50 USB (auto)"), ("analog", "3.5 mm / HDMI (auto)")]
        for _id, name, desc in self.win.engine.known_sinks()[:2]:
            entries.append((name, (desc or name)[:24]))
        for key, label in entries:
            b = ToggleButton(label, current == key, small=True)
            b.clicked.connect(lambda _=False, k=key: self._set_sink(k))
            self.sink_box.addWidget(b)
        _clear_layout(self.midi_box)
        exact = s.get("midi_input_exact") or ""
        b = ToggleButton("All devices (auto)", not exact, small=True)
        b.clicked.connect(lambda: self._set_midi(""))
        self.midi_box.addWidget(b)
        for name in self.win.router.available_inputs()[:3]:
            tb = ToggleButton((name.split(":")[0] if ":" in name else name)[:24], exact == name, small=True)
            tb.clicked.connect(lambda _=False, n=name: self._set_midi(n))
            self.midi_box.addWidget(tb)
        for frames, tb in self.lat_btns.items():
            tb.set_on(s["latency_frames"] == frames)
        is_carla = (self.win.engine.current_kit or {}).get("engine") == "carla"
        self.carla_save.setVisible(is_carla)
        self.carla_ui.setVisible(is_carla and bool(os.environ.get("DISPLAY")))

    def _set_sink(self, key: str) -> None:
        self.win.engine.set_audio_output(key)
        self.win.toast("Audio output changed")
        self.refresh()

    def _set_midi(self, name: str) -> None:
        self.win.router.set_input_selection(name)
        config.save_settings(self.win.settings)
        self.refresh()

    def _set_latency(self, frames: int) -> None:
        if frames == self.win.settings["latency_frames"]:
            return
        self.win.engine.set_latency(frames)
        self.win.toast(f"Latency {frames} samples - reloading preset")
        self.refresh()

    def _flip(self, key: str, btn: ToggleButton) -> None:
        self.win.settings[key] = not self.win.settings.get(key, True)
        btn.set_on(self.win.settings[key])
        config.save_settings(self.win.settings)

    def _save_plugin(self) -> None:
        ok = self.win.engine.save_plugin_state()
        self.win.toast("Plugin state saved" if ok else "No Carla plugin running")

    def _show_plugin_ui(self) -> None:
        kit = self.win.engine.current_kit
        if kit:
            self.win.engine.start_kit(kit, show_ui=True)
            self.win.show_page("kits")


def _clear_layout(lay) -> None:
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    def __init__(self, settings: dict, windowed: bool = False, splash: bool = True):
        super().__init__()
        self.settings = settings
        self.windowed = windowed
        self.setWindowTitle("SoundJam")
        self.kits: list[dict] = config.load_kits()
        self.status = EngineStatus()
        self._slider_busy = False
        self._status_text = ""
        self._preset_sent_for: tuple | None = None
        self._jingle = None                       # pw-play process for the startup song
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(lambda: self.toast_lbl.hide())

        self.router = MidiRouter(settings, self)
        self.engine = EngineManager(settings, self)
        self.engine.status_changed.connect(self.on_engine_status)
        self.engine.sinks_changed.connect(self.on_sinks)
        self.router.status.connect(self.on_midi_status)
        self.router.input_changed.connect(lambda _n: self.update_top())

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self._build_topbar())
        self.pages = QStackedWidget()
        lay.addWidget(self.pages, 1)
        lay.addWidget(self._build_bottombar())

        # pages
        self.kits_page = QWidget()
        self.kits_page.setObjectName("page")
        kl = QHBoxLayout(self.kits_page)
        kl.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        kl.setSpacing(D.px(8))
        self.grid = KitGrid(self.select_kit, settings.get("kits_per_page", 4))
        kl.addWidget(self.grid, 1)
        self.vis_panel = QFrame()
        self.vis_panel.setObjectName("panel")
        self.vis_panel.setFixedWidth(D.px(225))
        vl = QVBoxLayout(self.vis_panel)
        vl.setContentsMargins(2, 2, 2, 2)
        self.vis_stack = QStackedWidget()
        self.visualizer = DrumVisualizer()
        self.keys_visualizer = KeyboardVisualizer()
        self.chain_visualizer = ChainVisualizer()
        self.vis_stack.addWidget(self.visualizer)
        self.vis_stack.addWidget(self.keys_visualizer)
        self.vis_stack.addWidget(self.chain_visualizer)
        vl.addWidget(self.vis_stack)
        kl.addWidget(self.vis_panel)
        self.fx_page = FXPage(self)
        self.monitor_page = MonitorPage(self)
        self.settings_page = SettingsPage(self)
        self.pages.addWidget(self.kits_page)
        self.pages.addWidget(self.fx_page)
        self.pages.addWidget(self.monitor_page)
        self.pages.addWidget(self.settings_page)
        self.toast_lbl = QLabel("", self)
        self.toast_lbl.setObjectName("toast")
        self.toast_lbl.hide()

        self.mode = settings.get("mode", "drums") if settings.get("mode") in config.PRESET_TYPES else "drums"
        self.apply_mode(save=False)
        self.apply_visualizer()
        self.router.add_note_listener(self.visualizer.note_hit)
        self.router.add_event_listener(self.keys_visualizer.midi_event)

        self.splash: SplashOverlay | None = SplashOverlay(self) if splash else None
        if self.splash is not None:
            self.splash.on_ready = self._on_startup_ready

        # timers
        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(1000)
        self.stats_timer.timeout.connect(self.update_stats)
        self.stats_timer.start()
        self.health_timer = QTimer(self)
        self.health_timer.setInterval(2000)
        self.health_timer.timeout.connect(self.engine.health_tick)
        self.health_timer.start()
        self.vol_timer = QTimer(self)
        self.vol_timer.setInterval(3000)
        self.vol_timer.timeout.connect(self.sync_volume)
        self.vol_timer.start()
        self.hh_timer = QTimer(self)
        self.hh_timer.setInterval(60)
        self.hh_timer.timeout.connect(lambda: self.visualizer.set_hihat_position(self.router.hihat_position))
        self.hh_timer.start()
        if psutil is not None:
            psutil.cpu_percent(None)

        QTimer.singleShot(200, self.startup)

    # ---- bars --------------------------------------------------------------
    def _build_topbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topbar")
        bar.setFixedHeight(D.px(42))
        h = QHBoxLayout(bar)
        h.setContentsMargins(D.px(10), 0, D.px(6), 0)
        h.setSpacing(D.px(4))
        logo = QLabel("SoundJam")
        logo.setObjectName("title")
        h.addWidget(logo)
        h.addSpacing(D.px(6))
        self.mode_btns: dict[str, ToggleButton] = {}
        for key, label in MODE_LABELS.items():
            b = ToggleButton(label, False, kind="mode")
            b.setFixedWidth(D.px(70))
            b.clicked.connect(lambda _=False, k=key: self.set_mode(k))
            self.mode_btns[key] = b
            h.addWidget(b)
        h.addSpacing(D.px(6))
        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("status")
        self.status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        h.addWidget(self.status_lbl, 1)
        self.ram_lbl = QLabel("RAM —")
        self.ram_lbl.setObjectName("stat")
        self.ram_lbl.setFixedWidth(D.px(140))
        self.ram_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.cpu_lbl = QLabel("CPU —")
        self.cpu_lbl.setObjectName("stat")
        self.cpu_lbl.setFixedWidth(D.px(70))
        self.cpu_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lat_lbl = QLabel("")
        self.lat_lbl.setObjectName("stat")
        self.lat_lbl.setFixedWidth(D.px(96))
        self.lat_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        h.addWidget(self.ram_lbl)
        h.addWidget(self.cpu_lbl)
        h.addWidget(self.lat_lbl)
        gear = mk_button("⚙", "icon", lambda: self.show_page("settings"))
        gear.setFixedHeight(D.px(34))
        gear.setStyleSheet(f"min-height: {D.px(34)}px; font-size: {D.px(20)}px;")
        h.addWidget(gear)
        return bar

    def _build_bottombar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("bottombar")
        bar.setFixedHeight(D.px(74))
        h = QHBoxLayout(bar)
        h.setContentsMargins(D.px(8), D.px(8), D.px(8), D.px(8))
        h.setSpacing(D.px(6))
        self.vol_down = mk_button("−", "icon", lambda: self.nudge_volume(-1))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setFixedWidth(D.px(150))
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_slider_busy", True))
        self.slider.sliderReleased.connect(self._slider_released)
        self.slider.valueChanged.connect(self._slider_changed)
        self.vol_up = mk_button("+", "icon", lambda: self.nudge_volume(+1))
        self.vol_lbl = QLabel("70%")
        self.vol_lbl.setObjectName("stat")
        self.vol_lbl.setFixedWidth(D.px(44))
        for b in (self.vol_down, self.vol_up):
            b.setMinimumHeight(D.px(54))
        h.addWidget(self.vol_down)
        h.addWidget(self.slider)
        h.addWidget(self.vol_up)
        h.addWidget(self.vol_lbl)
        self.out_btn = mk_button("Out: Titan", "big", self.toggle_output, width=112)
        h.addWidget(self.out_btn)
        self.fx_btn = mk_button("FX: off", "big", lambda: self.show_page("fx"), width=118)
        h.addWidget(self.fx_btn)
        self.mon_btn = mk_button("Monitor", "big", lambda: self.show_page("monitor"), width=104)
        h.addWidget(self.mon_btn)
        h.addStretch(1)
        self.power_btn = mk_button("⏻", "danger", self.power_menu, width=60)
        self.power_btn.setStyleSheet(f"font-size: {D.px(22)}px;")
        h.addWidget(self.power_btn)
        return bar

    # ---- startup -----------------------------------------------------------
    def startup(self) -> None:
        self._splash(0.15, "Starting MIDI")
        self._play_startup_sound()
        self.router.start()
        self._splash(0.3, "Tuning audio")
        self.engine.apply_quantum()
        self.sync_volume()
        self.update_top()
        self.engine.health_tick()
        kit = None
        if self.settings.get("autoload_last_kit", True) and self.settings.get("last_kit"):
            kit = next((k for k in self.kits if k["id"] == self.settings["last_kit"]), None)
        if kit is not None:
            self._splash(0.5, f"Loading {kit['name']}")
            QTimer.singleShot(900, lambda: self.select_kit(kit, user_tap=False))
        else:
            QTimer.singleShot(1200, lambda: self._splash(1.0, "Ready"))

    def _play_startup_sound(self) -> None:
        song = config.find_startup_sound(self.settings)
        if not song or config.DEMO:
            return

        def run() -> None:
            target = None
            try:                                   # aim at the preferred output (Titan) if it is there
                graph = pw.dump()
                pattern = self.settings.get("sink_patterns", {}).get(self.settings.get("audio_output", "titan"))
                sink = graph.find_sink(pattern) if pattern else None
                target = sink.id if sink else None
            except pw.PipeWireError:
                pass
            self._jingle = pw.play_file(song, target)
            log.info("startup sound: %s", song)
        threading.Thread(target=run, name="jingle", daemon=True).start()

    def _on_startup_ready(self) -> None:
        """Splash finished (first preset playing): let the song ring a moment, then stop it."""
        if self.settings.get("startup_sound_stop_when_ready", True):
            QTimer.singleShot(1500, self.stop_startup_sound)

    def stop_startup_sound(self) -> None:
        proc = self._jingle
        self._jingle = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _splash(self, value: float, text: str | None = None) -> None:
        if self.splash is not None:
            try:
                self.splash.set_progress(value, text)
            except RuntimeError:       # already deleted
                self.splash = None

    def apply_cursor(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        while app.overrideCursor() is not None:
            app.restoreOverrideCursor()
        if self.settings.get("hide_cursor", True) and not self.windowed:
            app.setOverrideCursor(Qt.CursorShape.BlankCursor)

    def apply_visualizer(self) -> None:
        self.vis_panel.setVisible(bool(self.settings.get("show_visualizer", True)))

    # ---- navigation --------------------------------------------------------
    def show_page(self, name: str) -> None:
        idx = {"kits": 0, "fx": 1, "monitor": 2, "settings": 3}[name]
        self.pages.setCurrentIndex(idx)
        self.mon_btn.setText("‹ Kits" if name != "kits" else "Monitor")
        try:
            self.mon_btn.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        self.mon_btn.clicked.connect((lambda: self.show_page("kits")) if name != "kits" else (lambda: self.show_page("monitor")))

    def toast(self, text: str, ms: int = 2500) -> None:
        self.toast_lbl.setText(text)
        self.toast_lbl.adjustSize()
        self.toast_lbl.move((self.width() - self.toast_lbl.width()) // 2, D.px(50))
        self.toast_lbl.show()
        self.toast_lbl.raise_()
        self._toast_timer.start(ms)

    # ---- modes -------------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in config.PRESET_TYPES:
            return
        self.mode = mode
        self.apply_mode()
        self.show_page("kits")

    def apply_mode(self, save: bool = True) -> None:
        for key, b in self.mode_btns.items():
            b.set_on(key == self.mode)
        self.grid.set_kits([k for k in self.kits if k.get("type", "drums") == self.mode])
        self.vis_stack.setCurrentIndex({"drums": 0, "keys": 1, "guitar": 2}[self.mode])
        self.router.set_demo_mode(self.mode)
        self.settings["mode"] = self.mode
        if save:
            config.save_settings(self.settings)
        self.on_engine_status(self.status)

    # ---- kit handling ------------------------------------------------------
    def select_kit(self, kit: dict, user_tap: bool = True) -> None:
        if self.status.state.busy and self.status.kit_id == kit["id"]:
            return
        if user_tap and self.settings.get("startup_sound_stop_on_tap", False):
            self.stop_startup_sound()
        self.router.all_notes_off()
        self.router.set_map(kit.get("midi_map"))
        self.visualizer.set_visual_map(kit.get("visual_map"))
        self.grid.show_banner("")
        if kit.get("type", "drums") != self.mode:
            self.mode = kit.get("type", "drums")
            self.apply_mode()
        if self.engine.start_kit(kit):
            self.router.send_preset_change(kit.get("midi_map"))
            self._preset_sent_for = (kit["id"], self.status.pid)
            self.toast(f"{kit['name']}")

    def reload_kits(self) -> None:
        self.kits = config.load_kits()
        self.apply_mode(save=False)
        self.toast(f"{len(self.kits)} presets loaded")
        self.show_page("kits")

    @Slot(object)
    def on_engine_status(self, st: EngineStatus) -> None:
        self.status = st
        if st.state == EngineState.RUNNING and st.kit_id and (st.kit_id, st.pid) != self._preset_sent_for:
            kit = next((k for k in self.kits if k["id"] == st.kit_id), None)
            if kit is not None:
                QTimer.singleShot(150, lambda: self.router.send_preset_change(kit.get("midi_map")))
            self._preset_sent_for = (st.kit_id, st.pid)
        if st.state in (EngineState.RUNNING, EngineState.FAILED):
            self._splash(1.0, "Ready")
        elif st.state.busy and st.kit_name:
            self._splash(0.75, f"Loading {st.kit_name}")
        loading = st.kit_id if st.state.busy else None
        active = st.kit_id if st.state == EngineState.RUNNING else None
        failed = st.kit_id if st.state == EngineState.FAILED else None
        self.grid.set_states(active, loading, failed)
        self._update_chain_panel(st)
        if st.state == EngineState.FAILED:
            self.grid.show_banner(f"✕ {st.kit_name}: {st.detail}")
        elif st.state == EngineState.RUNNING and st.warning:
            self.grid.show_banner(f"⚠ {st.warning}")
        else:
            self.grid.show_banner("")
        self.update_top()
        if self.pages.currentIndex() == 3:
            self.settings_page.refresh()

    def on_sinks(self, _sinks) -> None:
        self._splash(0.45, "Audio ready")

    def _update_chain_panel(self, st: EngineStatus) -> None:
        kit = self.engine.current_kit
        if kit is None:
            self.chain_visualizer.set_status(MODE_IDLE["guitar"], False)
            return
        blocks: list[str] = []
        path = config.expand_path(kit.get("path")) if kit.get("engine") == "carla-rack" else None
        if path and os.path.exists(path):
            blocks = ChainVisualizer.blocks_from_carxp(path)
        elif path:
            found = config.find_chain(path)
            blocks = ChainVisualizer.blocks_from_carxp(str(found)) if found else []
        master = str(self.settings.get("master_fx", "off"))
        fx = kit.get("fx") or (master if master != "off" else None)
        if fx:
            chain = config.find_chain(str(fx))
            if chain:
                blocks += ChainVisualizer.blocks_from_carxp(str(chain))
        src = "Guitar in" if kit.get("audio_in") else ("MIDI in" if kit.get("type") != "guitar" else "Input")
        self.chain_visualizer.set_chain(kit["name"], blocks or ["(chain)"], src)
        if st.state == EngineState.RUNNING:
            self.chain_visualizer.set_status(st.warning or f"Playing {st.detail}", not st.warning)
        else:
            self.chain_visualizer.set_status(st.detail, False)

    @Slot(str)
    def on_midi_status(self, text: str) -> None:
        self.update_top()

    def update_top(self) -> None:
        st = self.status
        engine = ENGINE_LABELS.get(st.engine, st.engine)
        if st.state == EngineState.IDLE:
            txt = MODE_IDLE.get(self.mode, "Tap a preset")
        elif st.state == EngineState.RUNNING:
            txt = f"{st.kit_name} · {engine} {st.detail}"
        elif st.state == EngineState.FAILED:
            txt = f"{st.kit_name} · {engine} · failed"
        else:
            txt = f"{st.kit_name} · {engine} · {st.detail}"
        midi = self.router.input_name
        txt += "  |  " + (("MIDI: " + midi) if midi else "MIDI: waiting")
        self._status_text = txt
        fm = self.status_lbl.fontMetrics()
        self.status_lbl.setText(fm.elidedText(txt, Qt.TextElideMode.ElideRight, max(40, self.status_lbl.width() - 6)))
        frames = self.settings.get("latency_frames", 128)
        ms = frames / self.settings.get("sample_rate", 48000) * 1000
        self.lat_lbl.setText(f"{frames}·{ms:.1f}ms")
        pref = self.settings.get("audio_output", "titan")
        self.out_btn.setText({"titan": "Out: Titan", "analog": "Out: 3.5mm"}.get(pref, "Out: custom"))
        fx = str(self.settings.get("master_fx", "off"))
        titles = dict(config.list_fx_chains())
        short = titles.get(fx, fx[3:] if fx.startswith("fx-") else fx)
        self.fx_btn.setText("FX: off" if fx == "off" else "FX: " + short[:9])

    def update_stats(self) -> None:
        if psutil is None:
            return
        vm = psutil.virtual_memory()
        used_mb = (vm.total - vm.available) / (1024 * 1024)
        self.ram_lbl.setText(f"RAM {used_mb:,.0f}MB {vm.percent:.0f}%")
        self.cpu_lbl.setText(f"CPU {psutil.cpu_percent(None):.0f}%")

    # ---- volume ------------------------------------------------------------
    def sync_volume(self) -> None:
        if self._slider_busy:
            return
        vol, muted = pw.get_volume()
        self.slider.blockSignals(True)
        self.slider.setValue(int(round(vol * 100)))
        self.slider.blockSignals(False)
        self.vol_lbl.setText("MUTE" if muted else f"{int(round(vol * 100))}%")

    def _slider_changed(self, value: int) -> None:
        self.vol_lbl.setText(f"{value}%")
        if not self._slider_busy:
            pw.set_volume(value / 100.0)

    def _slider_released(self) -> None:
        self._slider_busy = False
        pw.set_volume(self.slider.value() / 100.0)

    def nudge_volume(self, direction: int) -> None:
        step = int(round(float(self.settings.get("volume_step", 0.05)) * 100))
        v = max(0, min(100, self.slider.value() + direction * step))
        self.slider.setValue(v)

    # ---- actions -----------------------------------------------------------
    def toggle_output(self) -> None:
        pref = self.settings.get("audio_output", "titan")
        new = "analog" if pref == "titan" else "titan"
        self.engine.set_audio_output(new)
        self.update_top()
        self.toast("Output: " + ("NUC 3.5 mm jack" if new == "analog" else "Titan 50 USB audio"))

    def restart_audio(self) -> None:
        res = ConfirmDialog.ask(self, "Restart audio?",
                                "Stops the sampler, restarts PipeWire and reloads the preset.\n"
                                "Use it if sound disappears or crackles after a USB re-plug.",
                                [("Restart Audio", "yes", "accent"), ("Cancel", "no", None)])
        if res == "yes":
            self.engine.restart_audio()
            self.show_page("kits")

    def power_menu(self) -> None:
        res = ConfirmDialog.ask(self, "Power", "Shut down SoundJam?",
                                [("Shut down", "off", "danger"), ("Reboot", "reboot", None), ("Cancel", "no", None)])
        if res in ("off", "reboot"):
            self.engine.shutdown()
            self.router.stop()
            action = "poweroff" if res == "off" else "reboot"
            if config.DEMO:
                self.toast(f"(demo) would run: systemctl {action}")
                return
            if not pw.system_power(action):
                self.toast("power command failed - see log")

    # ---- Qt events ---------------------------------------------------------
    def closeEvent(self, e) -> None:
        self.stop_startup_sound()
        self.engine.shutdown()
        self.router.stop()
        super().closeEvent(e)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.update_top()
        if self.splash is not None:
            try:
                self.splash.setGeometry(self.rect())
                self.splash.raise_()
            except RuntimeError:
                self.splash = None
        if self.toast_lbl.isVisible():
            self.toast_lbl.move((self.width() - self.toast_lbl.width()) // 2, D.px(50))


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def main() -> int:
    global D
    parser = argparse.ArgumentParser(description="SoundJam touch UI")
    parser.add_argument("--windowed", action="store_true", help="run in a window instead of fullscreen")
    parser.add_argument("--demo", action="store_true", help="fake PipeWire/MIDI (same as SOUNDJAM_DEMO=1)")
    parser.add_argument("--size", metavar="WxH", help="design for this screen size (default: detected, 800x480 windowed)")
    parser.add_argument("--no-splash", action="store_true", help="skip the loading screen")
    parser.add_argument("--screenshot", metavar="PNG", help="render the UI to PNG files and exit (for testing)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.demo:
        os.environ["SOUNDJAM_DEMO"] = "1"
        config.DEMO = True
        pw.DEMO = True
        import engine_manager as _em
        import midi_router as _mr
        _em.DEMO = True
        _mr.DEMO = True

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)
    os.environ.setdefault("QT_QPA_PLATFORMTHEME", "")
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_SynthesizeMouseForUnhandledTouchEvents, True)
    app = QApplication(sys.argv)
    app.setApplicationName("SoundJam")

    windowed = args.windowed or bool(args.screenshot)
    if args.size:
        w, h = (int(x) for x in args.size.lower().split("x"))
    elif windowed:
        w, h = BASE_W, BASE_H
    else:
        geo = app.primaryScreen().geometry()
        w, h = geo.width(), geo.height()
    D = Dim(w, h)
    app.setStyleSheet(build_style(D))
    f = QFont()
    f.setFamilies(["DejaVu Sans", "Noto Sans", "Liberation Sans", "Segoe UI", "Arial"])
    f.setPixelSize(D.px(16))
    app.setFont(f)

    settings = config.load_settings()
    win = MainWindow(settings, windowed=windowed, splash=not args.no_splash)
    if windowed:
        win.resize(w, h)
        win.show()
    else:
        win.showFullScreen()
    win.apply_cursor()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: app.quit())

    if args.screenshot:
        base = args.screenshot[:-4] if args.screenshot.lower().endswith(".png") else args.screenshot
        QTimer.singleShot(600, lambda: win.grab().save(base + "-splash.png"))

        def shoot_all():
            win.grab().save(base + ".png")
            win.show_page("fx")
            QTimer.singleShot(400, lambda: (win.grab().save(base + "-fx.png"), win.show_page("monitor"),
                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-monitor.png"), win.show_page("settings"),
                                                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-settings.png"),
                                                                                                            print("minimum size:", win.minimumSizeHint().width(),
                                                                                                                  win.minimumSizeHint().height()),
                                                                                                            app.quit()))))))
        QTimer.singleShot(4500, shoot_all)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
