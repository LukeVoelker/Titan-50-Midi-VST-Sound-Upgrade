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
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QPointF, QProcess, QRectF, QSize, Qt, QTimer, Signal, Slot  # noqa: E402
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap, QPolygonF, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QListWidget,
    QListWidgetItem, QMainWindow, QPlainTextEdit, QPushButton, QScroller, QSizePolicy, QSlider, QStackedWidget,
    QStyle, QStyleOptionSlider, QVBoxLayout, QWidget,
)

import calibration  # noqa: E402
import click as clickmod  # noqa: E402
import config  # noqa: E402
import fxchain  # noqa: E402
import library  # noqa: E402
import looper as loopermod  # noqa: E402
import tone3000  # noqa: E402
import tuner as tunermod  # noqa: E402
import updates  # noqa: E402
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
MODE_LABELS = {"drums": "Drums", "keys": "Keys", "guitar": "Guitar", "live": "★"}
ALL_MODES = ("drums", "keys", "guitar", "live")      # live = the favourites, across the three libraries


def engine_label(kit: dict) -> str:
    """'sfizz', 'DrumGizmo', ... ; Carla presets show the plugin format (VST3 / LV2 / CLAP)."""
    if kit.get("engine") == "carla":
        return str(kit.get("plugin_format") or "plugin").upper()
    return ENGINE_LABELS.get(kit.get("engine"), str(kit.get("engine")))
MODE_IDLE = {"drums": "Tap a kit to load it", "keys": "Tap a sound to load it", "guitar": "Tap a pedal chain to load it",
             "live": "Tap a favourite"}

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

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._tap = False

    def _rects(self):
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        st = self.style()
        return (st.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self),
                st.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self))

    def _value_at(self, x: float) -> int:
        handle, groove = self._rects()
        span = max(1, groove.width() - handle.width())
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(),
                                              int(x) - groove.x() - handle.width() // 2, span)

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton and not self._rects()[0].contains(ev.position().toPoint()):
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
    """The volume label: a speaker whose sound waves follow the level (none when muted)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._level = 70
        self.setFixedSize(D.px(34), D.px(54))

    def set_level(self, level: int) -> None:
        level = max(0, min(100, int(level)))
        if level != self._level:
            self._level = level
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        s = min(w, h * 0.6)
        cx, cy = w * 0.42, h / 2
        ink = QColor(DIM if self._level == 0 else TEXT)
        p.setPen(QPen(ink, 1.6))
        p.setBrush(QColor(ink))
        p.drawRect(QRectF(cx - s * 0.42, cy - s * 0.16, s * 0.2, s * 0.32))
        cone = QPolygonF([QPointF(cx - s * 0.22, cy - s * 0.16), QPointF(cx + s * 0.02, cy - s * 0.4),
                          QPointF(cx + s * 0.02, cy + s * 0.4), QPointF(cx - s * 0.22, cy + s * 0.16)])
        p.drawPolygon(cone)
        p.setBrush(Qt.BrushStyle.NoBrush)
        waves = 0 if self._level == 0 else (1 if self._level < 34 else (2 if self._level < 67 else 3))
        for k, radius in enumerate((0.2, 0.36, 0.52)):
            p.setPen(QPen(QColor(ACCENT) if k < waves else QColor("#333333"), 1.8))
            p.drawArc(QRectF(cx + s * 0.02 - radius * s, cy - radius * s, 2 * radius * s, 2 * radius * s), -40 * 16, 80 * 16)
        if self._level == 0:
            p.setPen(QPen(QColor(DANGER), 2))
            p.drawLine(QPointF(cx + s * 0.1, cy - s * 0.2), QPointF(cx + s * 0.5, cy + s * 0.2))
            p.drawLine(QPointF(cx + s * 0.5, cy - s * 0.2), QPointF(cx + s * 0.1, cy + s * 0.2))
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
        text = f"{self.kit['name']}\n{engine}{suffix}"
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
        self.empty_text = "No presets in this library.\nEdit ~/.config/soundjam/kits.json,\nthen Settings → Reload kits."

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
        return f"{star}{kit['name']}    ·  {engine}{suffix}"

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


class CommandDialog(QDialog):
    """Runs a maintenance command (Update, Import USB stick) and shows its output, touch-sized."""

    def __init__(self, parent, title: str, argv: list[str], messages: dict[int, str], on_done=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.messages = messages
        self.on_done = on_done
        self.exit_code: int | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(D.px(16), D.px(12), D.px(16), D.px(12))
        lay.setSpacing(D.px(8))
        t = QLabel(title)
        t.setObjectName("heading")
        lay.addWidget(t)
        self.out = QPlainTextEdit()
        self.out.setObjectName("cmdlog")
        self.out.setReadOnly(True)
        self.out.setMaximumBlockCount(500)
        self.out.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        QScroller.grabGesture(self.out.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        lay.addWidget(self.out, 1)
        self.status = QLabel("Working…")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        self.close_btn = mk_button("Close", "big", self.accept)
        self.close_btn.setEnabled(False)
        lay.addWidget(self.close_btn)
        self.setFixedSize(D.px(720), D.px(420))
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        self.proc.setProgram(argv[0])
        self.proc.setArguments(argv[1:])
        self.proc.start()

    def _read(self) -> None:
        text = bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        if text:
            self.out.moveCursor(QTextCursor.MoveOperation.End)
            self.out.insertPlainText(text)
            self.out.moveCursor(QTextCursor.MoveOperation.End)

    def _error(self, _err) -> None:
        if self.exit_code is None and self.proc.state() == QProcess.ProcessState.NotRunning:
            self.out.appendPlainText(f"could not run {self.proc.program()}: {self.proc.errorString()}")
            self._finished(-1, QProcess.ExitStatus.CrashExit)

    def _finished(self, code: int, status) -> None:
        if self.exit_code is not None:
            return
        self._read()
        if status == QProcess.ExitStatus.CrashExit and code == 0:
            code = -1
        self.exit_code = code
        self.status.setText(self.messages.get(code) or self.messages.get(-1) or f"Finished (code {code})")
        self.close_btn.setEnabled(True)
        if self.on_done is not None:
            self.on_done(code)

    @staticmethod
    def run(parent, title: str, argv: list[str], messages: dict[int, str], on_done=None) -> int | None:
        d = CommandDialog(parent, title, argv, messages, on_done)
        d.exec()
        return d.exit_code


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
        self.lbl.setFixedWidth(D.px(74))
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


class FXPage(QWidget):
    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self._loading = False
        root = QVBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(8))
        head = QHBoxLayout()
        title = QLabel("Master FX  ·  echo → reverb")
        title.setObjectName("heading")
        head.addWidget(title)
        head.addStretch(1)
        self.note = QLabel("")
        self.note.setObjectName("stat")
        head.addWidget(self.note)
        root.addLayout(head)

        cols = QHBoxLayout()
        cols.setSpacing(D.px(10))
        echo_panel, el = self._panel("ECHO")
        self.echo_type = QComboBox()
        self.echo_type.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for key, label in fxchain.ECHO_TYPES:
            self.echo_type.addItem(label, key)
        self.echo_type.currentIndexChanged.connect(lambda _i: self._changed())
        el.addWidget(self.echo_type)
        self.echo_time = FXSlider("Time", 40, 1500, 10, lambda v: f"{int(v)} ms", self._changed)
        self.echo_fb = FXSlider("Feedback", 0, 90, 1, lambda v: f"{int(v)} %", self._changed)
        self.echo_mix = FXSlider("Mix", 0, 100, 1, lambda v: f"{int(v)} %", self._changed)
        for s in (self.echo_time, self.echo_fb, self.echo_mix):
            el.addWidget(s)
        el.addStretch(1)
        cols.addWidget(echo_panel, 1)
        rev_panel, rl = self._panel("REVERB")
        self.rev_type = QComboBox()
        self.rev_type.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for key, label in fxchain.REVERB_TYPES:
            self.rev_type.addItem(label, key)
        self.rev_type.currentIndexChanged.connect(lambda _i: self._changed())
        rl.addWidget(self.rev_type)
        self.rev_decay = FXSlider("Decay", 0.2, 10.0, 0.1, lambda v: f"{v:.1f} s", self._changed)
        self.rev_size = FXSlider("Size", 0, 100, 1, lambda v: f"{int(v)} %", self._changed)
        self.rev_mix = FXSlider("Mix", 0, 100, 1, lambda v: f"{int(v)} %", self._changed)
        for s in (self.rev_decay, self.rev_size, self.rev_mix):
            rl.addWidget(s)
        rl.addStretch(1)
        cols.addWidget(rev_panel, 1)
        root.addLayout(cols, 1)

        foot = QHBoxLayout()
        foot.setSpacing(D.px(8))
        foot.addWidget(mk_button("‹ Back", None, lambda: win.show_page("kits"), width=110))
        foot.addWidget(mk_button("Both off", None, self._all_off, width=120))
        self.hint = QLabel("Changes apply a second after you stop moving a slider; the sound keeps playing.")
        self.hint.setObjectName("stat")
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        foot.addWidget(self.hint, 1)
        root.addLayout(foot)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(800)
        self._debounce.timeout.connect(self.apply)

    @staticmethod
    def _panel(title: str) -> tuple[QFrame, QVBoxLayout]:
        panel = QFrame()
        panel.setObjectName("panel")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(D.px(12), D.px(8), D.px(12), D.px(8))
        lay.setSpacing(D.px(6))
        h = QLabel(title)
        h.setObjectName("heading")
        lay.addWidget(h)
        return panel, lay

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.load()

    def load(self) -> None:
        m = fxchain.master_settings(self.win.settings)
        self._loading = True
        self.echo_type.setCurrentIndex(max(0, self.echo_type.findData(m["echo"])))
        self.rev_type.setCurrentIndex(max(0, self.rev_type.findData(m["reverb"])))
        self.echo_time.set_value(m["echo_time_ms"])
        self.echo_fb.set_value(m["echo_feedback"])
        self.echo_mix.set_value(m["echo_mix"])
        self.rev_decay.set_value(m["reverb_decay"])
        self.rev_size.set_value(m["reverb_size"])
        self.rev_mix.set_value(m["reverb_mix"])
        self._loading = False
        self._refresh_note()

    def _refresh_note(self) -> None:
        kit = self.win.engine.current_kit
        if kit and kit.get("fx"):
            self.note.setText(f"'{kit['name']}' uses its own chain - master FX applies to the others")
        else:
            self.note.setText("now: " + fxchain.describe_master(self.win.settings))

    def _changed(self) -> None:
        if self._loading:
            return
        self._debounce.start()

    def _all_off(self) -> None:
        self.echo_type.setCurrentIndex(0)
        self.rev_type.setCurrentIndex(0)
        self._debounce.stop()
        self.apply()

    def apply(self) -> None:
        m = {
            "echo": self.echo_type.currentData(), "echo_time_ms": int(self.echo_time.value()),
            "echo_feedback": int(self.echo_fb.value()), "echo_mix": int(self.echo_mix.value()),
            "reverb": self.rev_type.currentData(), "reverb_decay": round(self.rev_decay.value(), 1),
            "reverb_size": int(self.rev_size.value()), "reverb_mix": int(self.rev_mix.value()),
        }
        self.win.settings["master"] = m
        self.win.settings["master_fx"] = "off"          # the generated chain supersedes named chains
        config.save_settings(self.win.settings)
        self.win.apply_master_fx()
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
        self.sink_panel, self.sink_box = self._panel("Audio output  (3.5 mm jack)")
        cols.addWidget(self.sink_panel, 2)
        self.midi_panel, self.midi_box = self._panel("MIDI input")
        cols.addWidget(self.midi_panel, 2)

        right = QFrame()
        right.setObjectName("panel")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        rl.setSpacing(D.px(4))
        h2 = QLabel("Latency @ 48 kHz")
        h2.setObjectName("heading")
        rl.addWidget(h2)
        lrow = QHBoxLayout()
        lrow.setSpacing(D.px(6))
        self.lat_btns: dict[int, ToggleButton] = {}
        for frames in config.LATENCY_CHOICES:
            ms = frames / s.get("sample_rate", 48000) * 1000
            b = ToggleButton(f"{frames} · {ms:.1f} ms", s["latency_frames"] == frames, kind="flat")
            b.setFixedHeight(D.px(36))
            b.clicked.connect(lambda _=False, f=frames: self._set_latency(f))
            self.lat_btns[frames] = b
            lrow.addWidget(b)
        rl.addLayout(lrow)
        orow = QHBoxLayout()
        orow.setSpacing(D.px(6))
        self.autoload = ToggleButton("Auto-load", s.get("autoload_last_kit", True), kind="flat")
        self.autoload.clicked.connect(lambda: self._flip("autoload_last_kit", self.autoload))
        self.cursor = ToggleButton("No cursor", s.get("hide_cursor", True), kind="flat")
        self.cursor.clicked.connect(lambda: (self._flip("hide_cursor", self.cursor), win.apply_cursor()))
        self.vis = ToggleButton("Visualiser", s.get("show_visualizer", True), kind="flat")
        self.vis.clicked.connect(lambda: (self._flip("show_visualizer", self.vis), win.apply_visualizer()))
        self.prog = ToggleButton("Prog→★", s.get("midi_program_favourites", True), kind="flat")
        self.prog.clicked.connect(lambda: self._flip("midi_program_favourites", self.prog))
        for b in (self.autoload, self.cursor, self.vis, self.prog):
            b.setFixedHeight(D.px(36))
            orow.addWidget(b)
        rl.addLayout(orow)
        def flat(text: str, slot) -> QPushButton:       # one-line action buttons: 36 px keeps six rows on 480 px
            b = mk_button(text, "flat", slot)
            b.setFixedHeight(D.px(36))
            return b
        trow = QHBoxLayout()
        trow.setSpacing(D.px(6))
        trow.addWidget(flat("Calibrate touch", lambda: win.start_calibration(first_run=False)))
        trow.addWidget(flat("Reset touch", win.reset_calibration))
        rl.addLayout(trow)
        self.lib_lbl = QLabel("")
        self.lib_lbl.setObjectName("stat")
        self.lib_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        rl.addWidget(self.lib_lbl)
        lib_row = QHBoxLayout()
        lib_row.setSpacing(D.px(6))
        lib_row.addWidget(flat("Rescan library", win.rescan_library))
        lib_row.addWidget(flat("Import USB stick", win.import_usb))
        rl.addLayout(lib_row)
        rl.addStretch(1)
        self.carla_save = flat("Save state", self._save_plugin)
        self.carla_reset = flat("Reset state", self._reset_plugin)
        self.carla_ui = flat("Plugin UI", self._show_plugin_ui)
        for b in (self.carla_save, self.carla_reset, self.carla_ui):
            b.setVisible(False)
        crow = QHBoxLayout()
        crow.setSpacing(D.px(6))
        crow.addWidget(self.carla_save)
        crow.addWidget(self.carla_reset)
        crow.addWidget(self.carla_ui)
        rl.addLayout(crow)
        cols.addWidget(right, 3)
        root.addLayout(cols, 1)

        foot = QHBoxLayout()
        foot.setSpacing(D.px(8))
        foot.addWidget(mk_button("‹ Kits", None, lambda: win.show_page("kits"), width=88))
        foot.addWidget(mk_button("Reload", None, win.reload_kits, width=88))
        foot.addWidget(mk_button("Restart Audio", "danger", win.restart_audio, width=140))
        self.update_btn = mk_button("Check for updates", None, win.update_or_check, width=150)
        foot.addWidget(self.update_btn)
        foot.addStretch(1)
        self.net_lbl = QLabel("")
        ver = self.net_lbl
        self._version = updates.version_string()
        self._refresh_net()
        self.show_update_state(win.updates.last)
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
        if self.win.updates.stale(300):
            self.win.updates.check_now()

    def refresh(self) -> None:
        s = self.win.settings
        _clear_layout(self.sink_box)
        current = s.get("audio_output", "analog")
        entries = [("analog", "NUC 3.5 mm / HDMI (auto)"), ("titan", "Titan 50 USB (auto)")]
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
        self.carla_reset.setVisible(is_carla)
        self.carla_ui.setVisible(is_carla and bool(os.environ.get("DISPLAY")))
        self._refresh_net()

    def _refresh_net(self) -> None:
        host, ip = library.net_info()
        self.lib_lbl.setText(f"Network folder: {library.share_path(host)}")
        text = f"{host}.local · {ip or 'no network'}"
        if len(text) > 34:
            text = ip or f"{host}.local"
        self.net_lbl.setText(f"{self._version}\n{text}")

    def show_update_state(self, res: dict | None) -> None:
        """'Update now (3)' in green when GitHub is ahead, otherwise a plain 'Check for updates'."""
        behind = int(res.get("behind", 0)) if res and res.get("ok") else 0
        b = self.update_btn
        b.setText(f"Update now ({behind})" if behind else "Check for updates")
        b.setProperty("kind", "accent" if behind else None)
        b.style().unpolish(b)
        b.style().polish(b)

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

    def _reset_plugin(self) -> None:
        """Forget the saved plugin state and reload the preset in its initial state."""
        kit = self.win.engine.current_kit
        n = self.win.engine.reset_plugin_state()
        if kit:
            self.win.engine.start_kit(kit, force=True)
        self.win.toast(f"Plugin state reset ({n} file{'s' if n != 1 else ''}), reloading" if n else "Nothing to reset")

    def _show_plugin_ui(self) -> None:
        kit = self.win.engine.current_kit
        if kit:
            self.win.engine.start_kit(kit, show_ui=True)
            self.win.show_page("kits")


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
    """Big note name, a cents needle, the nearest guitar string. Lives in the side panel of the guitar page."""

    def __init__(self, win: "MainWindow", parent: QWidget | None = None):
        super().__init__(parent)
        self.win = win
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
        f = QFont(self.font())
        f.setPixelSize(D.px(15))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(TEXT)))
        p.drawText(QRectF(12, 6, w - 24, 26), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Tuner")
        p.setPen(QPen(QColor(DIM)))
        f.setPixelSize(D.px(12))
        f.setBold(False)
        p.setFont(f)
        status = {"off": "off", "starting": "starting…", "listening": "listening (play a string)", "on": "listening", "demo": "demo"}.get(t.status, t.status)
        if t.error and t.status == "error":
            status = t.error
        p.drawText(QRectF(12, 30, w - 24, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, status)
        # the note
        in_tune = fresh and abs(r.cents) <= 5
        f.setPixelSize(D.px(64))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(ACCENT if in_tune else (TEXT if fresh else "#444444"))))
        p.drawText(QRectF(0, h * 0.16, w, h * 0.26), Qt.AlignmentFlag.AlignCenter, r.label() if fresh else "--")
        f.setPixelSize(D.px(13))
        f.setBold(False)
        p.setFont(f)
        p.setPen(QPen(QColor(DIM)))
        sub = f"{r.freq:.1f} Hz  ·  string {tunermod.nearest_string(r.freq)}" if fresh else "play one string"
        p.drawText(QRectF(0, h * 0.42, w, 20), Qt.AlignmentFlag.AlignCenter, sub)
        # the needle: -50 .. +50 cents
        bar = QRectF(16, h * 0.52, w - 32, D.px(26))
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
            f.setPixelSize(D.px(14))
            f.setBold(True)
            p.setFont(f)
            p.setPen(QPen(col))
            word = "in tune" if abs(c) <= 5 else (f"{abs(c):.0f} cents {'sharp' if c > 0 else 'flat'}")
            p.drawText(QRectF(0, bar.bottom() + 8, w, 22), Qt.AlignmentFlag.AlignCenter, word)
        f.setPixelSize(D.px(11))
        f.setBold(False)
        p.setFont(f)
        p.setPen(QPen(QColor(DIM)))
        p.drawText(QRectF(bar.left(), bar.bottom() + 30, bar.width(), 16), Qt.AlignmentFlag.AlignLeft, "flat")
        p.drawText(QRectF(bar.left(), bar.bottom() + 30, bar.width(), 16), Qt.AlignmentFlag.AlignRight, "sharp")
        p.end()


class LooperPage(QWidget):
    """Record a few bars from the pads or keys, loop them, play over them, read the timing score."""

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.lp = win.looper
        self.setObjectName("page")
        root = QHBoxLayout(self)
        root.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        root.setSpacing(D.px(8))

        left = QFrame()
        left.setObjectName("panel")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(D.px(12), D.px(8), D.px(12), D.px(8))
        ll.setSpacing(D.px(6))
        head = QHBoxLayout()
        t = QLabel("Looper")
        t.setObjectName("heading")
        head.addWidget(t)
        self.state_lbl = QLabel("")
        self.state_lbl.setObjectName("status")
        self.state_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.state_lbl, 1)
        ll.addLayout(head)
        self.lamps = BeatLamps()
        ll.addWidget(self.lamps)
        self.bar_lbl = QLabel("")
        self.bar_lbl.setObjectName("title")
        self.bar_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ll.addWidget(self.bar_lbl)
        row1 = QHBoxLayout()
        row1.setSpacing(D.px(8))
        self.arm_btn = mk_button("Arm\n(first hit starts)", "big", self.lp.arm)
        self.rec_btn = mk_button("● Record\n(count-in)", "big", self.lp.record)
        for b in (self.arm_btn, self.rec_btn):
            b.setMinimumHeight(D.px(60))
            row1.addWidget(b)
        ll.addLayout(row1)
        row2 = QHBoxLayout()
        row2.setSpacing(D.px(8))
        self.play_btn = mk_button("▶ Play", "accent", self._play_stop)
        self.clear_btn = mk_button("Clear loop", "danger", self.lp.clear)
        for b in (self.play_btn, self.clear_btn):
            b.setMinimumHeight(D.px(60))
            row2.addWidget(b)
        ll.addLayout(row2)
        self.score_lbl = QLabel("Timing score appears here")
        self.score_lbl.setObjectName("heading")
        ll.addWidget(self.score_lbl)
        self.score_sub = QLabel("Hits are compared with the beat grid while you record and play along.")
        self.score_sub.setObjectName("stat")
        self.score_sub.setWordWrap(True)
        ll.addWidget(self.score_sub)
        ll.addStretch(1)
        root.addWidget(left, 11)

        right = QFrame()
        right.setObjectName("panel")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(D.px(10), D.px(8), D.px(10), D.px(8))
        rl.setSpacing(D.px(4))

        def flat(text: str, slot=None, kind: str = "flat") -> QPushButton:
            b = mk_button(text, kind, slot)
            b.setFixedHeight(D.px(36))
            return b

        h = QLabel("Tempo")
        h.setObjectName("heading")
        rl.addWidget(h)
        trow = QHBoxLayout()
        trow.setSpacing(D.px(4))
        minus = flat("−", lambda: self._bpm(-1))
        minus.setFixedWidth(D.px(44))
        trow.addWidget(minus)
        self.bpm_lbl = QLabel("120")
        self.bpm_lbl.setObjectName("title")
        self.bpm_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bpm_lbl.setFixedWidth(D.px(64))
        trow.addWidget(self.bpm_lbl)
        plus = flat("+", lambda: self._bpm(+1))
        plus.setFixedWidth(D.px(44))
        trow.addWidget(plus)
        bpm_unit = QLabel("BPM")
        bpm_unit.setObjectName("stat")
        trow.addWidget(bpm_unit)
        trow.addStretch(1)
        self.tap_btn = flat("TAP", self._tap, "accent")
        self.tap_btn.setFixedWidth(D.px(70))
        trow.addWidget(self.tap_btn)
        rl.addLayout(trow)
        h = QLabel("Time signature")
        h.setObjectName("heading")
        rl.addWidget(h)
        tsrow = QHBoxLayout()
        tsrow.setSpacing(D.px(4))
        self.ts_btns: dict[tuple[int, int], ToggleButton] = {}
        for beats, unit in loopermod.TIME_SIGNATURES:
            b = ToggleButton(f"{beats}/{unit}", False, kind="flat")
            b.setFixedHeight(D.px(36))
            b.clicked.connect(lambda _=False, bb=beats, uu=unit: self._ts(bb, uu))
            self.ts_btns[(beats, unit)] = b
            tsrow.addWidget(b)
        rl.addLayout(tsrow)
        self.bars_head = QLabel("Bars")
        self.bars_head.setObjectName("heading")
        rl.addWidget(self.bars_head)
        self.mrow = QHBoxLayout()
        self.mrow.setSpacing(D.px(4))
        self.m_btns: dict[int, ToggleButton] = {}
        self._build_measure_buttons()
        rl.addLayout(self.mrow)
        h = QLabel("Options")
        h.setObjectName("heading")
        rl.addWidget(h)
        orow = QHBoxLayout()
        orow.setSpacing(D.px(4))
        self.opt_btns: dict[str, ToggleButton] = {}
        for key, label in (("metronome", "Click rec"), ("play_click", "Click play"), ("count_in", "Count-in"), ("overdub", "Overdub")):
            b = ToggleButton(label, False, kind="flat")
            b.setFixedHeight(D.px(36))
            b.clicked.connect(lambda _=False, k=key: self._flip(k))
            self.opt_btns[key] = b
            orow.addWidget(b)
        rl.addLayout(orow)
        h = QLabel("Control pad  (starts / stops, hits are not played)")
        h.setObjectName("heading")
        rl.addWidget(h)
        prow = QHBoxLayout()
        prow.setSpacing(D.px(6))
        self.pad_lbl = QLabel("none")
        self.pad_lbl.setObjectName("stat")
        prow.addWidget(self.pad_lbl, 1)
        prow.addWidget(flat("Set pad", self.lp.capture_control_pad))
        prow.addWidget(flat("None", self.lp.clear_control_pad))
        rl.addLayout(prow)
        rl.addStretch(1)
        foot = QHBoxLayout()
        foot.addStretch(1)                      # the bottom bar's "‹ Kits" button leaves this page
        self.click_lbl = QLabel("")
        self.click_lbl.setObjectName("stat")
        foot.addWidget(self.click_lbl)
        rl.addLayout(foot)
        root.addWidget(right, 9)

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.refresh)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self.refresh()
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)

    # ---- controls ----------------------------------------------------------
    def _play_stop(self) -> None:
        if self.lp.state.running or self.lp.state == loopermod.LoopState.ARMED:
            self.lp.stop()
        else:
            self.lp.play()

    def _bpm(self, d: int) -> None:
        if self.lp.has_loop:
            self.win.toast("Clear the loop to change the tempo")
            return
        self.lp.set_bpm(self.lp.cfg.bpm + d)
        self.refresh()

    def _tap(self) -> None:
        if self.lp.has_loop:
            self.win.toast("Clear the loop to change the tempo")
            return
        bpm = self.lp.tap()
        if bpm:
            self.refresh()

    def _ts(self, beats: int, unit: int) -> None:
        if not self.lp.set_time_signature(beats, unit):
            self.win.toast("Clear the loop to change the time signature")
        self.refresh()

    def _build_measure_buttons(self) -> None:
        """One button per bar count the current time signature offers (1 .. 64, whole phrases only)."""
        choices = self.lp.measure_choices
        if tuple(self.m_btns) == choices:
            return
        while self.mrow.count():
            item = self.mrow.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.m_btns = {}
        for n in choices:
            b = ToggleButton(str(n), n == self.lp.cfg.measures, kind="flat")
            b.setFixedHeight(D.px(36))
            b.clicked.connect(lambda _=False, nn=n: self._measures(nn))
            self.m_btns[n] = b
            self.mrow.addWidget(b)
        cfg = self.lp.cfg
        p = loopermod.pulses_per_bar(cfg.beats_per_bar, cfg.beat_unit)
        self.bars_head.setText("Bars" if p in (2, 4) else f"Bars  (phrases of {p} in {cfg.beats_per_bar}/{cfg.beat_unit})")

    def _measures(self, n: int) -> None:
        if not self.lp.set_measures(n):
            self.win.toast("Clear the loop to change the number of bars")
        self.refresh()

    def _flip(self, key: str) -> None:
        self.lp.set_option(key, not getattr(self.lp.cfg, key))
        self.refresh()

    # ---- display -----------------------------------------------------------
    def refresh(self) -> None:
        lp = self.lp
        cfg = lp.cfg
        st = lp.state
        bar, beat, frac = lp.position()
        self.lamps.set_state(cfg.beats_per_bar, beat, frac, st.running)
        names = {loopermod.LoopState.IDLE: "Ready", loopermod.LoopState.ARMED: "Armed · hit a pad",
                 loopermod.LoopState.COUNT_IN: "Count-in", loopermod.LoopState.RECORDING: "● Recording",
                 loopermod.LoopState.PLAYING: "▶ Playing", loopermod.LoopState.STOPPED: "Stopped · loop kept"}
        self.state_lbl.setText(names.get(st, str(st)))
        if st == loopermod.LoopState.COUNT_IN:
            self.bar_lbl.setText(f"count-in  ·  {beat}")
        elif st.running:
            self.bar_lbl.setText(f"bar {bar} of {cfg.measures}  ·  beat {beat}" + (f"  ·  loop {lp.cycle + 1}" if st == loopermod.LoopState.PLAYING else ""))
        else:
            self.bar_lbl.setText(f"{cfg.measures} bar{'s' if cfg.measures != 1 else ''} of {cfg.beats_per_bar}/{cfg.beat_unit} at {cfg.bpm:g} BPM"
                                 + ("  ·  loop ready" if lp.has_loop else ""))
        self.play_btn.setText("■ Stop" if (st.running or st == loopermod.LoopState.ARMED) else "▶ Play")
        self.play_btn.setEnabled(st.running or st == loopermod.LoopState.ARMED or lp.has_loop)
        self.arm_btn.setEnabled(not st.running)
        self.rec_btn.setEnabled(not st.running)
        self.clear_btn.setEnabled(lp.has_loop or st == loopermod.LoopState.ARMED)
        live = lp.score if (st.running and lp.score.hits) else (lp.take_score if lp.take_score and lp.take_score.hits else None)
        if live is not None:
            self.score_lbl.setText(f"Timing {live.score}%")
            bias = live.bias_ms
            side = "late" if bias > 2 else ("early" if bias < -2 else "on the grid")
            grid = "eighths" if cfg.grid == 2 else ("sixteenths" if cfg.grid == 4 else "beats")
            self.score_sub.setText(f"{live.hits} hits · average {live.spread_ms:.0f} ms off the {grid} · "
                                   f"{abs(bias):.0f} ms {side}" + ("  (last take)" if live is lp.take_score else ""))
        else:
            self.score_lbl.setText("Timing score appears here")
            self.score_sub.setText(lp.message or "Hits are compared with the beat grid while you record and play along.")
        self.bpm_lbl.setText(f"{cfg.bpm:g}")
        for key, b in self.ts_btns.items():
            b.set_on(key == (cfg.beats_per_bar, cfg.beat_unit))
        self._build_measure_buttons()
        for n, b in self.m_btns.items():
            b.set_on(n == cfg.measures)
        for key, b in self.opt_btns.items():
            b.set_on(bool(getattr(cfg, key)))
        note = cfg.control_note
        self.pad_lbl.setText(f"note {note} ({note_name(note)})" if note is not None else ("hit a pad…" if lp._capture_pad else "none"))
        click = self.win.click
        self.click_lbl.setText("click: " + ("on" if click.running else ("ready" if click.available else "silent: " + (click.error or "no fluidsynth"))))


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
    program_change = Signal(int)         # MIDI program change from the pads / keyboard (MIDI thread -> UI)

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
        self.looper_page = LooperPage(self)
        self.pages.addWidget(self.kits_page)
        self.pages.addWidget(self.fx_page)
        self.pages.addWidget(self.monitor_page)
        self.pages.addWidget(self.settings_page)
        self.pages.addWidget(self.looper_page)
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
        h.addWidget(logo)
        h.addSpacing(D.px(6))
        self.mode_btns: dict[str, ToggleButton] = {}
        for key, label in MODE_LABELS.items():
            b = ToggleButton(label, False, kind="mode")
            b.setFixedWidth(D.px(70 if key != "live" else 58))
            if key == "live":
                b.setStyleSheet(f"font-size: {D.px(24)}px; padding-bottom: {D.px(3)}px;")   # the star reads small at 16 px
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
        return bar

    def _build_bottombar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("bottombar")
        bar.setFixedHeight(D.px(74))
        h = QHBoxLayout(bar)
        h.setContentsMargins(D.px(8), D.px(8), D.px(8), D.px(8))
        h.setSpacing(D.px(6))
        self.vol_down = mk_button("−", "icon", lambda: self.nudge_volume(-1))
        self.slider = TouchSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setFixedWidth(D.px(170))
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
        self.vol_icon = SpeakerIcon()
        h.addWidget(self.vol_icon)
        h.addWidget(self.vol_down)
        h.addWidget(self.slider)
        h.addWidget(self.vol_up)
        h.addWidget(self.vol_lbl)
        self.fx_btn = mk_button("FX: off", "big", lambda: self.show_page("fx"), width=124)
        h.addWidget(self.fx_btn)
        self.mon_btn = mk_button("Monitor", "big", lambda: self.show_page("monitor"), width=96)
        h.addWidget(self.mon_btn)
        self.loop_btn = mk_button("Loop", "big", lambda: self.show_page("looper"), width=84)
        h.addWidget(self.loop_btn)
        h.addStretch(1)
        gear = mk_button("⚙", "big", lambda: self.show_page("settings"), width=60)
        gear.setStyleSheet(f"font-size: {D.px(24)}px;")
        self.gear_badge = QLabel("", gear)            # green dot: an update is waiting
        self.gear_badge.setFixedSize(D.px(12), D.px(12))
        self.gear_badge.setStyleSheet(f"background: {ACCENT}; border-radius: {D.px(6)}px; border: 1px solid {BG};")
        self.gear_badge.move(D.px(60) - D.px(17), D.px(5))
        self.gear_badge.hide()
        h.addWidget(gear)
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
        if fxchain.master_is_on(self.settings):
            threading.Thread(target=lambda: fxchain.build_master_chain(self.settings), daemon=True).start()
        kit = None
        if self.settings.get("autoload_last_kit", True) and self.settings.get("last_kit"):
            kit = next((k for k in self.kits if k["id"] == self.settings["last_kit"]), None)
        if kit is not None and kit.get("available", True):
            self._splash(0.5, f"Loading {kit['name']}")
            QTimer.singleShot(900, lambda: self.select_kit(kit, user_tap=False))
        else:
            QTimer.singleShot(1200, lambda: self._splash(1.0, "Ready"))
        if self.splash is None:
            QTimer.singleShot(400, self._maybe_first_calibration)

    def _play_startup_sound(self) -> None:
        song = config.find_startup_sound(self.settings)
        if not song or config.DEMO:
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
            self._jingle = pw.play_file(song, target)
            log.info("startup sound: %s", song)
        threading.Thread(target=run, name="jingle", daemon=True).start()

    def _on_startup_ready(self) -> None:
        if self.settings.get("startup_sound_stop_when_ready", True):
            QTimer.singleShot(1500, self.stop_startup_sound)
        QTimer.singleShot(800, self._maybe_first_calibration)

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
        idx = {"kits": 0, "fx": 1, "monitor": 2, "settings": 3, "looper": 4}[name]
        self.pages.setCurrentIndex(idx)
        self.mon_btn.setText("‹ Kits" if name != "kits" else "Monitor")
        try:
            self.mon_btn.clicked.disconnect()
        except (RuntimeError, TypeError):
            pass
        self.mon_btn.clicked.connect((lambda: self.show_page("kits")) if name != "kits" else (lambda: self.show_page("monitor")))

    def toast(self, text: str, ms: int = 2500) -> None:
        """Short message at the top of the screen. Long texts (the 'not installed' hints) wrap to the screen
        width instead of running off both edges, and stay up long enough to be read."""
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

    # ---- modes / presets ---------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in ALL_MODES:
            return
        self.mode = mode
        self.apply_mode()
        self.show_page("kits")

    def favourite_kits(self) -> list[dict]:
        by_id = {k["id"]: k for k in self.kits}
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
        if self.mode == "live":
            self.apply_mode(save=False)
        else:
            self.browser.refresh_stars()

    def _midi_program(self, program: int, _channel: int) -> bool:
        """MIDI thread: program change n picks favourite n when that is switched on and the slot exists."""
        if not self.settings.get("midi_program_favourites", True):
            return False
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

    def apply_mode(self, save: bool = True) -> None:
        for key, b in self.mode_btns.items():
            b.set_on(key == self.mode)
        if self.mode == "live":
            self.browser.empty_text = ("No favourites yet.\nTap the ☆ corner of a preset in Drums, Keys or Guitar,\n"
                                       "or ☆ under the list. The Titan's kit buttons pick them in this order.")
            self.browser.set_kits(self.favourite_kits())
            kind = (self.engine.current_kit or {}).get("type", "drums")
        else:
            self.browser.empty_text = "No presets in this library.\nDrop a library into the SoundJam Library folder,\nor edit kits.json and tap Reload."
            self.browser.set_kits([k for k in self.kits if k.get("type", "drums") == self.mode])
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
        if ordered_ids and self.mode == "live":
            self.settings["favourites"] = list(ordered_ids)
        elif ordered_ids:
            rank = {kid: i for i, kid in enumerate(ordered_ids)}
            same = [k for k in self.kits if k.get("type", "drums") == self.mode]
            others = [k for k in self.kits if k.get("type", "drums") != self.mode]
            same.sort(key=lambda k: rank.get(k["id"], len(rank)))
            self.kits = others + same
            if not config.save_kit_order(self.mode, ordered_ids):
                self.toast("Could not save the order")
        config.save_settings(self.settings)

    def select_kit(self, kit: dict, user_tap: bool = True) -> None:
        if self.status.state.busy and self.status.kit_id == kit["id"]:
            return
        if not kit.get("available", True):
            self.toast(kit.get("missing_hint") or "not installed", 4000)
            return
        if user_tap and self.settings.get("startup_sound_stop_on_tap", False):
            self.stop_startup_sound()
        self.router.all_notes_off()
        self.router.set_map(kit.get("midi_map"))
        self.visualizer.set_visual_map(kit.get("visual_map"))
        self.browser.show_banner("")
        if kit.get("type", "drums") != self.mode and self.mode != "live":
            self.mode = kit.get("type", "drums")
            self.apply_mode()
        elif self.mode == "live":
            kind = kit.get("type", "drums")
            self.vis_stack.setCurrentIndex({"drums": 0, "keys": 1, "guitar": 2}.get(kind, 0))
            self.router.set_demo_mode(kind)
        if self.engine.start_kit(kit):
            self.router.send_preset_change(kit.get("midi_map"))
            self._preset_sent_for = (kit["id"], self.status.pid)
            self.toast(f"{kit['name']}")

    def reload_kits(self) -> None:
        self.kits = config.load_kits()
        self.apply_mode(save=False)
        self.toast(f"{len(self.kits)} presets loaded")
        self.show_page("kits")

    def apply_master_fx(self) -> None:
        """Rebuild master.carxp from settings and swap it in (or out) live."""
        def run() -> None:
            path, note = fxchain.build_master_chain(self.settings)
            if path is None and fxchain.master_is_on(self.settings) and note not in ("off", ""):
                log.warning("master fx: %s", note)
            self.engine.set_master_fx("master" if path is not None else "off")
        threading.Thread(target=run, name="master-fx", daemon=True).start()
        self.update_top()

    @Slot(object)
    def on_engine_status(self, st: EngineStatus) -> None:
        self.status = st
        title = st.kit_name or "" if st.state != EngineState.IDLE else ""
        self.visualizer.set_title(title)
        self.keys_visualizer.set_title(title)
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
        self.browser.set_states(active, loading, failed)
        self._update_chain_panel(st)
        if st.state == EngineState.FAILED:
            self.browser.show_banner(f"✕ {st.kit_name}: {st.detail}")
        elif st.state == EngineState.RUNNING and st.warning:
            self.browser.show_banner(f"⚠ {st.warning}")
        else:
            self.browser.show_banner("")
        self.update_top()
        if self.pages.currentIndex() == 3:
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
        self.chain_visualizer.set_chain(kit["name"], blocks or ["(chain)"], src, note)
        short = kit["name"].split(" NAM")[0].split(":")[0][:14]
        self.chain_visualizer.set_plugin_button(f"Open {short} window" if engine == "carla" else None)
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
            # the preset name lives in the side panel (and above the kit/keyboard); the top bar stays clean
            txt = "" if self.settings.get("show_visualizer", True) else f"{st.kit_name} · {engine} {st.detail}"
        elif st.state == EngineState.FAILED:
            txt = f"{st.kit_name} · {engine} · failed"
        else:
            txt = f"{st.kit_name} · {engine} · {st.detail}"
        midi = self.router.input_name
        txt += ("  |  " if txt else "") + (("MIDI: " + midi) if midi else "MIDI: waiting")
        self._status_text = txt
        fm = self.status_lbl.fontMetrics()
        self.status_lbl.setText(fm.elidedText(txt, Qt.TextElideMode.ElideRight, max(40, self.status_lbl.width() - 6)))
        frames = self.settings.get("latency_frames", 128)
        ms = frames / self.settings.get("sample_rate", 48000) * 1000
        self.lat_lbl.setText(f"{frames}·{ms:.1f}ms")
        label = fxchain.describe_master(self.settings)
        named = str(self.settings.get("master_fx", "off"))
        if label == "off" and named not in ("off", "", "master"):
            label = named[3:] if named.startswith("fx-") else named
        self.fx_btn.setText("FX: off" if label == "off" else "FX: " + label[:12])

    def _refresh_loop_button(self) -> None:
        running = self.looper.state.running
        want = "accent" if running else "big"
        if self.loop_btn.property("kind") != want:
            self.loop_btn.setProperty("kind", want)
            self.loop_btn.style().unpolish(self.loop_btn)
            self.loop_btn.style().polish(self.loop_btn)
        self.loop_btn.setText("● Loop" if self.looper.state == loopermod.LoopState.RECORDING else ("▶ Loop" if running else "Loop"))

    def update_stats(self) -> None:
        self._refresh_loop_button()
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
        self.vol_icon.set_level(0 if muted else self.slider.value())

    def _slider_changed(self, value: int) -> None:
        self.vol_lbl.setText(f"{value}%")
        self.vol_icon.set_level(self.slider.value())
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
    def restart_audio(self) -> None:
        res = ConfirmDialog.ask(self, "Restart audio?",
                                "Stops the sampler, restarts PipeWire and reloads the preset.\n"
                                "Use it if sound disappears or crackles after a USB re-plug.",
                                [("Restart Audio", "yes", "accent"), ("Cancel", "no", None)])
        if res == "yes":
            self.engine.restart_audio()
            self.show_page("kits")

    @Slot(dict)
    def on_update_check(self, res: dict) -> None:
        behind = int(res.get("behind", 0)) if res.get("ok") else 0
        self.gear_badge.setVisible(bool(behind))
        self.settings_page.show_update_state(res)
        key = f"{res.get('remote')}:{behind}"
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

    def update_or_check(self) -> None:
        last = self.updates.last
        if last and last.get("ok") and last.get("behind"):
            self.update_system()
        else:
            self.check_updates()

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
        CommandDialog.run(self, "Updating SoundJam", argv,
                          {0: "Updated. SoundJam restarts in a moment…", 3: "Already up to date.",
                           -1: "Update failed. Is the network cable in? The log above says why."})

    def import_usb(self) -> None:
        argv = ["sudo", "-n", "/usr/local/bin/soundjam-usb"]
        if config.DEMO:
            argv = [sys.executable, "-c", "print('(demo) looking for USB sticks...')\nraise SystemExit(4)"]
        CommandDialog.run(self, "Import from USB stick", argv,
                          {0: "Copied. New items show up within a minute.",
                           4: "No USB stick with Drums / Keys / Guitar / Plugins folders found.",
                           -1: "Import failed - the log above says why."},
                          on_done=lambda code: self.library.rescan() if code == 0 else None)

    def open_plugin_window(self) -> None:
        """The plugin's own window (TONE3000 rig builder, Decent Sampler browser) over the kiosk UI."""
        kit = self.engine.current_kit
        if kit is None or kit.get("engine") != "carla":
            return
        if config.DEMO or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            self.toast("(demo) the plugin window opens on the device; close it to come back")
            return
        self.engine.start_kit(kit, show_ui=True)
        self.toast(f"Opening {kit['name']}… close its window to come back; Settings → Save state keeps the rig")

    def toggle_tuner(self) -> None:
        """Tuner on: the guitar pane shows the needle, fed from the guitar interface. Off: back to the rig."""
        if self.tuner.running:
            self.tuner.stop()
            self.vis_stack.setCurrentIndex(2)
            self.chain_visualizer.tuner_btn.setText("Tuner")
            return
        if not self.tuner.available:
            self.toast("Tuner needs jalv and x42-plugins (setup.sh installs them)", 4000)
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
        self.stop_startup_sound()
        self.looper.shutdown()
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
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: app.quit())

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

            QTimer.singleShot(300, lambda: (keys_then_plugin(), win.show_page("fx"),
                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-fx.png"), win.show_page("monitor"),
                                                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-monitor.png"), win.show_page("looper"), win.looper_page._ts(3, 4),
                                                                                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-looper.png"), win.show_page("settings"),
                                                                                                                                            QTimer.singleShot(400, lambda: (win.grab().save(base + "-settings.png"),
                                                                                                                                                                            print("minimum size:", win.minimumSizeHint().width(),
                                                                                                                                                                                  win.minimumSizeHint().height()),
                                                                                                                                                                            app.quit()))))))))))
        QTimer.singleShot(5000, shoot_all)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
