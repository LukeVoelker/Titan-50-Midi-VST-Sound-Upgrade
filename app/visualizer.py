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
import time
from collections import deque
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QConicalGradient, QFont, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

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
    energy: float = 0.0
    t_hit: float = 0.0
    last_vel: int = 0
    flash_color: QColor = field(default_factory=lambda: QColor(ACCENT))


DEFAULT_PADS: list[Pad] = [
    Pad("crash", "Crash", 0.21, 0.17, 0.115, {49, 55, 52, 57}, "cymbal"),
    Pad("ride", "Ride", 0.77, 0.21, 0.125, {51, 53, 59}, "cymbal"),
    Pad("tom1", "Tom 1", 0.41, 0.30, 0.09, {48, 50}),
    Pad("tom2", "Tom 2", 0.60, 0.30, 0.09, {45, 47}),
    Pad("hihat", "Hi-Hat", 0.16, 0.50, 0.105, {42, 44, 46, 22, 26, 23, 21, 85, 86}, "hihat"),
    Pad("snare", "Snare", 0.35, 0.58, 0.115, {38, 40, 37, 39}),
    Pad("floor", "Floor", 0.71, 0.60, 0.12, {41, 43}),
    Pad("kick", "Kick", 0.50, 0.80, 0.14, {35, 36}, "kick"),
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
        self._pads = [Pad(p.key, p.label, p.cx, p.cy, p.r, set(p.notes), p.kind) for p in DEFAULT_PADS]
        self._note_to_pad: dict[int, Pad] = {}
        self._rebuild_index()
        self._queue: deque[tuple[int, int]] = deque(maxlen=256)
        self._last: tuple[str, int, int] | None = None
        self._last_t = 0.0
        self._hh_pos = 0
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ---- configuration -----------------------------------------------------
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
        header_h = 56 if compact else 64
        footer_h = 44 if compact else 54
        kit_rect = QRectF(6, header_h, w - 12, h - header_h - footer_h)
        kw, kh = kit_rect.width(), kit_rect.height()

        floor = QLinearGradient(0, kit_rect.top(), 0, kit_rect.bottom())
        floor.setColorAt(0.0, QColor("#0c0c0c"))
        floor.setColorAt(1.0, QColor("#171717"))
        p.fillRect(kit_rect, floor)

        for pad in sorted(self._pads, key=lambda q: q.cy):      # back row first
            cx = kit_rect.left() + pad.cx * kw
            cy = kit_rect.top() + pad.cy * kh
            r = pad.r * min(kw, kh * 1.25)
            self._draw_pad(p, pad, QPointF(cx, cy), r)

        # header: last hit
        f = QFont(self.font())
        f.setPixelSize(18 if compact else 22)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(TEXT))
        if self._last:
            label, note, vel = self._last
            nm = note_name(note)
            title = label if (label != nm and not label.startswith("note")) else (nm or label)
            p.drawText(QRectF(14, 8, w - 28, 28), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
            f2 = QFont(self.font())
            f2.setPixelSize(13 if compact else 17)
            p.setFont(f2)
            p.setPen(QPen(DIM))
            p.drawText(QRectF(14, 34, w - 28, 22), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"note {note}   velocity {vel}")
            bw = min(136.0, w * 0.34)
            bar = QRectF(w - bw - 12, 16, bw, 12)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(PAD_BASE)
            p.drawRoundedRect(bar, 6, 6)
            fill = QRectF(bar)
            fill.setWidth(bar.width() * vel / 127.0)
            p.setBrush(ACCENT_HOT if vel >= 110 else ACCENT)
            p.drawRoundedRect(fill, 6, 6)
        else:
            p.drawText(QRectF(14, 8, w - 28, 48), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "Hit a pad")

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
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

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

        # header: chord + notes
        f = QFont(self.font())
        f.setPixelSize(max(16, int(w / 7.5)))
        f.setBold(True)
        p.setFont(f)
        head = QRectF(10, 6, w - 20, keys_top - 20)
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
            bar = QRectF(w - bwid - 10, 12, bwid, 10)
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
    """Guitar / effects: the signal path as blocks plus the routing status."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._title = "Signal chain"
        self._blocks: list[str] = []
        self._status = "Load a chain preset"
        self._ok = False

    def set_chain(self, title: str, blocks: list[str], source_label: str = "Guitar in") -> None:
        self._title = title
        self._blocks = [source_label] + list(blocks) + ["Out"]
        self.update()

    def set_status(self, text: str, ok: bool) -> None:
        self._status = text
        self._ok = ok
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
        p.drawText(QRectF(12, 6, w - 24, int(h * 0.12)), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)
        blocks = self._blocks or ["Guitar in", "...", "Out"]
        top = int(h * 0.16)
        bottom = int(h * 0.82)
        n = len(blocks)
        gap = 6
        bh = min(34, max(18, (bottom - top - gap * (n - 1)) / n))
        f2 = QFont(self.font())
        f2.setPixelSize(max(10, int(bh * 0.5)))
        p.setFont(f2)
        y = top
        for i, name in enumerate(blocks):
            r = QRectF(14, y, w - 28, bh)
            is_end = i in (0, n - 1)
            g = QLinearGradient(0, r.top(), 0, r.bottom())
            g.setColorAt(0.0, _mix(QColor("#2a2a2a"), ACCENT, 0.3 if (is_end and self._ok) else 0.0))
            g.setColorAt(1.0, _mix(QColor("#161616"), ACCENT, 0.2 if (is_end and self._ok) else 0.0))
            p.setPen(QPen(ACCENT if (is_end and self._ok) else PAD_RING, 1.5))
            p.setBrush(g)
            p.drawRoundedRect(r, 7, 7)
            p.setPen(QPen(TEXT if not is_end or self._ok else DIM))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, name)
            if i < n - 1:
                p.setPen(QPen(PAD_RING, 2))
                cx = w / 2
                p.drawLine(QPointF(cx, y + bh), QPointF(cx, y + bh + gap))
            y += bh + gap
        f3 = QFont(self.font())
        f3.setPixelSize(max(10, int(w / 18)))
        p.setFont(f3)
        p.setPen(QPen(ACCENT if self._ok else QColor("#ffb4a2")))
        p.drawText(QRectF(12, int(h * 0.84), w - 24, int(h * 0.14)),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap, self._status)
        p.end()


__all__ = ["DrumVisualizer", "KeyboardVisualizer", "ChainVisualizer", "pitch_name", "math"]
