#!/usr/bin/env python3
"""
SoundJam - fullscreen touch UI for a standalone instrument brain
(drums / keys / guitar), designed for a 5" 800x480 panel and scaling up.

    python3 main.py                  fullscreen kiosk (what the systemd unit runs)
    python3 main.py --windowed       800x480 window for development
    python3 main.py --demo           fake PipeWire/MIDI so it runs on any desktop
    python3 main.py --size 1024x600  pretend the screen has another size

Screens
    Kits      preset grid or list (+ move up/down) with the live visualiser
    FX        master effects: echo slot + reverb slot with editable settings
    Monitor   last MIDI events, pad -> note mapping, engine log
    Settings  latency, options, touch calibration, restart audio
Bars
    Top       Drums/Keys/Guitar switch, status, RAM, CPU, latency
    Bottom    volume, FX, monitor, settings, power
"""
from __future__ import annotations

import argparse
import faulthandler
import logging
from collections import deque
import math
import os
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QObject, QPointF, QProcess, QRectF, QSize, Qt, QTimer, Signal, Slot  # noqa: E402
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap, QPolygonF, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QListWidget,
    QListWidgetItem, QMainWindow, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QScroller, QSizePolicy, QSlider, QStackedWidget,
    QStyle, QStyleOptionSlider, QVBoxLayout, QWidget,
)

import calibration  # noqa: E402
import click as clickmod  # noqa: E402
import config  # noqa: E402
import fxchain  # noqa: E402
import health  # noqa: E402
import library  # noqa: E402
import looper as loopermod  # noqa: E402
import plugin_window  # noqa: E402
import prewarm  # noqa: E402
import recovery  # noqa: E402
import reports  # noqa: E402
import tracks_session  # noqa: E402
import namlib  # noqa: E402
import tone3000  # noqa: E402
import tuner as tunermod  # noqa: E402
import updates  # noqa: E402
import wifi  # noqa: E402
import pipewire as pw  # noqa: E402
import engine_manager as enginemod  # noqa: E402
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
ALL_MODES = ("drums", "keys", "guitar")      # favourites have no tab of their own: ★ on a preset, the Titan's kit buttons pick them


def cpu_temperature() -> float | None:
    """The hottest CPU reading of whatever sensors the machine has (coretemp / x86_pkg_temp on the NUC, k10temp on
    AMD, acpitz as a last resort), in °C; None when there is none (or no psutil)."""
    if psutil is None or not hasattr(psutil, "sensors_temperatures"):
        return None
    try:
        sensors = psutil.sensors_temperatures() or {}
    except Exception:  # noqa: BLE001
        return None
    best = None
    for name in ("coretemp", "x86_pkg_temp", "k10temp", "zenpower", "cpu_thermal", "acpitz", "soc_thermal"):
        for entry in sensors.get(name, []):
            cur = getattr(entry, "current", None)
            if cur is not None and 0 < cur < 150:
                best = cur if best is None else max(best, cur)
        if best is not None:
            return float(best)
    for entries in sensors.values():                   # anything else that looks like a CPU
        for entry in entries:
            label = (getattr(entry, "label", "") or "").lower()
            cur = getattr(entry, "current", None)
            if cur is not None and 0 < cur < 150 and ("cpu" in label or "core" in label or "package" in label):
                best = cur if best is None else max(best, cur)
    return float(best) if best is not None else None


def engine_label(kit: dict) -> str:
    """'sfizz', 'DrumGizmo', ... ; Carla presets show the plugin format (VST3 / LV2 / CLAP)."""
    if kit.get("engine") == "carla":
        return str(kit.get("plugin_format") or "plugin").upper()
    return ENGINE_LABELS.get(kit.get("engine"), str(kit.get("engine")))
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
QPlainTextEdit#cmdlog {{ font-family: {MONO}; font-size: {p(12)}px; background: {BAR}; color: {TEXT};
    border: 1px solid {BORDER}; border-radius: {p(6)}px; }}
QLabel#heading {{ font-family: {MONO}; font-size: {p(15)}px; font-weight: bold; color: {ACCENT_LIGHT}; }}
QLabel#banner {{ font-size: {p(14)}px; color: #ffb4a2; background: #2a1414; border: 1px solid #5a2a2a;
                border-radius: {p(8)}px; padding: {p(5)}px {p(10)}px; }}
QLabel#toast {{ font-family: {MONO}; font-size: {p(15)}px; font-weight: bold; color: {BG}; background: {ACCENT};
               border-radius: {p(8)}px; padding: {p(6)}px {p(12)}px; }}
QLabel#mono {{ font-family: {MONO}; font-size: {p(14)}px; color: {TEXT}; background: #090909;
              border: 1px solid {BORDER}; border-radius: {p(8)}px; padding: {p(8)}px {p(10)}px; }}
QLabel#value {{ font-family: {MONO}; font-size: {p(14)}px; color: {ACCENT_LIGHT}; }}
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
QPushButton[kind="kit"][missing="true"] {{ color: #6f6f6f; border-color: #202020; background: #0f0f0f; }}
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
QPushButton[kind="tab"] {{ min-height: {p(54)}px; font-size: {p(16)}px; }}
QPushButton[kind="tab"][on="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="go"] {{ min-height: {p(84)}px; font-size: {p(22)}px; font-weight: bold; border: 3px solid {ACCENT};
                         border-radius: {p(16)}px; background: {ACCENT_DIM}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="go"][state="rec"] {{ border-color: #ff6b5a; background: #3a1512; color: #ffb4a2; }}
QPushButton[kind="go"][state="play"] {{ border-color: #3a3a3a; background: #161616; color: {TEXT}; }}
QPushButton[kind="go"][state="dim"] {{ border-color: #3a3a3a; background: #161616; color: {TEXT}; font-size: {p(18)}px; }}
QPushButton[kind="go"]:pressed {{ background: {ACCENT}; color: {BG}; border-color: {ACCENT_LIGHT}; }}
QPushButton[kind="go"]:disabled {{ color: #555; border-color: #202020; background: #111; }}
QPushButton[kind="row"] {{ text-align: left; min-height: {p(44)}px; padding: 0; border-radius: {p(8)}px; }}
QPushButton[kind="row"][on="true"] {{ border-color: {ACCENT}; }}
QPushButton[kind="row"]:disabled {{ color: {TEXT}; background: #101010; border-color: #1e1e1e; }}
QPushButton[kind="row"]:pressed {{ padding: 0; }}
QLabel#rowlabel {{ font-size: {p(15)}px; color: {TEXT}; background: transparent; }}
QLabel#rowvalue {{ font-family: {MONO}; font-size: {p(14)}px; color: {ACCENT_LIGHT}; background: transparent; }}
QPushButton[kind="row"]:pressed QLabel {{ color: {BG}; }}
QProgressBar {{ background: #151515; border: 1px solid {BORDER}; border-radius: {p(6)}px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: {p(5)}px; }}
QLabel#big {{ font-family: {MONO}; font-size: {p(26)}px; font-weight: bold; color: {TEXT}; }}
QLabel#bigdim {{ font-family: {MONO}; font-size: {p(15)}px; color: {DIM}; }}
QPushButton[kind="flat"] {{ min-height: {p(26)}px; max-height: {p(30)}px; padding: {p(1)}px {p(8)}px; font-size: {p(14)}px; }}
QPushButton[kind="flat"][on="true"] {{ background: {ACCENT_DIM}; border-color: {ACCENT}; color: {ACCENT_LIGHT}; }}
QPushButton[kind="flat"]:pressed {{ background: {ACCENT}; color: {BG}; }}
QPushButton[kind="mode"] {{ font-family: {MONO}; min-height: {p(32)}px; max-height: {p(32)}px; padding: 0 {p(4)}px;
                           font-size: {p(13)}px; border-radius: {p(7)}px; }}
QPushButton[kind="mode"][on="true"] {{ background: {ACCENT}; border-color: {ACCENT_LIGHT}; color: {BG}; font-weight: bold; }}
QPushButton[kind="mode"]:pressed {{ background: {ACCENT_LIGHT}; color: {BG}; }}
QComboBox {{ background: #161616; border: 2px solid #2e2e2e; border-radius: {p(9)}px; min-height: {p(44)}px;
            padding: 0 {p(10)}px; font-family: {MONO}; font-size: {p(16)}px; color: {TEXT}; }}
QComboBox:on {{ border-color: {ACCENT}; }}
QComboBox::drop-down {{ width: {p(44)}px; border: none; }}
QComboBox::down-arrow {{ width: {p(14)}px; height: {p(14)}px; }}
QComboBox QAbstractItemView {{ background: #141414; color: {TEXT}; border: 2px solid {ACCENT}; outline: none;
                              selection-background-color: {ACCENT_DIM}; selection-color: {ACCENT_LIGHT};
                              font-family: {MONO}; font-size: {p(16)}px; }}
QComboBox QAbstractItemView::item {{ min-height: {p(44)}px; padding: {p(4)}px {p(10)}px; }}
QListWidget {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: {p(10)}px; outline: none;
              font-family: {MONO}; font-size: {p(16)}px; }}
QListWidget::item {{ padding: {p(6)}px {p(12)}px; border-bottom: 1px solid #1c1c1c; }}
QListWidget::item:selected {{ background: {ACCENT_DIM}; color: {ACCENT_LIGHT}; border-left: {p(5)}px solid {ACCENT}; }}
QScrollBar:vertical {{ width: {p(18)}px; background: #0e0e0e; border: none; margin: 0; }}
QScrollBar::handle:vertical {{ background: #3a3a3a; min-height: {p(40)}px; border-radius: {p(8)}px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QSlider::groove:horizontal {{ height: {p(12)}px; background: #1e1e1e; border-radius: {p(6)}px; border: 1px solid {BORDER}; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: {p(6)}px; }}
QSlider::handle:horizontal {{ width: {p(28)}px; height: {p(28)}px; margin: {-p(8)}px 0; background: {TEXT};
                             border: 3px solid {ACCENT}; border-radius: {p(14)}px; }}
QSlider::handle:horizontal:pressed {{ background: {ACCENT}; border-color: {TEXT}; }}
QDialog {{ background: {PANEL}; border: 2px solid {ACCENT}; border-radius: {p(12)}px; }}
"""


def refresh_style(w: QWidget) -> None:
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


class TouchSlider(QSlider):
    """A slider for fingers: a tap anywhere on the track jumps the handle there, and dragging on from that point
    works. (A plain QSlider treats a press beside the handle as page-step with auto-repeat, so a finger held on the
    track makes the value run away.)"""

    HANDLE = 28          # handle diameter (design px)
    TRACK = 12           # track height (design px)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._tap = False
        self.setMinimumHeight(D.px(self.HANDLE) + 2)

    # The slider is drawn here, not by the style sheet: the handle's centre runs from half a handle in from the
    # left to half a handle in from the right, the filled part ends under the handle's centre, so the knob sits
    # on the end of the track at the maximum and no colour ever shows past it.
    def _geometry(self):
        hw = D.px(self.HANDLE)
        left = hw / 2
        right = max(left + 1, self.width() - hw / 2)
        return hw, left, right

    def _handle_x(self) -> float:
        hw, left, right = self._geometry()
        span = max(1, self.maximum() - self.minimum())
        f = (self.sliderPosition() - self.minimum()) / span
        if self.invertedAppearance():
            f = 1 - f
        return left + f * (right - left)

    def _rects(self):
        hw, left, right = self._geometry()
        cx = self._handle_x()
        handle = QRectF(cx - hw / 2, (self.height() - hw) / 2, hw, hw).toRect()
        groove = QRectF(0, (self.height() - D.px(self.TRACK)) / 2, self.width(), D.px(self.TRACK)).toRect()
        return handle, groove

    def _value_at(self, x: float) -> int:
        hw, left, right = self._geometry()
        f = max(0.0, min(1.0, (float(x) - left) / (right - left)))
        if self.invertedAppearance():
            f = 1 - f
        return int(round(self.minimum() + f * (self.maximum() - self.minimum())))

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        hw, left, right = self._geometry()
        th = D.px(self.TRACK)
        ty = (self.height() - th) / 2
        radius = th / 2
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(QColor("#1e1e1e"))
        p.drawRoundedRect(QRectF(0.5, ty + 0.5, self.width() - 1, th - 1), radius, radius)
        cx = self._handle_x()
        fill_w = cx if not self.invertedAppearance() else self.width() - cx
        if fill_w > radius:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(ACCENT) if self.isEnabled() else QColor("#3a3a3a"))
            x0 = 1 if not self.invertedAppearance() else cx
            p.drawRoundedRect(QRectF(x0, ty + 1, fill_w - 1, th - 2), radius - 1, radius - 1)
        p.setPen(QPen(QColor(ACCENT_LIGHT if self.isSliderDown() else "#3a3a3a"), 2))
        p.setBrush(QColor(ACCENT) if self.isSliderDown() else QColor(TEXT if self.isEnabled() else DIM))
        p.drawEllipse(QRectF(cx - hw / 2 + 1, (self.height() - hw) / 2 + 1, hw - 2, hw - 2))
        p.end()

    GRAB = 18            # extra reach around the knob (design px): fingers are wider than a pointer

    def _grab_rect(self):
        handle, _groove = self._rects()
        g = D.px(self.GRAB)
        return handle.adjusted(-g, -self.height(), g, self.height())    # whole height, knob plus a margin

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton and not self._grab_rect().contains(ev.position().toPoint()):
            self._tap = True
            self.setSliderDown(True)
            self.setSliderPosition(self._value_at(ev.position().x()))
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if self._tap:
            self.setSliderPosition(self._value_at(ev.position().x()))
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        if self._tap:
            self._tap = False
            self.setSliderDown(False)
            ev.accept()
            return
        super().mouseReleaseEvent(ev)


class SpeakerIcon(QWidget):
    """The volume label and the mute switch: a speaker whose sound waves follow the level; crossed out when the
    output is muted; a tap mutes and unmutes (set `on_tap`)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._level = 70
        self._muted = False
        self.on_tap = None
        self.setFixedSize(D.px(46), D.px(54))
        self.setToolTip("tap to mute / unmute")

    def set_level(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        if level != self._level:
            self._level = level
            self.update()

    def set_muted(self, muted: bool) -> None:
        if bool(muted) != self._muted:
            self._muted = bool(muted)
            self.update()

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if self.on_tap is not None:
            self.on_tap()
        ev.accept()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        s = min(w, h * 0.6)
        cx, cy = w * 0.42, h / 2
        muted = self._muted or self._level == 0
        ink = QColor(DIM if muted else TEXT)
        p.setPen(QPen(ink, 1.6))
        p.setBrush(QColor(ink))
        p.drawRect(QRectF(cx - s * 0.42, cy - s * 0.16, s * 0.2, s * 0.32))
        cone = QPolygonF([QPointF(cx - s * 0.22, cy - s * 0.16), QPointF(cx + s * 0.02, cy - s * 0.4),
                          QPointF(cx + s * 0.02, cy + s * 0.4), QPointF(cx - s * 0.22, cy + s * 0.16)])
        p.drawPolygon(cone)
        p.setBrush(Qt.BrushStyle.NoBrush)
        waves = 0 if muted else (1 if self._level < 34 else (2 if self._level < 67 else 3))
        for k, radius in enumerate((0.2, 0.36, 0.52)):
            p.setPen(QPen(QColor(ACCENT) if k < waves else QColor("#333333"), 1.8))
            p.drawArc(QRectF(cx + s * 0.02 - radius * s, cy - radius * s, 2 * radius * s, 2 * radius * s), -40 * 16, 80 * 16)
        if muted:
            p.setPen(QPen(QColor(DANGER), 2))
            p.drawLine(QPointF(cx + s * 0.1, cy - s * 0.2), QPointF(cx + s * 0.5, cy + s * 0.2))
            p.drawLine(QPointF(cx + s * 0.5, cy - s * 0.2), QPointF(cx + s * 0.1, cy + s * 0.2))
        p.end()


class RepeatButton(QPushButton):
    """A − / + button that repeats while held and speeds up: first after 450 ms, then every 150 ms, down to
    every 40 ms; after about forty steps it also steps five at a time (tempo from 60 to 200 in a few seconds).
    `step(direction)` is called with the sign times the multiplier."""

    def __init__(self, text: str, step, direction: int = 1, kind: str | None = "icon", big_steps: bool = True):
        super().__init__(text)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if kind:
            self.setProperty("kind", kind)
        self._step, self._dir, self._big = step, direction, big_steps
        self._count = 0
        self._repeated = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._tick)
        self.pressed.connect(self._down)
        self.released.connect(self._up)
        self.clicked.connect(self._click)

    def _down(self) -> None:
        self._count = 0
        self._repeated = False
        self._timer.start(450)

    def _up(self) -> None:
        self._timer.stop()

    def _tick(self) -> None:
        if not self.isDown():
            return
        self._count += 1
        self._repeated = True
        mult = 5 if (self._big and self._count > 40) else 1
        self._step(self._dir * mult)
        self._timer.start(max(40, 150 - self._count * 4))

    def _click(self) -> None:
        if not self._repeated:                          # a plain tap; a held button already stepped
            self._step(self._dir)


class PowerButton(QPushButton):
    """The power symbol drawn by hand: DejaVu Sans on the device has no ⏻ glyph."""

    def __init__(self, slot=None):
        super().__init__("")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", "danger")
        self.setFixedWidth(D.px(58))
        if slot:
            self.clicked.connect(slot)

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = min(self.width(), self.height()) * 0.22
        cx, cy = self.width() / 2, self.height() / 2
        pen = QPen(QColor("#ffb4a2" if not self.isDown() else BG), max(2.0, D.px(2.5)))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(QRectF(cx - r, cy - r, 2 * r, 2 * r), 120 * 16, 300 * 16)
        p.drawLine(QPointF(cx, cy - r - D.px(1)), QPointF(cx, cy - r * 0.15))
        p.end()


class StatusLabel(QLabel):
    """The top bar's one line of text: elided to whatever room the bar leaves it, again whenever that room
    changes (icons appearing at the right shrink it); below about 110 px a stub says nothing, so it shows blank."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self._full = ""

    def set_full(self, text: str) -> None:
        self._full = text
        self._apply()

    def _apply(self) -> None:
        room = self.width() - 6
        if room < D.px(110) or not self._full:
            super().setText("")
            return
        super().setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, room))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._apply()


class MidiIcon(QWidget):
    """The MIDI socket in the top bar: it blinks while no MIDI device is connected (still looking), and is solid
    once one is. A tap names the connected devices."""

    def __init__(self, on_tap=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.on_tap = on_tap
        self.names: list[str] = []
        self._phase = True
        self.setFixedSize(D.px(34), D.px(32))
        self.setToolTip("MIDI devices")
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._blink)
        self._timer.start()

    @property
    def connected(self) -> bool:
        return bool(self.names)

    @property
    def blinking(self) -> bool:
        return self._timer.isActive()

    def set_inputs(self, names: list[str]) -> None:
        names = [n for n in names if n]
        if names == self.names:
            return
        self.names = names
        if names:
            self._timer.stop()
            self._phase = True
        else:
            self._timer.start()
        self.update()

    def _blink(self) -> None:
        self._phase = not self._phase
        self.update()

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if self.on_tap is not None:
            self.on_tap()
        ev.accept()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        r = min(w, h) / 2 - 3
        c = QPointF(w / 2, h / 2)
        col = QColor(ACCENT) if self.names else QColor(ACCENT if self._phase else "#3a3a3a")
        p.setPen(QPen(col, 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, r, r)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        for deg in (180, 135, 90, 45, 0):                # the five pins of the DIN socket across its upper half
            a = math.radians(deg)
            p.drawEllipse(QPointF(c.x() + math.cos(a) * r * 0.58, c.y() - math.sin(a) * r * 0.58 + r * 0.12), r * 0.15, r * 0.15)
        p.drawRect(QRectF(c.x() - r * 0.16, c.y() + r * 0.6, r * 0.32, r * 0.32))   # the key notch at the bottom
        p.end()


class WifiIcon(QWidget):
    """Far top right: the Wi-Fi signal as four rising bars (filled by strength; all grey when an adapter is there
    but nothing is joined), a plug when the machine is wired only; hidden without any adapter. A tap opens the
    Wi-Fi chooser."""

    def __init__(self, on_tap=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.on_tap = on_tap
        self.kind = "none"
        self.signal: int | None = None
        self.setFixedSize(D.px(34), D.px(32))
        self.hide()

    @property
    def bars(self) -> int:
        """How many of the four bars are lit: 0 when nothing is joined, 1..4 by strength."""
        if self.kind != "wifi" or self.signal is None:
            return 0
        return max(1, min(4, 1 + int(self.signal) // 25))

    def set_state(self, st: dict) -> None:
        kind = st.get("kind", "none")
        signal = st.get("signal") if st.get("ssid") else None
        if kind == "wifi" and st.get("ssid") and signal is None:
            signal = 50
        if (kind, signal) != (self.kind, self.signal):
            self.kind, self.signal = kind, signal
            self.setToolTip(wifi.describe(st))
            self.update()
        self.setVisible(kind != "none")

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if self.on_tap is not None:
            self.on_tap()
        ev.accept()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        off = QColor("#3a3a3a")
        if self.kind == "wired":
            p.setPen(QPen(QColor(ACCENT), 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            body = QRectF(w * 0.28, h * 0.3, w * 0.44, h * 0.4)
            p.drawRoundedRect(body, 3, 3)
            p.drawLine(QPointF(w * 0.4, h * 0.3), QPointF(w * 0.4, h * 0.14))
            p.drawLine(QPointF(w * 0.6, h * 0.3), QPointF(w * 0.6, h * 0.14))
            p.drawLine(QPointF(w * 0.5, h * 0.7), QPointF(w * 0.5, h * 0.9))
            p.end()
            return
        lit = self.bars
        p.setPen(Qt.PenStyle.NoPen)
        bw = w * 0.15
        gap = w * 0.06
        x0 = (w - 4 * bw - 3 * gap) / 2
        for i in range(4):
            bh = h * (0.25 + 0.17 * i)
            p.setBrush(QColor(ACCENT) if i < lit else off)
            p.drawRoundedRect(QRectF(x0 + i * (bw + gap), h * 0.82 - bh, bw, bh), 2, 2)
        p.end()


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
        v = bool(v)
        if v == self._checked and self.property("on") == ("true" if v else "false"):
            return                      # re-polishing 15 buttons 20x a second is not free on the NUC
        self._checked = v
        self.setProperty("on", "true" if v else "false")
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
        self.on_ready = None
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
# preset browser: grid buttons or a list with move up/down
# --------------------------------------------------------------------------- #

class KitButton(QPushButton):
    def __init__(self, kit: dict):
        super().__init__()
        self.kit = kit
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", "kit")
        # Ignored horizontally: the grid decides the width, long names never widen the page
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(0, D.px(90))
        self.loading = False
        self.angle = 0
        self.fav = False
        self.on_star = None            # set by the browser: tap the star corner to (un)favourite
        self._star_hit = False
        self.set_state("idle")

    def set_fav(self, fav: bool) -> None:
        if fav != self.fav:
            self.fav = fav
            self.update()

    def _in_star(self, pos) -> bool:
        return self.on_star is not None and pos.x() > self.width() - D.px(58) and pos.y() < D.px(50)

    def mousePressEvent(self, e) -> None:
        if self._in_star(e.position()):
            self._star_hit = True
            self.on_star(self.kit)
            return
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        if self._star_hit:
            self._star_hit = False
            return
        super().mouseReleaseEvent(e)

    def set_state(self, state: str) -> None:
        self.loading = state == "loading"
        self.setProperty("active", "true" if state == "active" else "false")
        self.setProperty("failed", "true" if state == "failed" else "false")
        self.setProperty("loading", "true" if self.loading else "false")
        self.setProperty("missing", "true" if state == "missing" else "false")
        engine = engine_label(self.kit)
        suffix = {"active": "  ●  playing", "loading": "  loading...", "failed": "  ✕ failed"}.get(state, "")
        text = f"{self.kit.get('short') or self.kit['name']}\n{engine}{suffix}"
        if state == "missing":
            text += "\n↓ not downloaded"
        self.setText(text)
        refresh_style(self)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.on_star is not None and not self.loading:
            f = QFont(self.font())
            f.setPixelSize(D.px(22))
            p.setFont(f)
            p.setPen(QPen(QColor(ACCENT_LIGHT if self.fav else "#4a4a4a")))
            p.drawText(QRectF(self.width() - D.px(50), D.px(4), D.px(42), D.px(40)), Qt.AlignmentFlag.AlignCenter,
                       "★" if self.fav else "☆")
        if self.loading:
            r = D.px(13)
            rect = QRectF(self.width() - r * 2 - D.px(12), D.px(12), r * 2, r * 2)
            pen = QPen(QColor(WARN), D.px(4))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawArc(rect, -self.angle * 16, 100 * 16)
        p.end()


class KitBrowser(QWidget):
    """Grid (paged) or list (scroll + move up/down) view of one preset library."""

    def __init__(self, on_select, on_reorder, per_page: int = 4, view: str = "grid", parent=None):
        super().__init__(parent)
        self.on_select = on_select
        self.on_reorder = on_reorder
        self.per_page = max(2, per_page)
        self.view = view if view in ("grid", "list") else "grid"
        self.kits: list[dict] = []
        self.page = 0
        self.buttons: dict[str, KitButton] = {}
        self.active_id: str | None = None
        self.loading_id: str | None = None
        self.failed_id: str | None = None
        self.is_fav = lambda kid: False       # set by the window
        self.on_star = None                   # fn(kit): toggle favourite
        self.empty_text = "No presets in this library.\nEdit ~/.config/soundjam/kits.json,\nthen Settings → Reload the presets."

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(D.px(6))
        self.banner = QLabel("")
        self.banner.setObjectName("banner")
        self.banner.setWordWrap(True)
        self.banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.banner.hide()
        root.addWidget(self.banner)

        self.stack = QStackedWidget()
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(D.px(8))
        self.stack.addWidget(self.grid_host)
        self.list = QListWidget()
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setUniformItemSizes(True)
        QScroller.grabGesture(self.list.viewport(), QScroller.ScrollerGestureType.LeftMouseButtonGesture)
        self.list.itemClicked.connect(self._list_clicked)
        self.stack.addWidget(self.list)
        root.addWidget(self.stack, 1)

        nav = QHBoxLayout()
        nav.setContentsMargins(0, 0, 0, 0)
        nav.setSpacing(D.px(8))
        self.prev_btn = mk_button("‹  Prev", slot=lambda: self.goto(self.page - 1), width=110)
        self.next_btn = mk_button("Next  ›", slot=lambda: self.goto(self.page + 1), width=110)
        self.up_btn = mk_button("▲ Move up", slot=lambda: self._move(-1), width=130)
        self.down_btn = mk_button("▼ Move down", slot=lambda: self._move(+1), width=150)
        self.page_lbl = QLabel("")
        self.page_lbl.setObjectName("stat")
        self.page_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.view_btn = mk_button("☰ List", slot=self.toggle_view, width=100)
        self.star_btn = mk_button("☆", slot=self._star_current, width=60)
        self.star_btn.setStyleSheet(f"font-size: {D.px(22)}px;")
        nav.addWidget(self.prev_btn)
        nav.addWidget(self.next_btn)
        nav.addWidget(self.up_btn)
        nav.addWidget(self.down_btn)
        nav.addWidget(self.page_lbl, 1)
        nav.addWidget(self.star_btn)
        nav.addWidget(self.view_btn)
        self.nav_host = QWidget()
        self.nav_host.setLayout(nav)
        root.addWidget(self.nav_host)

        self.spin = QTimer(self)
        self.spin.setInterval(40)
        self.spin.timeout.connect(self._spin)

    # ---- data --------------------------------------------------------------
    def set_kits(self, kits: list[dict]) -> None:
        self.kits = list(kits)
        self.page = 0
        self._rebuild()

    def set_view(self, view: str) -> None:
        self.view = view
        self._rebuild()

    def toggle_view(self) -> None:
        self.set_view("list" if self.view == "grid" else "grid")
        self.on_reorder(None)          # lets the window persist the view mode

    def goto(self, page: int) -> None:
        pages = max(1, (len(self.kits) + self.per_page - 1) // self.per_page)
        self.page = max(0, min(pages - 1, page))
        self._rebuild()

    def _rebuild(self) -> None:
        self.stack.setCurrentIndex(0 if self.view == "grid" else 1)
        pages = max(1, (len(self.kits) + self.per_page - 1) // self.per_page)
        is_grid = self.view == "grid"
        self.prev_btn.setVisible(is_grid and pages > 1)
        self.next_btn.setVisible(is_grid and pages > 1)
        self.up_btn.setVisible(not is_grid)
        self.down_btn.setVisible(not is_grid)
        self.view_btn.setText("☰ List" if is_grid else "▦ Grid")
        if is_grid:
            self._rebuild_grid()
            self.page_lbl.setText(f"Page {self.page + 1} / {pages}" if pages > 1 else f"{len(self.kits)} presets")
        else:
            self._rebuild_list()
            self.page_lbl.setText("tap, then move")
        self._apply_states()

    def _rebuild_grid(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.buttons.clear()
        start = self.page * self.per_page
        chunk = self.kits[start:start + self.per_page]
        cols = 2 if self.per_page <= 4 else 3
        if not chunk:
            lbl = QLabel(self.empty_text)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setObjectName("status")
            self.grid.addWidget(lbl, 0, 0)
        for i, kit in enumerate(chunk):
            b = KitButton(kit)
            b.on_star = self.on_star
            b.set_fav(self.is_fav(kit["id"]))
            b.clicked.connect(lambda _=False, k=kit: self.on_select(k))
            self.grid.addWidget(b, i // cols, i % cols)
            self.buttons[kit["id"]] = b
        rows = max(1, (len(chunk) + cols - 1) // cols)
        for r in range(rows):
            self.grid.setRowStretch(r, 1)
        for c in range(cols):
            self.grid.setColumnStretch(c, 1)
        self.prev_btn.setEnabled(self.page > 0)
        pages = max(1, (len(self.kits) + self.per_page - 1) // self.per_page)
        self.next_btn.setEnabled(self.page < pages - 1)

    def _rebuild_list(self) -> None:
        current = self.list.currentItem().data(Qt.ItemDataRole.UserRole) if self.list.currentItem() else None
        self.list.clear()
        for kit in self.kits:
            it = QListWidgetItem(self._item_text(kit))
            it.setData(Qt.ItemDataRole.UserRole, kit["id"])
            it.setSizeHint(QSize(0, D.px(54)))
            self.list.addItem(it)
            if kit["id"] == current:
                self.list.setCurrentItem(it)

    def _item_text(self, kit: dict) -> str:
        engine = engine_label(kit)
        state = self._state_of(kit["id"], kit)
        suffix = {"active": "   ●  playing", "loading": "   loading...", "failed": "   ✕ failed",
                  "missing": "   ↓ not downloaded"}.get(state, "")
        star = "★ " if self.is_fav(kit["id"]) else ""
        return f"{star}{kit.get('short') or kit['name']}    ·  {engine}{suffix}"

    def current_kit(self) -> dict | None:
        """The kit the ★ button acts on: the selected list row, else the playing one."""
        if self.view == "list" and self.list.currentItem() is not None:
            kid = self.list.currentItem().data(Qt.ItemDataRole.UserRole)
            return next((k for k in self.kits if k["id"] == kid), None)
        return next((k for k in self.kits if k["id"] == self.active_id), None)

    def _star_current(self) -> None:
        kit = self.current_kit()
        if kit is not None and self.on_star is not None:
            self.on_star(kit)

    def refresh_stars(self) -> None:
        for kid, b in self.buttons.items():
            b.set_fav(self.is_fav(kid))
        self._apply_states()

    def _list_clicked(self, item: QListWidgetItem) -> None:
        kid = item.data(Qt.ItemDataRole.UserRole)
        kit = next((k for k in self.kits if k["id"] == kid), None)
        if kit is not None:
            self.on_select(kit)

    def _move(self, delta: int) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        kid = item.data(Qt.ItemDataRole.UserRole)
        idx = next((i for i, k in enumerate(self.kits) if k["id"] == kid), None)
        if idx is None:
            return
        new = idx + delta
        if not 0 <= new < len(self.kits):
            return
        self.kits[idx], self.kits[new] = self.kits[new], self.kits[idx]
        self._rebuild()
        self.list.setCurrentRow(new)
        self.list.scrollToItem(self.list.item(new))
        self.on_reorder([k["id"] for k in self.kits])

    # ---- states ------------------------------------------------------------
    def _state_of(self, kid: str, kit: dict | None = None) -> str:
        if kid == self.loading_id:
            return "loading"
        if kid == self.active_id:
            return "active"
        if kid == self.failed_id:
            return "failed"
        kit = kit or next((k for k in self.kits if k["id"] == kid), None)
        if kit is not None and not kit.get("available", True):
            return "missing"
        return "idle"

    def set_states(self, active: str | None, loading: str | None, failed: str | None) -> None:
        self.active_id, self.loading_id, self.failed_id = active, loading, failed
        self._apply_states()

    def _apply_states(self) -> None:
        for kid, b in self.buttons.items():
            b.set_state(self._state_of(kid, b.kit))
        cur = self.current_kit()
        self.star_btn.setEnabled(cur is not None)
        self.star_btn.setText("★" if (cur is not None and self.is_fav(cur["id"])) else "☆")
        if self.view == "list":
            for i in range(self.list.count()):
                it = self.list.item(i)
                kid = it.data(Qt.ItemDataRole.UserRole)
                kit = next((k for k in self.kits if k["id"] == kid), None)
                if kit is None:
                    continue
                it.setText(self._item_text(kit))
                st = self._state_of(kid, kit)
                it.setForeground(QColor({"active": ACCENT_LIGHT, "loading": WARN, "failed": DANGER,
                                         "missing": "#6f6f6f"}.get(st, TEXT)))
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

def run_dialog(dialog: QDialog) -> int:
    """exec() a dialog nobody reads afterwards, then let Qt delete it: a dialog parented to the window otherwise
    stays alive, hidden, after every opening (widgets, timers and connections piling up over an evening)."""
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()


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
        self.setFixedWidth(max(D.px(520), D.px(48) + len(buttons) * D.px(130) + (len(buttons) - 1) * D.px(10)))

    def _pick(self, key: str) -> None:
        self.result_key = key
        self.accept()

    @staticmethod
    def ask(parent, title, message, buttons) -> str | None:
        d = ConfirmDialog(title, message, buttons, parent)
        d.exec()
        return d.result_key


class Job(QObject):
    """A long maintenance command (kit download, USB import, update) running in the background: it keeps its log,
    its progress (lines `PROGRESS <percent|-1> <text>` printed by the script) and its exit code, and outlives the
    dialog that shows it. On the device the command runs in its own session at low CPU and disk priority, so
    playing goes on undisturbed and Stop ends the whole process tree."""

    changed = Signal()
    done = Signal(int)

    def __init__(self, kind: str, title: str, argv: list[str], messages: dict[int, str], stoppable: bool = True,
                 parent: QObject | None = None):
        super().__init__(parent)
        self.kind, self.title, self.messages, self.stoppable = kind, title, messages, stoppable
        self.log: deque[str] = deque(maxlen=600)
        self._partial = ""
        self.percent = -1
        self.progress = "starting…"
        self.exit_code: int | None = None
        self.started = time.monotonic()
        self.finished_at: float | None = None
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        if sys.platform.startswith("linux") and not config.DEMO:
            argv = ["setsid", "-w", "nice", "-n", "19", "ionice", "-c", "3"] + list(argv)
        self.proc.setProgram(argv[0])
        self.proc.setArguments(argv[1:])
        self.proc.start()

    @property
    def running(self) -> bool:
        return self.exit_code is None

    def _read(self) -> None:
        text = bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        if not text:
            return
        self._partial += text
        lines = self._partial.split("\n")
        self._partial = lines.pop()
        for raw in lines:
            raw = raw.rstrip("\r")                     # CRLF endings; then keep what a progress meter last drew
            line = raw.split("\r")[-1].rstrip()
            if line.startswith("PROGRESS "):
                parts = line.split(" ", 2)
                try:
                    self.percent = max(-1, min(100, int(parts[1])))
                except (ValueError, IndexError):
                    self.percent = -1
                self.progress = parts[2] if len(parts) > 2 else ""
            elif line:
                self.log.append(line)
        self.changed.emit()

    def _error(self, _err) -> None:
        if self.exit_code is None and self.proc.state() == QProcess.ProcessState.NotRunning:
            self.log.append(f"could not run {self.proc.program()}: {self.proc.errorString()}")
            self._finished(-1, QProcess.ExitStatus.CrashExit)

    def _finished(self, code: int, status) -> None:
        if self.exit_code is not None:
            return
        self._read()
        if self._partial.strip():
            self.log.append(self._partial.rstrip("\r").split("\r")[-1].rstrip())
            self._partial = ""
        if status == QProcess.ExitStatus.CrashExit and code == 0:
            code = -1
        self.exit_code = code
        self.finished_at = time.monotonic()
        self.percent = 100 if code == 0 else -1
        self.progress = self.message()
        self.changed.emit()
        self.done.emit(code)

    def message(self) -> str:
        code = self.exit_code
        if code is None:
            return self.progress
        return self.messages.get(code) or self.messages.get(-1) or f"Finished (code {code})"

    def status(self) -> str:
        """One short line for a Settings row: '36% · about 19 min left' while running, the outcome after."""
        if self.running:
            parts = [x.strip() for x in (self.progress or "").split("·") if x.strip()]
            tail = (parts[-1] if parts else "").replace("about ", "")
            if self.percent >= 0:
                return f"{self.percent}%" + (f" · {tail}" if tail and "left" in tail else "")
            return tail or parts[0] if parts else "working…"
        return ("done · " if self.exit_code == 0 else "") + self.message()

    def stop(self) -> None:
        """Stop: SIGTERM to the whole session (bash, curl, 7z, rsync…), SIGKILL six seconds later if needed."""
        if not self.running or not self.stoppable:
            return
        self.log.append("-- stopped from the screen")
        self.messages.setdefault(130, "Stopped.")
        self.messages.setdefault(143, "Stopped.")
        self._signal(signal.SIGTERM if hasattr(signal, "SIGTERM") else None)
        QTimer.singleShot(6000, lambda: self._signal(getattr(signal, "SIGKILL", None), hard=True) if self.running else None)

    def _signal(self, sig, hard: bool = False) -> None:
        pid = int(self.proc.processId() or 0)
        if pid and sig is not None and hasattr(os, "killpg"):
            try:
                os.killpg(pid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if hard:
            self.proc.kill()
        else:
            self.proc.terminate()


class JobDialog(QDialog):
    """Watches a Job: its log, a progress bar with speed and time left, Stop, and Close, which leaves the job
    running in the background (the Settings row keeps showing its progress; a toast says when it is done)."""

    def __init__(self, parent, job: Job):
        super().__init__(parent)
        self.job = job
        self._shown = 0
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(D.px(16), D.px(12), D.px(16), D.px(12))
        lay.setSpacing(D.px(8))
        t = QLabel(job.title)
        t.setObjectName("heading")
        t.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(t)
        self.out = QPlainTextEdit()
        self.out.setObjectName("cmdlog")
        self.out.setReadOnly(True)
        self.out.setMaximumBlockCount(600)
        self.out.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.out.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.out.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.out.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.out.verticalScrollBar().setStyleSheet(f"QScrollBar:vertical {{ width: {D.px(18)}px; }}")
        QScroller.grabGesture(self.out.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        QScroller.grabGesture(self.out.viewport(), QScroller.ScrollerGestureType.LeftMouseButtonGesture)
        lay.addWidget(self.out, 1)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(D.px(14))
        lay.addWidget(self.bar)
        self.status = QLabel("")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.setSpacing(D.px(8))
        self.stop_btn = mk_button("Stop", "danger", self._stop)
        row.addWidget(self.stop_btn)
        self.hint = QLabel("Close keeps it running in the background")
        self.hint.setObjectName("stat")
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.hint, 1)
        self.close_btn = mk_button("Close", "big", self.accept, width=160)
        row.addWidget(self.close_btn)
        lay.addLayout(row)
        self.setFixedSize(D.px(740), D.px(430))
        job.changed.connect(self._sync)
        job.done.connect(lambda _c: self._sync())
        self._sync()

    def _stop(self) -> None:
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("Stopping…")
        self.job.stop()

    def _sync(self) -> None:
        job = self.job
        log = list(job.log)
        if len(log) < self._shown:                     # the deque dropped old lines: redraw
            self._shown = 0
            self.out.clear()
        for line in log[self._shown:]:
            self.out.appendPlainText(line)
        self._shown = len(log)
        if job.percent < 0 and job.running:
            self.bar.setRange(0, 0)                     # busy stripe: no total known
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(max(0, job.percent))
        self.status.setText(job.progress if job.running else job.message())
        self.stop_btn.setVisible(job.stoppable and job.running)
        self.hint.setVisible(job.running)
        self.close_btn.setText("Close" if job.running else "Done")

    def done(self, r: int) -> None:
        try:
            self.job.changed.disconnect(self._sync)
        except (RuntimeError, TypeError):
            pass
        super().done(r)


# --------------------------------------------------------------------------- #
# FX page: echo slot + reverb slot
# --------------------------------------------------------------------------- #

class FXSlider(QWidget):
    """label | slider | value, with a scale so sliders can carry floats."""

    def __init__(self, label: str, lo: float, hi: float, step: float, fmt, on_change):
        super().__init__()
        self.lo, self.hi, self.step, self.fmt, self.on_change = lo, hi, step, fmt, on_change
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(D.px(8))
        self.lbl = QLabel(label)
        self.lbl.setObjectName("stat")
        self.lbl.setFixedWidth(D.px(84))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.setRange(0, int(round((hi - lo) / step)))
        self.slider.valueChanged.connect(self._changed)
        self.val = QLabel("")
        self.val.setObjectName("value")
        self.val.setFixedWidth(D.px(64))
        self.val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.lbl)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.val)

    def value(self) -> float:
        return self.lo + self.slider.value() * self.step

    def set_value(self, v: float) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(int(round((float(v) - self.lo) / self.step)))
        self.slider.blockSignals(False)
        self.val.setText(self.fmt(self.value()))

    def _changed(self, _v: int) -> None:
        self.val.setText(self.fmt(self.value()))
        self.on_change()


class MuteButton(QPushButton):
    """A small speaker: lit = the effect is heard, crossed = muted (bypassed, settings kept)."""

    def __init__(self, slot=None):
        super().__init__("")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", "flat")
        self.setFixedSize(D.px(46), D.px(30))
        self.muted = False
        if slot:
            self.clicked.connect(slot)

    def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)
        self.setToolTip("muted: tap to hear it" if self.muted else "tap to mute this effect")
        self.update()

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        cx, cy = w / 2 - D.px(4), h / 2
        s = D.px(5)
        colour = QColor(DIM) if self.muted else QColor(ACCENT_LIGHT)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(colour)
        body = QPolygonF([QPointF(cx - s * 1.6, cy - s * 0.6), QPointF(cx - s * 0.6, cy - s * 0.6), QPointF(cx + s * 0.6, cy - s * 1.6),
                          QPointF(cx + s * 0.6, cy + s * 1.6), QPointF(cx - s * 0.6, cy + s * 0.6), QPointF(cx - s * 1.6, cy + s * 0.6)])
        p.drawPolygon(body)
        pen = QPen(colour, max(1.5, D.px(1.6)))
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if self.muted:
            p.drawLine(QPointF(cx + s * 1.2, cy - s * 0.9), QPointF(cx + s * 2.6, cy + s * 0.9))
            p.drawLine(QPointF(cx + s * 2.6, cy - s * 0.9), QPointF(cx + s * 1.2, cy + s * 0.9))
        else:
            for r in (s * 1.3, s * 2.1):
                p.drawArc(QRectF(cx + s * 0.6 - r, cy - r, 2 * r, 2 * r), -40 * 16, 80 * 16)
        p.end()


class FXPage(QWidget):
    """Master effects in the order they run: EQ -> Compressor -> Echo -> Reverb. Every slot has a type, a mute
    (a bypass: the dry signal passes) and two or three knobs that work live on the running rack; a type change
    reloads the chain (gapless)."""

    SLOT_KEYS = ("eq", "comp", "echo", "reverb")
    TITLES = {"eq": "EQ", "comp": "COMP", "echo": "ECHO", "reverb": "REVERB"}

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self._loading = False
        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(6), D.px(10), D.px(6))
        root.setSpacing(D.px(6))
        head = QHBoxLayout()
        title = QLabel("Master FX  ·  EQ → Comp → Echo → Reverb")
        title.setObjectName("heading")
        head.addWidget(title)
        head.addStretch(1)
        self.note = QLabel("")
        self.note.setObjectName("stat")
        self.note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.note.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.note, 1)
        root.addLayout(head)

        self.types: dict[str, QComboBox] = {}
        self.mutes: dict[str, MuteButton] = {}
        self.knobs: dict[str, dict[str, FXSlider]] = {}
        pct = lambda v: f"{int(v)} %"                                              # noqa: E731
        db = lambda v: f"{int(v):+d} dB"                                           # noqa: E731
        grid = QGridLayout()
        grid.setSpacing(D.px(8))
        grid.addWidget(self._slot("eq", fxchain.EQ_TYPES, [
            ("eq_low", "Low", -12, 12, 1, db), ("eq_mid", "Mid", -12, 12, 1, db), ("eq_high", "High", -12, 12, 1, db)]), 0, 0)
        grid.addWidget(self._slot("comp", fxchain.COMP_TYPES, [
            ("comp_threshold", "Threshold", -40, 0, 1, lambda v: f"{int(v)} dB"), ("comp_makeup", "Make-up", 0, 12, 1, lambda v: f"+{int(v)} dB")]), 0, 1)
        grid.addWidget(self._slot("echo", fxchain.ECHO_TYPES, [
            ("echo_time_ms", "Time", 40, 1500, 10, lambda v: f"{int(v)} ms"),
            ("echo_feedback", "Feedback", 0, 120, 1, lambda v: ("forever" if int(v) == 100 else f"wash {int(v)} %" if v > 100 else f"{int(v)} %")),
            ("echo_mix", "Mix", 0, 100, 1, pct)]), 1, 0)
        grid.addWidget(self._slot("reverb", fxchain.REVERB_TYPES, [
            ("reverb_decay", "Decay", 0.2, 10.0, 0.1, lambda v: f"{v:.1f} s"), ("reverb_size", "Size", 0, 100, 1, pct),
            ("reverb_mix", "Mix", 0, 100, 1, pct)]), 1, 1)
        root.addLayout(grid, 1)
        # the names the rest of the app (and the tests) know
        self.echo_type, self.rev_type = self.types["echo"], self.types["reverb"]
        self.echo_mute, self.rev_mute = self.mutes["echo"], self.mutes["reverb"]
        self.echo_time, self.echo_fb, self.echo_mix = (self.knobs["echo"][k] for k in ("echo_time_ms", "echo_feedback", "echo_mix"))
        self.rev_decay, self.rev_size, self.rev_mix = (self.knobs["reverb"][k] for k in ("reverb_decay", "reverb_size", "reverb_mix"))

        foot = QHBoxLayout()
        foot.setSpacing(D.px(8))
        foot.addWidget(mk_button("‹ Back", None, lambda: win.show_page("kits"), width=100))
        foot.addWidget(mk_button("All off", None, self._all_off, width=100))
        self.hint = QLabel("Knobs work live · a type reloads the chain · the speaker mutes one effect")
        self.hint.setObjectName("stat")
        self.hint.setWordWrap(True)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        foot.addWidget(self.hint, 1)
        root.addLayout(foot)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(800)
        self._debounce.timeout.connect(self.apply)
        self._live_timer = QTimer(self)                 # knob moves go to the running rack at once (throttled)
        self._live_timer.setSingleShot(True)
        self._live_timer.setInterval(40)
        self._live_timer.timeout.connect(self._live)
        self._running: list[tuple[str, str, dict, bool]] | None = None    # the chain the rack was started with
        self._mutes = {k: False for k in self.SLOT_KEYS}

    def _slot(self, key: str, types: list[tuple[str, str]], specs: list) -> QFrame:
        """One effect: title, mute and type on the first line, its knobs below."""
        panel = QFrame()
        panel.setObjectName("panel")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(D.px(10), D.px(6), D.px(10), D.px(6))
        lay.setSpacing(D.px(4))
        head = QHBoxLayout()
        head.setSpacing(D.px(6))
        h = QLabel(self.TITLES[key])
        h.setObjectName("heading")
        h.setFixedWidth(D.px(72))
        head.addWidget(h)
        mute = MuteButton(lambda _=False, k=key: self._toggle_mute(k))
        head.addWidget(mute)
        combo = QComboBox()
        combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for k, label in types:
            combo.addItem(label, k)
        combo.currentIndexChanged.connect(lambda _i, k=key: self._type_changed(k))
        head.addWidget(combo, 1)
        lay.addLayout(head)
        knobs: dict[str, FXSlider] = {}
        for skey, label, lo, hi, step, fmt in specs:
            sl = FXSlider(label, lo, hi, step, fmt, self._changed)
            knobs[skey] = sl
            lay.addWidget(sl)
        lay.addStretch(1)
        self.types[key], self.mutes[key], self.knobs[key] = combo, mute, knobs
        return panel

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.load()

    def load(self) -> None:
        m = fxchain.master_settings(self.win.settings)
        self._loading = True
        for key in self.SLOT_KEYS:
            self.types[key].setCurrentIndex(max(0, self.types[key].findData(m.get(key, "off"))))
            for skey, sl in self.knobs[key].items():
                sl.set_value(m.get(skey, fxchain.DEFAULT_MASTER.get(skey, 0)))
            self._mutes[key] = bool(m.get(key + "_mute"))
            self.mutes[key].set_muted(self._mutes[key])
        if self._running is None:
            self._running = fxchain.stages(m)[0] if fxchain.master_is_on(self.win.settings) else []
        # Carla's parameter numbering per plugin comes from lv2info: fetched once for every type of every slot,
        # off the UI thread, so whichever type is chosen later its knobs work live (a missing table meant a
        # chain reload - a gap - on every knob move of that effect)
        self._warm_tables(m)
        self._loading = False
        self._refresh_note()

    def _refresh_note(self) -> None:
        kit = self.win.engine.current_kit
        if kit and kit.get("fx"):
            self.note.setText(f"'{kit['name']}' uses its own chain - master FX applies to the others")
        else:
            self.note.setText("now: " + fxchain.describe_master(self.win.settings))

    def _warm_tables(self, m: dict | None = None) -> None:
        m = m or self.current()
        threading.Thread(target=lambda: fxchain.warm_param_indices(fxchain.all_chain_uris(m)), name="lv2info", daemon=True).start()

    def _type_changed(self, key: str) -> None:
        if self._loading:
            return
        if key == "eq":                                  # an EQ type is a starting point for the three knobs
            preset = fxchain.EQ_PRESETS.get(self.types["eq"].currentData())
            if preset:
                self._loading = True
                for skey, v in zip(("eq_low", "eq_mid", "eq_high"), preset):
                    self.knobs["eq"][skey].set_value(v)
                self._loading = False
        self._changed()

    def _changed(self) -> None:
        if self._loading:
            return
        self._live_timer.start()
        self._debounce.start()

    def _toggle_mute(self, key: str) -> None:
        key = {"ECHO": "echo", "REVERB": "reverb", "EQ": "eq", "COMP": "comp"}.get(key, key)
        self._mutes[key] = not self._mutes[key]
        self.mutes[key].set_muted(self._mutes[key])
        self._changed()

    def _all_off(self) -> None:
        self._loading = True
        for key in self.SLOT_KEYS:
            self.types[key].setCurrentIndex(0)
        self._loading = False
        self._debounce.stop()
        self.apply()

    def current(self) -> dict:
        out: dict = {}
        for key in self.SLOT_KEYS:
            out[key] = self.types[key].currentData()
            out[key + "_mute"] = bool(self._mutes[key])
            for skey, sl in self.knobs[key].items():
                v = sl.value()
                out[skey] = round(v, 1) if skey == "reverb_decay" else int(v)
        return out

    def _live(self) -> bool:
        """Send what changed to the running rack: parameter values and mute (bypass). Only when the chain's
        shape is unchanged (same plugins in the same order); a new type needs a reload."""
        m = self.current()
        chain, _notes = fxchain.stages(m)
        running = self._running or []
        if not chain or [c[0] for c in chain] != [c[0] for c in running]:
            return False
        if not self.win.engine.fx_osc_target():
            return False
        ok = True
        for i, ((uri, _n, params, active), (_u, _rn, old_params, old_active)) in enumerate(zip(chain, running)):
            indices = fxchain.param_indices_cached(uri)
            if indices is None:
                self._warm_tables()                    # lv2info not done yet: the reload path handles this move
                return False
            changed = {indices[sym]: float(v) for sym, v in params.items()
                       if sym in indices and old_params.get(sym) != v}
            if changed or active != old_active:
                ok = self.win.engine.fx_live(i, changed, active if active != old_active else None) and ok
        if ok:
            self._running = chain
        return ok

    def apply(self) -> None:
        """Save the settings and the chain file. The rack is reloaded only when the chain's shape changed or
        it could not be reached live (then the reload is gapless anyway)."""
        m = self.current()
        self.win.settings["master"] = m
        self.win.settings["master_fx"] = "off"          # the generated chain supersedes named chains
        config.save_settings(self.win.settings)
        chain, _notes = fxchain.stages(m) if fxchain.master_is_on(self.win.settings) else ([], [])
        same_shape = [c[0] for c in chain] == [c[0] for c in (self._running or [])]
        live_ok = bool(chain) and same_shape and self._live()
        self.win.apply_master_fx(restart=not live_ok)
        self._running = chain
        self._refresh_note()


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
        self.minus = RepeatButton("−", self._nudge, -1, big_steps=False)
        self.plus = RepeatButton("+", self._nudge, +1, big_steps=False)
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
            self.win.router.set_map(kit["midi_map"], kit.get("type", "drums"))
            self.win.toast(f"Saved: {self.map_in} → {self.map_out}")
        else:
            self.win.toast("Could not write kits.json")

    def _reset(self) -> None:
        kit = self.win.engine.current_kit
        if kit is None or self.map_in is None:
            return
        if config.update_kit_midi_notes(kit["id"], self.map_in, None):
            kit.get("midi_map", {}).get("notes", {}).pop(str(self.map_in), None)
            self.win.router.set_map(kit.get("midi_map"), kit.get("type", "drums"))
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

class ListDialog(QDialog):
    """Pick one of a few options: a vertical list of big buttons, the current one lit."""

    def __init__(self, title: str, options: list[tuple[str, str]], current: str | None, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.result_key: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(D.px(20), D.px(16), D.px(20), D.px(16))
        lay.setSpacing(D.px(8))
        t = QLabel(title)
        t.setObjectName("heading")
        lay.addWidget(t)
        for label, key in options:
            b = ToggleButton(label, key == current, small=True)
            b.setMinimumHeight(D.px(50))
            b.clicked.connect(lambda _=False, k=key: self._pick(k))
            lay.addWidget(b)
        lay.addSpacing(D.px(4))
        lay.addWidget(mk_button("Cancel", None, self.reject))
        self.setFixedWidth(D.px(460))

    def _pick(self, key: str) -> None:
        self.result_key = key
        self.accept()

    @staticmethod
    def pick(parent, title: str, options: list[tuple[str, str]], current: str | None = None) -> str | None:
        d = ListDialog(title, options, current, parent)
        d.exec()
        return d.result_key


class SettingRow(QPushButton):
    """One settings line: what it is on the left, its current value on the right, tap to change it.
    Toggle rows show ON / OFF. Full width, so no label is ever cut off."""

    def __init__(self, label: str, slot=None, value: str = "", toggle: bool = False):
        super().__init__("")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("kind", "row")
        self.setFixedHeight(D.px(44))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(D.px(12), 0, D.px(12), 0)
        lay.setSpacing(D.px(8))
        self.lbl = QLabel(label)
        self.lbl.setObjectName("rowlabel")
        self.lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(self.lbl, 1)
        self.val = QLabel("")
        self.val.setObjectName("rowvalue")
        self.val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.val.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(self.val)
        self._label = label
        self._value = value
        self.is_toggle = toggle
        self.set_value(value)
        if slot is not None:
            self.clicked.connect(slot)

    def set_value(self, text: str) -> None:
        self._value = text
        self._fit()

    def _fit(self) -> None:
        """The label keeps its natural width (up to 70 % of the row), the value gets the rest; both elide rather
        than run under each other or off the row."""
        avail = max(D.px(80), self.width() - D.px(24) - D.px(8))
        fl, fv = self.lbl.fontMetrics(), self.val.fontMetrics()
        vnat = fv.horizontalAdvance(self._value) + 2 if self._value else 0
        reserve = min(vnat, int(avail * 0.55))          # a short value leaves the whole row to the label
        lw = min(fl.horizontalAdvance(self._label) + 2, avail - reserve)
        self.lbl.setFixedWidth(lw)
        self.lbl.setText(fl.elidedText(self._label, Qt.TextElideMode.ElideRight, lw))
        vw = max(D.px(30), avail - lw)
        self.val.setFixedWidth(vw)
        self.val.setText(fv.elidedText(self._value, Qt.TextElideMode.ElideRight, vw))

    def set_on(self, on: bool) -> None:
        self.set_value("ON" if on else "OFF")
        if self.property("on") != ("true" if on else "false"):
            self.setProperty("on", "true" if on else "false")
            refresh_style(self)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._fit()


def _scroll_column() -> tuple[QScrollArea, QVBoxLayout]:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
    area.viewport().setAutoFillBackground(False)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    QScroller.grabGesture(area.viewport(), QScroller.ScrollerGestureType.TouchGesture)
    QScroller.grabGesture(area.viewport(), QScroller.ScrollerGestureType.LeftMouseButtonGesture)
    inner = QWidget()
    inner.setAutoFillBackground(False)
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(0, 0, D.px(4), 0)
    lay.setSpacing(D.px(4))
    lay.addStretch(1)
    area.setWidget(inner)
    return area, lay


class WifiDialog(QDialog):
    """Pick a Wi-Fi network: the ones in range (strongest first, the joined one lit), Rescan, Forget, Cancel.
    A protected network asks for its password on the screen; the join runs as a Job and says how it went."""

    found = Signal(object, str)

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setFixedSize(D.px(600), D.px(440))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(D.px(16), D.px(12), D.px(16), D.px(12))
        lay.setSpacing(D.px(8))
        head = QHBoxLayout()
        t = QLabel("Wi-Fi")
        t.setObjectName("heading")
        head.addWidget(t)
        self.status = QLabel("")
        self.status.setObjectName("stat")
        self.status.setProperty("fit", "elide")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.status, 1)
        lay.addLayout(head)
        self.area, self.list = _scroll_column()
        lay.addWidget(self.area, 1)
        row = QHBoxLayout()
        row.setSpacing(D.px(8))
        self.rescan_btn = mk_button("Rescan", "flat", self.rescan, width=120)
        row.addWidget(self.rescan_btn)
        self.forget_btn = mk_button("Forget this network", "flat", self._forget, width=200)
        row.addWidget(self.forget_btn)
        row.addStretch(1)
        row.addWidget(mk_button("Cancel", None, self.reject, width=130))
        lay.addLayout(row)
        self.networks: list[dict] = []
        self.found.connect(self._show)
        self._set_status("looking for networks…")
        QTimer.singleShot(30, self.rescan)

    def _set_status(self, text: str) -> None:
        fm = self.status.fontMetrics()
        self.status.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(self.status.width(), D.px(200))))

    def _clear(self) -> None:
        while self.list.count() > 1:
            item = self.list.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()

    def rescan(self) -> None:
        self.rescan_btn.setEnabled(False)
        self._set_status("looking for networks…")

        def work() -> None:
            try:
                nets, why = wifi.scan()
            except Exception as exc:  # noqa: BLE001
                nets, why = [], str(exc)
            self.found.emit(nets, why)
        threading.Thread(target=work, name="wifi-scan", daemon=True).start()

    def _show(self, nets, why: str) -> None:
        self.rescan_btn.setEnabled(True)
        self.networks = list(nets or [])
        self._clear()
        current = (self.win.wifi_status or {}).get("ssid", "")
        for n in self.networks:
            value = f"{n['signal']} %" + ("  ·  password" if n["secured"] else "  ·  open")
            row = SettingRow(n["name"], lambda _=False, net=n: self._pick(net), value=value)
            if n["name"] == current:
                row.setProperty("on", "true")
                refresh_style(row)
            self.list.insertWidget(self.list.count() - 1, row)
        self.forget_btn.setVisible(bool(current))
        if why:
            self._set_status(why)
        elif not self.networks:
            self._set_status("no network found · Rescan")
        else:
            self._set_status((f"joined: {current} · " if current else "") + f"{len(self.networks)} in range · tap one to join")

    def _pick(self, net: dict) -> None:
        password = ""
        if net.get("secured"):
            import tracks_ui
            d = tracks_ui.TextDialog(self.win, f"Password for {net['name']}", "", limit=63)
            if d.exec() != QDialog.DialogCode.Accepted:
                return
            password = d.text
        self.accept()
        self.win.join_wifi(net["name"], password)

    def _forget(self) -> None:
        ok, msg = wifi.forget((self.win.wifi_status or {}).get("ssid", ""))
        self.win.toast(msg, 4000)
        self.win.read_wifi()
        QTimer.singleShot(400, self.rescan)


class SettingsPage(QWidget):
    """Two columns of settings rows (sound and instrument on the left, the system on the right). Each row shows
    its value; a tap opens the choice or flips the switch. Diagnostics live on the System check page."""

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        s = win.settings
        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(6))
        cols = QHBoxLayout()
        cols.setSpacing(D.px(8))

        def column(title: str):
            panel = QFrame()
            panel.setObjectName("panel")
            pl = QVBoxLayout(panel)
            pl.setContentsMargins(D.px(8), D.px(6), D.px(4), D.px(6))
            pl.setSpacing(D.px(4))
            h = QLabel(title)
            h.setObjectName("heading")
            pl.addWidget(h)
            area, lay = _scroll_column()
            pl.addWidget(area, 1)
            cols.addWidget(panel, 1)
            return lay

        def add(lay, row: SettingRow) -> SettingRow:
            lay.insertWidget(lay.count() - 1, row)
            return row

        left = column("Sound and instrument")
        self.r_output = add(left, SettingRow("Audio output", self._pick_sink))
        self.r_replug = add(left, SettingRow("Replug the audio interface", lambda: win.toast(win.engine.replug_input(), 5000), value="USB, by software"))
        self.r_midi = add(left, SettingRow("MIDI input", self._pick_midi))
        self.r_kbdrums = add(left, SettingRow("Keyboard plays drums", self._pick_keyboard_drums))
        self.r_lat_drums = add(left, SettingRow("Drums block size", lambda: self._pick_type_latency("drums")))
        self.r_lat_keys = add(left, SettingRow("Keys block size", lambda: self._pick_type_latency("keys")))
        self.r_lat_guitar = add(left, SettingRow("Guitar block size", lambda: self._pick_type_latency("guitar")))
        self.r_fx = add(left, SettingRow("Master effects", lambda: win.show_page("fx")))
        self.r_autoload = add(left, SettingRow("Load the last preset at start", lambda: self._flip("autoload_last_kit", self.r_autoload), toggle=True))
        self.r_vis = add(left, SettingRow("Kit and keyboard picture", lambda: (self._flip("show_visualizer", self.r_vis), win.apply_visualizer()), toggle=True))
        self.r_cursor = add(left, SettingRow("Hide the mouse pointer", lambda: (self._flip("hide_cursor", self.r_cursor), win.apply_cursor()), toggle=True))
        self.r_plugin_auto = add(left, SettingRow("Presets open their plugin window", self._toggle_plugin_auto, toggle=True))
        self.r_plugin_win = add(left, SettingRow("Open the plugin window now", lambda: win.open_plugin_window(), value="− / + / Back stay on screen"))
        self.r_plugin_state = add(left, SettingRow("Plugin settings", self._plugin_state, value="save or reset"))
        self.r_restart = add(left, SettingRow("Restart audio", win.restart_audio, value="PipeWire and the preset"))

        right = column("System")
        self.r_update = add(right, SettingRow("Software update", win.update_or_check))
        self.r_health = add(right, SettingRow("System check", lambda: win.show_page("health"), value="what is wrong · to do"))
        self.r_share = add(right, SettingRow("Share reports", self._share_menu, value="crash reports to the developer"))
        self.r_library = add(right, SettingRow("Library", self._library, value=""))
        self.r_wifi = add(right, SettingRow("Wi-Fi", win.wifi_setup))
        self.r_usb = add(right, SettingRow("Import from a USB stick", win.import_usb))
        self.r_kits = add(right, SettingRow("Download kits and plugins", lambda: win.download_kits()))
        self.r_touch = add(right, SettingRow("Touch screen", self._touch))
        self.r_monitor = add(right, SettingRow("MIDI monitor", lambda: win.show_page("monitor"), value="what the pads send"))
        self.r_reload = add(right, SettingRow("Reload the presets", win.reload_kits, value="kits.json and the Library"))
        self.r_stats = add(right, SettingRow("Memory and CPU", None))
        self.r_stats.setEnabled(False)
        self.r_about = add(right, SettingRow("SoundJam", None))
        self.r_about.setEnabled(False)
        root.addLayout(cols, 1)
        self._version = updates.version_string()
        self.show_update_state(win.updates.last)
        self.refresh()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.refresh()
        if self.win.updates.stale(300):
            self.win.updates.check_now()

    # ---- values ------------------------------------------------------------
    def _sink_entries(self) -> list[tuple[str, str]]:
        """The NUC's jack first; the screen-speaker modes only when PipeWire shows an HDMI output next to the
        jack (one sound card offers analog or HDMI, not both, unless its profile exposes every output)."""
        known = self.win.engine.known_sinks()
        hdmi = any("hdmi" in name.lower() for _id, name, _desc in known)
        entries = [("analog", "NUC 3.5 mm jack")]
        if hdmi:
            entries += [("auto", "Jack when plugged, else screen speakers"), ("hdmi", "Screen speakers (HDMI)"),
                        ("both", "Jack + screen speakers together")]
        entries.append(("titan", "Titan 50 USB"))
        for _id, name, desc in known[:4]:
            if name == "soundjam_both" or "pci-" in name:
                continue                                   # the modes above cover the NUC's own outputs
            entries.append((name, (desc or name)[:34]))
        current = self.win.settings.get("audio_output", "analog")
        if current not in dict(entries) and current in ("auto", "hdmi", "both"):
            entries.insert(1, (current, {"auto": "Jack when plugged, else screen speakers", "hdmi": "Screen speakers (HDMI)",
                                         "both": "Jack + screen speakers together"}[current] + " (no HDMI output now)"))
        return entries

    def refresh(self) -> None:
        s = self.win.settings
        current = s.get("audio_output", "auto")
        self.r_output.set_value(dict(self._sink_entries()).get(current, str(current)))
        exact = s.get("midi_input_exact") or ""
        self.r_midi.set_value((exact.split(":")[0] if ":" in exact else exact) if exact else "all devices (auto)")
        self.r_kbdrums.set_value("simple layout · every octave" if s.get("keyboard_drums", "simple") == "simple" else "GM notes as sent")
        self._refresh_latency_rows()
        self.r_fx.set_value(fxchain.describe_master(s))
        self.r_autoload.set_on(s.get("autoload_last_kit", True))
        self.r_vis.set_on(s.get("show_visualizer", True))
        self.r_cursor.set_on(s.get("hide_cursor", True))
        is_carla = (self.win.engine.current_kit or {}).get("engine") == "carla"
        has_display = bool(os.environ.get("DISPLAY") or config.DEMO)
        self.r_plugin_auto.setVisible(has_display)
        self.r_plugin_auto.set_on(bool(s.get("plugin_ui_auto", False)))
        self.r_plugin_win.setVisible(is_carla and has_display)
        self.r_plugin_state.setVisible(is_carla)
        host, ip = library.net_info()
        self.r_library.set_value(library.share_path(host))
        self.r_wifi.set_value(wifi.describe(self.win.wifi_status))
        self.r_touch.set_value("calibrated" if tuple(s.get("touch_matrix") or calibration.IDENTITY) != tuple(calibration.IDENTITY) else "default")
        self.r_about.set_value(f"{self._version} · {ip or host + '.local'}")
        self.refresh_stats()
        self.refresh_jobs()
        self._share_state = reports.status()
        if not self.win.job_running("share-connect"):
            self.r_share.set_value(reports.describe(self._share_state, auto=bool(s.get("share_auto", True))))

    def refresh_jobs(self) -> None:
        """The update / USB / download rows show the background job's progress, or what is left to fetch."""
        job = self.win.job
        rows = {"update": self.r_update, "usb": self.r_usb, "kits": self.r_kits, "share-connect": self.r_share}
        for kind, row in rows.items():
            if job is not None and job.kind == kind and (job.running or (job.finished_at and time.monotonic() - job.finished_at < 120)):
                row.set_value(("▶ " if job.running else "") + job.status())
                continue
            if kind == "kits":
                items = health.missing_downloads(list(self.win.kits))
                row.set_value(health.describe_downloads(items, short=True) if items else "all here")
            elif kind == "usb":
                row.set_value("")
            elif kind == "update":
                self.show_update_state(self.win.updates.last)
            elif kind == "share-connect":
                self.r_share.set_value(reports.describe(auto=bool(self.win.settings.get("share_auto", True))))

    def refresh_stats(self) -> None:
        self.r_stats.set_value(self.win.sys_text or "—")

    def show_update_state(self, res: dict | None) -> None:
        """'Update now (3)' in the accent colour when GitHub is ahead, otherwise a plain 'check now'."""
        behind = int(res.get("behind", 0)) if res and res.get("ok") else 0
        self.r_update.set_value(f"UPDATE NOW ({behind} new)" if behind else ("up to date · check again" if res and res.get("ok") else "check now"))
        want = "true" if behind else "false"
        if self.r_update.property("on") != want:
            self.r_update.setProperty("on", want)
            refresh_style(self.r_update)

    # ---- actions -----------------------------------------------------------
    def _pick_sink(self) -> None:
        key = ListDialog.pick(self.win, "Audio output", self._sink_entries(), self.win.settings.get("audio_output", "analog"))
        if key is not None:
            self.win.engine.set_audio_output(key)
            self.win.toast("Audio output changed")
            self.refresh()

    def _pick_midi(self) -> None:
        opts = [("All devices (auto)", "")]
        for name in self.win.router.available_inputs()[:6]:
            opts.append(((name.split(":")[0] if ":" in name else name)[:34], name))
        key = ListDialog.pick(self.win, "MIDI input", opts, self.win.settings.get("midi_input_exact") or "")
        if key is not None:
            self.win.router.set_input_selection(key)
            config.save_settings(self.win.settings)
            self.refresh()

    def _pick_keyboard_drums(self) -> None:
        key = ListDialog.pick(self.win, "A drum kit from the keyboard", [
            ("Simple layout: C kick · D snare · E F hats · G A B toms · black keys clap rim crash ride", "simple"),
            ("General MIDI: the notes as the keyboard sends them", "gm")], self.win.settings.get("keyboard_drums", "simple"))
        if key is not None:
            self.win.settings["keyboard_drums"] = key
            config.save_settings(self.win.settings)
            self.refresh()

    def _refresh_latency_rows(self) -> None:
        """Each instrument's block size: the chosen one, or what auto means here; plus what the playing preset of
        that kind actually runs at when a step-up or its own floor raised it."""
        import engine_manager as em
        s = self.win.settings
        rate = s.get("sample_rate", 48000)
        by_type = s.get("latency_by_type") or {}
        kit = self.win.engine.current_kit
        for kind, row in (("drums", self.r_lat_drums), ("keys", self.r_lat_keys), ("guitar", self.r_lat_guitar)):
            v = by_type.get(kind, "auto")
            if v in (None, "", "auto"):
                f = em.auto_latency(kind, s)
                text = f"auto · {f} samples" + (" on this CPU" if f != int(s.get("latency_frames", 128)) else "")
            else:
                f = int(v)
                text = f"{f} samples · {f / rate * 1000:.1f} ms"
            if kit is not None and em.kit_kind(kit) == kind:
                eff = self.win.engine.effective_latency()
                if eff != f:
                    text += f" · now {eff}"
            row.set_value(text)

    def _pick_type_latency(self, kind: str) -> None:
        rate = self.win.settings.get("sample_rate", 48000)
        import engine_manager as em
        auto = em.auto_latency(kind, self.win.settings)
        opts = [(f"auto · {auto} samples" + (" on this CPU" if auto != int(self.win.settings.get("latency_frames", 128)) else ""), "auto")]
        opts += [(f"{f} samples · {f / rate * 1000:.1f} ms" + ("   (tightest)" if f == min(config.LATENCY_CHOICES) else ""), str(f))
                 for f in config.LATENCY_CHOICES]
        current = (self.win.settings.get("latency_by_type") or {}).get(kind, "auto")
        label = {"drums": "Drums", "keys": "Keys", "guitar": "Guitar"}[kind]
        key = ListDialog.pick(self.win, f"{label} block size (smaller = tighter, bigger = fewer clicks)", opts, str(current))
        if key is not None and str(key) != str(current):
            self.win.engine.set_type_latency(kind, key)
            self.win.toast(f"{label}: {'auto' if key == 'auto' else key + ' samples'}" + (" - reloading preset" if self.win.engine.current_kit else ""))
            self.refresh()

    def _flip(self, key: str, row: SettingRow) -> None:
        self.win.settings[key] = not self.win.settings.get(key, True)
        row.set_on(self.win.settings[key])
        config.save_settings(self.win.settings)

    def _share_menu(self) -> None:
        """Not connected: the one-time GitHub code. Connected: share now, share with a note, automatic on/off,
        disconnect."""
        st = reports.status()
        if not st["connected"]:
            self.win.share_report("manual")                # asks: connect GitHub, or a public link now
            return
        auto = bool(self.win.settings.get("share_auto", True))
        key = ListDialog.pick(self.win, "Share reports", [
            ("Share a report now", "now"), ("Share with a note…", "note"), ("Share by public link", "link"),
            (f"After a crash, share by itself: {'ON' if auto else 'OFF'}", "auto"),
            (f"Disconnect GitHub ({st['login']})", "off")])
        if key == "now":
            self.win.share_report("manual")
        elif key == "link":
            self.win.share_report("manual", link=True)
        elif key == "note":
            import tracks_ui
            d = tracks_ui.TextDialog(self.win, "What happened? (goes to the developer)", "", limit=120)
            if d.exec() and d.text.strip():
                self.win.share_report("manual", d.text.strip())
        elif key == "auto":
            self.win.settings["share_auto"] = not auto
            config.save_settings(self.win.settings)
        elif key == "off":
            self.win.disconnect_reports()
        self.refresh()

    def _toggle_plugin_auto(self) -> None:
        on = not self.win.settings.get("plugin_ui_auto", False)
        self.win.settings["plugin_ui_auto"] = on
        config.save_settings(self.win.settings)
        self.r_plugin_auto.set_on(on)
        self.win.toast("Plugin windows open with every preset tap" if on else "Plugin windows only from Settings")

    def _plugin_state(self) -> None:
        key = ListDialog.pick(self.win, "Plugin settings (what was changed in its window)",
                              [("Save now", "save"), ("Reset to the plugin's defaults", "reset")])
        if key == "save":
            ok = self.win.engine.save_plugin_state()
            self.win.toast("Plugin settings saved" if ok else "No plugin running")
        elif key == "reset":
            kit = self.win.engine.current_kit
            n = self.win.engine.reset_plugin_state()
            if kit:
                self.win.engine.start_kit(kit, force=True)
            self.win.toast(f"Plugin settings reset ({n} file{'s' if n != 1 else ''}), reloading" if n else "Nothing to reset")

    def _library(self) -> None:
        host, _ip = library.net_info()
        key = ListDialog.pick(self.win, f"Library   {library.share_path(host)}",
                              [("Rescan the Library folder", "rescan"), ("Import from a USB stick", "usb")])
        if key == "rescan":
            self.win.rescan_library()
        elif key == "usb":
            self.win.import_usb()

    def _touch(self) -> None:
        key = ListDialog.pick(self.win, "Touch screen",
                              [("Calibrate (tap three targets)", "cal"), ("Reset the calibration to the default", "reset"),
                               ("Re-init the screen and the touch panel now", "reinit")])
        if key == "cal":
            self.win.start_calibration(first_run=False)
        elif key == "reset":
            self.win.reset_calibration()
        elif key == "reinit":
            self.win.screen_reset()


class BeatLamps(QWidget):
    """One lamp per beat of the bar; the current one lights, beat 1 brighter; a moving fill shows the fraction."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.beats = 4
        self.current = 0          # 1-based, 0 = off
        self.frac = 0.0
        self.active = False
        self.setMinimumHeight(D.px(44))

    def set_state(self, beats: int, current: int, frac: float, active: bool) -> None:
        if (beats, current, round(frac, 2), active) != (self.beats, self.current, round(self.frac, 2), self.active):
            self.beats, self.current, self.frac, self.active = beats, current, frac, active
            self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        n = max(1, self.beats)
        gap = D.px(8)
        r = min((w - gap * (n + 1)) / n, h - 6) / 2
        y = h / 2
        for i in range(n):
            cx = gap + r + i * (2 * r + gap)
            lit = self.active and self.current == i + 1
            accent = i == 0
            if lit:
                col = QColor(ACCENT_LIGHT if accent else ACCENT)
                col.setAlphaF(max(0.35, 1.0 - self.frac * 0.8))
            else:
                col = QColor("#262626" if not accent else "#2e2e2e")
            p.setPen(QPen(QColor(ACCENT if accent else BORDER), 1.5))
            p.setBrush(col)
            p.drawEllipse(QPointF(cx, y), r, r)
            f = QFont(self.font())
            f.setPixelSize(int(r * 0.9))
            f.setBold(accent)
            p.setFont(f)
            p.setPen(QPen(QColor(BG if lit else DIM)))
            p.drawText(QRectF(cx - r, y - r, 2 * r, 2 * r), Qt.AlignmentFlag.AlignCenter, str(i + 1))
        p.end()


class TunerView(QWidget):
    """Big note name, a cents needle, the nearest guitar string. Lives in the side panel of the guitar page, and
    (page=True, everything larger, no Done button) as the Tuner tab's whole page."""

    def __init__(self, win: "MainWindow", parent: QWidget | None = None, page: bool = False):
        super().__init__(parent)
        self.win = win
        self.page = page
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.reading = tunermod.Reading()
        self.shown_cents = 0.0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.addStretch(1)
        self.done_btn = QPushButton("Done tuning")
        self.done_btn.setProperty("kind", "small")
        self.done_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.done_btn.setFixedHeight(D.px(36))
        self.done_btn.clicked.connect(win.toggle_tuner)
        self.done_btn.setVisible(not page)
        lay.addWidget(self.done_btn)
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)

    def _poll(self) -> None:
        self.reading = self.win.tuner.reading()
        target = self.reading.cents if self.reading.valid else 0.0
        self.shown_cents += (target - self.shown_cents) * 0.35       # a little needle inertia
        self.update()

    def paintEvent(self, _e) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor(BG))
        r = self.reading
        t = self.win.tuner
        fresh = r.valid and (time.monotonic() - r.when) < 1.0 or (config.DEMO and r.valid)
        s = 1.7 if self.page else 1.0                    # the whole page gets bigger type and a longer needle
        f = QFont(self.font())
        f.setPixelSize(D.px(int(15 * s)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(TEXT)))
        p.drawText(QRectF(12, 6, w - 24, 26 * s), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Tuner")
        p.setPen(QPen(QColor(DIM)))
        f.setPixelSize(D.px(int(12 * s)))
        f.setBold(False)
        p.setFont(f)
        status = {"off": "off", "starting": "starting…", "listening": "listening (play a string)", "on": "listening", "demo": "demo"}.get(t.status, t.status)
        if t.error and t.status == "error":
            status = t.error
        if self.page:                                    # the whole page: the status sits right of the title, the note below
            if t.status in ("listening", "on", "demo"):
                status += "  ·  plug the guitar into the USB interface"
            p.drawText(QRectF(12, 6, w - 24, 26 * s), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, status)
        else:
            p.drawText(QRectF(12, 30, w - 24, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, status)
        # the note
        in_tune = fresh and abs(r.cents) <= 5
        f.setPixelSize(D.px(int(64 * s)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(ACCENT if in_tune else (TEXT if fresh else "#444444"))))
        p.drawText(QRectF(0, h * 0.16, w, h * 0.26), Qt.AlignmentFlag.AlignCenter, r.label() if fresh else "--")
        f.setPixelSize(D.px(int(13 * s)))
        f.setBold(False)
        p.setFont(f)
        p.setPen(QPen(QColor(DIM)))
        sub = f"{r.freq:.1f} Hz  ·  string {tunermod.nearest_string(r.freq)}" if fresh else "play one string"
        p.drawText(QRectF(0, h * 0.42, w, 20 * s), Qt.AlignmentFlag.AlignCenter, sub)
        # the needle: -50 .. +50 cents
        bar = QRectF(16 * s, h * 0.52, w - 32 * s, D.px(int(26 * s)))
        p.setPen(QPen(QColor(BORDER), 1.5))
        p.setBrush(QColor("#161616"))
        p.drawRoundedRect(bar, 6, 6)
        cx = bar.center().x()
        p.setPen(QPen(QColor(ACCENT), 2))
        p.drawLine(QPointF(cx, bar.top() - 6), QPointF(cx, bar.bottom() + 6))
        for k in (-40, -30, -20, -10, 10, 20, 30, 40):
            x = cx + k / 50.0 * bar.width() / 2
            p.setPen(QPen(QColor("#3a3a3a"), 1))
            p.drawLine(QPointF(x, bar.top() + 6), QPointF(x, bar.bottom() - 6))
        green = QRectF(cx - 5 / 50.0 * bar.width() / 2, bar.top() + 2, 10 / 50.0 * bar.width(), bar.height() - 4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(ACCENT_DIM))
        p.drawRoundedRect(green, 4, 4)
        if fresh:
            c = max(-50.0, min(50.0, self.shown_cents))
            x = cx + c / 50.0 * bar.width() / 2
            col = QColor(ACCENT if abs(c) <= 5 else (WARN if abs(c) <= 15 else DANGER))
            p.setBrush(col)
            p.drawRoundedRect(QRectF(x - 4, bar.top() - 4, 8, bar.height() + 8), 4, 4)
            f.setPixelSize(D.px(int(14 * s)))
            f.setBold(True)
            p.setFont(f)
            p.setPen(QPen(col))
            word = "in tune" if abs(c) <= 5 else (f"{abs(c):.0f} cents {'sharp' if c > 0 else 'flat'}")
            p.drawText(QRectF(0, bar.bottom() + 8, w, 22 * s), Qt.AlignmentFlag.AlignCenter, word)
        f.setPixelSize(D.px(int(11 * s)))
        f.setBold(False)
        p.setFont(f)
        p.setPen(QPen(QColor(DIM)))
        p.drawText(QRectF(bar.left(), bar.bottom() + 30 * s, bar.width(), 16 * s), Qt.AlignmentFlag.AlignLeft, "flat")
        p.drawText(QRectF(bar.left(), bar.bottom() + 30 * s, bar.width(), 16 * s), Qt.AlignmentFlag.AlignRight, "sharp")
        p.end()


# --------------------------------------------------------------------------- #

def _clear_layout(lay) -> None:
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()


class MainWindow(QMainWindow):
    tracks_changed = Signal()          # the tracks session changed something (any thread)
    tracks_message = Signal(str)       # a toast from the tracks session (any thread)
    volume_read = Signal(float, bool)  # wpctl answered (from the volume-read thread)
    program_change = Signal(int)         # MIDI program change from the pads / keyboard (MIDI thread -> UI)
    report_shared = Signal(bool, str)    # a crash report went out (or not): from the sharing thread
    app_error = Signal(str)              # an unhandled error was caught (any thread): a toast, the app goes on
    wifi_read = Signal(dict)             # wifi.quick_status() answered (from its thread)

    def __init__(self, settings: dict, windowed: bool = False, splash: bool = True):
        super().__init__()
        self._windowed = windowed
        self.settings = settings
        self.windowed = windowed
        self.setWindowTitle("SoundJam")
        self.kits: list[dict] = config.load_kits()
        self.status = EngineStatus()
        self._slider_busy = False
        self._status_text = ""
        self.wifi_status: dict = wifi.quick_status() if config.DEMO else {}
        self._wifi_reading = False
        self._tuner_page_started = False
        self._preset_sent_for: tuple | None = None
        self._jingle = None
        self._wizard = None
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(lambda: self.toast_lbl.hide())

        self.updates = updates.UpdateChecker(self)
        self.router = MidiRouter(settings, self)
        self.click = clickmod.ClickEngine()
        self.looper = loopermod.Looper(self.router, self.click, settings)
        self.tuner = tunermod.Tuner(settings)
        self.engine = EngineManager(settings, self)
        self.job: Job | None = None                 # the one background maintenance job (download, import, update)
        self.unclean_start = self._check_unclean_start()
        self._job_refresh = QTimer(self)
        self._job_refresh.setSingleShot(True)
        self._job_refresh.setInterval(400)
        self._job_refresh.timeout.connect(self._job_tick)
        self._touch_replugs = 0
        self._touch_busy = False
        self._started_at = time.monotonic()
        self.touch_note = ""
        self.touch_timer = QTimer(self)                 # the touch watchdog: a deaf panel is replugged by itself
        self.touch_timer.setInterval(5000)
        self.touch_timer.timeout.connect(self._touch_watchdog)
        QTimer.singleShot(8000, self.touch_timer.start)  # after the first seconds: the seat needs a moment at start
        self._share_busy = False                        # crash reports to the developer (reports.py)
        self.report_shared.connect(self._on_report_shared)
        self._share_timer = QTimer(self)                 # every 10 min: send what waits in the outbox
        self._share_timer.setInterval(600000)
        self._share_timer.timeout.connect(self.auto_share)
        if not config.DEMO or reports.FAKE_REMOTE:
            QTimer.singleShot(30000, self.auto_share)        # after a crash: the report goes out by itself
            self._share_timer.start()
        # ---- self-healing (recovery.py) ----
        self.safe_mode = recovery.safe_mode()              # the crash handler's doing after repeated crashes
        enginemod.SAFE_MODE = bool(self.safe_mode)
        self.app_error.connect(lambda msg: self.toast("Something went wrong, SoundJam goes on: " + msg, 6000))
        recovery.install_excepthook(self.app_error.emit)
        # "the UI thread is alive": a heartbeat file every 20 s; the kiosk's main process (kiosk/supervise.py) feeds
        # systemd's watchdog while it is fresh (its own pings would be ignored: the app is not in the unit's cgroup)
        self._hb_timer = QTimer(self)
        self._hb_timer.setInterval(recovery.HEARTBEAT_S * 1000)
        self._hb_timer.timeout.connect(recovery.heartbeat)
        if not config.DEMO and sys.platform.startswith("linux"):
            self._hb_timer.start()
            recovery.heartbeat()
            log.info("heartbeat: %s every %d s (watchdog %s)", recovery.heartbeat_path(), recovery.HEARTBEAT_S,
                     f"{recovery.watchdog_usec() // 1000000} s" if recovery.watchdog_usec() else "not set in this environment")
        self._display_watch = recovery.DisplayWatch(recovery.connectors())
        self._display_timer = QTimer(self)
        self._display_timer.setInterval(10000)
        self._display_timer.timeout.connect(self._display_tick)
        if not config.DEMO and sys.platform.startswith("linux") and not windowed:
            self._display_timer.start()
            try:
                recovery.kill_leftovers()                   # engines a crashed run left holding the audio ports
            except Exception as exc:  # noqa: BLE001
                log.warning("leftover check failed: %s", exc)
        QTimer.singleShot(recovery.QUIET_MINUTES * 60000, self._quiet_minutes)
        QTimer.singleShot(20000, lambda: prewarm.start(list(self.kits), self.settings, self.engine.current_kit))   # RAM: the next presets read ahead
        reports.EXTRA_PROVIDERS.append(lambda: {               # the shared report carries the app's own memory too
            "Engine log (last 200 lines)": "\n".join(self.engine.recent_log(200)),
            "Engine status now": f"{self.status.state.name}: {self.status.detail or ''} {self.status.warning or ''}".strip(),
            "Engine CPU (one core = 100 %) and block size": f"{self.engine.cpu_pct:.0f} % · {self.engine.effective_latency()} samples "
                                                            f"(global {self.settings.get('latency_frames', 128)}, per preset {self.settings.get('latency_by_kit') or {}})",
            "Recovery log (last 30)": "\n".join(recovery.recent(30)),
            "Looper now": f"{self.looper.state.value} · {self.looper.cfg.bpm:g} BPM · click while playing {'on' if self.looper.cfg.play_click else 'off'}"
                          f" · click while recording {'on' if self.looper.cfg.metronome else 'off'} · click volume {self.looper.cfg.click_volume:g}"
                          f" · {'a loop exists' if self.looper.has_loop else 'no loop'}"
                          f"\nclick synth: {'running' if self.click.running else 'not running'}"
                          f"{' (ready after %.2f s)' % self.click.ready_after if self.click.ready_after else ''}"
                          f"{' - ' + self.click.error if self.click.error else ''}"
                          f"\naudio layers: {self.tracks.status_text or 'not started'}"
                          f"{' - ' + self.tracks.error if self.tracks.error else ''}",
            "Safe mode": recovery.describe_safe_mode(self.safe_mode) if self.safe_mode else "off",
            "Touch / input": self.touch_note or "touch screen seen" if not self.windowed else "windowed",
            "Presets loaded": str(len(self.kits)), "Mode / page": f"{self.mode} / page index {self.pages.currentIndex()}"})
        if self.safe_mode:
            QTimer.singleShot(2500, lambda: self.toast("Safe mode after repeated crashes: the last preset, plugin windows, master "
                                                       "effects and the startup song stay off this time. All back after 10 quiet minutes.", 9000))
        self.plugin_window = plugin_window.PluginWindow(self.engine, self)   # a plugin's own window, with a way back
        self.plugin_window.prev.connect(lambda: self.step_kit(-1))
        self.plugin_window.next.connect(lambda: self.step_kit(+1))
        self.plugin_window.back.connect(self.close_plugin_window)
        self.plugin_window.closed.connect(lambda: QTimer.singleShot(1500, self.raise_window))
        self.tracks = tracks_session.TracksSession(settings, self.looper, self.engine, fake=config.DEMO,
                                                   on_change=self.tracks_changed.emit, on_message=self.tracks_message.emit)
        self.tracks_message.connect(lambda text: self.toast(text, 5000))
        self.volume_read.connect(self._apply_volume)
        self._links_sent_for = None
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
        # The panel is exactly 800x480: never let a long label grow the window past the screen.
        lay.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self.setMinimumSize(1, 1)
        lay.addWidget(self._build_topbar())
        self.pages = QStackedWidget()
        lay.addWidget(self.pages, 1)
        lay.addWidget(self._build_bottombar())

        self.kits_page = QWidget()
        self.kits_page.setObjectName("page")
        kl = QHBoxLayout(self.kits_page)
        kl.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        kl.setSpacing(D.px(8))
        self.browser = KitBrowser(self.select_kit, self.on_reorder, settings.get("kits_per_page", 4),
                                  settings.get("view_mode", "grid"))
        self.browser.is_fav = lambda kid: kid in (self.settings.get("favourites") or [])
        self.browser.on_star = self.toggle_favourite
        self.router.program_hook = self._midi_program
        self.program_change.connect(self.select_favourite)
        kl.addWidget(self.browser, 1)
        self.vis_panel = QFrame()
        self.vis_panel.setObjectName("panel")
        self.vis_panel.setFixedWidth(D.px(225))
        vl = QVBoxLayout(self.vis_panel)
        vl.setContentsMargins(2, 2, 2, 2)
        self.vis_stack = QStackedWidget()
        self.visualizer = DrumVisualizer()
        self.keys_visualizer = KeyboardVisualizer()
        self.chain_visualizer = ChainVisualizer()
        self.chain_visualizer.ui_btn.clicked.connect(self.open_plugin_window)
        self.chain_visualizer.capture_btn.clicked.connect(self.pick_capture)
        self.chain_visualizer.tuner_btn.clicked.connect(self.toggle_tuner)
        self.tuner_view = TunerView(self)
        self.vis_stack.addWidget(self.visualizer)
        self.vis_stack.addWidget(self.keys_visualizer)
        self.vis_stack.addWidget(self.chain_visualizer)
        self.vis_stack.addWidget(self.tuner_view)
        vl.addWidget(self.vis_stack)
        kl.addWidget(self.vis_panel)
        self.fx_page = FXPage(self)
        self.monitor_page = MonitorPage(self)
        self.settings_page = SettingsPage(self)
        import tracks_ui
        tracks_ui.M = sys.modules[__name__]
        self.loop_page = tracks_ui.TakePage(self, "loop")
        self.record_page = tracks_ui.TakePage(self, "song")
        self.demos_page = tracks_ui.DemosPage(self)
        self.health_page = tracks_ui.HealthPage(self)
        self.tuner_page = TunerView(self, page=True)
        self.page_index = {"kits": 0, "fx": 1, "monitor": 2, "settings": 3, "loop": 4, "record": 5, "demos": 6, "health": 7,
                           "tuner": 8}
        for page in (self.kits_page, self.fx_page, self.monitor_page, self.settings_page, self.loop_page,
                     self.record_page, self.demos_page, self.health_page, self.tuner_page):
            self.pages.addWidget(page)
        self.toast_lbl = QLabel("", self)
        self.toast_lbl.setObjectName("toast")
        self.toast_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.toast_lbl.hide()

        self.mode = settings.get("mode", "drums") if settings.get("mode") in ALL_MODES else "drums"
        self.apply_mode(save=False)
        self.apply_visualizer()
        self.router.add_note_listener(self.visualizer.note_hit)
        self.router.add_event_listener(self.keys_visualizer.midi_event)

        self.splash: SplashOverlay | None = SplashOverlay(self) if splash else None
        if self.splash is not None:
            self.splash.on_ready = self._on_startup_ready

        self.stats_timer = QTimer(self)
        self.stats_timer.setInterval(1000)
        self.stats_timer.timeout.connect(self.update_stats)
        self.stats_timer.start()
        self.wifi_read.connect(self._apply_wifi)
        self.wifi_timer = QTimer(self)                  # the signal icon: every 10 s, off the UI thread
        self.wifi_timer.setInterval(10000)
        self.wifi_timer.timeout.connect(self.read_wifi)
        self.wifi_timer.start()
        QTimer.singleShot(1500, self.read_wifi)
        self.midi_icon.set_inputs(self.router.input_names)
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
        # the SoundJam Library: folders dropped into Drums/Keys/Guitar/Plugins become presets while we run
        self.library = library.LibraryWatcher(library.library_dir(settings), self)
        self.library.imported.connect(self.on_library_imported)
        self.library.failed.connect(self.on_library_failed)
        QTimer.singleShot(12000, self.library.start)
        ver = updates.version_string()
        if self.settings.get("library_scanned_version") != ver:
            # a new version: one full scan of the Library by itself, so a change in how presets are made reaches the
            # folders that were copied in earlier (the watcher alone only sees folders that changed)
            self.settings["library_scanned_version"] = ver
            config.save_settings(self.settings)
            QTimer.singleShot(25000, lambda: self.library.rescan(force=True))
        # over-the-air updates: is GitHub ahead of what is installed? (45 s after start, then hourly)
        self.updates.result.connect(self.on_update_check)
        self._update_toast_pending = False
        self._update_announced = ""
        QTimer.singleShot(0, self.updates.start)
        QTimer.singleShot(200, self.startup)

    # ---- bars --------------------------------------------------------------
    def _build_topbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topbar")
        bar.setFixedHeight(D.px(42))
        h = QHBoxLayout(bar)
        h.setContentsMargins(D.px(10), 0, D.px(10), 0)
        h.setSpacing(D.px(4))
        logo = QLabel("SoundJam")
        logo.setObjectName("title")
        logo.setMinimumWidth(logo.fontMetrics().horizontalAdvance("SoundJam") + D.px(4))
        h.addWidget(logo)
        h.addSpacing(D.px(4))
        self.mode_btns: dict[str, ToggleButton] = {}
        for key, label in MODE_LABELS.items():              # four tabs, a socket and two readouts share 800 px: tight padding
            b = ToggleButton(label, False, kind="mode")
            b.setFixedWidth(max(D.px(60), b.fontMetrics().horizontalAdvance(label) + D.px(16)))
            b.clicked.connect(lambda _=False, k=key: self.set_mode(k))
            self.mode_btns[key] = b
            h.addWidget(b)
        self.tuner_btn = ToggleButton("Tuner", False, kind="mode")     # the fourth tab: the tuner page (★ had it before)
        self.tuner_btn.setFixedWidth(max(D.px(60), self.tuner_btn.fontMetrics().horizontalAdvance("Tuner") + D.px(16)))
        self.tuner_btn.clicked.connect(lambda: self.show_page("kits" if self.tuner_btn.is_on() else "tuner"))
        h.addWidget(self.tuner_btn)
        h.addSpacing(D.px(2))
        self.midi_icon = MidiIcon(on_tap=self._midi_tap)              # blinks until a MIDI device is connected
        h.addWidget(self.midi_icon)
        h.addSpacing(D.px(2))
        self.status_lbl = StatusLabel()
        self.status_lbl.setObjectName("status")
        self.status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        h.addWidget(self.status_lbl, 1)
        mono = QFont()
        mono.setFamilies([f.strip().strip('"') for f in MONO.split(",") if f.strip() and f.strip() != "monospace"])
        mono.setPixelSize(D.px(13))
        fm = QFontMetrics(mono)

        def stat(longest: str) -> QLabel:              # wide enough for its longest text, never clipped
            lbl = QLabel("")
            lbl.setObjectName("stat")
            lbl.setFixedWidth(fm.horizontalAdvance(longest) + D.px(12))
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return lbl
        self.ram_lbl = stat("RAM 3,999MB 100%")          # the NUC has 4 GB; a 16 GB PC shows the same number of characters
        self.ram_lbl.setText("RAM —")
        self.cpu_lbl = stat("CPU 100%")
        self.cpu_lbl.setText("CPU —")
        self.temp_lbl = stat("100°C")              # the hottest CPU sensor, colour-coded (far right)
        self.temp_lbl.setText("")
        self._temp_band = ""
        self.lat_lbl = stat("256·5.3ms")
        self.sys_text = ""
        for lbl in (self.ram_lbl, self.cpu_lbl, self.temp_lbl):   # the readout the user watches while playing
            h.addWidget(lbl)
        self.lat_lbl.hide()                            # latency lives in Settings (its row) and the System check
        self.wifi_icon = WifiIcon(on_tap=self.wifi_setup)   # far right: the Wi-Fi signal (or the wired plug)
        h.addWidget(self.wifi_icon)
        return bar

    def _build_bottombar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("bottombar")
        bar.setFixedHeight(D.px(74))
        h = QHBoxLayout(bar)
        h.setContentsMargins(D.px(8), D.px(8), D.px(8), D.px(8))
        h.setSpacing(D.px(6))
        self.vol_down = RepeatButton("−", self.nudge_volume, -1, big_steps=False)
        self.slider = TouchSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setFixedWidth(D.px(116))
        self.slider.setFixedHeight(D.px(58))             # the whole bar height answers to a finger
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_slider_busy", True))
        self.slider.sliderReleased.connect(self._slider_released)
        self.slider.valueChanged.connect(self._slider_changed)
        self.vol_up = RepeatButton("+", self.nudge_volume, +1, big_steps=False)
        self.vol_lbl = QLabel("70%")
        self.vol_lbl.setObjectName("stat")
        self.vol_lbl.setFixedWidth(D.px(44))
        for b in (self.vol_down, self.vol_up):
            b.setMinimumHeight(D.px(54))
        self.vol_icon = SpeakerIcon()
        self.vol_icon.on_tap = self.toggle_mute
        self._muted = False
        h.addWidget(self.vol_icon)
        h.addWidget(self.vol_down)
        h.addWidget(self.slider)
        h.addWidget(self.vol_up)
        self.vol_lbl.hide()                           # the icon shows the level and mute; the number is in the log
        h.addStretch(1)
        # the pages as tabs: the lit one is the page on screen; Kits is home
        self.tab_btns: dict[str, ToggleButton] = {}
        for key, label, width in (("kits", "Kits", 76), ("fx", "FX", 66), ("loop", "Loop", 90), ("record", "Record", 106)):
            b = ToggleButton(label, key == "kits", kind="tab")
            b.setFixedWidth(D.px(width))
            b.clicked.connect(lambda _=False, k=key: self.show_page(k))
            self.tab_btns[key] = b
            h.addWidget(b)
        self.fx_btn = self.tab_btns["fx"]
        self.loop_btn = self.tab_btns["loop"]
        gear = ToggleButton("⚙", False, kind="tab")
        gear.setFixedWidth(D.px(58))
        gear.setStyleSheet(f"font-size: {D.px(24)}px;")
        gear.clicked.connect(lambda: self.show_page("settings"))
        self.tab_btns["settings"] = gear
        self.gear_badge = QLabel("", gear)            # dot: an update is waiting
        self.gear_badge.setFixedSize(D.px(12), D.px(12))
        self.gear_badge.setStyleSheet(f"background: {ACCENT}; border-radius: {D.px(6)}px; border: 1px solid {BG};")
        self.gear_badge.move(D.px(58) - D.px(17), D.px(5))
        self.gear_badge.hide()
        h.addWidget(gear)
        self.power_btn = PowerButton(self.power_menu)
        h.addWidget(self.power_btn)
        return bar

    # ---- startup -----------------------------------------------------------
    def startup(self) -> None:
        self._splash(0.15, "Starting MIDI")
        if not self.safe_mode:
            self._play_startup_sound()
        self.router.start()
        self._splash(0.3, "Tuning audio")
        self.engine.apply_quantum()
        self.sync_volume()
        self.update_top()
        self.engine.health_tick()
        if fxchain.master_is_on(self.settings) and not self.safe_mode:
            threading.Thread(target=lambda: fxchain.build_master_chain(self.settings), daemon=True).start()
        kit = None
        if self.settings.get("autoload_last_kit", True) and self.settings.get("last_kit") and not self.safe_mode:
            kit = next((k for k in self.kits if k["id"] == self.settings["last_kit"]), None)
        if kit is not None and kit.get("available", True):
            self._splash(0.5, f"Loading {kit['name']}")
            QTimer.singleShot(900, lambda: self.select_kit(kit, user_tap=False))
            # the screen is ready as soon as the kit is *loading* (its button spins): a big DrumGizmo or plugin kit
            # takes 20-60 s and the loading bar used to sit at 95 % all that time
            QTimer.singleShot(1600, lambda: self._splash(1.0, "Ready"))
        else:
            QTimer.singleShot(1200, lambda: self._splash(1.0, "Ready"))
        if self.splash is None:
            QTimer.singleShot(400, self._maybe_first_calibration)

    def _play_startup_sound(self) -> None:
        song = config.find_startup_sound(self.settings)
        if not song or config.DEMO:
            return
        adopted = self._adopt_jingle()
        if adopted:
            log.info("startup sound: already playing from the kiosk launcher (pid %d)", adopted)
            return

        def run() -> None:
            target = None
            try:
                graph = pw.dump()
                pref = self.settings.get("audio_output", "analog")
                pats = self.settings.get("sink_patterns", {}).get(pref)
                for pat in ((pats if isinstance(pats, list) else [pats]) if pats else []):
                    sink = graph.find_sink(pat)
                    if sink:
                        target = sink.id
                        break
            except pw.PipeWireError:
                pass
            self._jingle = pw.play_file(song, target, float(self.settings.get("startup_sound_volume", 0.5)))
            log.info("startup sound: %s", song)
        threading.Thread(target=run, name="jingle", daemon=True).start()

    def _on_startup_ready(self) -> None:
        """The loading splash is done (it fades over 650 ms): the intro song fades with it."""
        if self.settings.get("startup_sound_follows_splash", True):
            self.fade_startup_sound(700)
        elif self.settings.get("startup_sound_stop_when_ready", True):
            QTimer.singleShot(1500, self.stop_startup_sound)
        QTimer.singleShot(800, self._maybe_first_calibration)

    def fade_startup_sound(self, ms: int = 700) -> None:
        """Turn the song's own stream down in steps (wpctl on its node), then end it: no click, in time with the
        splash. When the stream cannot be found, it simply ends after the same time."""
        pid = (self._jingle.pid if self._jingle is not None and self._jingle.poll() is None else 0) or getattr(self, "_jingle_pid", 0)
        if not pid:
            return

        def work() -> None:
            node = None
            try:
                nodes = pw.dump().nodes_for_pids([pid])
                node = nodes[0].id if nodes else None
            except Exception:  # noqa: BLE001
                node = None
            steps = 6
            if node is not None:
                vol = float(self.settings.get("startup_sound_volume", 0.2))
                for i in range(1, steps + 1):
                    pw.set_volume(max(0.0, vol * (1.0 - i / steps)), str(node))
                    time.sleep(ms / 1000.0 / steps)
            else:
                time.sleep(ms / 1000.0)
            self.stop_startup_sound()
        threading.Thread(target=work, name="jingle-fade", daemon=True).start()

    def _adopt_jingle(self) -> int:
        """The kiosk launcher starts the intro music as soon as PipeWire answers (SOUNDJAM_JINGLE_PID); take it
        over so it is not started twice and can be stopped when the first preset is ready. Returns the pid or 0."""
        raw = os.environ.get("SOUNDJAM_JINGLE_PID", "")
        if not raw.isdigit():
            return 0
        pid = int(raw)
        try:
            os.kill(pid, 0)
        except (OSError, AttributeError):
            return 0
        self._jingle_pid = pid
        return pid

    def stop_startup_sound(self) -> None:
        if not getattr(self, "_jingle_pid", 0):
            self._adopt_jingle()                         # the launcher's player, even before startup() ran
        proc = self._jingle
        self._jingle = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        pid, self._jingle_pid = getattr(self, "_jingle_pid", 0), 0
        if pid:
            try:
                os.kill(pid, signal.SIGTERM if hasattr(signal, "SIGTERM") else 15)
            except OSError:
                pass

    def _splash(self, value: float, text: str | None = None) -> None:
        if self.splash is not None:
            try:
                self.splash.set_progress(value, text)
            except RuntimeError:
                self.splash = None

    # ---- touch calibration ------------------------------------------------
    def _maybe_first_calibration(self) -> None:
        if not self.settings.get("touch_calibrated", False):
            self.start_calibration(first_run=True)

    def start_calibration(self, first_run: bool = False) -> None:
        if self._wizard is not None:
            return
        current = tuple(self.settings.get("touch_matrix") or calibration.IDENTITY)
        if config.DEMO or not calibration.helper_available():
            apply_fn = lambda m: (True, "demo")      # noqa: E731 - nothing to write to on a dev box
        else:
            apply_fn = calibration.apply_system_matrix
        self.show_page("kits")
        self._wizard = calibration.CalibrationWizard(self, current=current, apply_fn=apply_fn, first_run=first_run)
        self._wizard.finished.connect(self._calibration_done)
        self._wizard.setGeometry(self.rect())

    def _calibration_done(self, matrix) -> None:
        self._wizard = None
        self.settings["touch_calibrated"] = True
        if matrix is not None:
            self.settings["touch_matrix"] = list(matrix)
            self.toast("Touch calibration saved")
        config.save_settings(self.settings)

    def reset_calibration(self) -> None:
        if not config.DEMO and calibration.helper_available():
            calibration.clear_system_matrix()
        self.settings["touch_matrix"] = list(calibration.IDENTITY)
        self.settings["touch_calibrated"] = True
        config.save_settings(self.settings)
        self.toast("Touch calibration reset")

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
        name = {"looper": "loop"}.get(name, name)
        log.info("ui: page %s", name)                      # the shared report shows the last taps
        leaving_tuner = self.pages.currentIndex() == self.page_index["tuner"] and name != "tuner"
        self.pages.setCurrentIndex(self.page_index[name])
        if name in ("loop", "record"):
            self.click.warm()                              # the click synth is up before the first count-in
        lit = {"monitor": "settings", "health": "settings", "demos": "settings"}.get(name, name)
        for key, b in self.tab_btns.items():
            b.set_on(key == lit)
        self.tuner_btn.set_on(name == "tuner")
        if name == "tuner":
            self._start_tuner_page()
        elif leaving_tuner:
            self._stop_tuner_page()

    def _start_tuner_page(self) -> None:
        """The Tuner tab: the tracker runs while the page is on screen (fed from the guitar interface)."""
        if self.tuner.running:
            return
        if not self.tuner.available:
            self.toast("Tuner needs pw-cat and numpy (setup.sh installs them)", 4000)
            return
        if self.tuner.start():
            self._tuner_page_started = True
        else:
            self.toast(self.tuner.error or "tuner could not start", 4000)

    def _stop_tuner_page(self) -> None:
        """Leaving the Tuner tab stops what it started (a tuner switched on in the guitar pane keeps running)."""
        if self._tuner_page_started:
            self._tuner_page_started = False
            self.tuner.stop()
            self.chain_visualizer.tuner_btn.setText("Tuner")

    def current_page(self) -> str:
        idx = self.pages.currentIndex()
        return next((k for k, v in self.page_index.items() if v == idx), "kits")

    def toast(self, text: str, ms: int = 2500) -> None:
        """Short message at the top of the screen. Long texts (the 'not installed' hints) wrap to the screen
        width instead of running off both edges, and stay up long enough to be read. While a dialog is open the
        message shows inside the dialog: the main window's label sat behind the modal, unseen (the measures lock
        message was the one found that way)."""
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self and modal.isVisible() and isinstance(modal, QDialog):
            self._toast_in(modal, text, ms)
            return
        lbl = self.toast_lbl
        max_w = self.width() - D.px(32)
        lbl.setWordWrap(False)
        lbl.setText(text)
        lbl.adjustSize()
        if lbl.width() > max_w:
            lbl.setWordWrap(True)
            lbl.resize(max_w, lbl.heightForWidth(max_w))
            ms = max(ms, min(9000, 1000 + 45 * len(text)))
        lbl.move((self.width() - lbl.width()) // 2, D.px(50))
        lbl.show()
        lbl.raise_()
        self._toast_timer.start(ms)

    @staticmethod
    def _toast_in(dialog: QDialog, text: str, ms: int) -> None:
        """The same message as a label on top of an open dialog (styled like the main toast)."""
        lbl = getattr(dialog, "_sj_toast", None)
        if lbl is None:
            lbl = QLabel("", dialog)
            lbl.setObjectName("toast")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            timer = QTimer(dialog)
            timer.setSingleShot(True)
            timer.timeout.connect(lbl.hide)
            dialog._sj_toast, dialog._sj_toast_timer = lbl, timer
        max_w = max(D.px(120), dialog.width() - D.px(24))
        lbl.setWordWrap(False)
        lbl.setText(text)
        lbl.adjustSize()
        if lbl.width() > max_w:
            lbl.setWordWrap(True)
            lbl.resize(max_w, lbl.heightForWidth(max_w))
            ms = max(ms, min(9000, 1000 + 45 * len(text)))
        lbl.move((dialog.width() - lbl.width()) // 2, D.px(8))
        lbl.show()
        lbl.raise_()
        dialog._sj_toast_timer.start(ms)

    # ---- modes / presets ---------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in ALL_MODES:
            return
        self.mode = mode
        self.apply_mode()
        self.show_page("kits")
        self.recall_last_sound(mode)

    def recall_last_sound(self, mode: str) -> None:
        """Back on a library tab, the sound you last played there comes back by itself."""
        last = (self.settings.get("last_kit_by_type") or {}).get(mode)
        if not last:
            return
        kit = next((k for k in self.kits if k["id"] == last and k.get("type", "drums") == mode
                    and k.get("available", True) and not k.get("hidden")), None)
        if kit is None or (self.engine.current_kit or {}).get("id") == kit["id"]:
            return
        self.select_kit(kit, user_tap=False)

    def favourite_kits(self) -> list[dict]:
        by_id = {k["id"]: k for k in self.kits if not k.get("hidden")}
        return [by_id[kid] for kid in (self.settings.get("favourites") or []) if kid in by_id]

    def toggle_favourite(self, kit: dict) -> None:
        favs = list(self.settings.get("favourites") or [])
        if kit["id"] in favs:
            favs.remove(kit["id"])
            self.toast(f"☆ {kit['name']} removed from favourites")
        else:
            favs.append(kit["id"])
            self.toast(f"★ {kit['name']} is favourite {len(favs)}  (Titan kit button {len(favs)})")
        self.settings["favourites"] = favs
        config.save_settings(self.settings)
        self.browser.refresh_stars()

    def _midi_program(self, program: int, _channel: int) -> bool:
        """MIDI thread: program change n (the Titan's kit buttons) picks favourite n when that slot exists.
        Always on: there is no switch for it any more (it was too easy to turn off by accident)."""
        favs = self.settings.get("favourites") or []
        if 0 <= program < len(favs):
            self.program_change.emit(program)
            return True
        return False

    @Slot(int)
    def select_favourite(self, index: int) -> None:
        favs = self.favourite_kits()
        if 0 <= index < len(favs):
            self.select_kit(favs[index], user_tap=False)

    def _sync_looper_kit(self, kit: dict) -> None:
        """The looper swallows the hi-hat off the drums and records what this kit is: tell it which."""
        self.looper.instrument = str(kit.get("type", "drums"))
        hh = getattr(getattr(self.router, "_table", None), "hihat", None)
        notes = set(loopermod.DEFAULT_HIHAT_NOTES)
        if hh is not None:
            notes |= set(hh.pad_notes) | {hh.pedal_note, hh.closed_note, hh.open_note}
            if hh.half_note is not None:
                notes.add(hh.half_note)
        self.looper.set_hihat_notes(notes)

    def apply_mode(self, save: bool = True) -> None:
        log.info("ui: mode %s", self.mode)
        for key, b in self.mode_btns.items():
            b.set_on(key == self.mode)
        self.browser.empty_text = "No presets in this library.\nDrop a library into the SoundJam Library folder,\nor edit kits.json and tap Reload."
        self.browser.set_kits([k for k in self.kits if k.get("type", "drums") == self.mode and not k.get("hidden")])
        kind = self.mode
        if self.tuner.running and kind != "guitar":
            self.tuner.stop()
            self.chain_visualizer.tuner_btn.setText("Tuner")
        self.vis_stack.setCurrentIndex({"drums": 0, "keys": 1, "guitar": 2}.get(kind, 0) if not (self.tuner.running and kind == "guitar") else 3)
        self.router.set_demo_mode(kind)
        self.settings["mode"] = self.mode
        if save:
            config.save_settings(self.settings)
        self.on_engine_status(self.status)

    def on_reorder(self, ordered_ids) -> None:
        self.settings["view_mode"] = self.browser.view
        if ordered_ids:
            rank = {kid: i for i, kid in enumerate(ordered_ids)}
            same = [k for k in self.kits if k.get("type", "drums") == self.mode]
            others = [k for k in self.kits if k.get("type", "drums") != self.mode]
            same.sort(key=lambda k: rank.get(k["id"], len(rank)))
            self.kits = others + same
            if not config.save_kit_order(self.mode, ordered_ids):
                self.toast("Could not save the order")
        config.save_settings(self.settings)

    def select_kit(self, kit: dict, user_tap: bool = True, show_ui: bool | None = None) -> None:
        """Load a preset. show_ui: open its own window too (None = the 'Open plugin windows' setting).
        Whatever goes wrong on the way is logged with its traceback and shown, never allowed to take the app down."""
        try:
            self._select_kit(kit, user_tap, show_ui)
        except Exception as exc:  # noqa: BLE001
            log.exception("loading %s failed", kit.get("name"))
            self.toast(f"Could not load {kit.get('name', 'the preset')}: {type(exc).__name__}: {exc}"[:160], 6000)

    def _select_kit(self, kit: dict, user_tap: bool = True, show_ui: bool | None = None) -> None:
        log.info("ui: select '%s' (%s%s)", kit.get("name"), kit.get("engine"), ", tap" if user_tap else ", auto")
        QTimer.singleShot(4000, lambda: prewarm.start(list(self.kits), self.settings, kit))   # its neighbours next
        if self.status.state.busy and self.status.kit_id == kit["id"]:
            return
        if not kit.get("available", True):
            self.toast(kit.get("missing_hint") or "not installed", 4000)
            return
        if user_tap and self.settings.get("startup_sound_stop_on_tap", False):
            self.stop_startup_sound()
        self.router.all_notes_off()
        self.router.set_map(kit.get("midi_map"), kit.get("type", "drums"))
        self._sync_looper_kit(kit)
        by_type = self.settings.setdefault("last_kit_by_type", {})
        if by_type.get(kit.get("type", "drums")) != kit["id"]:
            by_type[kit.get("type", "drums")] = kit["id"]
            config.save_settings(self.settings)
        self.visualizer.set_visual_map(kit.get("visual_map"))
        self.browser.show_banner("")
        if kit.get("type", "drums") != self.mode:
            self.mode = kit.get("type", "drums")
            self.apply_mode()
        # a plugin window only for a tap of yours: the automatic loads (start-up, a tab's last sound, MIDI program
        # changes) never open one, so a crash in a plugin window cannot repeat itself at every start
        want_ui = (user_tap and self.wants_plugin_window(kit)) if show_ui is None else (show_ui and kit.get("engine") == "carla")
        if want_ui:
            if self.plugin_window.active and self.engine.ui_shown:
                self.engine.save_plugin_state()            # the previous plugin keeps what was changed in its window
            self.open_plugin_window(kit, minutes=int(self.settings.get("plugin_ui_minutes", 5)))
            return
        if self.plugin_window.active:
            self.plugin_window.release()                   # a preset without a window: SoundJam is visible again
        if self.engine.start_kit(kit):
            self.router.send_preset_change(kit.get("midi_map"))
            self._preset_sent_for = (kit["id"], self.status.pid)
            self.toast(f"{kit['name']}")

    def reload_kits(self, show: bool = True) -> None:
        self.kits = config.load_kits()
        self.apply_mode(save=False)
        self.toast(f"{len(self.kits)} presets loaded")
        if show:
            self.show_page("kits")

    def apply_master_fx(self, restart: bool = True) -> None:
        """Rebuild master.carxp from settings; restart=True swaps the rack (gapless), False only writes the file
        for the next start because the running rack was already updated live."""
        def run() -> None:
            path, note = fxchain.build_master_chain(self.settings)
            if path is None and fxchain.master_is_on(self.settings) and note not in ("off", ""):
                log.warning("master fx: %s", note)
            if restart or (path is None) != (not fxchain.master_is_on(self.settings)):
                self.engine.set_master_fx("master" if path is not None else "off")
            else:
                self.settings["master_fx"] = "master" if path is not None else "off"
        threading.Thread(target=run, name="master-fx", daemon=True).start()
        self.update_top()

    @Slot(object)
    def on_engine_status(self, st: EngineStatus) -> None:
        self.status = st
        if self.plugin_window.kit is not None and not self.engine.ui_shown and not st.state.busy:
            self.plugin_window.release()                   # closed elsewhere (crash restart, stop): bar down
            QTimer.singleShot(1500, self.raise_window)
        title = st.kit_name or "" if st.state != EngineState.IDLE else ""
        self.visualizer.set_title(title)
        self.keys_visualizer.set_title(title)
        if st.state == EngineState.RUNNING and st.kit_id and (st.kit_id, st.pid) != self._preset_sent_for:
            kit = next((k for k in self.kits if k["id"] == st.kit_id), None)
            if kit is not None:
                QTimer.singleShot(150, lambda: self.router.send_preset_change(kit.get("midi_map")))
            self._preset_sent_for = (st.kit_id, st.pid)
        if st.state == EngineState.RUNNING and self.tracks.started and (st.kit_id, st.pid) != self._links_sent_for:
            self._links_sent_for = (st.kit_id, st.pid)
            threading.Thread(target=self.tracks.apply_links, name="tracks-links", daemon=True).start()
        if st.state in (EngineState.RUNNING, EngineState.FAILED):
            self._splash(1.0, "Ready")
        elif st.state.busy and st.kit_name:
            self._splash(0.75, f"Loading {st.kit_name}")
        loading = st.kit_id if st.state.busy else None
        active = st.kit_id if st.state == EngineState.RUNNING else None
        failed = st.kit_id if st.state == EngineState.FAILED else None
        self.browser.set_states(active, loading, failed)
        self._update_chain_panel(st)
        if st.state == EngineState.FAILED:
            self.browser.show_banner(f"✕ {st.kit_name}: {st.detail}")
        elif st.state == EngineState.RUNNING and st.warning:
            self.browser.show_banner(f"⚠ {st.warning}")
        else:
            self.browser.show_banner("")
        self.update_top()
        key = (st.state, st.kit_id, st.sink_name, st.warning)
        if self.pages.currentIndex() == 3 and key != getattr(self, "_settings_refresh_key", None):
            self._settings_refresh_key = key          # not on every "Loading 12s" tick: refresh() rebuilds buttons
            self.settings_page.refresh()

    def on_sinks(self, _sinks) -> None:
        self._splash(0.45, "Audio ready")

    def _update_chain_panel(self, st: EngineStatus) -> None:
        """The guitar pane always shows a guitar path: the running rig, or the generic one while another preset plays."""
        kit = self.engine.current_kit
        if kit is None or kit.get("type") != "guitar":
            generic = [("pedal", "Pedals"), ("amp", "Amp head"), ("cab", "Cabinet"), ("fx", "Echo · Reverb")]
            self.chain_visualizer.set_chain("Guitar", generic, "Guitar in", "")
            if kit is None:
                self.chain_visualizer.set_status(MODE_IDLE["guitar"], False)
            else:
                self.chain_visualizer.set_status(f"{kit['name']} is playing · tap a pedal chain or rig", False)
            self.chain_visualizer.set_plugin_button(None)
            self.chain_visualizer.set_capture_button(None)
            return
        blocks: list = []
        note = ""
        engine = kit.get("engine")
        path = config.expand_path(kit.get("path")) if engine == "carla-rack" else None
        if path and os.path.exists(path):
            blocks = ChainVisualizer.blocks_from_carxp(path)
        elif path:
            found = config.find_chain(path)
            blocks = ChainVisualizer.blocks_from_carxp(str(found)) if found else []
        elif engine == "carla":
            if "tone3000" in (str(kit.get("path", "")) + kit["name"]).lower():
                blocks, note = tone3000.rig_for_kit(kit)          # pedal -> head -> cab from the saved rig
            else:
                blocks = [("plugin", kit["name"])]
        fx = kit.get("fx") or ("master" if fxchain.master_is_on(self.settings) else None)
        if fx:
            chain = config.find_chain(str(fx))
            if chain:
                blocks += ChainVisualizer.blocks_from_carxp(str(chain))
        src = "Guitar in" if kit.get("audio_in") else ("MIDI in" if kit.get("type") != "guitar" else "Input")
        self.chain_visualizer.set_chain(kit.get("short") or kit["name"], blocks or ["(chain)"], src, note)
        short = (kit.get("short") or kit["name"]).split(" NAM")[0].split(":")[0][:14]
        self.chain_visualizer.set_plugin_button(f"Open {short} window" if engine == "carla" else None)
        if kit.get("generated") == namlib.GENERATED:
            title = namlib.current_title(kit)
            self.chain_visualizer.set_capture_button("Capture: " + (title[:26] + "…" if len(title) > 27 else title) if title else "Capture…")
            if not note and (kit.get("nam") or {}).get("note"):
                note = str(kit["nam"]["note"])
                self.chain_visualizer.set_chain(kit.get("short") or kit["name"], blocks or ["(chain)"], src, note)
        else:
            self.chain_visualizer.set_capture_button(None)
        if st.state == EngineState.RUNNING:
            self.chain_visualizer.set_status(st.warning or f"Playing {st.detail}", not st.warning)
        else:
            self.chain_visualizer.set_status(st.detail, False)

    def pick_capture(self) -> None:
        """Generated NAM presets: put another file from the Library's Guitar folder into the preset's capture slot
        (the same kind of gear: pedals for a pedal preset, amps and rigs for an amp one) and reload it."""
        kit = self.engine.current_kit
        if kit is None or kit.get("generated") != namlib.GENERATED:
            return
        caps = namlib.scan(library.library_dir(self.settings) / "Guitar")
        choices = namlib.choices_for(kit, caps)
        if not choices:
            self.toast("No captures of that kind in the Library's Guitar folder", 5000)
            return
        current = next((b.get("file") for b in (kit.get("nam") or {}).get("blocks") or [] if b.get("kind") == "nam"), None)
        opts = [((c.title[:44] + "…" if len(c.title) > 45 else c.title), str(c.path)) for c in choices]
        key = ListDialog.pick(self, f"Capture for {kit['name']}", opts, str(current) if current else None)
        if key is None or key == str(current):
            return
        cap = next((c for c in choices if str(c.path) == key), None)
        if cap is None:
            return
        entry = namlib.swap_capture(config.KITS_FILE, kit["id"], cap)
        if entry is None:
            self.toast("Could not change the capture (the preset is not in kits.json)", 5000)
            return
        self.kits = config.load_kits()
        new_kit = next((k for k in self.kits if k["id"] == kit["id"]), None)
        if new_kit is None:
            return
        self.toast(f"{kit['name']}: now {cap.title}", 5000)
        self.select_kit(new_kit, user_tap=False)
        self.engine.start_kit(new_kit, force=True)          # the rack file / state changed under the same name

    @Slot(str)
    def on_midi_status(self, text: str) -> None:
        self.update_top()

    def _midi_tap(self) -> None:
        names = [n.split(":")[0] for n in self.router.input_names]
        if names:
            self.toast("MIDI connected: " + ", ".join(dict.fromkeys(names)), 5000)
        else:
            self.toast("Looking for a MIDI device… plug the Titan or the keyboard into USB (Settings → MIDI input picks one)", 6000)

    # ---- Wi-Fi -----------------------------------------------------------
    def read_wifi(self) -> None:
        """The signal icon and the Settings row, read off the UI thread (iw can take a moment)."""
        if self._wifi_reading:
            return
        self._wifi_reading = True

        def work() -> None:
            try:
                st = wifi.quick_status()
            except Exception as exc:  # noqa: BLE001
                log.warning("wifi status failed: %s", exc)
                st = {"kind": "none"}
            self.wifi_read.emit(st)
        threading.Thread(target=work, name="wifi-status", daemon=True).start()

    def _apply_wifi(self, st: dict) -> None:
        self._wifi_reading = False
        self.wifi_status = st
        self.wifi_icon.set_state(st)
        if self.pages.currentIndex() == self.page_index["settings"]:
            self.settings_page.r_wifi.set_value(wifi.describe(st))

    def wifi_setup(self) -> None:
        """Settings → Wi-Fi: the networks in range, a password typed on the screen, the join with its outcome."""
        if self.pages.currentIndex() != self.page_index["settings"]:
            self.show_page("settings")
        run_dialog(WifiDialog(self))
        self.read_wifi()

    def join_wifi(self, ssid: str, password: str, show: bool = True) -> None:
        """Join as a background job (its dialog shows the progress and the outcome; Close keeps it going)."""
        msgs = dict(wifi.JOIN_MESSAGES)
        msgs[0] = f"Connected to {ssid}."
        job = self.start_job("wifi", f"Joining {ssid}", wifi.join_argv(ssid, password), msgs, on_done=lambda _code: self.read_wifi())
        if job is not None and show:
            self.show_job()

    def update_top(self) -> None:
        st = self.status
        engine = ENGINE_LABELS.get(st.engine, st.engine)
        if st.state == EngineState.IDLE:
            txt = MODE_IDLE.get(self.mode, "Tap a preset")
        elif st.state == EngineState.RUNNING:
            # the preset name lives in the side panel (and above the kit/keyboard); the top bar stays clean
            txt = "" if self.settings.get("show_visualizer", True) else f"{st.kit_name} · {engine} {st.detail}"
        elif st.state == EngineState.FAILED:
            txt = f"{st.kit_name} · {engine} · failed"
        else:
            txt = f"{st.kit_name} · {engine} · {st.detail}"
        self.midi_icon.set_inputs(self.router.input_names)   # the socket blinks until a device is connected
        self._status_text = txt
        self.status_lbl.set_full(txt)                        # elided to the room left, blank when that is only a stub
        frames = self.settings.get("latency_frames", 128)
        ms = frames / self.settings.get("sample_rate", 48000) * 1000
        self.lat_lbl.setText(f"{frames}·{ms:.1f}ms")
        label = fxchain.describe_master(self.settings)
        named = str(self.settings.get("master_fx", "off"))
        if label == "off" and named not in ("off", "", "master"):
            label = named[3:] if named.startswith("fx-") else named
        self.fx_btn.setText("FX" if label == "off" else "FX on")

    def _refresh_tabs(self) -> None:
        """The Loop / Record tab shows what the looper is doing, so it is visible from any page."""
        st = self.looper.state
        mark = "● " if st == loopermod.LoopState.RECORDING else ("▶ " if st.running else "")
        song = self.tracks.song
        which = "record" if song is not None and not song.is_loop else "loop"
        for key, base in (("loop", "Loop"), ("record", "Record")):
            self.tab_btns[key].setText((mark if key == which else "") + base)

    def update_stats(self) -> None:
        self._refresh_tabs()
        if psutil is None:
            return
        vm = psutil.virtual_memory()
        used_mb = (vm.total - vm.available) / (1024 * 1024)
        cpu = psutil.cpu_percent(None)                 # once per tick: a second call measures microseconds (100 %)
        self.ram_lbl.setText(f"RAM {used_mb:,.0f}MB {vm.percent:.0f}%")
        self.cpu_lbl.setText(f"CPU {cpu:.0f}%")
        temp = cpu_temperature()
        self.sys_text = f"RAM {used_mb:,.0f} MB ({vm.percent:.0f}%) · CPU {cpu:.0f}%"
        if temp is None:
            self.temp_lbl.setText("")
        else:
            self.temp_lbl.setText(f"{temp:.0f}°C")
            self.sys_text += f" · {temp:.0f} °C"
            band = "hot" if temp >= 85 else ("warm" if temp >= 72 else "cool")
            if band != self._temp_band:                # restyle only when the colour changes
                self._temp_band = band
                colour = {"hot": DANGER, "warm": "#ffd166", "cool": "#7ddc7d"}[band]
                self.temp_lbl.setStyleSheet(f"color: {colour}; font-weight: {'bold' if band != 'cool' else 'normal'};")
        if self.pages.currentIndex() == self.page_index["settings"]:
            self.settings_page.refresh_stats()

    # ---- volume ------------------------------------------------------------
    def sync_volume(self) -> None:
        """Read the output volume off the UI thread (wpctl can take seconds while PipeWire restarts)."""
        if self._slider_busy or self.status.state.busy or getattr(self, "_vol_reading", False):
            return
        self._vol_reading = True

        def read():
            try:
                vol, muted = pw.get_volume()
            except Exception:  # noqa: BLE001
                vol, muted = None, False
            finally:
                self._vol_reading = False
            if vol is not None:
                self.volume_read.emit(float(vol), bool(muted))

        threading.Thread(target=read, name="volume-read", daemon=True).start()

    @Slot(float, bool)
    def _apply_volume(self, vol: float, muted: bool) -> None:
        if self._slider_busy:
            return
        self.slider.blockSignals(True)
        self.slider.setValue(int(round(vol * 100)))
        self.slider.blockSignals(False)
        self._muted = bool(muted)
        self.vol_lbl.setText("MUTE" if muted else f"{int(round(vol * 100))}%")
        self.vol_icon.set_muted(bool(muted))
        self.vol_icon.set_level(self.slider.value())

    def toggle_mute(self) -> None:
        """The speaker icon: mute / unmute the output (the volume stays where it is)."""
        self._muted = not self._muted
        self.vol_icon.set_muted(self._muted)
        self.vol_lbl.setText("MUTE" if self._muted else f"{self.slider.value()}%")
        muted = self._muted

        def work() -> None:
            try:
                pw.set_mute(muted)
            except Exception as exc:  # noqa: BLE001
                log.warning("mute failed: %s", exc)
        threading.Thread(target=work, name="mute", daemon=True).start()
        self.toast("Muted" if muted else "Sound on", 1500)

    def _slider_changed(self, value: int) -> None:
        self.vol_lbl.setText(f"{value}%")
        self.vol_icon.set_level(self.slider.value())
        if not self._slider_busy:
            pw.set_volume(value / 100.0)
        if self._muted and value > 0:                  # moving the slider while muted means "I want to hear it"
            self.toggle_mute()

    def _slider_released(self) -> None:
        self._slider_busy = False
        pw.set_volume(self.slider.value() / 100.0)

    def nudge_volume(self, direction: int) -> None:
        step = int(round(float(self.settings.get("volume_step", 0.05)) * 100))
        v = max(0, min(100, self.slider.value() + direction * step))
        self.slider.setValue(v)

    # ---- actions -----------------------------------------------------------
    def restart_audio(self) -> None:
        res = ConfirmDialog.ask(self, "Restart audio?",
                                "Stops the sampler, restarts PipeWire and reloads the preset.\n"
                                "Use it if sound disappears or crackles after a USB re-plug.",
                                [("Restart Audio", "yes", "accent"), ("Cancel", "no", None)])
        if res == "yes":
            self.click.stop()            # fluidsynth / jalv survive a PipeWire restart as deaf zombies: restart them too
            self.tuner.stop()
            self.engine.restart_audio()
            self.show_page("kits")

    @Slot(dict)
    def on_update_check(self, res: dict) -> None:
        behind = int(res.get("behind", 0)) if res.get("ok") else 0
        self.gear_badge.setVisible(bool(behind))
        self.settings_page.show_update_state(res)
        key = f"{res.get('remote')}:{behind}"
        if getattr(self, "_update_after_check", False):   # the Software update row: a fresh look first, then the question
            self._update_after_check = False
            self._update_toast_pending = False
            if behind:
                self._update_announced = key
                self.update_system()
            elif res.get("ok"):
                self.toast(f"Already the newest version ({updates.version_string()})", ms=5000)
            else:
                self.toast(f"Could not reach GitHub: {res.get('error') or 'offline'} - Settings → Wi-Fi", ms=6000)
            return
        if behind and self._update_announced != key:
            self._update_announced = key
            self.toast(f"Update available: {behind} new change{'s' if behind != 1 else ''} · Settings → Update now", ms=6000)
        elif self._update_toast_pending:
            self.toast("Up to date" if res.get("ok") else f"Could not check: {res.get('error')}", ms=4000)
        self._update_toast_pending = False

    def check_updates(self) -> None:
        self._update_toast_pending = True
        self.toast("Checking GitHub…")
        self.updates.check_now()

    # ---- touch watchdog --------------------------------------------------------
    @staticmethod
    def has_touch_screen() -> bool:
        """Does the app have a touch screen (the compositor / X server handed one to Qt)?"""
        try:
            from PySide6.QtGui import QInputDevice
            return any(d.type() == QInputDevice.DeviceType.TouchScreen for d in QInputDevice.devices())
        except Exception:  # noqa: BLE001
            return True

    TOUCH_REPLUG_MAX = 3            # attempts per start ...
    TOUCH_REPLUG_WINDOW_S = 120     # ... within the first two minutes: the boot-time deaf panel, nothing else

    def _touch_watchdog(self) -> None:
        """Every five seconds after start: no touch screen known to the app -> a software replug of the panel's
        USB touch controller (root helper). Bounded to a few tries in the first minutes, so a panel that works
        but presents itself differently is never replugged behind the player's back."""
        if self.windowed or config.DEMO or not sys.platform.startswith("linux"):
            return
        if self.has_touch_screen():
            if self._touch_replugs:
                log.info("touch screen present again after %d replug(s)", self._touch_replugs)
                self.touch_note = f"touch screen came back after {self._touch_replugs} USB replug(s)"
                self._touch_replugs = 0
            self.touch_timer.stop()                     # it is there: nothing more to watch
            return
        if self._touch_busy:
            return
        if self._touch_replugs >= self.TOUCH_REPLUG_MAX or time.monotonic() - self._started_at > self.TOUCH_REPLUG_WINDOW_S:
            self.touch_timer.stop()
            if self._touch_replugs:
                self.touch_note = f"no touch screen for the app after {self._touch_replugs} USB replug(s): cable / hub / port?"
            return
        self._touch_busy = True
        self._touch_replugs += 1
        n = self._touch_replugs

        def work() -> None:
            try:
                r = subprocess.run(["sudo", "-n", "/usr/local/bin/soundjam-touchreset"], capture_output=True, text=True, timeout=20)
                out = (r.stdout or r.stderr).strip().splitlines()
                log.warning("no touch screen for the app: USB replug %d -> %s", n, out[-1] if out else r.returncode)
                self.touch_note = f"no touch screen seen: USB replug tried {n} time(s)"
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("touch replug failed: %s", exc)
            finally:
                self._touch_busy = False
        threading.Thread(target=work, name="touch-replug", daemon=True).start()

    # ---- self-healing ----------------------------------------------------------
    def _display_tick(self) -> None:
        """Every 10 s: a display connector that reports itself gone is re-detected (a few times an hour at most),
        the way the touch panel gets replugged."""
        try:
            action = self._display_watch.observe(recovery.connectors())
        except Exception as exc:  # noqa: BLE001
            log.debug("display watch: %s", exc)
            return
        if not action:
            return
        what, _, name = action.partition(" ")
        if what == "back":
            recovery.note("screen", f"display {name} is back")
            self.toast("The screen came back by itself", 4000)
            return
        recovery.note("screen", f"display {name} reports 'disconnected': re-detecting it and replugging the touch panel")
        self.screen_reset(quiet=True)

    def screen_reset(self, quiet: bool = False) -> None:
        """Re-init the screen: display connectors re-detected, the touch controller replugged, the X11 output
        cycled. Settings -> Touch screen, the System check, and the display watch use it."""
        if not quiet:
            self.toast("Re-initialising the screen…", 3000)

        def work() -> None:
            msg = recovery.screen_reset()
            recovery.note("screen", "re-init: " + msg)
            self.tracks_message.emit("Screen re-init: " + msg[:120])
        threading.Thread(target=work, name="screen-reset", daemon=True).start()

    def _quiet_minutes(self) -> None:
        """Ten minutes without a crash: the crash episode (safe mode, the handler's round count) is over."""
        if recovery.mark_healthy():
            self.safe_mode = None
            enginemod.SAFE_MODE = False
            self.toast("Ten quiet minutes: safe mode is off. The last preset and the effects come back at the next start.", 7000)

    def leave_safe_mode(self) -> None:
        if recovery.leave_safe_mode():
            self.safe_mode = None
            enginemod.SAFE_MODE = False
            self.toast("Safe mode is off: the last preset and the effects come back at the next start", 6000)
        else:
            self.toast("Safe mode was not on")
        if self.pages.currentIndex() == self.page_index.get("health"):
            self.health_page.run()

    # ---- crash loop guard ----------------------------------------------------
    RUN_MARKER = "running"

    def _check_unclean_start(self) -> bool:
        """A marker file lives while the app runs and goes at a clean close. Finding it at start means the last
        run died (or the compositor took it down): the risky conveniences stay off for this run."""
        try:
            marker = config.CONFIG_DIR / self.RUN_MARKER
            unclean = marker.exists()
            config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        except OSError:
            return False
        if unclean:
            log.warning("the previous run did not end cleanly: plugin windows stay closed this time")
        return unclean

    def _clear_run_marker(self) -> None:
        try:
            (config.CONFIG_DIR / self.RUN_MARKER).unlink(missing_ok=True)
        except OSError:
            pass

    # ---- background jobs ---------------------------------------------------
    def start_job(self, kind: str, title: str, argv: list[str], messages: dict[int, str], on_done=None,
                  stoppable: bool = True) -> "Job | None":
        """Run a maintenance command in the background (one at a time). Returns None when another job runs."""
        if self.job is not None and self.job.running:
            self.toast("Still busy: " + self.job.title + " - it shows under Settings", 4000)
            return None
        job = Job(kind, title, argv, messages, stoppable, self)
        self.job = job
        job.changed.connect(self._job_changed)
        job.done.connect(lambda code: self._job_done(job, code, on_done))
        self._job_tick()
        return job

    def run_job(self, kind: str, title: str, argv: list[str], messages: dict[int, str], on_done=None,
                stoppable: bool = True) -> None:
        job = self.start_job(kind, title, argv, messages, on_done, stoppable)
        if job is not None:
            self.show_job()

    def show_job(self) -> None:
        if self.job is not None:
            run_dialog(JobDialog(self, self.job))

    def job_running(self, kind: str | None = None) -> bool:
        return self.job is not None and self.job.running and (kind is None or self.job.kind == kind)

    def _job_changed(self) -> None:
        if not self._job_refresh.isActive():
            self._job_refresh.start()

    def _job_tick(self) -> None:
        running = self.job_running()
        self.gear_badge.setStyleSheet(f"background: {'#ffffff' if running else ACCENT}; border-radius: {D.px(6)}px; border: 1px solid {BG};")
        self.gear_badge.setVisible(running or self._update_toast_pending)
        if self.pages.currentIndex() == self.page_index["settings"]:
            self.settings_page.refresh_jobs()

    def _job_done(self, job: "Job", code: int, on_done) -> None:
        if on_done is not None:
            try:
                on_done(code)
            except Exception as exc:  # noqa: BLE001
                log.warning("job %s on_done failed: %s", job.kind, exc)
        self.toast(f"{job.title}: {job.message()}", 6000)
        self._job_tick()

    def download_kits(self, on_done=None) -> None:
        """Settings / System check: fetch every free kit and install every vendor plugin a preset still misses."""
        if self.job_running("kits"):
            self.show_job()
            return
        items = health.missing_downloads(list(self.kits))
        if not items:
            self.toast("Every free kit and plugin is already here")
            return
        flags = [f for f, _l, _s in items]
        script = config.APP_DIR.parent / "scripts" / "get-kits.sh"
        argv = ["env", f"APP_DIR={config.APP_DIR}", f"SRC_DIR={config.APP_DIR.parent}", "bash", str(script)] + flags
        if config.DEMO or sys.platform.startswith("win"):
            argv = [sys.executable, "-c", "import time\n"
                    "print('(demo) would run: get-kits.sh " + " ".join(flags) + "')\n"
                    "for i in range(0, 101, 20):\n"
                    "    print('PROGRESS %d Salamander drums: %d of 350 MB · 4.2 MB/s · %d s left' % (i, i * 350 // 100, (100 - i)), flush=True); time.sleep(0.4)\n"
                    "print('done')"]

        def finished(code: int) -> None:
            if code == 0:
                self.reload_kits(show=False)
            if on_done is not None:
                on_done(code)

        self.run_job("kits", "Downloading " + health.describe_downloads(items), argv,
                     {0: "Done: the new kits and plugins are in their lists.",
                      130: "Stopped. What was downloaded so far resumes next time.",
                      143: "Stopped. What was downloaded so far resumes next time.",
                      -1: "Not everything arrived: check the network (Settings → System check) and run it again; "
                          "partial downloads resume."},
                     on_done=finished)

    # ---- crash reports to the developer --------------------------------------
    def share_report(self, kind: str = "manual", note: str = "", why: str = "", link: bool | None = None) -> bool:
        """Share the crash report + logs over the internet (reports.py): a file in the private GitHub repository
        the instrument made, or - not connected yet, no gh tool - by a public link shown on the screen. Asks which
        when there is a choice. True = sharing started."""
        st = reports.status()
        if link is None and not st["connected"] and not reports.FAKE_REMOTE:
            options = [("Public link now: the address shows here, tell it to the developer", "link")]
            if st["gh"]:
                options.insert(0, ("Connect GitHub once: private, and automatic after every crash", "gh"))
            key = ListDialog.pick(self, "How should the report reach the developer?", options)
            if key is None:
                return False
            if key == "gh":
                self.connect_reports(then_share=(kind, note))
                return False
            link = True
        if self._share_busy:
            self.toast("Still sharing the previous report…")
            return False
        self._share_busy = True
        settings = dict(self.settings)

        def work() -> None:
            try:
                ok, msg = reports.share_link(settings, kind, note) if link else reports.send(settings, kind, note, why)
            except Exception as exc:  # noqa: BLE001
                log.exception("sharing a report failed")
                ok, msg = False, f"Could not share the report: {exc}"
            self.report_shared.emit(ok, msg)
        threading.Thread(target=work, name="share-report", daemon=True).start()
        return True

    def auto_share(self) -> None:
        """By itself: after a crash (the previous run died, the crash handler's record, a traceback or a bad exit
        in the log) a report is captured and sent, at most one per 10 minutes; reports that waited offline go too."""
        st = reports.status()
        if self._share_busy or not st["connected"]:
            return
        auto = bool(self.settings.get("share_auto", True))
        if not auto and not st["outbox"]:
            return
        self._share_busy = True
        settings, unclean = dict(self.settings), self.unclean_start

        def work() -> None:
            try:
                if auto:
                    ok, msg = reports.auto_send(settings, unclean)
                else:
                    sent, err = reports.flush()
                    ok, msg = bool(sent), (f"Shared {len(sent)} waiting report{'s' if len(sent) != 1 else ''}" if sent else err)
            except Exception as exc:  # noqa: BLE001
                log.exception("automatic report failed")
                ok, msg = False, str(exc)
            self.report_shared.emit(ok, msg if (ok or msg.startswith("Saved")) else "")   # quiet when there was nothing to do
        threading.Thread(target=work, name="share-auto", daemon=True).start()

    def _on_report_shared(self, ok: bool, msg: str) -> None:
        self._share_busy = False
        if msg:
            self.toast(msg, 15000 if "link" in msg else 6000)
        if self.pages.currentIndex() == self.page_index.get("settings"):
            self.settings_page.refresh()

    def connect_reports(self, then_share: tuple | None = None) -> None:
        """GitHub's device login on the panel: a code to type on the phone, then the private repository is made."""
        if self.job_running("share-connect"):
            self.show_job()
            return
        argv = [sys.executable, str(config.APP_DIR / "reports.py"), "connect"]

        def finished(code: int) -> None:
            self.settings_page.refresh()
            if code == 0 and then_share:
                self.share_report(*then_share)
        self.run_job("share-connect", "Connect GitHub for crash reports", argv,
                     {0: "Connected. Crash reports now reach the developer by themselves.",
                      1: "Not connected: GitHub did not finish the login (the lines above say why). Try again, or Share by link.",
                      5: "The GitHub tool is not installed yet: Software update installs it. Meanwhile Share by link works.",
                      6: "No internet connection right now: Settings → Wi-Fi, then try again.",
                      130: "Stopped.", 143: "Stopped.", -1: "Not connected - see the lines above."},
                     on_done=finished)

    def disconnect_reports(self) -> None:
        self.toast(reports.disconnect(), 6000)
        self.settings_page.refresh()

    def update_or_check(self) -> None:
        """The Software update row: always look at GitHub first (a check from an hour ago may miss the newest
        version), then ask with the live count - or say that this is already the newest."""
        if self.job_running("update"):
            self.show_job()
            return
        self._update_after_check = True
        self.toast("Checking GitHub for a newer version…")
        self.updates.check_now()

    def update_system(self) -> None:
        last = self.updates.last or {}
        lines = "\n".join("• " + s for s in (last.get("subjects") or [])[:3])
        intro = (f"{last.get('behind')} new change{'s' if last.get('behind') != 1 else ''}:\n{lines}\n\n"
                 if last.get("ok") and last.get("behind") else "")
        res = ConfirmDialog.ask(self, "Update SoundJam?",
                                intro + "Downloads the newest version, reinstalls it and restarts the screen.\n"
                                "Takes a few minutes; the sound stops while it restarts.",
                                [("Update now", "yes", "accent"), ("Cancel", "no", None)])
        if res != "yes":
            return
        argv = ["sudo", "-n", "/usr/local/bin/soundjam-update"]
        if config.DEMO:
            argv = [sys.executable, "-c", "import time\nprint('(demo) git pull'); time.sleep(0.4)\n"
                                          "print('Already up to date: 0ff78a8 SoundJam (demo)')\nraise SystemExit(3)"]
        self.run_job("update", "Updating SoundJam", argv,
                     {0: "Updated. SoundJam restarts in a moment…", 3: "Already up to date.",
                      -1: "Update failed. Is the network up? The log above says why."}, stoppable=False)

    def import_usb(self) -> None:
        argv = ["sudo", "-n", "/usr/local/bin/soundjam-usb"]
        if config.DEMO:
            argv = [sys.executable, "-c", "print('(demo) looking for USB sticks...')\nraise SystemExit(4)"]
        if self.job_running("usb"):
            self.show_job()
            return
        self.run_job("usb", "Importing from the USB stick", argv,
                     {0: "Copied. New items show up within a minute.",
                      4: "No USB stick with Drums / Keys / Guitar / Plugins folders found.",
                      130: "Stopped. Run it again to copy the rest.", 143: "Stopped. Run it again to copy the rest.",
                      -1: "Import failed - the log above says why."},
                     on_done=lambda code: self.library.rescan() if code == 0 else None)

    PLUGIN_WINDOW_MINUTES = (2, 5, 15)

    def wants_plugin_window(self, kit: dict | None) -> bool:
        """Settings -> 'Open plugin windows': every tap on a plugin preset opens its own window. Never after an
        unclean start (a crash loop must not reopen what crashed), and never without a display."""
        return bool(kit and kit.get("engine") == "carla" and self.settings.get("plugin_ui_auto", False)
                    and not self.unclean_start and not self.safe_mode and os.environ.get("DISPLAY"))

    def open_plugin_window(self, kit: dict | None = None, minutes: int | None = None) -> None:
        """The plugin's own window (TONE3000 rig builder, Decent Sampler browser, a drum plugin's mixer) over the
        kiosk UI. With the plugin bar (− / + / Back drawn above it) the window stays until Back; without a bar it
        closes by itself after `minutes` (asked when not given). Either way the plugin's state is kept."""
        kit = kit or self.engine.current_kit
        if kit is None or kit.get("engine") != "carla":
            self.toast("Load a plugin preset first (TONE3000, Decent Sampler, AVL drums…)")
            return
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not config.DEMO:
            self.toast("Plugin windows need the rebuilt Cage screen system (Settings → System check, the 'plugin windows' row); "
                       "Software update builds it", 7000)
            return
        if minutes is None and not plugin_window.bar_possible():
            choice = ConfirmDialog.ask(
                self, "Open the plugin's own window?",
                "It covers the whole screen, and the touch panel has no way to close it. SoundJam takes the screen "
                "back by itself after the time you pick, keeping the plugin's settings.",
                [(f"{m} min", str(m), "big") for m in self.PLUGIN_WINDOW_MINUTES] + [("Cancel", "cancel", "big")])
            if not choice or choice == "cancel":
                return
            minutes = int(choice)
        if minutes is None:
            minutes = int(self.settings.get("plugin_ui_minutes", 5))
        how = self.plugin_window.open(kit, minutes, sub=self._kit_position(kit))
        demo = "(demo) " if config.DEMO else ""
        if how == "bar":
            self.toast(f"{demo}Opening {kit['name']}… − / + switch presets, Back returns", 5000)
        elif how == "timer":
            self.toast(f"{demo}Opening {kit['name']}… SoundJam comes back by itself in {minutes} min", 6000)

    def plugin_window_open(self) -> bool:
        return self.plugin_window.active

    def close_plugin_window(self) -> None:
        """Take the screen back: the plugin's state is saved, the preset restarts without its window and the
        compositor shows SoundJam again (plus a re-map of our window, in case anything else is on top)."""
        if self.plugin_window.close("back"):
            self.toast("Plugin window closed, its settings are kept", 4000)

    def _kit_siblings(self, kit: dict) -> list[dict]:
        kind = kit.get("type", "drums")
        return [k for k in self.kits if k.get("type", "drums") == kind and k.get("available", True) and not k.get("hidden")]

    def _kit_position(self, kit: dict) -> str:
        sib = self._kit_siblings(kit)
        ids = [k["id"] for k in sib]
        return f"{ids.index(kit['id']) + 1} of {len(sib)}" if kit["id"] in ids else ""

    def step_kit(self, d: int) -> None:
        """− / + on the plugin bar: the neighbouring preset of the same library (wrapping), its window opened
        when it has one, plain otherwise (then SoundJam is visible again)."""
        kit = self.engine.current_kit or self.plugin_window.kit
        if kit is None:
            return
        sib = self._kit_siblings(kit)
        ids = [k["id"] for k in sib]
        if kit["id"] not in ids or len(sib) < 2:
            self.toast("No other preset in this library")
            return
        nxt = sib[(ids.index(kit["id"]) + d) % len(sib)]
        self.select_kit(nxt, user_tap=False, show_ui=True)

    def raise_window(self) -> None:
        """Ask to be on top again after a plugin window went away. Under the kiosk compositor the plugin window's
        disappearance already brings this window back (it shows the most recently mapped surface that is left), so
        only a polite raise is done here: re-creating the surface (hide + show) is the kind of operation that has
        crashed Cage 0.2.1 before, which takes the whole screen down with it."""
        self.raise_()
        self.activateWindow()

    def toggle_tuner(self) -> None:
        """Tuner on: the guitar pane shows the needle, fed from the guitar interface. Off: back to the rig."""
        if self.tuner.running:
            self.tuner.stop()
            self.vis_stack.setCurrentIndex(2)
            self.chain_visualizer.tuner_btn.setText("Tuner")
            return
        if not self.tuner.available:
            self.toast("Tuner needs pw-cat and numpy (setup.sh installs them)", 4000)
            return
        if self.tuner.start():
            self.vis_stack.setCurrentIndex(3)
            self.chain_visualizer.tuner_btn.setText("Tuner on")
        else:
            self.toast(self.tuner.error or "tuner could not start", 4000)

    def rescan_library(self) -> None:
        self.toast("Scanning the library…")
        self.library.rescan(force=True)

    @Slot(list)
    def on_library_imported(self, items: list) -> None:
        self.kits = config.load_kits()
        self.apply_mode(save=False)
        text = "; ".join(str(i) for i in items)
        self.toast("Library: " + (text[:70] + "…" if len(text) > 72 else text), ms=5000)

    @Slot(list)
    def on_library_failed(self, items: list) -> None:
        text = "; ".join(str(i) for i in items)
        self.toast("Library: " + (text[:70] + "…" if len(text) > 72 else text), ms=6000)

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
        self._clear_run_marker()
        self.plugin_window.shutdown()
        self.stop_startup_sound()
        self.looper.shutdown()
        self.tracks.shutdown()
        self.tuner.stop()
        self.engine.shutdown()
        self.router.stop()
        super().closeEvent(e)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.update_top()
        for overlay in (self.splash, self._wizard):
            if overlay is not None:
                try:
                    overlay.setGeometry(self.rect())
                    overlay.raise_()
                except RuntimeError:
                    pass
        if self.toast_lbl.isVisible():
            self.toast_lbl.move((self.width() - self.toast_lbl.width()) // 2, D.px(50))


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def main() -> int:
    global D
    faulthandler.enable()                  # a segfault in Qt still leaves the Python traceback in the journal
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
    if args.screenshot:
        import tempfile
        os.environ.setdefault("SOUNDJAM_LIBRARY_DIR", tempfile.mkdtemp(prefix="soundjam-shots-"))   # no recordings in the real Library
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
    if settings.get("hide_cursor", True) and not windowed:
        app.setOverrideCursor(Qt.CursorShape.BlankCursor)     # from the first frame, not after the window is up
    win = MainWindow(settings, windowed=windowed, splash=not args.no_splash)
    if windowed:
        win.resize(w, h)
        win.show()
    elif app.platformName().startswith("wayland"):
        # Cage 0.2.x (Ubuntu 26.04, wlroots 0.19) aborts with "Assertion `surface->initialized' failed" when a
        # client asks for fullscreen before its first commit, which is exactly what showFullScreen() does under
        # Qt Wayland. Cage maximises every window to the output anyway, so a frameless window at screen size is
        # the same thing without the crash (the kiosk also sets QT_WAYLAND_DISABLE_WINDOWDECORATION=1).
        win.setWindowFlags(win.windowFlags() | Qt.WindowType.FramelessWindowHint)
        win.resize(w, h)
        win.show()
    else:
        win.showFullScreen()
    win.apply_cursor()

    def end_presplash() -> None:
        """The launcher's splash picture (presplash.py) has done its job once our window is on screen; so has
        the intro song (startup_sound_stop_on_show)."""
        raw = os.environ.get("SOUNDJAM_PRESPLASH_PID", "")
        if raw.isdigit() and hasattr(signal, "SIGTERM"):
            try:
                os.kill(int(raw), signal.SIGTERM)
            except OSError:
                pass
        if win.splash is None and win.settings.get("startup_sound_follows_splash", True):
            win.stop_startup_sound()                    # no splash to follow: no song either
    QTimer.singleShot(1500, end_presplash)             # the app's own splash is on screen for sure by then: no black frame
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if hasattr(signal, "SIGTERM"):
        # close the window properly (engines, looper, tracks engine stopped) instead of a bare quit
        signal.signal(signal.SIGTERM, lambda *_: QTimer.singleShot(0, win.close))

    if args.screenshot:
        base = args.screenshot[:-4] if args.screenshot.lower().endswith(".png") else args.screenshot
        QTimer.singleShot(600, lambda: win.grab().save(base + "-splash.png"))

        def shoot_all():
            if win._wizard is not None:
                win.grab().save(base + "-calibration.png")
                win._wizard._finish(None)
            win.grab().save(base + ".png")
            longest = max((k.get("missing_hint") or "" for k in win.kits), key=len, default="")
            win.toast(longest or "not installed: soundjam kits --decentsampler  (Decent_Sampler-*-Linux-Static folder "
                      "in the Library's Plugins folder, vendor/Plugins or ~/Downloads)", 60000)
            QApplication.processEvents()
            win.grab().save(base + "-toast.png")
            print("toast geometry:", win.toast_lbl.geometry().getRect(), "window:", win.width(), win.height())
            win.toast_lbl.hide()
            win.browser.set_view("list")

            def keys_then_plugin():
                win.grab().save(base + "-list.png")
                win.browser.set_view("grid")
                win.set_mode("keys")
                QApplication.processEvents()
                win.grab().save(base + "-keys.png")
                plug = next((k for k in win.kits if k.get("engine") == "carla" and k.get("available", True)), None)
                if plug is not None:
                    win.select_kit(plug, user_tap=False)

            def run_steps(steps):
                if not steps:
                    return
                delay, fn = steps[0]
                QTimer.singleShot(delay, lambda: (fn(), run_steps(steps[1:])))

            def shot(name):
                return lambda: win.grab().save(f"{base}-{name}.png")

            def song_with_tracks():
                """Song mode with two short layers, so the trim bar and the track / bus dialogs have something to show."""
                win.show_page("record")
                import numpy as np
                import tracks as tr
                sess = win.tracks
                sess.new_song("song", "Kitchen demo")
                song = sess.song
                for name, inst, frames in (("Drums 1", "drums", 48000 * 6), ("Vocals", "mic", 48000 * 5)):
                    t = song.add_track(name, song.new_track_file(name), inst, frames=frames)
                    with tr.WavWriter(song.path_of(t)) as w:
                        w.write(np.zeros((frames, 2), np.float32))
                song.tracks[1].send_reverb, song.tracks[1].bus = 30, "b"
                song.buses["b"]["name"] = "Vocal bus"
                song.save()
                sess._apply_song(song)
                win.record_page.refresh()

            def dialog_shots():
                import tracks_ui
                song = win.tracks.song
                for name, dlg in (("trackdialog", lambda: tracks_ui.TrackDialog(win, win, win.tracks, song.tracks[1].id)),
                                  ("busdialog", lambda: tracks_ui.BusDialog(win, win, win.tracks, "b")),
                                  ("masterdialog", lambda: tracks_ui.MasterDialog(win, win, win.tracks)),
                                  ("options", lambda: tracks_ui.OptionsDialog(win, win.record_page)),
                                  ("source", lambda: tracks_ui.SourceDialog(win, win.tracks)),
                                  ("crash", lambda: tracks_ui.CrashReportDialog(win)),
                                  ("chain", lambda: tracks_ui.ChainDialog(win, win, "Drums 1: effects",
                                                                          [{"type": "eq", "low": 3}, {"type": "chorus"}, {"type": "comp", "on": False}],
                                                                          lambda items, save=True: None)),
                                  ("mix", lambda: tracks_ui.MixDialog(win, win.record_page)),
                                  ("keyboard", lambda: tracks_ui.TextDialog(win, "Track name", "Vocals"))):
                    d = dlg()
                    d.show()
                    QApplication.processEvents()
                    d.grab().save(f"{base}-{name}.png")
                    d.close()
                    d.deleteLater()

            run_steps([
                (300, lambda: (keys_then_plugin(), win.show_page("fx"))),
                (400, lambda: (shot("fx")(), win.show_page("monitor"))),
                (400, lambda: (shot("monitor")(), win.show_page("loop"), win.looper.set_time_signature(3, 4))),
                (600, lambda: (shot("loop")(), song_with_tracks())),
                (500, lambda: (shot("record")(), dialog_shots(), win.show_page("demos"))),
                (400, lambda: (shot("demos")(), win.show_page("tuner"))),
                (900, lambda: (shot("tuner")(), win.show_page("health"))),
                (2500, lambda: (shot("health")(), win.show_page("settings"))),
                (400, lambda: (shot("settings")(), print("minimum size:", win.minimumSizeHint().width(),
                                                         win.minimumSizeHint().height()), app.quit())),
            ])

        QTimer.singleShot(5000, shoot_all)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
