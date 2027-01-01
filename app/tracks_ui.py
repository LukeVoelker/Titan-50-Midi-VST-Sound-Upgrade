"""
tracks_ui.py: the Loop / Song page (transport + audio layers), its dialogs (track mix, master effects, record
source, a touch keyboard), the Demos library page and the System check page.

main.py sets `M` to itself before building these pages: the shared scale (M.D), buttons and widgets live there.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QScroller,
                               QSizePolicy, QVBoxLayout, QWidget)

import health
import looper as loopermod
import tracks as tr

M = None  # the main module (set by main.py)
APP_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = APP_DIR.parent / "scripts"

CHIP = {  # status -> (text colour, background)
    "fail": ("#ffb4a2", "#5a2a2a"), "todo": ("#ffd27a", "#4a3a12"), "warn": ("#fff3a0", "#3a3a12"),
    "ok": ("#9be69b", "#143a1a"), "info": ("#c8c8c8", "#262626"),
}


def px(v: float) -> int:
    return M.D.px(v)


def heading(text: str) -> QLabel:
    h = QLabel(text)
    h.setObjectName("heading")
    return h


def flat(text: str, slot=None, kind: str = "flat", width: int | None = None) -> QPushButton:
    b = M.mk_button(text, kind, slot, width)
    b.setFixedHeight(px(36))
    return b


def scroll_area() -> tuple[QScrollArea, QVBoxLayout]:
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
    lay.setContentsMargins(0, 0, px(6), 0)
    lay.setSpacing(px(4))
    lay.addStretch(1)
    area.setWidget(inner)
    return area, lay


def clear_layout(lay) -> None:
    while lay.count() > 1:                       # keep the trailing stretch
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


def frameless(dialog: QDialog, w: int, h: int) -> None:
    dialog.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
    dialog.setModal(True)
    dialog.setFixedSize(px(w), px(h))


# --------------------------------------------------------------------------- #
# touch keyboard
# --------------------------------------------------------------------------- #
class TextDialog(QDialog):
    ROWS = ("1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm")

    def __init__(self, parent, title: str, text: str = ""):
        super().__init__(parent)
        frameless(self, 760, 400)
        self.text = text
        self.shift = not text
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        lay.addWidget(heading(title))
        self.display = QLabel("")
        self.display.setObjectName("mono")
        self.display.setFixedHeight(px(44))
        lay.addWidget(self.display)
        for i, row in enumerate(self.ROWS):
            hl = QHBoxLayout()
            hl.setSpacing(px(4))
            if i:
                hl.addSpacing(px(18 * i))
            for ch in row:
                b = M.mk_button(ch, "flat", lambda _=False, c=ch: self._key(c))
                b.setFixedSize(px(60), px(46))
                hl.addWidget(b)
            hl.addStretch(1)
            lay.addLayout(hl)
        bottom = QHBoxLayout()
        bottom.setSpacing(px(4))
        self.shift_btn = M.ToggleButton("⇧", self.shift, kind="flat")
        self.shift_btn.setFixedSize(px(70), px(46))
        self.shift_btn.clicked.connect(self._shift)
        bottom.addWidget(self.shift_btn)
        for ch in ("-", "'", "&"):
            b = M.mk_button(ch.replace("&", "&&"), "flat", lambda _=False, c=ch: self._key(c))
            b.setFixedSize(px(50), px(46))
            bottom.addWidget(b)
        space = M.mk_button("space", "flat", lambda: self._key(" "))
        space.setFixedHeight(px(46))
        bottom.addWidget(space, 1)
        back = M.mk_button("⌫", "flat", self._backspace)
        back.setFixedSize(px(80), px(46))
        bottom.addWidget(back)
        cancel = M.mk_button("Cancel", None, self.reject)
        cancel.setFixedSize(px(100), px(46))
        bottom.addWidget(cancel)
        done = M.mk_button("Done", "accent", self.accept)
        done.setFixedSize(px(100), px(46))
        bottom.addWidget(done)
        lay.addLayout(bottom)
        lay.addStretch(1)
        self._show()

    def _show(self) -> None:
        self.display.setText(self.text + "▏")

    def _key(self, ch: str) -> None:
        if len(self.text) >= 60:
            return
        self.text += ch.upper() if self.shift and ch.isalpha() else ch
        if self.shift:
            self.shift = False
            self.shift_btn.set_on(False)
        self._show()

    def _shift(self) -> None:
        self.shift = not self.shift
        self.shift_btn.set_on(self.shift)

    def _backspace(self) -> None:
        self.text = self.text[:-1]
        self._show()

    @staticmethod
    def ask(parent, title: str, text: str = "") -> str | None:
        d = TextDialog(parent, title, text)
        return d.text.strip() if d.exec() == QDialog.DialogCode.Accepted else None


# --------------------------------------------------------------------------- #
# dialogs: record source, one track, master effects
# --------------------------------------------------------------------------- #
class SourceDialog(QDialog):
    def __init__(self, parent, session):
        super().__init__(parent)
        frameless(self, 720, 420)
        self.session = session
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        lay.addWidget(heading("Record from"))
        area, inner = scroll_area()
        for s in session.sources():
            b = M.ToggleButton(s["label"], s["key"] == session.source_key, kind="flat")
            b.setFixedHeight(px(44))
            b.clicked.connect(lambda _=False, k=s["key"]: self._pick(k))
            inner.insertWidget(inner.count() - 1, b)
        note = QLabel("The instrument = what you hear (drums, keys or guitar, with the master effects).\n"
                      "An interface input records the raw signal (Behringer, mixer, microphone).")
        note.setObjectName("stat")
        note.setWordWrap(True)
        inner.insertWidget(inner.count() - 1, note)
        lay.addWidget(area, 1)
        lay.addWidget(M.mk_button("Close", "big", self.accept))

    def _pick(self, key: str) -> None:
        self.session.set_source(key)
        self.accept()


class SliderRow(QWidget):
    """label | TouchSlider | value, for a float setting."""
    changed = Signal(float)
    released = Signal()

    def __init__(self, label: str, lo: float, hi: float, value: float, fmt, scale: float = 1.0):
        super().__init__()
        self.scale = scale
        self.fmt = fmt
        hl = QHBoxLayout(self)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(px(8))
        lbl = QLabel(label)
        lbl.setObjectName("stat")
        lbl.setFixedWidth(px(64))
        hl.addWidget(lbl)
        self.slider = M.TouchSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(int(round(lo * scale)), int(round(hi * scale)))
        self.slider.setValue(int(round(value * scale)))
        self.slider.setFixedHeight(px(34))
        self.slider.valueChanged.connect(self._moved)
        self.slider.sliderReleased.connect(self.released.emit)
        hl.addWidget(self.slider, 1)
        self.value_lbl = QLabel(fmt(value))
        self.value_lbl.setObjectName("value")
        self.value_lbl.setFixedWidth(px(96))
        self.value_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(self.value_lbl)

    def value(self) -> float:
        return self.slider.value() / self.scale

    def set_value(self, v: float) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(int(round(v * self.scale)))
        self.slider.blockSignals(False)
        self.value_lbl.setText(self.fmt(v))

    def _moved(self, raw: int) -> None:
        v = raw / self.scale
        self.value_lbl.setText(self.fmt(v))
        self.changed.emit(v)


def fmt_db(v: float) -> str:
    return f"{v:+.1f} dB" if abs(v) >= 0.05 else "0 dB"


def fmt_pan(v: float) -> str:
    if abs(v) < 0.02:
        return "centre"
    return f"{'L' if v < 0 else 'R'} {abs(v) * 100:.0f}%"


class TrackDialog(QDialog):
    def __init__(self, parent, win, session, track_id: str):
        super().__init__(parent)
        frameless(self, 760, 440)
        self.win, self.s, self.tid = win, session, track_id
        t = session.song.get(track_id)
        self.t = t
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        head = QHBoxLayout()
        self.title = QLabel(t.name)
        self.title.setObjectName("title")
        head.addWidget(self.title, 1)
        info = QLabel(f"{t.instrument_label} · {tr.fmt_duration(t.frames, session.song.rate)} · {'from ' + t.source if t.source and t.source != 'instrument' else 'the instrument'}")
        info.setObjectName("stat")
        head.addWidget(info)
        head.addWidget(flat("Rename", self._rename, width=100))
        lay.addLayout(head)
        body = QHBoxLayout()
        body.setSpacing(px(14))
        left = QVBoxLayout()
        left.setSpacing(px(2))
        self.gain = SliderRow("Gain", -40, 12, t.gain_db, fmt_db, 2)
        self.pan = SliderRow("Pan", -1, 1, t.pan, fmt_pan, 50)
        self.low = SliderRow("Low", -12, 12, t.eq.low, fmt_db, 2)
        self.mid = SliderRow("Mid", -12, 12, t.eq.mid, fmt_db, 2)
        self.high = SliderRow("High", -12, 12, t.eq.high, fmt_db, 2)
        for row, key in ((self.gain, "gain_db"), (self.pan, "pan"), (self.low, "low"), (self.mid, "mid"), (self.high, "high")):
            row.changed.connect(lambda v, k=key: self._live(k, v))
            row.released.connect(self.s.save_song)
            left.addWidget(row)
        body.addLayout(left, 11)
        right = QVBoxLayout()
        right.setSpacing(px(2))
        self.echo = SliderRow("Echo", 0, 100, t.send_echo, lambda v: f"{v:.0f}%", 1)
        self.reverb = SliderRow("Reverb", 0, 100, t.send_reverb, lambda v: f"{v:.0f}%", 1)
        for row, key in ((self.echo, "send_echo"), (self.reverb, "send_reverb")):
            row.changed.connect(lambda v, k=key: self._live(k, v))
            row.released.connect(self.s.save_song)
            right.addWidget(row)
        comp_row = QHBoxLayout()
        comp_row.setSpacing(px(3))
        lbl = QLabel("Comp")
        lbl.setObjectName("stat")
        lbl.setFixedWidth(px(52))
        comp_row.addWidget(lbl)
        self.comp_btns = {}
        for val, text in tr.COMPRESSOR_TYPES:
            b = M.ToggleButton(text, t.comp == val, kind="flat")
            b.setFixedHeight(px(32))
            b.clicked.connect(lambda _=False, v=val: self._comp(v))
            self.comp_btns[val] = b
            comp_row.addWidget(b, 1)
        right.addLayout(comp_row)
        bus_row = QHBoxLayout()
        bus_row.setSpacing(px(3))
        lbl = QLabel("Bus")
        lbl.setObjectName("stat")
        lbl.setFixedWidth(px(52))
        bus_row.addWidget(lbl)
        self.bus_btns = {}
        for val, text in (("master", "Master"), ("a", session.song.buses["a"]["name"]), ("b", session.song.buses["b"]["name"])):
            b = M.ToggleButton(text, t.bus == val, kind="flat")
            b.setFixedHeight(px(32))
            b.clicked.connect(lambda _=False, v=val: self._bus(v))
            self.bus_btns[val] = b
            bus_row.addWidget(b, 1)
        right.addLayout(bus_row)
        nudge_row = QHBoxLayout()
        nudge_row.setSpacing(px(3))
        lbl = QLabel("Nudge")
        lbl.setObjectName("stat")
        lbl.setFixedWidth(px(52))
        nudge_row.addWidget(lbl)
        nudge_row.addWidget(flat("◀ 5 ms", lambda: self._nudge(-5)))
        nudge_row.addWidget(flat("5 ms ▶", lambda: self._nudge(+5)))
        self.offset_lbl = QLabel("")
        self.offset_lbl.setObjectName("value")
        nudge_row.addWidget(self.offset_lbl, 1)
        right.addLayout(nudge_row)
        body.addLayout(right, 10)
        lay.addLayout(body)
        self._show_offset()
        toggles = QHBoxLayout()
        toggles.setSpacing(px(6))
        self.mute = M.ToggleButton("Mute", t.mute, kind="flat")
        self.solo = M.ToggleButton("Solo", t.solo, kind="flat")
        for b, key in ((self.mute, "mute"), (self.solo, "solo")):
            b.setFixedHeight(px(40))
            b.clicked.connect(lambda _=False, bb=b, k=key: self._flip(bb, k))
            toggles.addWidget(b)
        toggles.addWidget(flat("Reset EQ", self._reset_eq))
        toggles.addWidget(flat("▲", lambda: self._move(-1), width=56))
        toggles.addWidget(flat("▼", lambda: self._move(+1), width=56))
        lay.addLayout(toggles)
        foot = QHBoxLayout()
        foot.setSpacing(px(6))
        rerec = M.mk_button("● Re-record this track", "accent", self._rerecord)
        rerec.setFixedHeight(px(46))
        foot.addWidget(rerec, 1)
        self.delete_btn = M.mk_button("Delete", "danger", self._delete)
        self.delete_btn.setFixedSize(px(150), px(46))
        foot.addWidget(self.delete_btn)
        close = M.mk_button("Close", "big", self.accept)
        close.setFixedSize(px(120), px(46))
        foot.addWidget(close)
        lay.addLayout(foot)
        self._armed_delete = False

    def _live(self, key: str, v: float) -> None:
        if key in ("low", "mid", "high"):
            self.s.set_track(self.tid, save=False, eq={key: v})
        else:
            self.s.set_track(self.tid, save=False, **{key: v})

    def _comp(self, val: str) -> None:
        self.s.set_track(self.tid, comp=val)
        for k, b in self.comp_btns.items():
            b.set_on(k == val)

    def _bus(self, val: str) -> None:
        self.s.set_track(self.tid, bus=val)
        for k, b in self.bus_btns.items():
            b.set_on(k == val)

    def _nudge(self, ms: float) -> None:
        self.s.nudge(self.tid, ms)
        self._show_offset()

    def _show_offset(self) -> None:
        t = self.s.song.get(self.tid) if self.s.song else None
        if t is None:
            return
        ms = t.offset / self.s.song.rate * 1000.0
        self.offset_lbl.setText("in time" if abs(ms) < 0.5 else f"{ms:+.0f} ms")

    def _flip(self, btn, key: str) -> None:
        btn.set_on(not btn.is_on())
        self.s.set_track(self.tid, **{key: btn.is_on()})

    def _reset_eq(self) -> None:
        for row in (self.low, self.mid, self.high):
            row.set_value(0.0)
        self.s.set_track(self.tid, eq={"low": 0, "mid": 0, "high": 0})

    def _move(self, d: int) -> None:
        self.s.move_track(self.tid, d)

    def _rename(self) -> None:
        name = TextDialog.ask(self, "Track name", self.t.name)
        if name:
            self.s.set_track(self.tid, name=name)
            self.title.setText(name)

    def _rerecord(self) -> None:
        self.s.rerecord(self.tid)
        self.win.toast(f"Next take replaces {self.t.name}: tap Arm or Record", 4000)
        self.accept()

    def _delete(self) -> None:
        if not self._armed_delete:
            self._armed_delete = True
            self.delete_btn.setText("Really delete?")
            QTimer.singleShot(3000, lambda: (self.delete_btn.setText("Delete"), setattr(self, "_armed_delete", False)))
            return
        self.s.remove_track(self.tid)
        self.accept()


class MasterDialog(QDialog):
    def __init__(self, parent, win, session):
        super().__init__(parent)
        frameless(self, 770, 450)
        self.win, self.s = win, session
        m = session.song.master
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(8), px(14), px(8))
        lay.setSpacing(px(4))
        lay.addWidget(heading("Master effects  (on the mix when you export; Preview plays 15 s of it)"))
        self.type_btns: dict[tuple[str, str], object] = {}
        for key, label, types in (("compressor", "Compressor", tr.COMPRESSOR_TYPES), ("echo", "Echo", tr.ECHO_TYPES),
                                  ("reverb", "Reverb", tr.REVERB_TYPES)):
            row = QHBoxLayout()
            row.setSpacing(px(4))
            lbl = QLabel(label)
            lbl.setObjectName("stat")
            lbl.setFixedWidth(px(84))
            row.addWidget(lbl)
            for val, text in types:
                b = M.ToggleButton(text, m.get(key, "off") == val, kind="flat")
                b.setFixedHeight(px(34))
                b.clicked.connect(lambda _=False, k=key, v=val: self._type(k, v))
                self.type_btns[(key, val)] = b
                row.addWidget(b, 1)
            lay.addLayout(row)
        self.sliders = {}
        for key, label, lo, hi, fmt, scale in (("echo_time_ms", "Time", 40, 1200, lambda v: f"{v:.0f} ms", 1),
                                               ("echo_feedback", "Repeats", 0, 90, lambda v: f"{v:.0f}%", 1),
                                               ("echo_mix", "Echo", 0, 100, lambda v: f"{v:.0f}% of mix", 1),
                                               ("reverb_decay", "Decay", 0.3, 10, lambda v: f"{v:.1f} s", 10),
                                               ("reverb_mix", "Reverb", 0, 100, lambda v: f"{v:.0f}% of mix", 1),
                                               ("gain_db", "Gain", -12, 12, fmt_db, 2)):
            row = SliderRow(label, lo, hi, float(m.get(key, tr.DEFAULT_MASTER.get(key, 0))), fmt, scale)
            row.changed.connect(lambda v, k=key: self._val(k, v))
            self.sliders[key] = row
            lay.addWidget(row)
        foot = QHBoxLayout()
        foot.setSpacing(px(6))
        self.preview_btn = M.mk_button("▶ Preview 15 s", "accent", self._preview)
        self.preview_btn.setFixedHeight(px(44))
        foot.addWidget(self.preview_btn, 1)
        self.summary = QLabel(tr.describe_master(m))
        self.summary.setObjectName("stat")
        foot.addWidget(self.summary, 2)
        close = M.mk_button("Close", "big", self.accept)
        close.setFixedSize(px(120), px(44))
        foot.addWidget(close)
        lay.addLayout(foot)

    def _type(self, key: str, val: str) -> None:
        self.s.set_master(**{key: val})
        for (k, v), b in self.type_btns.items():
            if k == key:
                b.set_on(v == val)
        self.summary.setText(tr.describe_master(self.s.song.master))

    def _val(self, key: str, v: float) -> None:
        self.s.set_master(**{key: v})
        self.summary.setText(tr.describe_master(self.s.song.master))

    def _preview(self) -> None:
        if self.s.busy:
            self.win.toast("Still busy: " + self.s.busy)
            return
        if not self.s.preview_master(15.0, on_done=lambda note: self.win.tracks_message.emit(note or "Preview finished")):
            self.win.toast("Nothing to preview yet")
            return
        self.win.toast("Rendering the preview…", 3000)


class BusDialog(QDialog):
    """One group bus: its gain, compressor, sends, and which tracks go through it."""

    def __init__(self, parent, win, session, key: str):
        super().__init__(parent)
        frameless(self, 760, 440)
        self.win, self.s, self.key = win, session, key
        song = session.song
        b = song.buses[key]
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        head = QHBoxLayout()
        self.title = QLabel(b["name"])
        self.title.setObjectName("title")
        head.addWidget(self.title, 1)
        head.addWidget(flat("Rename", self._rename, width=100))
        lay.addLayout(head)
        self.gain = SliderRow("Gain", -40, 12, float(b.get("gain_db", 0.0)), fmt_db, 2)
        self.gain.changed.connect(lambda v: self.s.set_bus(self.key, gain_db=v))
        lay.addWidget(self.gain)
        self.echo = SliderRow("Echo", 0, 100, float(b.get("send_echo", 0.0)), lambda v: f"{v:.0f}%", 1)
        self.echo.changed.connect(lambda v: self.s.set_bus(self.key, send_echo=v))
        lay.addWidget(self.echo)
        self.reverb = SliderRow("Reverb", 0, 100, float(b.get("send_reverb", 0.0)), lambda v: f"{v:.0f}%", 1)
        self.reverb.changed.connect(lambda v: self.s.set_bus(self.key, send_reverb=v))
        lay.addWidget(self.reverb)
        comp_row = QHBoxLayout()
        comp_row.setSpacing(px(3))
        lbl = QLabel("Comp")
        lbl.setObjectName("stat")
        lbl.setFixedWidth(px(52))
        comp_row.addWidget(lbl)
        self.comp_btns = {}
        for val, text in tr.COMPRESSOR_TYPES:
            bt = M.ToggleButton(text, b.get("comp", "off") == val, kind="flat")
            bt.setFixedHeight(px(34))
            bt.clicked.connect(lambda _=False, v=val: self._comp(v))
            self.comp_btns[val] = bt
            comp_row.addWidget(bt, 1)
        lay.addLayout(comp_row)
        lay.addWidget(heading("Tracks on this bus  (tap to add / remove)"))
        grid = QGridLayout()
        grid.setSpacing(px(4))
        self.track_btns = {}
        for i, t in enumerate(song.tracks):
            bt = M.ToggleButton(t.name, t.bus == key, kind="flat")
            bt.setFixedHeight(px(36))
            bt.clicked.connect(lambda _=False, tid=t.id: self._assign(tid))
            self.track_btns[t.id] = bt
            grid.addWidget(bt, i // 5, i % 5)
        if not song.tracks:
            hint = QLabel("no tracks yet")
            hint.setObjectName("stat")
            grid.addWidget(hint, 0, 0)
        lay.addLayout(grid)
        lay.addStretch(1)
        lay.addWidget(M.mk_button("Close", "big", self.accept))

    def _comp(self, val: str) -> None:
        self.s.set_bus(self.key, comp=val)
        for k, b in self.comp_btns.items():
            b.set_on(k == val)

    def _assign(self, tid: str) -> None:
        t = self.s.song.get(tid)
        if t is None:
            return
        new = "master" if t.bus == self.key else self.key
        self.s.set_track(tid, bus=new)
        self.track_btns[tid].set_on(new == self.key)

    def _rename(self) -> None:
        name = TextDialog.ask(self, "Bus name", self.s.song.buses[self.key]["name"])
        if name:
            self.s.set_bus(self.key, name=name)
            self.title.setText(name)


class TrimBar(QWidget):
    """Song mode: the whole recording as a bar; drag the left / right handle to trim the start / end."""

    HANDLE = 16

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.setFixedHeight(px(40))
        self._drag: str | None = None
        self._preview: tuple[int, int] | None = None

    def _song(self):
        return self.page.s.song

    def _extent(self) -> int:
        song = self._song()
        if song is None:
            return 1
        return max(1, max((t.end for t in song.tracks), default=0))

    def _x_of(self, frame: int) -> float:
        m = px(self.HANDLE)
        return m + (self.width() - 2 * m) * (frame / self._extent())

    def _frame_of(self, x: float) -> int:
        m = px(self.HANDLE)
        span = max(1, self.width() - 2 * m)
        return int(round(max(0.0, min(1.0, (x - m) / span)) * self._extent()))

    def _region(self) -> tuple[int, int]:
        song = self._song()
        if song is None:
            return 0, 1
        if self._preview is not None:
            return self._preview
        return song.start, song.end or self._extent()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.rect()
        p.fillRect(r, QColor("#151515"))
        song = self._song()
        if song is None or not song.tracks:
            p.setPen(QColor("#666666"))
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, "record a song, then trim it here")
            p.end()
            return
        start, end = self._region()
        x0, x1 = self._x_of(start), self._x_of(end)
        m = px(self.HANDLE)
        p.fillRect(QRectF(m, r.height() * 0.3, r.width() - 2 * m, r.height() * 0.4), QColor("#2a2a2a"))
        p.fillRect(QRectF(x0, r.height() * 0.2, max(2.0, x1 - x0), r.height() * 0.6), QColor(90, 200, 90, 110))
        for x in (x0, x1):
            p.fillRect(QRectF(x - m / 2, 2, m, r.height() - 4), QColor("#9be69b"))
        pos = self.page.s.client.position() if self.page.s.client is not None and self.page.lp.state.running else None
        if pos is not None:
            xp = self._x_of(max(0, min(self._extent(), pos)))
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawLine(int(xp), 2, int(xp), r.height() - 2)
        p.setPen(QColor("#c8c8c8"))
        p.drawText(r.adjusted(m + 4, 0, -m - 4, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   f"{tr.fmt_duration(start)} – {tr.fmt_duration(end)}  ({tr.fmt_duration(max(0, end - start))})")
        p.end()

    def mousePressEvent(self, ev) -> None:
        if self._song() is None or not self._song().tracks:
            return
        x = ev.position().x()
        start, end = self._region()
        d0, d1 = abs(x - self._x_of(start)), abs(x - self._x_of(end))
        if min(d0, d1) <= px(28):
            self._drag = "start" if d0 <= d1 else "end"
            ev.accept()

    def mouseMoveEvent(self, ev) -> None:
        if self._drag is None:
            return
        f = self._frame_of(ev.position().x())
        start, end = self._region()
        if self._drag == "start":
            start = min(f, end - self._song().rate // 4)
        else:
            end = max(f, start + self._song().rate // 4)
        self._preview = (max(0, start), min(self._extent(), end))
        self.update()

    def mouseReleaseEvent(self, ev) -> None:
        if self._drag is None:
            return
        if self._preview is not None:
            start, end = self._preview
            rate = self._song().rate
            self.page.s.set_trim(start_s=start / rate, end_s=end / rate if end < self._extent() else 0)
        self._drag, self._preview = None, None
        self.update()


# --------------------------------------------------------------------------- #
# the Loop / Song page
# --------------------------------------------------------------------------- #
class LayerRow(QWidget):
    def __init__(self, page, index: int, track: tr.Track, song: tr.Song):
        super().__init__()
        self.page, self.tid = page, track.id
        hl = QHBoxLayout(self)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(px(4))
        self.btn = M.mk_button(f"{index}  {track.name}", "flat", lambda: page.open_track(track.id))
        self.btn.setFixedHeight(px(34))
        self.btn.setStyleSheet("text-align: left; padding-left: %dpx;" % px(10))
        hl.addWidget(self.btn, 1)
        bits = [track.instrument_label, tr.fmt_duration(track.frames, song.rate)]
        if abs(track.gain_db) >= 0.5:
            bits.append(f"{track.gain_db:+.0f} dB")
        if track.bus in song.buses:
            bits.append(song.buses[track.bus]["name"])
        if track.send_reverb or track.send_echo:
            bits.append("fx")
        info = QLabel(" · ".join(bits))
        info.setObjectName("stat")
        info.setFixedWidth(px(150))
        hl.addWidget(info)
        self.mute = M.ToggleButton("M", track.mute, kind="flat")
        self.solo = M.ToggleButton("S", track.solo, kind="flat")
        for b, key in ((self.mute, "mute"), (self.solo, "solo")):
            b.setFixedSize(px(40), px(34))
            b.clicked.connect(lambda _=False, bb=b, k=key: page.flip_track(track.id, bb, k))
            hl.addWidget(b)


class TracksPage(QWidget):
    """Record a few bars (or a whole song) from the pads, keys, guitar or an interface, layer more on top,
    mix them, read the timing score; the Demos page keeps the results."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.lp = win.looper
        self.s = win.tracks
        self.setObjectName("page")
        root = QHBoxLayout(self)
        root.setContentsMargins(px(10), px(8), px(10), px(8))
        root.setSpacing(px(8))

        left = QFrame()
        left.setObjectName("panel")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(px(12), px(8), px(12), px(8))
        ll.setSpacing(px(6))
        head = QHBoxLayout()
        head.setSpacing(px(4))
        self.mode_btns = {}
        for key, text in (("loop", "Loop"), ("song", "Song")):
            b = M.ToggleButton(text, False, kind="flat")
            b.setFixedSize(px(74), px(34))
            b.clicked.connect(lambda _=False, k=key: self._mode(k))
            self.mode_btns[key] = b
            head.addWidget(b)
        self.title_btn = M.mk_button("", "flat", self._rename_song)
        self.title_btn.setFixedHeight(px(34))
        head.addWidget(self.title_btn, 1)
        self.state_lbl = QLabel("")
        self.state_lbl.setObjectName("status")
        self.state_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.state_lbl)
        ll.addLayout(head)
        self.lamps = M.BeatLamps()
        ll.addWidget(self.lamps)
        self.bar_lbl = QLabel("")
        self.bar_lbl.setObjectName("title")
        self.bar_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ll.addWidget(self.bar_lbl)
        row1 = QHBoxLayout()
        row1.setSpacing(px(8))
        self.arm_btn = M.mk_button("Arm", "big", self.lp.arm)
        self.rec_btn = M.mk_button("● Record", "big", self.lp.record)
        self.play_btn = M.mk_button("▶ Play", "accent", self._play_stop)
        for b in (self.arm_btn, self.rec_btn, self.play_btn):
            b.setMinimumHeight(px(52))
            row1.addWidget(b)
        ll.addLayout(row1)
        lhead = QHBoxLayout()
        self.layers_lbl = QLabel("Layers")
        self.layers_lbl.setObjectName("heading")
        lhead.addWidget(self.layers_lbl, 1)
        self.undo_btn = flat("Undo last", self._undo, width=100)
        lhead.addWidget(self.undo_btn)
        self.clear_btn = flat("Clear all", self._clear, width=90)
        lhead.addWidget(self.clear_btn)
        ll.addLayout(lhead)
        self.layer_area, self.layer_list = scroll_area()
        ll.addWidget(self.layer_area, 1)
        self.score_lbl = QLabel("Timing score appears here")
        self.score_lbl.setObjectName("stat")
        self.score_lbl.setWordWrap(True)
        ll.addWidget(self.score_lbl)
        root.addWidget(left, 11)

        right = QFrame()
        right.setObjectName("panel")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(px(10), px(6), px(10), px(6))
        rl.setSpacing(px(3))
        rl.addWidget(heading("Tempo"))
        trow = QHBoxLayout()
        trow.setSpacing(px(4))
        minus = flat("−", lambda: self._bpm(-1), width=44)
        trow.addWidget(minus)
        self.bpm_lbl = QLabel("120")
        self.bpm_lbl.setObjectName("title")
        self.bpm_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bpm_lbl.setFixedWidth(px(64))
        trow.addWidget(self.bpm_lbl)
        trow.addWidget(flat("+", lambda: self._bpm(+1), width=44))
        unit = QLabel("BPM")
        unit.setObjectName("stat")
        trow.addWidget(unit)
        trow.addStretch(1)
        self.tap_btn = flat("TAP", self._tap, "accent", width=70)
        trow.addWidget(self.tap_btn)
        rl.addLayout(trow)
        rl.addWidget(heading("Time signature"))
        tsrow = QHBoxLayout()
        tsrow.setSpacing(px(4))
        self.ts_btns = {}
        for beats, unit_ in loopermod.TIME_SIGNATURES:
            b = M.ToggleButton(f"{beats}/{unit_}", False, kind="flat")
            b.setFixedHeight(px(34))
            b.clicked.connect(lambda _=False, bb=beats, uu=unit_: self._ts(bb, uu))
            self.ts_btns[(beats, unit_)] = b
            tsrow.addWidget(b)
        rl.addLayout(tsrow)
        self.bars_head = heading("Bars")
        rl.addWidget(self.bars_head)
        self.mrow = QHBoxLayout()
        self.mrow.setSpacing(px(4))
        self.m_btns: dict[int, object] = {}
        rl.addLayout(self.mrow)
        self.trim_widget = TrimBar(self)
        rl.addWidget(self.trim_widget)
        self._build_measure_buttons()
        rl.addWidget(heading("Options"))
        orow = QHBoxLayout()
        orow.setSpacing(px(4))
        self.opt_btns = {}
        for key, label in (("metronome", "Click rec"), ("play_click", "Click play"), ("count_in", "Count-in")):
            b = M.ToggleButton(label, False, kind="flat")
            b.setFixedHeight(px(34))
            b.clicked.connect(lambda _=False, k=key: self._flip(k))
            self.opt_btns[key] = b
            orow.addWidget(b)
        self.trigger_btn = flat("Start: hi-hat", self._trigger)
        orow.addWidget(self.trigger_btn)
        rl.addLayout(orow)
        srow = QHBoxLayout()
        srow.setSpacing(px(4))
        self.source_btn = flat("Record from: Instrument", self._source)
        srow.addWidget(self.source_btn, 1)
        self.monitor_btn = M.ToggleButton("Monitor", False, kind="flat")
        self.monitor_btn.setFixedSize(px(92), px(36))
        self.monitor_btn.clicked.connect(self._monitor)
        srow.addWidget(self.monitor_btn)
        rl.addLayout(srow)
        prow = QHBoxLayout()
        prow.setSpacing(px(4))
        self.pad_lbl = QLabel("Control pad: none")
        self.pad_lbl.setObjectName("stat")
        prow.addWidget(self.pad_lbl, 1)
        prow.addWidget(flat("Set pad", self.lp.capture_control_pad, width=86))
        prow.addWidget(flat("None", self.lp.clear_control_pad, width=66))
        rl.addLayout(prow)
        rl.addStretch(1)
        foot = QHBoxLayout()
        foot.setSpacing(px(4))
        foot.addWidget(flat("Demos", lambda: win.show_page("demos")))
        foot.addWidget(flat("Master", self._master))
        foot.addWidget(flat("Buses", self._buses))
        self.export_btn = flat("Export", self._export)
        foot.addWidget(self.export_btn)
        foot.addWidget(flat("New", self._new))
        rl.addLayout(foot)
        self.click_lbl = QLabel("")
        self.click_lbl.setObjectName("stat")
        self.click_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        rl.addWidget(self.click_lbl)
        root.addWidget(right, 9)

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.refresh)
        self._layers_key = None
        win.tracks_changed.connect(self.refresh_layers)

    # ---- page life ---------------------------------------------------------
    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self.s.started:
            self.s.start()
            if not self.s.active and self.s.error:
                self.win.toast("Audio layers off: " + self.s.error, 6000)
        self.refresh_layers()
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
            self.win.toast("This piece has layers: the tempo is fixed (New starts a fresh one)")
            return
        self.lp.set_bpm(self.lp.cfg.bpm + d)
        self.s.sync_song_settings()
        self.refresh()

    def _tap(self) -> None:
        if self.lp.has_loop:
            self.win.toast("This piece has layers: the tempo is fixed")
            return
        bpm = self.lp.tap()
        if bpm is not None:
            self.s.sync_song_settings()
        self.refresh()

    def _ts(self, beats: int, unit: int) -> None:
        if not self.lp.set_time_signature(beats, unit):
            self.win.toast("This piece has layers: the time signature is fixed")
        self.s.sync_song_settings()
        self.refresh()

    def _build_measure_buttons(self) -> None:
        choices = self.lp.measure_choices
        if tuple(self.m_btns) != choices:
            while self.mrow.count():
                item = self.mrow.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            self.m_btns = {}
            for n in choices:
                b = M.ToggleButton(str(n), n == self.lp.cfg.measures, kind="flat")
                b.setFixedHeight(px(34))
                b.clicked.connect(lambda _=False, nn=n: self._measures(nn))
                self.m_btns[n] = b
                self.mrow.addWidget(b)
        cfg = self.lp.cfg
        p = loopermod.pulses_per_bar(cfg.beats_per_bar, cfg.beat_unit)
        loop = not self.lp.free
        self.bars_head.setText(("Bars" if p in (2, 4) else f"Bars  (phrases of {p} in {cfg.beats_per_bar}/{cfg.beat_unit})") if loop else "Trim  (drag the handles)")
        for b in self.m_btns.values():
            b.setVisible(loop)
        self.trim_widget.setVisible(not loop)

    def _measures(self, n: int) -> None:
        if not self.lp.set_measures(n):
            self.win.toast("This piece has layers: the length is fixed")
        self.s.sync_song_settings()
        self.refresh()

    def _flip(self, key: str) -> None:
        self.lp.set_option(key, not getattr(self.lp.cfg, key))
        self.refresh()

    def _trigger(self) -> None:
        keys = [k for k, _ in loopermod.START_TRIGGERS]
        cur = self.lp.cfg.start_trigger
        nxt = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0]
        self.lp.set_option("start_trigger", nxt)
        self.refresh()

    def _source(self) -> None:
        SourceDialog(self.win, self.s).exec()
        self.refresh()

    def _mode(self, key: str) -> None:
        if not self.s.started:
            self.s.start()
        if key == "song" and not self.s.active:
            self.win.toast("Song mode needs the audio layers (numpy + pw-cat): " + (self.s.error or self.s.why))
            return
        self.s.set_mode(key)
        self._build_measure_buttons()
        self.refresh()

    def _monitor(self) -> None:
        on = not self.s.monitoring
        if on and self.s.source_key == "instrument":
            self.win.toast("The instrument is heard anyway; Monitor is for a mic or line input")
            self.monitor_btn.set_on(False)
            return
        ok = self.s.monitor(on)
        self.monitor_btn.set_on(ok)
        if on and not ok:
            self.win.toast("Could not route the input to the speakers")

    def _buses(self) -> None:
        if self.s.song is None:
            return
        d = QDialog(self.win)
        frameless(d, 420, 200)
        lay = QVBoxLayout(d)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.addWidget(heading("Which bus?"))
        for key in tr.BUS_KEYS:
            name = self.s.song.buses[key]["name"]
            n = sum(1 for t in self.s.song.tracks if t.bus == key)
            b = M.mk_button(f"{name}   ({n} track{'s' if n != 1 else ''})", "flat", lambda _=False, k=key: (d.accept(), self._open_bus(k)))
            b.setFixedHeight(px(44))
            lay.addWidget(b)
        lay.addWidget(M.mk_button("Cancel", None, d.reject))
        d.exec()

    def _open_bus(self, key: str) -> None:
        BusDialog(self.win, self.win, self.s, key).exec()
        self.refresh_layers()

    def _undo(self) -> None:
        song = self.s.song
        if song is None or not song.tracks:
            self.win.toast("No layer to remove")
            return
        if self.lp.state.running:
            self.lp.stop()
        t = song.tracks[-1]
        self.s.remove_track(t.id)
        self.win.toast(f"{t.name} removed")

    def _clear(self) -> None:
        if not self.lp.has_loop:
            self.lp.clear()
            return
        if getattr(self, "_clear_armed", False):
            self._clear_armed = False
            self.clear_btn.setText("Clear all")
            self.lp.stop()
            self.lp.clear()
            self.win.toast("Cleared: a fresh piece with the same settings")
            return
        self._clear_armed = True
        self.clear_btn.setText("Sure?")
        QTimer.singleShot(3000, lambda: (setattr(self, "_clear_armed", False), self.clear_btn.setText("Clear all")))

    def _new(self) -> None:
        self.s.new_song()
        self.win.toast("New piece: same tempo and signature, no layers")
        self._build_measure_buttons()
        self.refresh()

    def _rename_song(self) -> None:
        if self.s.song is None:
            return
        name = TextDialog.ask(self.win, "Name of this piece", self.s.song.title)
        if name:
            self.s.rename(name)
            self.refresh()

    def _master(self) -> None:
        if self.s.song is None:
            return
        MasterDialog(self.win, self.win, self.s).exec()
        self.refresh()

    def _export(self) -> None:
        if self.s.song is None or not self.s.song.tracks:
            self.win.toast("Nothing to export yet")
            return
        if self.lp.state.running:
            self.lp.stop()

        def done(res):
            notes = [n for n in res.get("notes", []) if not n.startswith("exported to")]
            n = len(res.get("files", []))
            self.win.tracks_message.emit(f"Exported {n} files to the piece's Export folder (see \\\\soundjam\\SoundJam\\Recordings)"
                                         + (": " + "; ".join(notes) if notes else ""))

        if self.s.export("wav", stems=True, on_done=done):
            self.win.toast("Exporting the mix and the tracks…", 4000)

    def open_track(self, tid: str) -> None:
        if self.s.song is None or self.s.song.get(tid) is None:
            return
        TrackDialog(self.win, self.win, self.s, tid).exec()
        self.refresh_layers()

    def flip_track(self, tid: str, btn, key: str) -> None:
        btn.set_on(not btn.is_on())
        self.s.set_track(tid, **{key: btn.is_on()})

    # ---- display -----------------------------------------------------------
    def refresh_layers(self) -> None:
        song = self.s.song
        if song is None:
            return
        key = tuple((t.id, t.name, t.mute, t.solo, t.frames, round(t.gain_db), t.bus, bool(t.send_reverb or t.send_echo))
                    for t in song.tracks) + (song.id, tuple(b["name"] for b in song.buses.values()))
        if key == self._layers_key:
            return
        self._layers_key = key
        clear_layout(self.layer_list)
        for i, t in enumerate(song.tracks, 1):
            self.layer_list.insertWidget(self.layer_list.count() - 1, LayerRow(self, i, t, song))
        if not song.tracks:
            hint = QLabel("No layers yet. Arm (the hi-hat starts bar 1) or Record (count-in), play, and the take "
                          "becomes layer 1. Switch to Keys or Guitar and record on top; the hi-hat pedal starts "
                          "those takes too. Up to 10 layers, each with its own gain, pan and EQ."
                          if self.s.active else
                          "MIDI loop only: audio layers need numpy/scipy and pw-cat on the device (soundjam update).")
            hint.setObjectName("stat")
            hint.setWordWrap(True)
            self.layer_list.insertWidget(0, hint)
        self.layers_lbl.setText(f"Layers {len(song.tracks)}/{tr.MAX_TRACKS}" if song.tracks else "Layers")
        self._build_measure_buttons()

    def refresh(self) -> None:
        lp, s = self.lp, self.s
        cfg = lp.cfg
        st = lp.state
        song = s.song
        bar, beat, frac = lp.position()
        self.lamps.set_state(cfg.beats_per_bar, beat, frac, st.running)
        names = {loopermod.LoopState.IDLE: "Ready", loopermod.LoopState.ARMED: "Armed",
                 loopermod.LoopState.COUNT_IN: "Count-in", loopermod.LoopState.RECORDING: "● Recording",
                 loopermod.LoopState.PLAYING: "▶ Playing", loopermod.LoopState.STOPPED: "Stopped"}
        self.state_lbl.setText(names.get(st, str(st)))
        for key, b in self.mode_btns.items():
            b.set_on(song is not None and song.mode == key)
        if song is not None:
            self.title_btn.setText(("★ " if song.starred else "") + song.title)
        if st == loopermod.LoopState.COUNT_IN:
            self.bar_lbl.setText(f"count-in  ·  {beat}")
        elif st.running:
            extra = f"  ·  loop {lp.cycle + 1}" if st == loopermod.LoopState.PLAYING and not lp.free else ""
            if lp.free:
                self.bar_lbl.setText(f"bar {bar}  ·  beat {beat}  ·  {tr.fmt_duration(int(lp.elapsed() * tr.RATE))}")
            else:
                self.bar_lbl.setText(f"bar {bar} of {cfg.measures}  ·  beat {beat}{extra}")
        elif lp.free:
            length = song.duration() if song else "0:00"
            self.bar_lbl.setText(f"song  ·  {length}  ·  {cfg.beats_per_bar}/{cfg.beat_unit} at {cfg.bpm:g} BPM")
        else:
            self.bar_lbl.setText(f"{cfg.measures} bar{'s' if cfg.measures != 1 else ''} of {cfg.beats_per_bar}/{cfg.beat_unit} at {cfg.bpm:g} BPM"
                                 + (f"  ·  {lp.loop_len:.1f} s" if cfg.measures else ""))
        running = st.running or st == loopermod.LoopState.ARMED
        self.play_btn.setText("■ Stop" if running else "▶ Play")
        self.play_btn.setEnabled(running or lp.has_loop)
        self.arm_btn.setEnabled(not st.running)
        self.rec_btn.setEnabled(not st.running)
        self.arm_btn.setText({"hihat": "Arm\n(hi-hat starts)", "any": "Arm\n(first hit starts)", "pad": "Arm\n(pad starts)"}.get(cfg.start_trigger, "Arm"))
        self.rec_btn.setText("● Record\n(count-in)" if cfg.count_in else "● Record\n(now)")
        live = lp.score if st in (loopermod.LoopState.RECORDING, loopermod.LoopState.PLAYING) else (lp.take_score or lp.score)
        if live.hits:
            self.score_lbl.setText("Timing: " + live.describe() + ("  (last take)" if live is lp.take_score else ""))
        else:
            self.score_lbl.setText(lp.message or ("Hits are compared with the beat grid while you record and play along."))
        self.bpm_lbl.setText(f"{cfg.bpm:g}")
        for key, b in self.ts_btns.items():
            b.set_on(key == (cfg.beats_per_bar, cfg.beat_unit))
        for n, b in self.m_btns.items():
            b.set_on(n == cfg.measures)
        if lp.free and self.trim_widget.isVisible():
            self.trim_widget.update()
        self.monitor_btn.set_on(s.monitoring)
        for key, b in self.opt_btns.items():
            b.set_on(bool(getattr(cfg, key)))
        self.trigger_btn.setText("Start: " + dict(loopermod.START_TRIGGERS).get(cfg.start_trigger, cfg.start_trigger).lower())
        self.source_btn.setText("Record from: " + s.source_label())
        note = cfg.control_note
        self.pad_lbl.setText("Control pad: " + (f"note {note} ({M.note_name(note)})" if note is not None else ("hit a pad…" if lp._capture_pad else "none")))
        click = self.win.click
        bits = ["click: " + ("on" if click.running else ("ready" if click.available else "silent: " + (click.error or "no fluidsynth")))]
        if s.started:
            bits.append(s.status_text)
        if s.busy:
            bits.append(s.busy + "…")
        self.click_lbl.setText("  ·  ".join(bits))
        self.export_btn.setEnabled(not s.busy)


# --------------------------------------------------------------------------- #
# the Demos page
# --------------------------------------------------------------------------- #
class DemosPage(QWidget):
    def __init__(self, win):
        super().__init__()
        self.win = win
        self.s = win.tracks
        self.setObjectName("page")
        root = QVBoxLayout(self)
        root.setContentsMargins(px(10), px(8), px(10), px(8))
        root.setSpacing(px(6))
        head = QHBoxLayout()
        head.setSpacing(px(6))
        head.addWidget(heading("Demos & loops"))
        self.count_lbl = QLabel("")
        self.count_lbl.setObjectName("stat")
        head.addWidget(self.count_lbl, 1)
        head.addWidget(flat("New loop", lambda: self._new("loop"), width=100))
        head.addWidget(flat("New song", lambda: self._new("song"), width=100))
        head.addWidget(M.mk_button("‹ Loop page", None, lambda: win.show_page("looper"), width=120))
        root.addLayout(head)
        self.area, self.list = scroll_area()
        root.addWidget(self.area, 1)
        self.note = QLabel("Starred pieces stay at the top. Exports land in the piece's Export folder, reachable from a PC at "
                           "\\\\soundjam\\SoundJam\\Recordings.")
        self.note.setObjectName("stat")
        self.note.setWordWrap(True)
        root.addWidget(self.note)
        win.tracks_changed.connect(self._maybe_refresh)
        self._armed_delete: str | None = None

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self.s.started:
            self.s.start()
        self.refresh()

    def _maybe_refresh(self) -> None:
        if self.isVisible():
            self.refresh()

    def _new(self, mode: str) -> None:
        if mode == "song" and not self.s.active:
            self.win.toast("Song mode needs the audio layers (numpy + pw-cat on the device)")
            return
        self.s.new_song(mode)
        self.win.show_page("looper")

    def refresh(self) -> None:
        songs = self.s.songs()
        current = self.s.song.folder if self.s.song else None
        clear_layout(self.list)
        self.count_lbl.setText(f"{len(songs)} pieces" if songs else "nothing recorded yet")
        for song in songs:
            row = QWidget()
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(px(4))
            star = M.ToggleButton("★" if song.starred else "☆", song.starred, kind="flat")
            star.setFixedSize(px(44), px(40))
            star.clicked.connect(lambda _=False, sg=song: self._star(sg))
            hl.addWidget(star)
            title = M.mk_button(song.title + ("  ◂ open" if current == song.folder else ""), "flat",
                                lambda _=False, sg=song: self._open(sg))
            title.setFixedHeight(px(40))
            title.setMinimumWidth(px(120))
            title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            title.setStyleSheet("text-align: left; padding-left: %dpx;" % px(10))
            hl.addWidget(title, 3)
            info = QLabel(f"{'loop ' + str(song.measures) + ' bars' if song.is_loop else 'song'} · {song.beats_per_bar}/{song.beat_unit} "
                          f"{song.bpm:g} · {len(song.tracks)} tr · {song.duration()} · {(song.updated or song.created)[5:10]}")
            info.setObjectName("stat")
            info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            hl.addWidget(info, 3)
            hl.addWidget(flat("Rename", lambda _=False, sg=song: self._rename(sg), width=80))
            hl.addWidget(flat("Export", lambda _=False, sg=song: self._export(sg), width=76))
            hl.addWidget(flat("Delete" if self._armed_delete != song.id else "Sure?", lambda _=False, sg=song: self._delete(sg), width=76))
            self.list.insertWidget(self.list.count() - 1, row)

    def _star(self, song: tr.Song) -> None:
        self.s.star(song, not song.starred)
        self.refresh()

    def _open(self, song: tr.Song) -> None:
        self.s.open_song(song)
        self.win.show_page("looper")

    def _rename(self, song: tr.Song) -> None:
        name = TextDialog.ask(self.win, "Name of this piece", song.title)
        if name:
            self.s.rename(name, song)
            self.refresh()

    def _export(self, song: tr.Song) -> None:
        if not song.tracks:
            self.win.toast("Nothing recorded in this piece")
            return
        if self.s.busy:
            self.win.toast("Still busy: " + self.s.busy)
            return
        self.s.busy = "exporting"

        def work():
            try:
                res = tr.export_song(song, fmt="wav", stems=True)
                msg = f"Exported {len(res['files'])} files: {song.title}"
            except Exception as exc:  # noqa: BLE001
                msg = f"Export failed: {exc}"
            self.s.busy = ""
            self.win.tracks_message.emit(msg)
            self.win.tracks_changed.emit()

        threading.Thread(target=work, name="demo-export", daemon=True).start()
        self.win.toast(f"Exporting {song.title}…", 3000)

    def _delete(self, song: tr.Song) -> None:
        if self._armed_delete != song.id:
            self._armed_delete = song.id
            self.refresh()
            QTimer.singleShot(3000, lambda: (setattr(self, "_armed_delete", None), self._maybe_refresh()))
            return
        self._armed_delete = None
        self.s.delete_song(song)
        self.win.toast(f"{song.title} deleted")
        self.refresh()


# --------------------------------------------------------------------------- #
# the System check page
# --------------------------------------------------------------------------- #
class HealthPage(QWidget):
    results = Signal(object)

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setObjectName("page")
        self.checks: list = []
        self._running = False
        root = QVBoxLayout(self)
        root.setContentsMargins(px(10), px(8), px(10), px(8))
        root.setSpacing(px(6))
        head = QHBoxLayout()
        head.setSpacing(px(6))
        head.addWidget(heading("System check"))
        head.addStretch(1)
        self.refresh_btn = flat("Refresh", self.run, width=90)
        head.addWidget(self.refresh_btn)
        self.dl_btn = flat("Download kits", self._download, width=130)
        head.addWidget(self.dl_btn)
        head.addWidget(flat("Save report", self._save, width=110))
        head.addWidget(M.mk_button("‹ Settings", None, lambda: win.show_page("settings"), width=110))
        root.addLayout(head)
        self.summary = QLabel("")
        self.summary.setObjectName("value")
        root.addWidget(self.summary)
        self.area, self.list = scroll_area()
        root.addWidget(self.area, 1)
        self.results.connect(self._show)

    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self.checks:
            self.run()

    def run(self) -> None:
        if self._running:
            return
        self._running = True
        self.summary.setText("checking…")
        self.refresh_btn.setEnabled(False)
        win = self.win
        ctx = {"settings": win.settings, "kits": list(win.kits), "engine_status": win.status, "router": win.router,
               "tracks": getattr(win, "tracks", None),
               "updates_text": None}
        try:
            import updates
            ctx["updates_text"] = updates.describe(win.updates.last) if win.updates.last else None
        except Exception:  # noqa: BLE001
            pass

        def work():
            res = health.run_checks(ctx)
            self.results.emit(res)

        threading.Thread(target=work, name="system-check", daemon=True).start()

    def _show(self, checks) -> None:
        self._running = False
        self.refresh_btn.setEnabled(True)
        self.checks = list(checks)
        self.summary.setText(health.summarize(self.checks))
        clear_layout(self.list)
        groups = [("fail", "Fix these"), ("todo", "Still to do"), ("warn", "Keep an eye on"), ("info", "Facts"), ("ok", "Fine")]
        for status, title in groups:
            items = [c for c in self.checks if c.status == status]
            if not items:
                continue
            h = heading(f"{title} ({len(items)})")
            self.list.insertWidget(self.list.count() - 1, h)
            if status == "ok":
                lbl = QLabel(" · ".join(f"{c.area}: {c.title}" for c in items))
                lbl.setObjectName("stat")
                lbl.setWordWrap(True)
                self.list.insertWidget(self.list.count() - 1, lbl)
                continue
            for c in items:
                self.list.insertWidget(self.list.count() - 1, self._row(c))
        self.dl_btn.setVisible(any(c.action == "download-kits" for c in self.checks))

    def _row(self, c) -> QWidget:
        row = QFrame()
        row.setObjectName("panel")
        hl = QHBoxLayout(row)
        hl.setContentsMargins(px(8), px(4), px(8), px(4))
        hl.setSpacing(px(8))
        fg, bg = CHIP.get(c.status, CHIP["info"])
        chip = QLabel(health.LABELS.get(c.status, c.status))
        chip.setStyleSheet(f"color: {fg}; background: {bg}; border-radius: {px(6)}px; padding: {px(2)}px {px(8)}px; font-weight: bold;")
        chip.setFixedWidth(px(60))
        chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hl.addWidget(chip)
        text = QVBoxLayout()
        text.setSpacing(0)
        t = QLabel(f"{c.area}: {c.title}")
        t.setWordWrap(True)
        text.addWidget(t)
        if c.detail:
            d = QLabel(c.detail)
            d.setObjectName("stat")
            d.setWordWrap(True)
            text.addWidget(d)
        if c.fix:
            f = QLabel("→ " + c.fix)
            f.setObjectName("value")
            f.setWordWrap(True)
            text.addWidget(f)
        hl.addLayout(text, 1)
        action = {"download-kits": ("Download", self._download), "rescan": ("Rescan", self.win.rescan_library),
                  "update": ("Update", self.win.update_or_check), "import-usb": ("Import USB", self.win.import_usb),
                  "calibrate": ("Calibrate", lambda: self.win.start_calibration(first_run=False))}.get(c.action)
        if action:
            hl.addWidget(flat(action[0], action[1], width=110))
        return row

    def _download(self) -> None:
        flags = [f for f, _l, _s in health.missing_downloads(list(self.win.kits))]
        if not flags:
            self.win.toast("All free kits are already here")
            return
        script = SCRIPTS_DIR / "get-kits.sh"
        argv = ["env", f"APP_DIR={APP_DIR}", f"SRC_DIR={APP_DIR.parent}", "bash", str(script)] + flags
        if M.config.DEMO or sys.platform.startswith("win"):
            argv = [sys.executable, "-c", "print('(demo) would run: get-kits.sh " + " ".join(flags) + "')"]
        M.CommandDialog.run(self.win, "Download free kits  (" + " ".join(flags) + ")", argv,
                            {0: "Done. Tap Reload on the Settings page (or wait a minute) and the kits appear.",
                             -1: "The download did not finish: check the network and try again."},
                            on_done=lambda code: (self.win.reload_kits(), self.run()) if code == 0 else None)

    def _save(self) -> None:
        p = health.save_report(self.checks, self.win.settings)
        self.win.toast(f"Report saved: {p.name} in the Library (network share)" if p else "Could not save the report", 5000)


__all__ = ["TracksPage", "DemosPage", "HealthPage", "TextDialog", "TrackDialog", "MasterDialog", "SourceDialog", "BusDialog", "TrimBar"]
