"""
SoundJam - live visualisers.

DrumVisualizer      top-down 3D-ish kit: shells, heads, brass cymbals; pads flash with velocity
KeyboardVisualizer  a real-proportion piano strip that slides with your hands, chord + note names
ChainVisualizer     signal path blocks for guitar / effect chains

All feeds come from the MIDI thread through lock-free deques; painting runs on
a 30 fps QTimer that only repaints when something changed.
"""
from __future__ import annotations

import math
import re
import time
from collections import deque
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QConicalGradient, QFont, QLinearGradient, QPainter, QPen, QPolygonF, QRadialGradient
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from midi_router import note_name
from theory import chord_name, note_list, pitch_name

ACCENT = QColor("#5ad85a")
ACCENT_HOT = QColor("#ffd166")
BG = QColor("#0c0c0c")
PAD_BASE = QColor("#1e1e1e")
PAD_RING = QColor("#343434")
TEXT = QColor("#f0f0e0")
DIM = QColor("#9a9a90")
BRASS = QColor("#c9a24a")
BRASS_DARK = QColor("#7a5c1e")
BRASS_LIGHT = QColor("#f1d98a")
HEAD = QColor("#2a2a2a")
HEAD_LIGHT = QColor("#4a4a4a")
SHELL = QColor("#141414")
SHELL_LIGHT = QColor("#3a2c22")


@dataclass
class Pad:
    key: str
    label: str
    cx: float            # relative centre (0..1)
    cy: float
    r: float             # relative radius (fraction of panel width)
    notes: set[int]
    kind: str = "drum"   # drum | cymbal | hihat | kick
    z: int = 0           # draw order (back to front)
    energy: float = 0.0
    t_hit: float = 0.0
    last_vel: int = 0
    flash_color: QColor = field(default_factory=lambda: QColor(ACCENT))


DEFAULT_PADS: list[Pad] = [
    Pad("crash", "Crash", 0.21, 0.30, 0.12, {49, 55, 52, 57}, "cymbal", 0),
    Pad("ride", "Ride", 0.80, 0.34, 0.13, {51, 53, 59}, "cymbal", 1),
    Pad("hihat", "Hi-Hat", 0.15, 0.50, 0.105, {42, 44, 46, 22, 26, 23, 21, 85, 86}, "hihat", 2),
    Pad("kick", "Kick", 0.50, 0.66, 0.17, {35, 36}, "kick", 3),
    Pad("tom1", "Tom 1", 0.40, 0.42, 0.10, {48, 50}, "drum", 4),
    Pad("tom2", "Tom 2", 0.60, 0.42, 0.10, {45, 47}, "drum", 5),
    Pad("floor", "Floor", 0.78, 0.64, 0.125, {41, 43}, "drum", 6),
    Pad("snare", "Snare", 0.29, 0.63, 0.115, {38, 40, 37, 39}, "drum", 7),
]


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(int(a.red() + (b.red() - a.red()) * t),
                  int(a.green() + (b.green() - a.green()) * t),
                  int(a.blue() + (b.blue() - a.blue()) * t))


# --------------------------------------------------------------------------- #
# drums
# --------------------------------------------------------------------------- #

class DrumVisualizer(QWidget):
    FADE_S = 0.45
    TILT = 0.72          # ellipse squash: looking at the kit from above and in front

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._pads = [Pad(p.key, p.label, p.cx, p.cy, p.r, set(p.notes), p.kind, p.z) for p in DEFAULT_PADS]
        self._note_to_pad: dict[int, Pad] = {}
        self._rebuild_index()
        self._queue: deque[tuple[int, int]] = deque(maxlen=256)
        self._last: tuple[str, int, int] | None = None
        self._last_t = 0.0
        self._hh_pos = 0
        self._title = ""
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ---- page life: the 30 Hz tick runs only while the kit is on screen ------
    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)

    # ---- configuration -----------------------------------------------------
    def set_title(self, text: str) -> None:
        """The kit name, shown above the kit."""
        if text != self._title:
            self._title = text
            self.update()

    def set_visual_map(self, mapping: dict | None) -> None:
        for p in self._pads:
            p.notes = set(next(d.notes for d in DEFAULT_PADS if d.key == p.key))
        for key, notes in (mapping or {}).items():
            for p in self._pads:
                if p.key == key:
                    p.notes = {int(n) for n in notes}
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self._note_to_pad = {}
        for p in self._pads:
            for n in p.notes:
                self._note_to_pad.setdefault(n, p)

    # ---- feed (any thread) -------------------------------------------------
    def note_hit(self, note: int, velocity: int, _note_out: int | None = None) -> None:
        self._queue.append((note, velocity))

    def set_hihat_position(self, pos: int) -> None:
        self._hh_pos = max(0, min(127, int(pos)))

    # ---- animation ---------------------------------------------------------
    def _tick(self) -> None:
        now = time.monotonic()
        dirty = False
        while self._queue:
            note, vel = self._queue.popleft()
            pad = self._note_to_pad.get(note)
            if pad is None:
                self._last = (f"note {note}", note, vel)
            else:
                pad.energy = max(pad.energy, 0.35 + 0.65 * vel / 127.0)
                pad.t_hit = now
                pad.last_vel = vel
                pad.flash_color = QColor(ACCENT_HOT) if vel >= 110 else QColor(ACCENT)
                self._last = (pad.label, note, vel)
            self._last_t = now
            dirty = True
        for pad in self._pads:
            if pad.energy > 0:
                age = now - pad.t_hit
                pad.energy = max(0.0, (1 - age / self.FADE_S)) * (0.35 + 0.65 * pad.last_vel / 127.0)
                dirty = True
        if dirty or (self._last and now - self._last_t < 1.5):
            self.update()

    # ---- painting ----------------------------------------------------------
    def paintEvent(self, _event) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), BG)
        compact = w <= 300
        header_h = (56 if compact else 64) + (18 if self._title else 0)
        footer_h = 44 if compact else 54
        kit_rect = QRectF(6, header_h, w - 12, h - header_h - footer_h)
        kw, kh = kit_rect.width(), kit_rect.height()

        floor = QLinearGradient(0, kit_rect.top(), 0, kit_rect.bottom())
        floor.setColorAt(0.0, QColor("#0c0c0c"))
        floor.setColorAt(1.0, QColor("#171717"))
        p.fillRect(kit_rect, floor)

        scale = min(kw, kh * 1.25)
        pos = {pad.key: (QPointF(kit_rect.left() + pad.cx * kw, kit_rect.top() + pad.cy * kh), pad.r * scale)
               for pad in self._pads}
        self._draw_hardware(p, pos, kit_rect)
        for pad in sorted(self._pads, key=lambda q: q.z):       # back to front
            c, r = pos[pad.key]
            self._draw_pad(p, pad, c, r)

        # header: kit name, then the last hit
        top = 8
        if self._title:
            ft = QFont(self.font())
            ft.setPixelSize(13 if compact else 15)
            ft.setBold(True)
            p.setFont(ft)
            p.setPen(QPen(TEXT))
            p.drawText(QRectF(14, 4, w - 28, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       p.fontMetrics().elidedText(self._title, Qt.TextElideMode.ElideRight, w - 28))
            top = 24
        f = QFont(self.font())
        f.setPixelSize(18 if compact else 22)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(TEXT))
        if self._last:
            label, note, vel = self._last
            nm = note_name(note)
            title = label if (label != nm and not label.startswith("note")) else (nm or label)
            p.drawText(QRectF(14, top, w - 28, 28), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
            f2 = QFont(self.font())
            f2.setPixelSize(13 if compact else 17)
            p.setFont(f2)
            p.setPen(QPen(DIM))
            p.drawText(QRectF(14, top + 26, w - 28, 22), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"note {note}   velocity {vel}")
            bw = min(136.0, w * 0.34)
            bar = QRectF(w - bw - 12, top + 8, bw, 12)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(PAD_BASE)
            p.drawRoundedRect(bar, 6, 6)
            fill = QRectF(bar)
            fill.setWidth(bar.width() * vel / 127.0)
            p.setBrush(ACCENT_HOT if vel >= 110 else ACCENT)
            p.drawRoundedRect(fill, 6, 6)
        else:
            p.setPen(QPen(DIM if self._title else TEXT))
            p.drawText(QRectF(14, top, w - 28, 48 - (top - 8)), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Hit a pad")

        # footer: hi-hat pedal
        p.setPen(QPen(DIM))
        f3 = QFont(self.font())
        f3.setPixelSize(13 if compact else 16)
        p.setFont(f3)
        p.drawText(QRectF(14, h - footer_h + 4, 120, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Hi-hat pedal")
        bar = QRectF(14, h - footer_h + 26, w - 28, 10)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PAD_BASE)
        p.drawRoundedRect(bar, 5, 5)
        fill = QRectF(bar)
        fill.setWidth(max(6.0, bar.width() * self._hh_pos / 127.0))
        p.setBrush(ACCENT)
        p.drawRoundedRect(fill, 5, 5)
        p.setPen(QPen(DIM))
        state = "closed" if self._hh_pos >= 100 else ("half" if self._hh_pos >= 60 else "open")
        p.drawText(QRectF(w - 110, h - footer_h + 4, 96, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, state)
        p.end()

    # -- the rug the kit stands on ---------------------------------------------
    def _draw_hardware(self, p: QPainter, pos: dict, kit_rect: QRectF) -> None:
        rug = QRadialGradient(QPointF(kit_rect.center().x(), kit_rect.bottom() - kit_rect.height() * 0.14), kit_rect.width() * 0.55)
        rug.setColorAt(0.0, QColor("#232323"))
        rug.setColorAt(1.0, QColor("#111111"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(rug)
        p.drawEllipse(QPointF(kit_rect.center().x(), kit_rect.bottom() - kit_rect.height() * 0.16),
                      kit_rect.width() * 0.5, kit_rect.height() * 0.17)

    # -- individual pieces ---------------------------------------------------
    def _draw_pad(self, p: QPainter, pad: Pad, c: QPointF, r: float) -> None:
        e = max(0.0, min(1.0, pad.energy))
        rx, ry = r, r * self.TILT
        if e > 0:   # glow halo
            glow = QRadialGradient(c, r * 1.6)
            col = QColor(pad.flash_color)
            col.setAlphaF(0.45 * e)
            glow.setColorAt(0.0, col)
            col2 = QColor(pad.flash_color)
            col2.setAlphaF(0.0)
            glow.setColorAt(1.0, col2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(c, r * 1.6, r * 1.6 * self.TILT)
        if pad.kind in ("cymbal", "hihat"):
            self._draw_cymbal(p, pad, c, rx, ry, e)
        elif pad.kind == "kick":
            self._draw_kick(p, pad, c, r, e)
        else:
            self._draw_drum(p, pad, c, rx, ry, e)
        f = QFont(self.font())
        f.setPixelSize(12 if r < 40 else 15)
        f.setBold(True)
        p.setFont(f)
        label_rect = QRectF(c.x() - r * 1.3, c.y() - 10, r * 2.6, 20)
        # dark halo so labels stay readable over brass and bright heads
        p.setPen(QPen(QColor(0, 0, 0, 200)))
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            p.drawText(label_rect.translated(dx, dy), Qt.AlignmentFlag.AlignCenter, pad.label)
        p.setPen(QPen(TEXT if e > 0.3 else QColor("#d8d8cc")))
        p.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, pad.label)
        if e > 0.05 and pad.last_vel:
            f.setPixelSize(12)
            p.setFont(f)
            vr = QRectF(c.x() - r, c.y() + 9, r * 2, 18)
            p.setPen(QPen(QColor(0, 0, 0, 200)))
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                p.drawText(vr.translated(dx, dy), Qt.AlignmentFlag.AlignCenter, str(pad.last_vel))
            p.setPen(QPen(TEXT))
            p.drawText(vr, Qt.AlignmentFlag.AlignCenter, str(pad.last_vel))

    def _draw_drum(self, p: QPainter, pad: Pad, c: QPointF, rx: float, ry: float, e: float) -> None:
        depth = ry * 0.55
        shell = QLinearGradient(c.x() - rx, 0, c.x() + rx, 0)
        shell.setColorAt(0.0, SHELL)
        shell.setColorAt(0.5, SHELL_LIGHT)
        shell.setColorAt(1.0, SHELL)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(shell)
        p.drawRect(QRectF(c.x() - rx, c.y(), rx * 2, depth))
        p.drawEllipse(QPointF(c.x(), c.y() + depth), rx, ry)
        p.setBrush(QColor(0, 0, 0, 110))
        p.drawEllipse(QPointF(c.x(), c.y() + depth + ry * 0.35), rx * 1.05, ry * 0.45)
        head = QRadialGradient(QPointF(c.x() - rx * 0.3, c.y() - ry * 0.4), rx * 1.3)
        head.setColorAt(0.0, _mix(HEAD_LIGHT, pad.flash_color, 0.15 + 0.85 * e))
        head.setColorAt(1.0, _mix(HEAD, pad.flash_color, 0.6 * e))
        p.setBrush(head)
        p.setPen(QPen(_mix(QColor("#5a5a5a"), pad.flash_color, e), 2.5))
        p.drawEllipse(c, rx, ry)
        p.setPen(QPen(QColor(255, 255, 255, 60), 1.2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, rx * 0.93, ry * 0.93)

    def _draw_kick(self, p: QPainter, pad: Pad, c: QPointF, r: float, e: float) -> None:
        depth = r * 0.22
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawEllipse(QPointF(c.x(), c.y() + r * 0.95), r * 1.1, r * 0.22)
        shell = QLinearGradient(c.x() - r, 0, c.x() + r, 0)
        shell.setColorAt(0.0, SHELL)
        shell.setColorAt(0.5, SHELL_LIGHT)
        shell.setColorAt(1.0, SHELL)
        p.setBrush(shell)
        p.drawEllipse(QPointF(c.x() + depth, c.y()), r, r)
        head = QRadialGradient(QPointF(c.x() - r * 0.3, c.y() - r * 0.3), r * 1.4)
        head.setColorAt(0.0, _mix(HEAD_LIGHT, pad.flash_color, 0.15 + 0.85 * e))
        head.setColorAt(1.0, _mix(HEAD, pad.flash_color, 0.6 * e))
        p.setBrush(head)
        p.setPen(QPen(_mix(QColor("#6a6a6a"), pad.flash_color, e), 3))
        p.drawEllipse(c, r, r)
        p.setPen(QPen(QColor("#111111"), 1.5))
        p.setBrush(QColor("#0a0a0a"))
        p.drawEllipse(QPointF(c.x() + r * 0.45, c.y() + r * 0.35), r * 0.18, r * 0.18)
        p.setPen(QPen(QColor(255, 255, 255, 50), 1.2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, r * 0.9, r * 0.9)

    def _draw_cymbal(self, p: QPainter, pad: Pad, c: QPointF, rx: float, ry: float, e: float) -> None:
        if pad.kind == "hihat":
            gap = 4 + 6 * (1 - self._hh_pos / 127.0)
            self._brass_disc(p, QPointF(c.x(), c.y() + gap), rx * 0.98, ry * 0.98, e * 0.5, pad.flash_color)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 90))
        p.drawEllipse(QPointF(c.x(), c.y() + ry * 0.5), rx * 1.0, ry * 0.4)
        self._brass_disc(p, c, rx, ry, e, pad.flash_color)

    def _brass_disc(self, p: QPainter, c: QPointF, rx: float, ry: float, e: float, flash: QColor) -> None:
        grad = QConicalGradient(c, 25)
        for stop, col in ((0.0, BRASS), (0.18, BRASS_LIGHT), (0.36, BRASS_DARK), (0.55, BRASS),
                          (0.72, BRASS_LIGHT), (0.9, BRASS_DARK), (1.0, BRASS)):
            grad.setColorAt(stop, _mix(col, flash, 0.75 * e))
        p.setBrush(grad)
        p.setPen(QPen(_mix(BRASS_DARK, flash, e), 1.5))
        p.drawEllipse(c, rx, ry)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for k in (0.78, 0.58, 0.4):
            p.setPen(QPen(QColor(0, 0, 0, 55), 1))
            p.drawEllipse(c, rx * k, ry * k)
        bell = QRadialGradient(QPointF(c.x() - rx * 0.08, c.y() - ry * 0.12), rx * 0.3)
        bell.setColorAt(0.0, _mix(BRASS_LIGHT, flash, e))
        bell.setColorAt(1.0, _mix(BRASS_DARK, flash, e))
        p.setBrush(bell)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(c, rx * 0.22, ry * 0.22)


# --------------------------------------------------------------------------- #
# keys
# --------------------------------------------------------------------------- #

class KeyboardVisualizer(QWidget):
    """
    Piano strip with real key proportions (white keys about 1:5.4), two or
    three octaves depending on the width, sliding to follow the played range.
    Shows the chord name and the note names being held.
    """
    FADE_S = 0.35
    BLACK = {1, 3, 6, 8, 10}

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._queue: deque[tuple[str, int, int]] = deque(maxlen=512)
        self._held: dict[int, int] = {}
        self._released: dict[int, tuple[float, int]] = {}
        self._low = 48
        self._last: tuple[int, int] | None = None
        self._last_t = 0.0
        self._sustain = False
        self._mod = 0
        self._bend = 8192
        self._chord = ""
        self._chord_t = 0.0
        self._title = ""
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()                      # hidden pages cost nothing: no 30 Hz tick behind another page
        super().hideEvent(e)

    def set_title(self, text: str) -> None:
        """The preset name, shown above the keys (the top bar has no room for it)."""
        if text != self._title:
            self._title = text
            self.update()

    def midi_event(self, kind: str, a: int, b: int) -> None:
        self._queue.append((kind, a, b))

    def _octaves(self) -> int:
        return 2 if self.width() < 300 else 3

    def _tick(self) -> None:
        now = time.monotonic()
        dirty = False
        while self._queue:
            kind, a, b = self._queue.popleft()
            dirty = True
            if kind == "on":
                self._held[a] = b
                self._released.pop(a, None)
                self._last = (a, b)
                self._last_t = now
                self._slide_to(a)
            elif kind == "off":
                vel = self._held.pop(a, None)
                if vel is not None:
                    self._released[a] = (now, vel)
            elif kind == "cc":
                if a == 64:
                    self._sustain = b >= 64
                elif a == 1:
                    self._mod = b
            elif kind == "pb":
                self._bend = a
        if dirty and self._held:
            self._chord = chord_name(self._held.keys())
            self._chord_t = now
        for n, (t_off, _v) in list(self._released.items()):
            if now - t_off > self.FADE_S:
                del self._released[n]
            dirty = True
        if dirty:
            self.update()

    def _slide_to(self, note: int) -> None:
        span = self._octaves() * 12
        if note < self._low:
            self._low = max(0, (note // 12) * 12)
        elif note >= self._low + span:
            self._low = min(120 - span, (note // 12) * 12 - span + 12)

    def paintEvent(self, _event) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), BG)
        now = time.monotonic()
        compact = w < 300
        footer_h = 36 if compact else 44
        margin = 8

        span = self._octaves() * 12
        whites = [n for n in range(self._low, self._low + span) if n % 12 not in self.BLACK]
        kw = (w - 2 * margin) / max(1, len(whites))
        key_h = min(h * 0.42, kw * 5.4)
        keys_top = h - footer_h - key_h - 10
        case = QRectF(margin - 4, keys_top - 8, w - 2 * margin + 8, key_h + 16)
        case_g = QLinearGradient(0, case.top(), 0, case.bottom())
        case_g.setColorAt(0.0, QColor("#2a2a2a"))
        case_g.setColorAt(1.0, QColor("#101010"))
        p.setPen(QPen(QColor("#3a3a3a"), 1))
        p.setBrush(case_g)
        p.drawRoundedRect(case, 6, 6)
        x_of = {n: margin + i * kw for i, n in enumerate(whites)}
        for n in whites:
            r = QRectF(x_of[n], keys_top, kw - 1.2, key_h)
            col = self._key_color(n, now, white=True)
            g = QLinearGradient(0, r.top(), 0, r.bottom())
            g.setColorAt(0.0, col.darker(108))
            g.setColorAt(0.85, col)
            g.setColorAt(1.0, col.darker(125))
            p.setPen(QPen(QColor("#0a0a0a"), 1))
            p.setBrush(g)
            p.drawRoundedRect(r, 2, 2)
            if n % 12 == 0:
                f = QFont(self.font())
                f.setPixelSize(max(8, int(kw * 0.5)))
                p.setFont(f)
                p.setPen(QPen(QColor("#555555")))
                p.drawText(QRectF(r.left(), r.bottom() - kw * 0.9, r.width(), kw * 0.8),
                           Qt.AlignmentFlag.AlignCenter, f"C{n // 12 - 1}")
        bw = kw * 0.6
        bh = key_h * 0.62
        for n in range(self._low, self._low + span):
            if n % 12 not in self.BLACK or (n - 1) not in x_of:
                continue
            x = x_of[n - 1] + kw - bw / 2
            r = QRectF(x, keys_top, bw, bh)
            col = self._key_color(n, now, white=False)
            g = QLinearGradient(0, r.top(), 0, r.bottom())
            g.setColorAt(0.0, col.lighter(130))
            g.setColorAt(1.0, col)
            p.setPen(QPen(QColor("#050505"), 1))
            p.setBrush(g)
            p.drawRoundedRect(r, 2, 2)

        # header: preset name, then chord + notes
        title_h = 0
        if self._title:
            ft = QFont(self.font())
            ft.setPixelSize(max(13, int(w / 14)))
            ft.setBold(True)
            p.setFont(ft)
            fm = p.fontMetrics()
            lines = []
            words = self._title.split()
            cur = ""
            for word in words:                       # wrap to two lines, elide the rest
                trial = (cur + " " + word).strip()
                if fm.horizontalAdvance(trial) <= w - 20 or not cur:
                    cur = trial
                else:
                    lines.append(cur)
                    cur = word
            lines.append(cur)
            if len(lines) > 2:
                lines = lines[:2]
                lines[1] = fm.elidedText(" ".join(lines[1:] + words[len(" ".join(lines).split()):]), Qt.TextElideMode.ElideRight, w - 20)
            line_h = fm.height() + 1
            p.setPen(QPen(TEXT))
            for i, ln in enumerate(lines):
                p.drawText(QRectF(10, 6 + i * line_h, w - 20, line_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                           fm.elidedText(ln, Qt.TextElideMode.ElideRight, w - 20))
            title_h = line_h * len(lines) + 4
            p.setPen(QPen(QColor("#2a2a2a"), 1))
            p.drawLine(QPointF(10, 6 + title_h), QPointF(w - 10, 6 + title_h))
            title_h += 4
        f = QFont(self.font())
        f.setPixelSize(max(16, int(w / 7.5)))
        f.setBold(True)
        p.setFont(f)
        head = QRectF(10, 6 + title_h, w - 20, max(30, keys_top - 20 - title_h))
        if self._held:
            p.setPen(QPen(ACCENT))
            p.drawText(QRectF(head.left(), head.top(), head.width(), head.height() * 0.5),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._chord)
            f2 = QFont(self.font())
            f2.setPixelSize(max(11, int(w / 17)))
            p.setFont(f2)
            p.setPen(QPen(TEXT))
            p.drawText(QRectF(head.left(), head.top() + head.height() * 0.5, head.width(), head.height() * 0.28),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
                       note_list(self._held.keys()))
            if self._last:
                p.setPen(QPen(DIM))
                p.drawText(QRectF(head.left(), head.top() + head.height() * 0.78, head.width(), head.height() * 0.22),
                           Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                           f"{len(self._held)} held · vel {self._last[1]}")
        elif self._chord and now - self._chord_t < 2.5:
            p.setPen(QPen(DIM))
            p.drawText(QRectF(head.left(), head.top(), head.width(), head.height() * 0.5),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._chord)
        else:
            p.setPen(QPen(TEXT))
            p.drawText(head, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Play")
        if self._last:
            vel = self._last[1]
            bwid = min(120.0, w * 0.3)
            bar = QRectF(w - bwid - 10, head.top() + 6, bwid, 10)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(PAD_BASE)
            p.drawRoundedRect(bar, 5, 5)
            fill = QRectF(bar)
            fill.setWidth(bar.width() * vel / 127.0)
            p.setBrush(ACCENT_HOT if vel >= 110 else ACCENT)
            p.drawRoundedRect(fill, 5, 5)

        # footer: sustain / mod / bend
        fy = h - footer_h + 4
        f4 = QFont(self.font())
        f4.setPixelSize(max(10, int(w / 19)))
        p.setFont(f4)
        p.setPen(QPen(ACCENT if self._sustain else DIM))
        p.drawText(QRectF(10, fy, w * 0.3, footer_h - 8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "SUSTAIN" if self._sustain else "sustain")
        p.setPen(QPen(DIM))
        p.drawText(QRectF(w * 0.33, fy, w * 0.12, footer_h - 8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "mod")
        bar = QRectF(w * 0.45, fy + (footer_h - 8) / 2 - 4, w * 0.18, 8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PAD_BASE)
        p.drawRoundedRect(bar, 4, 4)
        fill = QRectF(bar)
        fill.setWidth(bar.width() * self._mod / 127.0)
        p.setBrush(ACCENT)
        p.drawRoundedRect(fill, 4, 4)
        p.setPen(QPen(DIM))
        p.drawText(QRectF(w * 0.66, fy, w * 0.12, footer_h - 8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "bend")
        bar = QRectF(w * 0.78, fy + (footer_h - 8) / 2 - 4, w * 0.19, 8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PAD_BASE)
        p.drawRoundedRect(bar, 4, 4)
        rel = (self._bend - 8192) / 8192.0
        mid = bar.center().x()
        if abs(rel) > 0.02:
            p.setBrush(ACCENT_HOT)
            p.drawRoundedRect(QRectF(min(mid, mid + rel * bar.width() / 2), bar.top(), abs(rel) * bar.width() / 2, bar.height()), 2, 2)
        else:
            p.setBrush(PAD_RING)
            p.drawRect(QRectF(mid - 1.5, bar.top(), 3, bar.height()))
        p.end()

    def _key_color(self, n: int, now: float, white: bool) -> QColor:
        base = QColor("#ece9e0") if white else QColor("#1b1b1b")
        vel = self._held.get(n)
        if vel is not None:
            return _mix(base, ACCENT_HOT if vel >= 110 else ACCENT, 0.55 + 0.45 * vel / 127.0)
        rel = self._released.get(n)
        if rel is not None:
            t_off, v = rel
            k = max(0.0, 1 - (now - t_off) / self.FADE_S)
            return _mix(base, ACCENT, k * (0.4 + 0.5 * v / 127.0))
        return base


# --------------------------------------------------------------------------- #
# chains
# --------------------------------------------------------------------------- #

class ChainVisualizer(QWidget):
    """Guitar / effects: the signal path drawn as a pedalboard (guitar -> pedals -> head -> cab -> FX -> out)."""

    KIND_WORDS = (
        ("cab", r"\bcab|cabinet|\bir\b|impulse|speaker|\d+x1[02]\b|greenback|v30|celestion"),
        ("amp", r"\bamp\b|\bhead\b|combo|jcm|plexi|marshall|fender|\bvox\b|ac30|mesa|boogie|orange|bogner|dumble|"
                r"matchless|ampeg|hiwatt|soldano|friedman|peavey|5150|rectifier|twin|deluxe|bassman|tweed|princeton|"
                r"supro|laney|engl|diezel|svt|jca|blackstar"),
        ("reverb", r"reverb|\bverb\b|\bhall\b|plate|spring|\broom\b|cathedral|ambien"),
        ("echo", r"delay|echo|tape|slap|ping"),
        ("pedal", r"comp|gate|\beq\b|boost|drive|\bod\b|\bts\d|screamer|fuzz|dist|chorus|flang|phas|trem|wah|pitch|"
                  r"vibrato|octav|whammy|pedal|muff|\brat\b|klon|centaur|tube|preamp|capture|nam\b"),
        ("guitar", r"guitar in|^input$|^in$"),
        ("midi", r"midi"),
        ("out", r"^out$|output|main out"),
        ("plugin", r"tone3000|plugin|vst|lv2|clap|carla|omni-84|decent"),
    )
    KIND_FILL = {"pedal": "#173117", "amp": "#33250f", "cab": "#242424", "echo": "#1a2230", "reverb": "#1e1a30",
                 "fx": "#1c1c1c", "plugin": "#1c1c1c", "guitar": "#1c1c1c", "midi": "#1c1c1c", "out": "#1c1c1c"}

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._title = "Signal chain"
        self._blocks: list[tuple[str, str]] = []
        self._status = "Load a chain preset"
        self._note = ""
        self._ok = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.addStretch(1)
        self.ui_btn = QPushButton("Open plugin window")
        self.ui_btn.setProperty("kind", "small")
        self.ui_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ui_btn.setFixedHeight(36)
        self.ui_btn.hide()
        lay.addWidget(self.ui_btn)
        self.capture_btn = QPushButton("Capture")             # generated NAM presets: swap the captured gear
        self.capture_btn.setProperty("kind", "small")
        self.capture_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.capture_btn.setFixedHeight(36)
        self.capture_btn.hide()
        lay.addWidget(self.capture_btn)
        self.tuner_btn = QPushButton("Tuner")
        self.tuner_btn.setProperty("kind", "small")
        self.tuner_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tuner_btn.setFixedHeight(36)
        lay.addWidget(self.tuner_btn)

    @classmethod
    def guess_kind(cls, name: str) -> str:
        low = name.lower()
        for kind, rx in cls.KIND_WORDS:
            if re.search(rx, low):
                return kind
        return "fx"

    def set_chain(self, title: str, blocks: list, source_label: str = "Guitar in", note: str = "") -> None:
        self._title = title
        self._note = note
        src_kind = "midi" if "midi" in source_label.lower() else "guitar"
        rows: list[tuple[str, str]] = [(src_kind, source_label)]
        for b in blocks:
            if isinstance(b, (tuple, list)) and len(b) == 2:
                rows.append((str(b[0]), str(b[1])))
            else:
                rows.append((self.guess_kind(str(b)), str(b)))
        rows.append(("out", "Out"))
        self._blocks = rows
        self.update()

    def set_status(self, text: str, ok: bool) -> None:
        self._status = text
        self._ok = ok
        self.update()

    def set_plugin_button(self, label: str | None) -> None:
        if label:
            self.ui_btn.setText(label)
            self.ui_btn.show()
        else:
            self.ui_btn.hide()
        self.update()

    def set_capture_button(self, label: str | None) -> None:
        if label:
            self.capture_btn.setText(label)
            self.capture_btn.show()
        else:
            self.capture_btn.hide()
        self.update()

    @staticmethod
    def blocks_from_carxp(path: str) -> list[str]:
        import xml.etree.ElementTree as ET
        try:
            root = ET.parse(path).getroot()
        except Exception:
            return []
        names = []
        for plug in root.iter("Plugin"):
            info = plug.find("Info")
            if info is None:
                continue
            name = (info.findtext("Name") or info.findtext("Label") or info.findtext("URI") or "?").strip()
            if "#" in name:
                name = name.rsplit("#", 1)[-1]
            names.append(name[:18])
        return names

    # ---- icons -------------------------------------------------------------
    def _icon(self, p: QPainter, kind: str, box: QRectF, lit: bool) -> None:
        s = box.height()
        cx, cy = box.center().x(), box.center().y()
        ink = QColor(ACCENT if lit else "#cfcfc0")
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if kind == "pedal":
            body = QRectF(cx - s * 0.28, cy - s * 0.42, s * 0.56, s * 0.84)
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#1f3d1f"))
            p.drawRoundedRect(body, 3, 3)
            p.setBrush(QColor("#0c0c0c"))
            p.drawEllipse(QPointF(cx, cy - s * 0.18), s * 0.12, s * 0.12)       # knob
            p.setBrush(QColor("#9a9a90"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(cx, cy + s * 0.22), s * 0.1, s * 0.1)         # footswitch
            p.setBrush(QColor(ACCENT_HOT) if lit else QColor("#6a2b2b"))
            p.drawEllipse(QPointF(cx + s * 0.17, cy - s * 0.3), s * 0.04, s * 0.04)   # LED
        elif kind == "amp":
            body = QRectF(cx - s * 0.44, cy - s * 0.26, s * 0.88, s * 0.52)
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#3a2c12"))
            p.drawRoundedRect(body, 3, 3)
            p.setPen(QPen(ink, 1.4))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx - s * 0.14, cy - s * 0.4, s * 0.28, s * 0.22), 0, 180 * 16)      # handle
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(BRASS_LIGHT)
            for dx in (-0.26, -0.09, 0.09, 0.26):
                p.drawEllipse(QPointF(cx + dx * s, cy - s * 0.08), s * 0.05, s * 0.05)           # knobs
            p.setBrush(QColor("#111111"))
            p.drawRect(QRectF(cx - s * 0.36, cy + s * 0.06, s * 0.72, s * 0.1))                   # grille strip
        elif kind == "cab":
            body = QRectF(cx - s * 0.4, cy - s * 0.4, s * 0.8, s * 0.8)
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#262626"))
            p.drawRoundedRect(body, 3, 3)
            p.setPen(QPen(BRASS_DARK, 1.2))
            p.setBrush(QColor("#0e0e0e"))
            p.drawEllipse(QPointF(cx, cy), s * 0.3, s * 0.3)
            p.setBrush(BRASS)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(cx, cy), s * 0.11, s * 0.11)
        elif kind in ("echo", "reverb", "fx"):
            p.setPen(QPen(ink, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            if kind == "echo":
                for i, hgt in enumerate((0.7, 0.5, 0.32, 0.18)):
                    x = cx - s * 0.33 + i * s * 0.22
                    p.drawLine(QPointF(x, cy + s * hgt / 2), QPointF(x, cy - s * hgt / 2))
            else:
                pts = [QPointF(cx - s * 0.4 + t * s * 0.8, cy + math.sin(t * math.pi * 3) * s * 0.3 * (1 - t * 0.6))
                       for t in (k / 24 for k in range(25))]
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPolyline(pts)
        elif kind == "guitar":
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#3a2c22"))
            p.drawEllipse(QPointF(cx - s * 0.1, cy + s * 0.14), s * 0.24, s * 0.2)
            p.drawEllipse(QPointF(cx - s * 0.02, cy - s * 0.08), s * 0.19, s * 0.16)
            p.setPen(QPen(ink, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cx + s * 0.05, cy - s * 0.14), QPointF(cx + s * 0.42, cy - s * 0.42))
        elif kind == "midi":
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#1c1c1c"))
            p.drawEllipse(QPointF(cx, cy), s * 0.36, s * 0.36)
            p.setBrush(ink)
            p.setPen(Qt.PenStyle.NoPen)
            for ang in (-60, -30, 0, 30, 60):
                a = math.radians(ang - 90)
                p.drawEllipse(QPointF(cx + math.cos(a) * s * 0.22, cy + math.sin(a) * s * 0.22), s * 0.045, s * 0.045)
        elif kind == "plugin":
            body = QRectF(cx - s * 0.42, cy - s * 0.32, s * 0.84, s * 0.64)
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#1c1c1c"))
            p.drawRoundedRect(body, 3, 3)
            p.drawLine(QPointF(body.left(), body.top() + s * 0.16), QPointF(body.right(), body.top() + s * 0.16))
            p.setPen(QPen(ink, 1.4))
            for i in range(3):
                x = body.left() + s * 0.14 + i * s * 0.22
                p.drawLine(QPointF(x, body.bottom() - s * 0.1), QPointF(x, body.top() + s * 0.3 + i * s * 0.08))
        else:   # out: a speaker
            p.setPen(QPen(ink, 1.6))
            p.setBrush(QColor("#1c1c1c"))
            p.drawRect(QRectF(cx - s * 0.36, cy - s * 0.14, s * 0.18, s * 0.28))
            cone = QPolygonF([QPointF(cx - s * 0.18, cy - s * 0.14), QPointF(cx + s * 0.02, cy - s * 0.34),
                              QPointF(cx + s * 0.02, cy + s * 0.34), QPointF(cx - s * 0.18, cy + s * 0.14)])
            p.drawPolygon(cone)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for k in (0.2, 0.34):
                p.drawArc(QRectF(cx + s * 0.02 - k * s, cy - k * s, 2 * k * s, 2 * k * s), -45 * 16, 90 * 16)

    def paintEvent(self, _event) -> None:
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), BG)
        f = QFont(self.font())
        f.setPixelSize(max(12, int(w / 13)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(TEXT))
        title_h = max(26, int(h * 0.11))
        p.drawText(QRectF(12, 6, w - 24, title_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)
        rows = self._blocks or [("guitar", "Guitar in"), ("fx", "..."), ("out", "Out")]
        reserved = (self.ui_btn.height() + 8 if self.ui_btn.isVisible() else 0) + self.tuner_btn.height() + 14
        status_h = max(34, int(h * 0.15))
        top = 8 + title_h
        bottom = h - reserved - status_h
        n = len(rows)
        gap = 5
        bh = min(34.0, max(16.0, (bottom - top - gap * (n - 1)) / n))
        f2 = QFont(self.font())
        f2.setPixelSize(max(10, min(14, int(bh * 0.5))))
        p.setFont(f2)
        y = float(top)
        cx = 14 + bh * 0.5 + 6
        for i, (kind, name) in enumerate(rows):
            r = QRectF(14, y, w - 28, bh)
            is_end = i in (0, n - 1)
            lit = self._ok and (is_end or kind in ("pedal", "amp", "cab", "echo", "reverb", "fx", "plugin"))
            g = QLinearGradient(0, r.top(), 0, r.bottom())
            base = QColor(self.KIND_FILL.get(kind, "#1c1c1c"))
            g.setColorAt(0.0, _mix(base.lighter(135), ACCENT, 0.25 if (is_end and self._ok) else 0.0))
            g.setColorAt(1.0, _mix(base, ACCENT, 0.15 if (is_end and self._ok) else 0.0))
            p.setPen(QPen(ACCENT if (is_end and self._ok) else PAD_RING, 1.5))
            p.setBrush(g)
            p.drawRoundedRect(r, 7, 7)
            self._icon(p, kind, QRectF(r.left() + 6, r.top() + 2, bh - 4, bh - 4), lit)
            p.setFont(f2)
            p.setPen(QPen(TEXT if not is_end or self._ok else DIM))
            fm = p.fontMetrics()
            label = fm.elidedText(name, Qt.TextElideMode.ElideRight, int(r.width() - bh - 16))
            p.drawText(QRectF(r.left() + bh + 8, r.top(), r.width() - bh - 12, bh),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            if i < n - 1:                                        # the cable to the next box
                p.setPen(QPen(QColor("#4a4a4a"), 2.2))
                p.drawLine(QPointF(cx, y + bh), QPointF(cx, y + bh + gap))
            y += bh + gap
        f3 = QFont(self.font())
        f3.setPixelSize(max(10, min(13, int(w / 18))))
        p.setFont(f3)
        p.setPen(QPen(ACCENT if self._ok else QColor("#ffb4a2")))
        text = self._status if not self._note else f"{self._status}\n{self._note}"
        p.drawText(QRectF(12, bottom + 2, w - 24, status_h - 2),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, text)
        p.end()

__all__ = ["DrumVisualizer", "KeyboardVisualizer", "ChainVisualizer", "pitch_name", "math"]
