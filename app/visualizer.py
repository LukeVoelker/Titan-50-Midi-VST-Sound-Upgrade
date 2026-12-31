"""
SoundJam - live drum visualiser.

A schematic top-down kit. Each pad lights up when its note arrives, with the
flash size/brightness following velocity and fading out over ~400 ms. Shows
the last hit (name, note, velocity), a velocity bar and the hi-hat pedal
position. Fed from the MIDI thread through a lock-free deque; painting
happens on a 30 fps QTimer that only runs while something is lit.
"""
from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from midi_router import note_name

ACCENT = QColor("#5ad85a")
ACCENT_HOT = QColor("#ffd166")
BG = QColor("#0c0c0c")
PAD_BASE = QColor("#1e1e1e")
PAD_RING = QColor("#343434")
TEXT = QColor("#f0f0e0")
DIM = QColor("#9a9a90")


@dataclass
class Pad:
    key: str
    label: str
    cx: float            # relative centre (0..1)
    cy: float
    r: float             # relative radius (fraction of widget width)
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


class DrumVisualizer(QWidget):
    FADE_S = 0.45

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(260, 300)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._pads = [Pad(p.key, p.label, p.cx, p.cy, p.r, set(p.notes), p.kind) for p in DEFAULT_PADS]
        self._note_to_pad: dict[int, Pad] = {}
        self._rebuild_index()
        self._queue: deque[tuple[int, int]] = deque(maxlen=256)
        self._last: tuple[str, int, int] | None = None
        self._last_t = 0.0
        self._hh_pos = 0
        self._unknown_notes: deque[int] = deque(maxlen=4)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ---- configuration -----------------------------------------------------
    def set_visual_map(self, mapping: dict | None) -> None:
        """
        Optional per-kit override: {"snare": [38, 40], "tom1": [48], ...}.
        Pads not mentioned keep their GM defaults.
        """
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
                self._unknown_notes.append(note)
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

        header_h = 64 if w > 300 else 56
        footer_h = 54 if w > 300 else 46
        kit_rect = QRectF(6, header_h, w - 12, h - header_h - footer_h)
        kw, kh = kit_rect.width(), kit_rect.height()

        # pads
        for pad in self._pads:
            cx = kit_rect.left() + pad.cx * kw
            cy = kit_rect.top() + pad.cy * kh
            r = pad.r * min(kw, kh * 1.25)
            self._draw_pad(p, pad, QPointF(cx, cy), r)

        # header: last hit
        p.setPen(QPen(TEXT))
        f = QFont(self.font())
        f.setPixelSize(22 if w > 300 else 18)
        f.setBold(True)
        p.setFont(f)
        if self._last:
            label, note, vel = self._last
            nm = note_name(note)
            title = f"{label}" if label != nm and not label.startswith("note") else (nm or label)
            p.drawText(QRectF(14, 8, w - 28, 28), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"{title}")
            f2 = QFont(self.font())
            f2.setPixelSize(17 if w > 300 else 13)
            p.setFont(f2)
            p.setPen(QPen(DIM))
            p.drawText(QRectF(14, 34, w - 28, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"note {note}   velocity {vel}")
            # velocity bar on the right of the header
            bw = min(136.0, w * 0.34)
            bar = QRectF(w - bw - 12, 16, bw, 12)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(PAD_BASE)
            p.drawRoundedRect(bar, 6, 6)
            fill = QRectF(bar)
            fill.setWidth(bar.width() * vel / 127.0)
            p.setBrush(ACCENT_HOT if vel >= 110 else ACCENT)
            p.drawRoundedRect(fill, 6, 6)
            if w > 300:
                p.setPen(QPen(DIM))
                p.drawText(QRectF(w - bw - 12, 34, bw, 22), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                           "velocity")
        else:
            p.drawText(QRectF(14, 8, w - 28, 48), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "Hit a pad")

        # footer: hi-hat pedal position
        p.setPen(QPen(DIM))
        f3 = QFont(self.font())
        f3.setPixelSize(16)
        p.setFont(f3)
        p.drawText(QRectF(14, h - footer_h + 6, 120, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "Hi-hat pedal")
        bar = QRectF(14, h - footer_h + 30, w - 28, 12)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PAD_BASE)
        p.drawRoundedRect(bar, 6, 6)
        fill = QRectF(bar)
        fill.setWidth(max(6.0, bar.width() * self._hh_pos / 127.0))
        p.setBrush(ACCENT)
        p.drawRoundedRect(fill, 6, 6)
        p.setPen(QPen(DIM))
        state = "closed" if self._hh_pos >= 100 else ("half" if self._hh_pos >= 60 else "open")
        p.drawText(QRectF(w - 120, h - footer_h + 6, 106, 20), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   state)
        p.end()

    def _draw_pad(self, p: QPainter, pad: Pad, c: QPointF, r: float) -> None:
        e = max(0.0, min(1.0, pad.energy))
        # glow
        if e > 0:
            glow = QColor(pad.flash_color)
            glow.setAlphaF(0.35 * e)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            gr = r * (1.15 + 0.35 * e)
            p.drawEllipse(c, gr, gr)
        base = QColor(PAD_BASE)
        if e > 0:
            base = _mix(PAD_BASE, pad.flash_color, 0.15 + 0.85 * e)
        p.setBrush(base)
        p.setPen(QPen(PAD_RING, 2))
        if pad.kind == "cymbal":
            p.drawEllipse(c, r, r * 0.78)
            p.setPen(QPen(_mix(PAD_RING, pad.flash_color, e), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(c, r * 0.55, r * 0.42)
            p.drawEllipse(c, r * 0.2, r * 0.15)
        elif pad.kind == "hihat":
            p.drawEllipse(c, r, r * 0.78)
            p.setPen(QPen(_mix(PAD_RING, pad.flash_color, e), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(c, r * 0.5, r * 0.38)
        else:
            p.drawEllipse(c, r, r)
            p.setPen(QPen(_mix(PAD_RING, pad.flash_color, e), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(c, r * 0.8, r * 0.8)
        # label
        f = QFont(self.font())
        f.setPixelSize(15 if r < 45 else 17)
        f.setBold(e > 0.3)
        p.setFont(f)
        p.setPen(QPen(TEXT if e > 0.3 else DIM))
        rect = QRectF(c.x() - r * 1.3, c.y() - 12, r * 2.6, 24)
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, pad.label)
        if e > 0.05 and pad.last_vel:
            f.setPixelSize(13)
            p.setFont(f)
            p.setPen(QPen(TEXT))
            p.drawText(QRectF(c.x() - r, c.y() + 10, r * 2, 20), Qt.AlignmentFlag.AlignCenter, str(pad.last_vel))


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(int(a.red() + (b.red() - a.red()) * t),
                  int(a.green() + (b.green() - a.green()) * t),
                  int(a.blue() + (b.blue() - a.blue()) * t))


class KeyboardVisualizer(QWidget):
    """
    Keys mode: three octaves of piano keys that light up while notes are held
    (brightness follows velocity, release fades out), plus last note name,
    velocity bar, sustain pedal, mod wheel and pitch bend indicators. The
    visible range slides to keep the played notes on screen.
    """
    OCTAVES = 3
    FADE_S = 0.35
    BLACK = {1, 3, 6, 8, 10}

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._queue: deque[tuple[str, int, int]] = deque(maxlen=512)
        self._held: dict[int, int] = {}          # note -> velocity
        self._released: dict[int, tuple[float, int]] = {}
        self._low = 48                            # C3
        self._last: tuple[int, int] | None = None
        self._last_t = 0.0
        self._sustain = False
        self._mod = 0
        self._bend = 8192
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ---- feed (any thread) -------------------------------------------------
    def midi_event(self, kind: str, a: int, b: int) -> None:
        self._queue.append((kind, a, b))

    # ---- animation ---------------------------------------------------------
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
        for n, (t_off, _v) in list(self._released.items()):
            if now - t_off > self.FADE_S:
                del self._released[n]
            dirty = True
        if dirty:
            self.update()

    def _slide_to(self, note: int) -> None:
        span = self.OCTAVES * 12
        if note < self._low:
            self._low = max(0, (note // 12) * 12)
        elif note >= self._low + span:
            self._low = min(120 - span, (note // 12) * 12 - span + 12)

    # ---- painting ----------------------------------------------------------
    def paintEvent(self, _event) -> None:
        from midi_router import pitch_name
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), BG)
        header_h = int(h * 0.19)
        footer_h = int(h * 0.17)
        keys_rect = QRectF(8, header_h, w - 16, h - header_h - footer_h)
        now = time.monotonic()

        # header
        f = QFont(self.font())
        f.setPixelSize(max(12, int(w / 11)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(TEXT))
        if self._last:
            note, vel = self._last
            p.drawText(QRectF(10, 4, w * 0.55, header_h * 0.55), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       pitch_name(note))
            f2 = QFont(self.font())
            f2.setPixelSize(max(10, int(w / 17)))
            p.setFont(f2)
            p.setPen(QPen(DIM))
            p.drawText(QRectF(10, header_h * 0.5, w * 0.6, header_h * 0.45),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"note {note}  vel {vel}  {len(self._held)} held")
            bar = QRectF(w * 0.6, header_h * 0.22, w * 0.36, max(8.0, header_h * 0.18))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(PAD_BASE)
            p.drawRoundedRect(bar, 5, 5)
            fill = QRectF(bar)
            fill.setWidth(bar.width() * vel / 127.0)
            p.setBrush(ACCENT_HOT if vel >= 110 else ACCENT)
            p.drawRoundedRect(fill, 5, 5)
        else:
            p.drawText(QRectF(10, 0, w - 20, header_h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "Play a key")

        # keys
        span = self.OCTAVES * 12
        whites = [n for n in range(self._low, self._low + span) if n % 12 not in self.BLACK]
        kw = keys_rect.width() / max(1, len(whites))
        x_of = {}
        for i, n in enumerate(whites):
            x_of[n] = keys_rect.left() + i * kw
        for n in whites:
            r = QRectF(x_of[n], keys_rect.top(), kw - 1.5, keys_rect.height())
            col = self._key_color(n, now, white=True)
            p.setPen(QPen(QColor("#0e1014"), 1))
            p.setBrush(col)
            p.drawRoundedRect(r, 3, 3)
            if n % 12 == 0:
                f3 = QFont(self.font())
                f3.setPixelSize(max(9, int(kw * 0.55)))
                p.setFont(f3)
                p.setPen(QPen(QColor("#343434")))
                p.drawText(QRectF(r.left(), r.bottom() - kw * 0.9, r.width(), kw * 0.8),
                           Qt.AlignmentFlag.AlignCenter, f"C{n // 12 - 1}")
        bw = kw * 0.62
        bh = keys_rect.height() * 0.6
        for n in range(self._low, self._low + span):
            if n % 12 not in self.BLACK:
                continue
            left_white = n - 1
            if left_white not in x_of:
                continue
            x = x_of[left_white] + kw - bw / 2
            r = QRectF(x, keys_rect.top(), bw, bh)
            p.setPen(QPen(QColor("#0e1014"), 1))
            p.setBrush(self._key_color(n, now, white=False))
            p.drawRoundedRect(r, 2, 2)

        # footer: sustain / mod / bend
        fy = h - footer_h + 4
        f4 = QFont(self.font())
        f4.setPixelSize(max(10, int(w / 19)))
        p.setFont(f4)
        p.setPen(QPen(ACCENT if self._sustain else DIM))
        p.drawText(QRectF(10, fy, w * 0.3, footer_h - 8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "SUSTAIN" if self._sustain else "sustain")
        # mod wheel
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
        # pitch bend (centre zero)
        p.setPen(QPen(DIM))
        p.drawText(QRectF(w * 0.66, fy, w * 0.12, footer_h - 8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "bend")
        bar = QRectF(w * 0.78, fy + (footer_h - 8) / 2 - 4, w * 0.19, 8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PAD_BASE)
        p.drawRoundedRect(bar, 4, 4)
        rel = (self._bend - 8192) / 8192.0
        mid = bar.center().x()
        fill = QRectF(min(mid, mid + rel * bar.width() / 2), bar.top(), abs(rel) * bar.width() / 2, bar.height())
        p.setBrush(ACCENT_HOT if abs(rel) > 0.02 else PAD_RING)
        p.drawRoundedRect(fill if abs(rel) > 0.02 else QRectF(mid - 1.5, bar.top(), 3, bar.height()), 2, 2)
        p.end()

    def _key_color(self, n: int, now: float, white: bool) -> QColor:
        base = QColor("#e6e9ee") if white else QColor("#1a1e26")
        vel = self._held.get(n)
        if vel is not None:
            return _mix(base, ACCENT_HOT if vel >= 110 else ACCENT, 0.55 + 0.45 * vel / 127.0)
        rel = self._released.get(n)
        if rel is not None:
            t_off, v = rel
            k = max(0.0, 1 - (now - t_off) / self.FADE_S)
            return _mix(base, ACCENT, k * (0.4 + 0.5 * v / 127.0))
        return base


class ChainVisualizer(QWidget):
    """
    Guitar / effects mode: shows the signal path as blocks
    (Guitar in -> pedal -> amp -> cab -> reverb -> Out) read from the preset's
    Carla project, plus the input/output routing status reported by the engine.
    """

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
        """Plugin names in a Carla project file, in rack order."""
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
            col = _mix(PAD_BASE, ACCENT, 0.35) if (is_end and self._ok) else PAD_BASE
            p.setPen(QPen(ACCENT if (is_end and self._ok) else PAD_RING, 1.5))
            p.setBrush(col)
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


__all__ = ["DrumVisualizer", "KeyboardVisualizer", "ChainVisualizer", "math"]
