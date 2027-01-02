"""
tracks_ui.py: the Loop and Record pages (one big button, a bar and the time; settings and the layer mix behind
dialogs), their dialogs (options, mix, track, master effects, buses, record source, a touch keyboard), the Demos
library page and the System check page.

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
            # out of the tree at once: a widget only scheduled for deletion stays a visible child until the event
            # loop gets to it (painted at its old place for a moment, counted by findChildren)
            w.hide()
            w.setParent(None)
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
def run_dialog(dialog: QDialog) -> int:
    """exec() a dialog that nobody reads afterwards, then let Qt delete it. A dialog parented to the window stayed
    alive, hidden, after every opening: its widgets, timers and signal connections piled up over an evening."""
    try:
        return dialog.exec()
    finally:
        dialog.deleteLater()


class TextDialog(QDialog):
    """An on-screen keyboard: letters (⇧ for one capital), and behind "#+=" the symbols a Wi-Fi password needs."""
    ROWS = ("1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm")
    SYMBOL_ROWS = ("1234567890", "!@#$%^&*()", "_+=.,?/:;", "\"[]{}~|")

    def __init__(self, parent, title: str, text: str = "", limit: int = 60):
        super().__init__(parent)
        frameless(self, 760, 400)
        self.text = text
        self.limit = limit
        self.shift = not text
        self.symbols = False
        self.keys: list[list] = []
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
            keys = []
            for ch in row:
                b = M.mk_button(ch, "flat", None)
                b.setProperty("ch", ch)
                b.clicked.connect(lambda _=False, btn=b: self._key(str(btn.property("ch"))))
                b.setFixedSize(px(60), px(46))
                hl.addWidget(b)
                keys.append(b)
            self.keys.append(keys)
            hl.addStretch(1)
            lay.addLayout(hl)
        bottom = QHBoxLayout()
        bottom.setSpacing(px(4))
        self.shift_btn = M.ToggleButton("⇧", self.shift, kind="flat")
        self.shift_btn.setFixedSize(px(70), px(46))
        self.shift_btn.clicked.connect(self._shift)
        bottom.addWidget(self.shift_btn)
        self.sym_btn = M.ToggleButton("#+=", False, kind="flat")
        self.sym_btn.setFixedSize(px(70), px(46))
        self.sym_btn.clicked.connect(self._toggle_symbols)
        bottom.addWidget(self.sym_btn)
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
        if len(self.text) >= self.limit:
            return
        self.text += ch.upper() if self.shift and ch.isalpha() else ch
        if self.shift:
            self.shift = False
            self.shift_btn.set_on(False)
        self._show()

    def _shift(self) -> None:
        self.shift = not self.shift
        self.shift_btn.set_on(self.shift)

    def _toggle_symbols(self) -> None:
        """Swap the letter rows for the symbol rows and back (the same buttons, relabelled)."""
        self.symbols = not self.symbols
        self.sym_btn.set_on(self.symbols)
        self.sym_btn.setText("abc" if self.symbols else "#+=")
        rows = self.SYMBOL_ROWS if self.symbols else self.ROWS
        for keys, row in zip(self.keys, rows):
            for i, b in enumerate(keys):
                ch = row[i] if i < len(row) else ""
                b.setProperty("ch", ch)
                b.setText(ch.replace("&", "&&"))
                b.setVisible(bool(ch))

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
    """Where a take is recorded from: the instrument you hear, or any audio input that is plugged in right now
    (interfaces in stereo pairs and mono, USB microphones). For an input: a live level meter and the input
    gain, to set the level before the take."""

    def __init__(self, parent, session):
        super().__init__(parent)
        frameless(self, 740, 440)
        self.session = session
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        head = QHBoxLayout()
        head.addWidget(heading("Record from"), 1)
        head.addWidget(flat("Rescan inputs", self._rebuild, width=120))
        lay.addLayout(head)
        self.area, self.inner = scroll_area()
        lay.addWidget(self.area, 1)
        # level + gain for the chosen input
        meter_row = QHBoxLayout()
        meter_row.setSpacing(px(8))
        self.meter_lbl = QLabel("Level")
        self.meter_lbl.setObjectName("stat")
        meter_row.addWidget(self.meter_lbl)
        from PySide6.QtWidgets import QProgressBar
        self.meter = QProgressBar()
        self.meter.setRange(0, 100)
        self.meter.setTextVisible(False)
        self.meter.setFixedHeight(px(14))
        meter_row.addWidget(self.meter, 1)
        self.peak_lbl = QLabel("")
        self.peak_lbl.setObjectName("value")
        self.peak_lbl.setFixedWidth(px(70))
        self.peak_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        meter_row.addWidget(self.peak_lbl)
        lay.addLayout(meter_row)
        gain_row = QHBoxLayout()
        gain_row.setSpacing(px(8))
        g = QLabel("Input gain")
        g.setObjectName("stat")
        gain_row.addWidget(g)
        self.gain_minus = M.RepeatButton("−", self._gain, -1, kind="flat", big_steps=False)
        self.gain_minus.setFixedSize(px(48), px(36))
        gain_row.addWidget(self.gain_minus)
        self.gain_lbl = QLabel("")
        self.gain_lbl.setObjectName("value")
        self.gain_lbl.setFixedWidth(px(64))
        self.gain_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        gain_row.addWidget(self.gain_lbl)
        self.gain_plus = M.RepeatButton("+", self._gain, +1, kind="flat", big_steps=False)
        self.gain_plus.setFixedSize(px(48), px(36))
        gain_row.addWidget(self.gain_plus)
        self.hint = QLabel("")
        self.hint.setObjectName("stat")
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        gain_row.addWidget(self.hint, 1)
        gain_row.addWidget(M.mk_button("Done", "accent", self.accept, width=130))
        lay.addLayout(gain_row)
        self._hold = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._rebuild()

    def _rebuild(self) -> None:
        clear_layout(self.inner)
        cur = self.session.source_key
        for s_ in self.session.sources():
            kind = "" if s_["key"] == "instrument" else self.session.source_kind(s_["label"])
            text = s_["label"] + ("   · microphone" if kind == "mic" else "")
            b = M.ToggleButton(text, s_["key"] == cur, kind="flat")
            b.setFixedHeight(px(44))
            b.setStyleSheet("text-align: left; padding-left: %dpx;" % px(12))
            b.clicked.connect(lambda _=False, k=s_["key"]: self._pick(k))
            self.inner.insertWidget(self.inner.count() - 1, b)
        note = QLabel("The instrument = what you hear (drums, keys or guitar, with the master effects). An input records "
                      "the raw signal and is heard through the speakers while it is chosen. Plug a microphone or "
                      "interface in and tap Rescan inputs.")
        note.setObjectName("stat")
        note.setWordWrap(True)
        self.inner.insertWidget(self.inner.count() - 1, note)
        self._refresh_gain()

    def _pick(self, key: str) -> None:
        self.session.set_source(key)
        self._rebuild()

    def _refresh_gain(self) -> None:
        is_input = self.session.source_key != "instrument"
        for w in (self.gain_minus, self.gain_plus, self.gain_lbl, self.meter, self.peak_lbl, self.meter_lbl):
            w.setEnabled(is_input)
        if not is_input:
            self.gain_lbl.setText("—")
            self.hint.setText("pick an input to set its level")
            self.meter.setValue(0)
            self.peak_lbl.setText("")
            return
        gain = self.session.input_gain()
        self.gain_lbl.setText(f"{int(round(gain * 100))} %" if gain is not None else "?")
        self.hint.setText("play or sing at your loudest: the bar should reach the right without turning red")

    def _gain(self, d: int) -> None:
        gain = self.session.input_gain()
        if gain is None:
            return
        new = max(0.0, min(1.5, round(gain + 0.05 * d, 2)))
        if self.session.set_input_gain(new):
            self.gain_lbl.setText(f"{int(round(new * 100))} %")

    def _tick(self) -> None:
        if self.session.source_key == "instrument":
            return
        peak = self.session.input_peak()
        self._hold = max(peak, self._hold * 0.85)
        import math
        db = 20 * math.log10(max(1e-5, self._hold))
        pct = int(max(0, min(100, (db + 60) / 60 * 100)))     # -60 dBFS .. 0 dBFS
        self.meter.setValue(pct)
        self.peak_lbl.setText(f"{db:.0f} dB" if self._hold > 1e-4 else "silent")
        hot = self._hold >= 0.98
        self.meter.setStyleSheet("QProgressBar::chunk { background: #ff6b5a; }" if hot else
                                 ("QProgressBar::chunk { background: #ffd166; }" if db > -6 else ""))

    def done(self, r: int) -> None:
        self._timer.stop()
        super().done(r)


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
        lbl.setFixedWidth(px(72))                      # "Repeats" whole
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
        head.addWidget(flat("Effects", self._effects, width=96))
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
        for text, d in (("◀ 5 ms", -1), ("5 ms ▶", +1)):
            b = M.RepeatButton(text, lambda k: self._nudge(5 * k), d, kind="flat", big_steps=False)
            b.setFixedHeight(px(36))
            nudge_row.addWidget(b)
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

    def _effects(self) -> None:
        """This track's insert chain (after its own gain, pan, EQ and compressor)."""
        t = self.s.song.get(self.tid)
        if t is None:
            return
        run_dialog(ChainDialog(self, self.win, f"{t.name}: effects", t.fx, lambda items, save=True: self.s.set_track(self.tid, save=save, fx=items)))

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
            lbl.setFixedWidth(px(94))                  # "Compressor" whole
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
        foot.addWidget(flat("Chain", self._chain, width=90))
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

    def _chain(self) -> None:
        """The master's own insert chain (EQ, compressor, chorus, flanger, phaser), before its compressor."""
        m = self.s.song.master
        ChainDialog(self, self.win, "Master: effect chain (runs before the master compressor)", m.get("fx", []),
                    lambda items, save=True: self.s.set_master(save=save, fx=items)).exec()
        self.summary.setText(tr.describe_master(self.s.song.master))

    def _preview(self) -> None:
        if self.s.busy:
            self.win.toast("Still busy: " + self.s.busy)
            return
        if not self.s.preview_master(15.0, on_done=lambda note: self.win.tracks_message.emit(note or "Preview finished")):
            self.win.toast("Nothing to preview yet")
            return
        self.win.toast("Rendering the preview…", 3000)


class ChainDialog(QDialog):
    """The insert effects of one track, one bus or the master, as boxes in the order they run (left to right):
    tap a box for its knobs, + adds one at the end, the footer mutes, moves or removes the chosen one. Every
    change is live in the engine; a slider is saved when the finger lifts."""

    def __init__(self, parent, win, title: str, items: list, apply):
        super().__init__(parent)
        frameless(self, 770, 450)
        self.win = win
        self.apply_items = apply                      # apply(items, save=True)
        self.items = tr.clean_fx(items)
        self.sel = 0 if self.items else -1
        self._rows: list = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(8))
        lay.addWidget(heading(title))
        self.boxes = QHBoxLayout()
        self.boxes.setSpacing(px(6))
        lay.addLayout(self.boxes)
        self.body_host = QWidget()
        self.body = QVBoxLayout(self.body_host)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(px(4))
        lay.addWidget(self.body_host, 1)
        foot = QHBoxLayout()
        foot.setSpacing(px(6))
        self.mute_btn = flat("Mute", self._mute, width=96)
        self.left_btn = flat("◀ Earlier", lambda: self._move(-1), width=110)
        self.right_btn = flat("Later ▶", lambda: self._move(+1), width=100)
        self.remove_btn = flat("Remove", self._remove, width=100)
        for b in (self.mute_btn, self.left_btn, self.right_btn, self.remove_btn):
            foot.addWidget(b)
        self.summary = M.StatusLabel()                 # elided to the room the buttons leave it
        self.summary.setObjectName("stat")
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        foot.addWidget(self.summary, 1)
        close = M.mk_button("Close", "big", self.accept)
        close.setFixedSize(px(120), px(44))
        foot.addWidget(close)
        lay.addLayout(foot)
        self._rebuild()

    # ---- the row of boxes ----
    @staticmethod
    def _clear(layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                ChainDialog._clear(item.layout())

    def _rebuild(self) -> None:
        self._clear(self.boxes)
        for i, it in enumerate(self.items):
            label = tr.FX_LABEL[it["type"]] + ("" if it.get("on", True) else "  ·  off")
            b = M.ToggleButton(label, i == self.sel, kind="flat")
            b.setFixedHeight(px(52))
            b.clicked.connect(lambda _=False, i=i: self._select(i))
            self.boxes.addWidget(b, 1)
        plus = M.mk_button("+", "accent" if not self.items else None, self._add)
        plus.setFixedSize(px(64), px(52))
        plus.setEnabled(len(self.items) < tr.MAX_FX)
        self.boxes.addWidget(plus)
        if len(self.items) < 3:
            self.boxes.addStretch(2)
        has = 0 <= self.sel < len(self.items)
        self.mute_btn.setEnabled(has)
        self.mute_btn.setText("Unmute" if has and not self.items[self.sel].get("on", True) else "Mute")
        self.left_btn.setEnabled(has and self.sel > 0)
        self.right_btn.setEnabled(has and self.sel < len(self.items) - 1)
        self.remove_btn.setEnabled(has)
        self.summary.set_full(tr.describe_fx(self.items) or "no effects yet: + adds one (they run left to right)")
        self._controls()

    def _controls(self) -> None:
        self._clear(self.body)
        self._rows = []
        if not (0 <= self.sel < len(self.items)):
            hint = QLabel("EQ, Compressor, Chorus, Flanger, Phaser: tap + to add one. They run in the order of the boxes;\n"
                          "a track's chain runs after its own gain, pan, EQ and compressor; the master's before its compressor.")
            hint.setObjectName("stat")
            hint.setWordWrap(True)
            self.body.addWidget(hint)
            self.body.addStretch(1)
            return
        it = self.items[self.sel]
        t = it["type"]
        if t == "comp":
            row = QHBoxLayout()
            row.setSpacing(px(4))
            lbl = QLabel("Type")
            lbl.setObjectName("stat")
            lbl.setFixedWidth(px(84))
            row.addWidget(lbl)
            for val, text in tr.COMPRESSOR_TYPES:
                if val == "off":
                    continue
                b = M.ToggleButton(text, it.get("kind") == val, kind="flat")
                b.setFixedHeight(px(40))
                b.clicked.connect(lambda _=False, v=val: self._set_param("kind", v))
                row.addWidget(b, 1)
            self.body.addLayout(row)
        else:
            specs = {"rate": ("Rate", 0.05, 5.0, lambda v: f"{v:.2f} Hz", 100), "depth": ("Depth", 0, 100, lambda v: f"{v:.0f}%", 1),
                     "mix": ("Mix", 0, 100, lambda v: f"{v:.0f}%", 1), "feedback": ("Feedback", 0, 90, lambda v: f"{v:.0f}%", 1),
                     "low": ("Low", -12, 12, fmt_db, 2), "mid": ("Mid", -12, 12, fmt_db, 2), "high": ("High", -12, 12, fmt_db, 2)}
            for key in tr.FX_DEFAULTS[t]:
                label, lo, hi, fmt, scale = specs[key]
                row = SliderRow(label, lo, hi, float(it.get(key, tr.FX_DEFAULTS[t][key])), fmt, scale)
                row.changed.connect(lambda v, k=key: self._set_param(k, v, save=False))
                row.released.connect(lambda: self._apply(True))
                self._rows.append(row)
                self.body.addWidget(row)
        self.body.addStretch(1)

    # ---- actions ----
    def _apply(self, save: bool = True) -> None:
        self.apply_items([dict(it) for it in self.items], save)
        self.summary.set_full(tr.describe_fx(self.items) or "no effects yet: + adds one (they run left to right)")

    def _select(self, i: int) -> None:
        self.sel = i
        self._rebuild()

    def _set_param(self, key: str, value, save: bool = True) -> None:
        if not (0 <= self.sel < len(self.items)):
            return
        self.items[self.sel][key] = value
        self.items = tr.clean_fx(self.items)
        self._apply(save)
        if key == "kind":
            self._controls()

    def _add(self) -> None:
        key = M.ListDialog.pick(self.win, "Add an effect (it goes last)", [(label, k) for k, label in tr.FX_TYPES])
        if key is None or len(self.items) >= tr.MAX_FX:
            return
        self.items.append({"type": key, "on": True, **tr.FX_DEFAULTS[key]})
        self.items = tr.clean_fx(self.items)
        self.sel = len(self.items) - 1
        self._apply(True)
        self._rebuild()

    def _mute(self) -> None:
        if 0 <= self.sel < len(self.items):
            self.items[self.sel]["on"] = not self.items[self.sel].get("on", True)
            self._apply(True)
            self._rebuild()

    def _move(self, delta: int) -> None:
        j = self.sel + delta
        if 0 <= self.sel < len(self.items) and 0 <= j < len(self.items):
            self.items[self.sel], self.items[j] = self.items[j], self.items[self.sel]
            self.sel = j
            self._apply(True)
            self._rebuild()

    def _remove(self) -> None:
        if 0 <= self.sel < len(self.items):
            self.items.pop(self.sel)
            self.sel = min(self.sel, len(self.items) - 1)
            self._apply(True)
            self._rebuild()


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
        head.addWidget(flat("Effects", self._effects, width=96))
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

    def _effects(self) -> None:
        """This bus's insert chain (after its gain and compressor)."""
        b = self.s.song.buses.get(self.key) or {}
        ChainDialog(self, self.win, f"{b.get('name', 'Bus')}: effects", b.get("fx", []),
                    lambda items, save=True: self.s.set_bus(self.key, save=save, fx=items)).exec()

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
        p.drawText(r.adjusted(m + px(12), 0, -m - px(12), 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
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
        info.setFixedWidth(px(210))
        info.setProperty("fit", "elide")
        info.setText(info.fontMetrics().elidedText(" · ".join(bits), Qt.TextElideMode.ElideRight, px(206)))
        hl.addWidget(info)
        self.mute = M.ToggleButton("M", track.mute, kind="flat")
        self.solo = M.ToggleButton("S", track.solo, kind="flat")
        for b, key in ((self.mute, "mute"), (self.solo, "solo")):
            b.setFixedSize(px(40), px(34))
            b.clicked.connect(lambda _=False, bb=b, k=key: page.flip_track(track.id, bb, k))
            hl.addWidget(b)


class LoopBar(QWidget):
    """Loop mode: the cycle as one bar split into measures, filled up to the playhead."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.setFixedHeight(px(34))

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.rect()
        p.fillRect(r, QColor("#151515"))
        lp = self.page.lp
        cfg = lp.cfg
        n = max(1, int(cfg.measures))
        m = px(6)
        w = r.width() - 2 * m
        top, h = r.height() * 0.28, r.height() * 0.44
        for i in range(n):
            x0, x1 = m + w * i / n, m + w * (i + 1) / n
            p.fillRect(QRectF(x0 + 1, top, max(1.0, x1 - x0 - 2), h), QColor("#2a2a2a"))
        st = lp.state
        if st in (loopermod.LoopState.RECORDING, loopermod.LoopState.PLAYING):
            bar, beat, frac = lp.position()
            f = max(0.0, min(1.0, ((bar - 1) + (beat - 1 + frac) / max(1, cfg.beats_per_bar)) / n))
            colour = QColor(255, 107, 90, 150) if st == loopermod.LoopState.RECORDING else QColor(90, 200, 90, 130)
            p.fillRect(QRectF(m, top, w * f, h), colour)
            x = m + w * f
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawLine(int(x), 2, int(x), r.height() - 2)
        p.end()


class OptionsDialog(QDialog):
    """Everything about the next take that is not the big button: tempo, signature, length, how a take starts,
    the click, monitoring and the control pad. The page keeps the screen for playing."""

    def __init__(self, win, page):
        super().__init__(win)
        self.win, self.page, self.lp, self.s = win, page, page.lp, page.s
        frameless(self, 780, 440)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(16), px(10), px(16), px(10))
        lay.setSpacing(px(4))
        top = QHBoxLayout()
        top.addWidget(heading("Loop settings" if page.mode == "loop" else "Recording settings"), 1)
        self.fixed_lbl = QLabel("")
        self.fixed_lbl.setObjectName("stat")
        top.addWidget(self.fixed_lbl)
        lay.addLayout(top)

        lay.addWidget(heading("Tempo"))
        trow = QHBoxLayout()
        trow.setSpacing(px(6))
        minus = M.RepeatButton("−", self._bpm, -1, kind="flat")
        minus.setFixedSize(px(56), px(36))
        trow.addWidget(minus)
        self.bpm_lbl = QLabel("120")
        self.bpm_lbl.setObjectName("title")
        self.bpm_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bpm_lbl.setFixedWidth(px(72))
        trow.addWidget(self.bpm_lbl)
        plus = M.RepeatButton("+", self._bpm, +1, kind="flat")
        plus.setFixedSize(px(56), px(36))
        trow.addWidget(plus)
        unit = QLabel("BPM")
        unit.setObjectName("stat")
        trow.addWidget(unit)
        trow.addSpacing(px(10))
        trow.addWidget(flat("TAP", self._tap, "accent", width=80))
        trow.addStretch(1)
        lay.addLayout(trow)

        lay.addWidget(heading("Time signature"))
        tsrow = QHBoxLayout()
        tsrow.setSpacing(px(6))
        self.ts_btns = {}
        for beats, unit_ in loopermod.TIME_SIGNATURES:
            b = M.ToggleButton(f"{beats}/{unit_}", False, kind="flat")
            b.setFixedHeight(px(36))
            b.clicked.connect(lambda _=False, bb=beats, uu=unit_: self._ts(bb, uu))
            self.ts_btns[(beats, unit_)] = b
            tsrow.addWidget(b)
        tsrow.addStretch(1)
        lay.addLayout(tsrow)

        self.bars_head = heading("Bars")
        lay.addWidget(self.bars_head)
        self.mrow = QHBoxLayout()
        self.mrow.setSpacing(px(6))
        self.m_btns: dict[int, object] = {}
        lay.addLayout(self.mrow)
        if page.mode != "loop":
            self.bars_head.hide()

        lay.addWidget(heading("A take starts with"))
        srow = QHBoxLayout()
        srow.setSpacing(px(6))
        self.start_btns = {}
        for key, label in (("countin", "Count-in"), ("hihat", "Hi-hat"), ("any", "Any hit"), ("pad", "Control pad")):
            b = M.ToggleButton(label, False, kind="flat")
            b.setFixedHeight(px(36))
            b.clicked.connect(lambda _=False, k=key: self._start(k))
            self.start_btns[key] = b
            srow.addWidget(b)
        self.ci_btns = {}
        for n in (1, 2):
            b = M.ToggleButton(f"{n} bar{'s' if n == 2 else ''}", False, kind="flat")
            b.setFixedHeight(px(36))
            b.clicked.connect(lambda _=False, nn=n: self._count_in_bars(nn))
            self.ci_btns[n] = b
            srow.addWidget(b)
        self.pad_btn = flat("Set pad", self.lp.capture_control_pad)
        srow.addWidget(self.pad_btn)
        self.nopad_btn = flat("No pad", self.lp.clear_control_pad)
        srow.addWidget(self.nopad_btn)
        self.pad_lbl = QLabel("")
        self.pad_lbl.setObjectName("stat")
        srow.addWidget(self.pad_lbl, 1)
        lay.addLayout(srow)

        lay.addWidget(heading("Click"))
        orow = QHBoxLayout()
        orow.setSpacing(px(6))
        self.opt_btns = {}
        for key, label in (("metronome", "While recording"), ("play_click", "While playing")):
            b = M.ToggleButton(label, False, kind="flat")
            b.setFixedHeight(px(36))
            b.clicked.connect(lambda _=False, k=key: self._flip(k))
            self.opt_btns[key] = b
            orow.addWidget(b)
        self.tone_btn = flat("Tone: Woodblock", self._tone, width=150)
        orow.addWidget(self.tone_btn)
        vol_minus = M.RepeatButton("−", self._click_volume, -1, kind="flat", big_steps=False)
        vol_minus.setFixedSize(px(44), px(36))
        orow.addWidget(vol_minus)
        self.vol_lbl = QLabel("")
        self.vol_lbl.setObjectName("value")
        self.vol_lbl.setFixedWidth(px(52))
        self.vol_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        orow.addWidget(self.vol_lbl)
        vol_plus = M.RepeatButton("+", self._click_volume, +1, kind="flat", big_steps=False)
        vol_plus.setFixedSize(px(44), px(36))
        orow.addWidget(vol_plus)
        orow.addStretch(1)
        lay.addLayout(orow)
        lay.addStretch(1)
        foot = QHBoxLayout()
        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("stat")
        self.status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        foot.addWidget(self.status_lbl, 1)
        foot.addWidget(M.mk_button("Done", "accent", self.accept, width=140))
        lay.addLayout(foot)
        self._timer = QTimer(self)
        self._timer.setInterval(300)
        self._timer.timeout.connect(self._sync)
        self._timer.start()
        self._sync()

    # -- actions
    def _locked(self) -> bool:
        if self.lp.has_loop:
            # said inside the dialog: a toast on the main window stays hidden behind this modal dialog
            self.fixed_lbl.setText("Layers recorded: bars, tempo and signature are fixed · New starts a fresh piece")
            self.fixed_lbl.setStyleSheet(f"color: {M.ACCENT}; font-weight: bold;")
            return True
        return False

    def _bpm(self, d: int) -> None:
        if self._locked():
            return
        self.lp.set_bpm(self.lp.cfg.bpm + d)
        self.s.sync_song_settings()
        self._sync()

    def _tap(self) -> None:
        if self._locked():
            return
        if self.lp.tap() is not None:
            self.s.sync_song_settings()
        self._sync()

    def _ts(self, beats: int, unit: int) -> None:
        if not self.lp.set_time_signature(beats, unit):
            self._locked()
        self.s.sync_song_settings()
        self._sync()

    def _measures(self, n: int) -> None:
        if not self.lp.set_measures(n):
            self._locked()
        self.s.sync_song_settings()
        self._sync()

    def _start(self, key: str) -> None:
        if key == "countin":
            self.lp.set_option("count_in", True)
        else:
            self.lp.set_option("count_in", False)
            self.lp.set_option("start_trigger", key)
        self._sync()

    def _flip(self, key: str) -> None:
        self.lp.set_option(key, not getattr(self.lp.cfg, key))
        self._sync()

    def _count_in_bars(self, n: int) -> None:
        self.lp.set_option("count_in", True)
        self.lp.set_option("count_in_bars", n)
        self._sync()

    def _tone(self) -> None:
        import click as clickmod
        keys = list(clickmod.TONES)
        cur = self.lp.cfg.click_tone
        nxt = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0]
        self.lp.set_option("click_tone", nxt)
        try:
            self.win.click.beat("accent", self.lp.cfg.click_volume, nxt)      # hear it
        except Exception:  # noqa: BLE001
            pass
        self._sync()

    def _click_volume(self, d: int) -> None:
        v = max(0.0, min(1.0, round(self.lp.cfg.click_volume + 0.05 * d, 2)))
        self.lp.set_option("click_volume", v)
        try:
            self.win.click.beat("beat", v, self.lp.cfg.click_tone)
        except Exception:  # noqa: BLE001
            pass
        self._sync()

    # -- display
    def _sync(self) -> None:
        lp, cfg = self.lp, self.lp.cfg
        self.bpm_lbl.setText(f"{cfg.bpm:g}")
        for key, b in self.ts_btns.items():
            b.set_on(key == (cfg.beats_per_bar, cfg.beat_unit))
        if self.page.mode == "loop":
            choices = lp.measure_choices
            if tuple(self.m_btns) != choices:
                while self.mrow.count():
                    item = self.mrow.takeAt(0)
                    if item.widget() is not None:
                        item.widget().deleteLater()
                self.m_btns = {}
                for n in choices:
                    b = M.ToggleButton(str(n), n == cfg.measures, kind="flat")
                    b.setFixedHeight(px(36))
                    b.clicked.connect(lambda _=False, nn=n: self._measures(nn))
                    self.m_btns[n] = b
                    self.mrow.addWidget(b)
                self.mrow.addStretch(1)
            p = loopermod.pulses_per_bar(cfg.beats_per_bar, cfg.beat_unit)
            self.bars_head.setText("Bars" if p in (2, 4) else f"Bars  (phrases of {p} in {cfg.beats_per_bar}/{cfg.beat_unit})")
            for n, b in self.m_btns.items():
                b.set_on(n == cfg.measures)
                b.setEnabled(not lp.has_loop)                  # greyed while the piece has layers
        for b in self.ts_btns.values():
            b.setEnabled(not lp.has_loop)
        for key, b in self.start_btns.items():
            b.set_on((key == "countin") if cfg.count_in else (key == cfg.start_trigger))
        note = cfg.control_note
        self.pad_lbl.setText(f"pad: note {note} ({M.note_name(note)}), drums only" if note is not None else ("hit a drum pad…" if lp._capture_pad else "no control pad"))
        self.nopad_btn.setVisible(note is not None or lp._capture_pad)
        for key, b in self.opt_btns.items():
            b.set_on(bool(getattr(cfg, key)))
        for n, b in self.ci_btns.items():
            b.set_on(cfg.count_in and (2 if int(cfg.count_in_bars) >= 2 else 1) == n)
            b.setVisible(bool(cfg.count_in))
        import click as clickmod
        self.tone_btn.setText("Tone: " + clickmod.TONE_LABELS.get(cfg.click_tone, cfg.click_tone))
        self.vol_lbl.setText(f"{int(round(cfg.click_volume * 100))} %")
        if not lp.has_loop:
            self.fixed_lbl.setText("")
            self.fixed_lbl.setStyleSheet("")
        elif not self.fixed_lbl.text():
            self.fixed_lbl.setText("tempo, signature and length are fixed: this piece has layers")
        click = self.win.click
        bits = ["click " + ("on" if click.running else ("ready" if click.available else "silent: " + (click.error or "no fluidsynth")))]
        if self.s.started:
            bits.append(self.s.status_text)
        text = "  ·  ".join(bits)
        fm = self.status_lbl.fontMetrics()
        self.status_lbl.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(80, self.status_lbl.width() - 6)))


class MixDialog(QDialog):
    """The layers of the piece: tap one to mix or re-record it, mute / solo, master effects, buses, export."""

    def __init__(self, win, page):
        super().__init__(win)
        self.win, self.page, self.lp, self.s = win, page, page.lp, page.s
        frameless(self, 780, 440)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(16), px(10), px(16), px(10))
        lay.setSpacing(px(6))
        head = QHBoxLayout()
        self.title_lbl = heading("Layers")
        head.addWidget(self.title_lbl, 1)
        self.undo_btn = flat("Remove last", self._undo, width=120)
        head.addWidget(self.undo_btn)
        self.clear_btn = flat("Clear all", self._clear, width=100)
        head.addWidget(self.clear_btn)
        lay.addLayout(head)
        self.area, self.list = scroll_area()
        lay.addWidget(self.area, 1)
        foot = QHBoxLayout()
        foot.setSpacing(px(6))
        foot.addWidget(flat("Master FX", self._master))
        foot.addWidget(flat("Buses", self._buses))
        self.export_btn = flat("Export mix + tracks", self._export)
        foot.addWidget(self.export_btn)
        foot.addStretch(1)
        foot.addWidget(M.mk_button("Done", "accent", self.accept, width=140))
        lay.addLayout(foot)
        self._clear_armed = False
        self.win.tracks_changed.connect(self.refresh_layers)
        self.refresh_layers()

    def done(self, r: int) -> None:
        try:
            self.win.tracks_changed.disconnect(self.refresh_layers)
        except (RuntimeError, TypeError):
            pass
        super().done(r)

    def refresh_layers(self) -> None:
        song = self.s.song
        clear_layout(self.list)
        if song is None:
            return
        for i, t in enumerate(song.tracks, 1):
            self.list.insertWidget(self.list.count() - 1, LayerRow(self, i, t, song))
        if not song.tracks:
            hint = QLabel("No layers yet. Record one from the page behind this dialog."
                          if self.s.active else
                          "MIDI loop only: audio layers need numpy/scipy and pw-cat on the device (soundjam update).")
            hint.setObjectName("stat")
            hint.setWordWrap(True)
            self.list.insertWidget(0, hint)
        self.title_lbl.setText(f"Layers {len(song.tracks)} of {tr.MAX_TRACKS}" if song.tracks else "Layers")
        self.export_btn.setEnabled(bool(song.tracks) and not self.s.busy)
        self.undo_btn.setEnabled(bool(song.tracks))

    def open_track(self, tid: str) -> None:
        if self.s.song is None or self.s.song.get(tid) is None:
            return
        run_dialog(TrackDialog(self.win, self.win, self.s, tid))
        self.refresh_layers()

    def flip_track(self, tid: str, btn, key: str) -> None:
        btn.set_on(not btn.is_on())
        self.s.set_track(tid, **{key: btn.is_on()})

    def _undo(self) -> None:
        self.page.undo()

    def _clear(self) -> None:
        if not self._clear_armed:
            self._clear_armed = True
            self.clear_btn.setText("Sure?")
            QTimer.singleShot(3000, lambda: (setattr(self, "_clear_armed", False), self.clear_btn.setText("Clear all")))
            return
        self._clear_armed = False
        self.clear_btn.setText("Clear all")
        self.lp.stop()
        self.lp.clear()
        self.win.toast("Cleared: a fresh piece with the same settings")
        self.accept()

    def _master(self) -> None:
        if self.s.song is not None:
            run_dialog(MasterDialog(self.win, self.win, self.s))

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
            b = M.mk_button(f"{name}   ({n} track{'s' if n != 1 else ''})", "flat",
                            lambda _=False, k=key: (d.accept(), run_dialog(BusDialog(self.win, self.win, self.s, k)), self.refresh_layers()))
            b.setFixedHeight(px(44))
            lay.addWidget(b)
        lay.addWidget(M.mk_button("Cancel", None, d.reject))
        d.exec()

    def _export(self) -> None:
        self.page.export()
        self.export_btn.setEnabled(False)


class TakePage(QWidget):
    """The Loop page (mode "loop") and the Record page (mode "song"): one big button that says what it does next,
    a bar and the time, and the rest behind Settings / Mix. Modelled on a pedal looper: Record → Play →
    Record more, Undo, with the count-in or the hi-hat starting a take."""

    def __init__(self, win, mode: str = "loop"):
        super().__init__()
        self.win = win
        self.lp = win.looper
        self.s = win.tracks
        self.mode = mode
        self.setObjectName("page")
        root = QVBoxLayout(self)
        root.setContentsMargins(px(10), px(6), px(10), px(6))
        root.setSpacing(px(5))

        head = QHBoxLayout()
        head.setSpacing(px(6))
        head.addWidget(heading("Loop" if mode == "loop" else "Record"))
        self.title_btn = flat("", self._rename_song)
        self.title_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.title_btn.setStyleSheet("text-align: left; padding-left: %dpx;" % px(10))
        head.addWidget(self.title_btn, 1)
        self.source_btn = flat("", self._source)
        head.addWidget(self.source_btn)
        root.addLayout(head)

        self.lamps = M.BeatLamps()
        self.lamps.setFixedHeight(px(36))
        root.addWidget(self.lamps)
        self.bar = LoopBar(self) if mode == "loop" else TrimBar(self)
        self.bar.setFixedHeight(px(34))
        root.addWidget(self.bar)
        self.state_lbl = QLabel("")
        self.state_lbl.setObjectName("big")
        self.state_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        root.addWidget(self.state_lbl)
        self.sub_lbl = QLabel("")
        self.sub_lbl.setObjectName("bigdim")
        self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        root.addWidget(self.sub_lbl)

        row = QHBoxLayout()
        row.setSpacing(px(8))
        self.go_btn = M.mk_button("", "go", self._go)
        row.addWidget(self.go_btn, 1)
        self.play_btn = M.mk_button("▶ Play", "go", self._play_stop)
        self.play_btn.setProperty("state", "play")
        self.play_btn.setFixedWidth(px(172))
        row.addWidget(self.play_btn)
        self.undo_btn = M.mk_button("Undo", "go", self.undo)
        self.undo_btn.setProperty("state", "dim")
        self.undo_btn.setFixedWidth(px(120))
        row.addWidget(self.undo_btn)
        root.addLayout(row)

        foot = QHBoxLayout()
        foot.setSpacing(px(6))
        self.opt_btn = flat("Settings", self._options)
        self.mix_btn = flat("Mix", self._mix)
        self.fx_btn = flat("FX", self._master)
        self.new_btn = flat("New", self._new)
        self.demos_btn = flat("Demos", lambda: win.show_page("demos"))
        for b in (self.opt_btn, self.mix_btn, self.fx_btn, self.new_btn, self.demos_btn):
            foot.addWidget(b, 1)
        root.addLayout(foot)

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.refresh)
        self._go_state = None
        win.tracks_changed.connect(self._layers_changed)

    # ---- page life ---------------------------------------------------------
    def showEvent(self, e) -> None:
        super().showEvent(e)
        if not self.s.started:
            self.s.start()
            if not self.s.active and self.s.error:
                self.win.toast("Audio layers off: " + self.s.error, 6000)
        if self.s.active or self.mode == "loop":
            self.s.ensure_mode(self.mode)
        self.refresh()
        self._timer.start()

    def hideEvent(self, e) -> None:
        self._timer.stop()
        super().hideEvent(e)

    def _layers_changed(self) -> None:
        if self.isVisible():
            self.refresh()

    # ---- the big button ----------------------------------------------------
    def _go(self) -> None:
        lp = self.lp
        st = lp.state
        if st in (loopermod.LoopState.ARMED, loopermod.LoopState.COUNT_IN, loopermod.LoopState.RECORDING):
            lp.stop()                                     # cancel (loop take) or done (song take)
            return
        if self.mode == "song" and not self.s.active:
            self.win.toast("Recording needs the audio layers (numpy + pw-cat on the device): " + (self.s.error or self.s.why))
            return
        if st == loopermod.LoopState.PLAYING:
            lp.stop()
        if lp.cfg.count_in:
            lp.record()
        else:
            lp.arm()

    def _play_stop(self) -> None:
        if self.lp.state.running or self.lp.state == loopermod.LoopState.ARMED:
            self.lp.stop()
        elif self.lp.has_loop:
            self.lp.play()

    def undo(self) -> None:
        song = self.s.song
        if self.lp.state.running:
            self.lp.stop()
        if song is None or not song.tracks:
            if self.lp.has_loop:
                self.lp.clear()
                self.win.toast("Loop cleared")
            else:
                self.win.toast("No layer to remove")
            return
        t = song.tracks[-1]
        self.s.remove_track(t.id)
        self.win.toast(f"{t.name} removed")

    # ---- the small buttons -------------------------------------------------
    def _options(self) -> None:
        run_dialog(OptionsDialog(self.win, self))
        self.refresh()

    def _mix(self) -> None:
        if self.s.song is None:
            return
        run_dialog(MixDialog(self.win, self))
        self.refresh()

    def _master(self) -> None:
        if self.s.song is None:
            return
        run_dialog(MasterDialog(self.win, self.win, self.s))

    def _source(self) -> None:
        run_dialog(SourceDialog(self.win, self.s))
        self.refresh()

    def _new(self) -> None:
        self.s.new_song(self.mode)
        self.win.toast("New piece: same tempo and signature, no layers")
        self.refresh()

    def _rename_song(self) -> None:
        if self.s.song is None:
            return
        name = TextDialog.ask(self.win, "Name of this piece", self.s.song.title)
        if name:
            self.s.rename(name)
            self.refresh()

    def export(self) -> None:
        if self.s.song is None or not self.s.song.tracks:
            self.win.toast("Nothing to export yet")
            return
        if self.lp.state.running:
            self.lp.stop()
        run_dialog(ExportDialog(self.win, self.s, [self.s.song]))

    # ---- display -----------------------------------------------------------
    def _set_go(self, text: str, state: str) -> None:
        if self._go_state != (text, state):
            self._go_state = (text, state)
            self.go_btn.setText(text)
            if self.go_btn.property("state") != state:
                self.go_btn.setProperty("state", state)
                M.refresh_style(self.go_btn)

    def refresh(self) -> None:
        lp, s = self.lp, self.s
        cfg, st, song = lp.cfg, lp.state, s.song
        LS = loopermod.LoopState
        # 20 redraws a second while the beat lamps move; 4 while the page just sits there (a small CPU)
        want = 50 if (st.running or st == LS.ARMED) else 250
        if self._timer.interval() != want:
            self._timer.setInterval(want)
        bar, beat, frac = lp.position()
        self.lamps.set_state(cfg.beats_per_bar, beat, frac, st.running)
        self.bar.update()
        if song is not None:
            self.title_btn.setText(("★ " if song.starred else "") + song.title)
        self.source_btn.setText("From: " + s.source_label())
        n_layers = len(song.tracks) if song else 0
        ts = f"{cfg.beats_per_bar}/{cfg.beat_unit}"
        start_txt = (f"{cfg.count_in_bars}-bar count-in" if int(cfg.count_in_bars) >= 2 else "count-in") if cfg.count_in else {"hihat": "hi-hat starts", "any": "first hit starts",
                                                      "pad": "control pad starts"}.get(cfg.start_trigger, "")
        loop = self.mode == "loop"
        setup = (f"{cfg.measures} bar{'s' if cfg.measures != 1 else ''} · {ts} · {cfg.bpm:g} BPM · {start_txt}" if loop
                 else f"{ts} · {cfg.bpm:g} BPM · {start_txt}")
        live = lp.score if st in (LS.RECORDING, LS.PLAYING) else (lp.take_score or lp.score)
        timing = ("Timing: " + live.describe()) if live.hits else ""
        layers_txt = f"{n_layers} layer{'s' if n_layers != 1 else ''}"
        if st == LS.IDLE and not s.active and s.started:
            state = "Audio layers off" if loop else "Recording off"
            sub = (s.error or s.why or "the audio engine is not running") + "  ·  System check explains"
            go = ("● RECORD (MIDI only)" if loop else "● RECORD", "dim")
        elif st == LS.IDLE:
            state, sub = "Ready", setup
            go = ("● RECORD", "idle")
        elif st == LS.ARMED:
            state, sub = lp.message or "Waiting for the first hit", setup
            go = ("✕ Cancel", "dim")
        elif st == LS.COUNT_IN:
            state, sub = f"Count-in   {beat}", setup
            go = ("✕ Cancel", "dim")
        elif st == LS.RECORDING:
            if loop:
                state = f"● Recording   bar {bar} of {cfg.measures}"
                go = ("✕ Cancel take", "rec")
            else:
                state = f"● {tr.fmt_duration(int(lp.elapsed() * tr.RATE))}   ·   bar {bar}"
                go = ("■ Done", "rec")
            sub = timing or (f"layer {n_layers + 1}" + (f" of {tr.MAX_TRACKS}" if s.active else ""))
        elif st == LS.PLAYING:
            if loop:
                state = f"▶ bar {bar} of {cfg.measures}   ·   loop {lp.cycle + 1}"
            else:
                state = f"▶ {tr.fmt_duration(int(lp.elapsed() * tr.RATE))}  /  {song.duration() if song else '0:00'}"
            sub = timing or layers_txt
            go = ("● RECORD MORE\n" + start_txt, "idle")
        else:                                              # STOPPED: something recorded
            state = f"{layers_txt} · {song.duration() if song else '0:00'}" if not loop else f"{layers_txt} · {cfg.measures} bars · {cfg.bpm:g} BPM"
            sub = timing or "Play, record more on top, or Undo the last layer"
            go = ("● RECORD MORE\n" + start_txt, "idle")
        if st == LS.IDLE and (s.active or not s.started):
            go = ("● RECORD\n" + start_txt, "idle")
        self.state_lbl.setText(state)
        self.sub_lbl.setText(sub)
        self._set_go(*go)
        running = st.running or st == LS.ARMED
        show_play = running or lp.has_loop
        if self.play_btn.isVisible() != show_play:
            self.play_btn.setVisible(show_play)
        self.play_btn.setText("■ Stop" if running else "▶ Play")
        show_undo = (n_layers > 0 or lp.has_loop) and not running
        if self.undo_btn.isVisible() != show_undo:
            self.undo_btn.setVisible(show_undo)
        self.mix_btn.setText(f"Mix · {n_layers}" if n_layers else "Mix")
        self.mix_btn.setEnabled(song is not None)
        self.opt_btn.setEnabled(not running)
        self.new_btn.setEnabled(not running)


class ExportDialog(QDialog):
    """Where the exported files go: this device (each piece's Export folder on the network share) or a USB stick
    plugged in right now; WAV (24-bit) or FLAC; one piece or all of them."""

    def __init__(self, win, session, songs: list):
        super().__init__(win)
        self.win, self.s = win, session
        self.songs = [sg for sg in songs if sg.tracks]
        frameless(self, 700, 420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        n = len(self.songs)
        title = self.songs[0].title if n == 1 else f"{n} pieces"
        head = QHBoxLayout()
        head.addWidget(heading(f"Export {title}"), 1)
        head.addWidget(flat("Rescan sticks", self._rebuild, width=120))
        lay.addLayout(head)
        self.area, self.inner = scroll_area()
        lay.addWidget(self.area, 1)
        frow = QHBoxLayout()
        frow.setSpacing(px(6))
        self.fmt_btns = {}
        for key, label in (("wav", "WAV 24-bit"), ("flac", "FLAC")):
            b = M.ToggleButton(label, key == "wav", kind="flat")
            b.setFixedHeight(px(36))
            b.clicked.connect(lambda _=False, k=key: self._fmt(k))
            self.fmt_btns[key] = b
            frow.addWidget(b)
        self.stems_btn = M.ToggleButton("One file per track too", True, kind="flat")
        self.stems_btn.setFixedHeight(px(36))
        self.stems_btn.clicked.connect(lambda: self.stems_btn.set_on(not self.stems_btn.is_on()))
        frow.addWidget(self.stems_btn)
        frow.addStretch(1)
        frow.addWidget(M.mk_button("Cancel", None, self.reject, width=110))
        lay.addLayout(frow)
        self.fmt = "wav"
        self._rebuild()

    def _fmt(self, key: str) -> None:
        self.fmt = key
        for k, b in self.fmt_btns.items():
            b.set_on(k == key)

    def _rebuild(self) -> None:
        import usbdrive
        clear_layout(self.inner)
        b = M.mk_button("This device   (each piece's Export folder, reachable from the PC as \\\\soundjam\\SoundJam\\Recordings)", "flat",
                        lambda: self._go(None))
        b.setFixedHeight(px(46))
        b.setStyleSheet("text-align: left; padding-left: %dpx;" % px(12))
        self.inner.insertWidget(self.inner.count() - 1, b)
        sticks = usbdrive.list_sticks()
        for st in sticks:
            b = M.mk_button(usbdrive.describe(st) + ("" if st["mountpoint"] else "   · will be mounted"), "flat",
                            lambda _=False, s_=st: self._go(s_))
            b.setFixedHeight(px(46))
            b.setStyleSheet("text-align: left; padding-left: %dpx;" % px(12))
            self.inner.insertWidget(self.inner.count() - 1, b)
        note = QLabel("No USB stick listed? Plug one in (FAT / exFAT / NTFS / ext4) and tap Rescan sticks. Files land in "
                      "SoundJam/Recordings/<piece> on the stick, which is unmounted when the export is done."
                      if not sticks else "The stick is unmounted when the export is done: wait for the message before pulling it.")
        note.setObjectName("stat")
        note.setWordWrap(True)
        self.inner.insertWidget(self.inner.count() - 1, note)

    def _go(self, stick: dict | None) -> None:
        import usbdrive
        if not self.songs:
            self.win.toast("Nothing recorded in these pieces")
            self.reject()
            return
        dest_root = None
        if stick is not None:
            mp = usbdrive.mount(stick)
            if not mp:
                self.win.toast("Could not mount the stick (try another port, or a FAT-formatted stick)", 5000)
                return
            try:
                dest_root = usbdrive.export_root(mp)
            except OSError as exc:
                self.win.toast(f"Cannot write to the stick: {exc}", 5000)
                return
        n = len(self.songs)
        where = "the stick" if stick is not None else "this device"

        def done(results):
            files = sum(len(r.get("files", [])) for _sg, r in results)
            bad = [sg.title for sg, r in results if any(nt.startswith("export failed") for nt in r.get("notes", []))]
            msg = f"Exported {n} piece{'s' if n != 1 else ''} ({files} files) to {where}"
            if stick is not None:
                msg += " - the stick can be pulled out"
            if bad:
                msg += "; failed: " + ", ".join(bad)
            self.win.tracks_message.emit(msg)
            self.win.tracks_changed.emit()

        if self.s.export_many(self.songs, dest_root, fmt=self.fmt, stems=self.stems_btn.is_on(),
                              on_progress=lambda t: self.win.tracks_message.emit("Exporting " + t), on_done=done, stick=stick):
            self.win.toast(f"Exporting {n} piece{'s' if n != 1 else ''} to {where}…", 4000)
            self.accept()
        else:
            self.win.toast("Still busy: " + (self.s.busy or "try again in a moment"))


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
        head.addWidget(heading("Demos"))
        self.count_lbl = QLabel("")
        self.count_lbl.setObjectName("stat")
        head.addWidget(self.count_lbl, 1)
        head.addWidget(flat("Export all…", self._export_all, width=110))
        head.addWidget(flat("New loop", lambda: self._new("loop"), width=100))
        head.addWidget(flat("New recording", lambda: self._new("song"), width=130))
        root.addLayout(head)
        self.area, self.list = scroll_area()
        root.addWidget(self.area, 1)
        self.note = QLabel("★ pieces stay at the top. A piece is kept once it has a recorded layer; empty ones are dropped when "
                           "you move on. Export… puts a piece, or all of them, on this device or on a USB stick.")
        self.note.setObjectName("stat")
        self.note.setWordWrap(True)
        root.addWidget(self.note)
        win.tracks_changed.connect(self._maybe_refresh)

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
            self.win.toast("Recording needs the audio layers (numpy + pw-cat on the device)")
            return
        self.s.new_song(mode)
        self.win.show_page("loop" if mode == "loop" else "record")

    def refresh(self) -> None:
        current = self.s.song.folder if self.s.song else None
        # an empty piece with its default name is a placeholder, not a demo: it is not listed (it disappears by
        # itself once another piece is opened), unless it is starred or was given a name
        songs = [sg for sg in self.s.songs() if sg.tracks or sg.starred or not sg.title.startswith("Demo ")]
        clear_layout(self.list)
        self.count_lbl.setText(f"{len(songs)} pieces" if songs else "nothing recorded yet")
        for song in songs:
            row = QWidget()
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(px(6))
            star = M.ToggleButton("★" if song.starred else "☆", song.starred, kind="flat")
            star.setFixedSize(px(50), px(50))
            star.setStyleSheet(f"font-size: {px(22)}px;")
            star.clicked.connect(lambda _=False, sg=song: self._star(sg))
            hl.addWidget(star)
            kind = f"loop · {song.measures} bars" if song.is_loop else "recording"
            info = (f"{kind} · {song.beats_per_bar}/{song.beat_unit} at {song.bpm:g} · {len(song.tracks)} layer"
                    f"{'s' if len(song.tracks) != 1 else ''} · {song.duration()} · {(song.updated or song.created)[:10]}")
            title = M.mk_button(song.title + ("   ◂ open" if current == song.folder else "") + "\n" + info, "flat",
                                lambda _=False, sg=song: self._open(sg))
            title.setFixedHeight(px(50))
            title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            title.setStyleSheet("text-align: left; padding-left: %dpx; font-size: %dpx;" % (px(10), px(15)))
            hl.addWidget(title, 1)
            more = flat("⋯", lambda _=False, sg=song: self._more(sg), width=56)
            more.setFixedHeight(px(50))
            more.setStyleSheet(f"font-size: {px(22)}px;")
            hl.addWidget(more)
            self.list.insertWidget(self.list.count() - 1, row)

    def _star(self, song: tr.Song) -> None:
        self.s.star(song, not song.starred)
        self.refresh()

    def _open(self, song: tr.Song) -> None:
        self.s.open_song(song)
        self.win.show_page("loop" if song.is_loop else "record")

    def _more(self, song: tr.Song) -> None:
        d = QDialog(self.win)
        frameless(d, 460, 330)
        lay = QVBoxLayout(d)
        lay.setContentsMargins(px(14), px(10), px(14), px(10))
        lay.setSpacing(px(6))
        lay.addWidget(heading(song.title))
        for text, fn in (("Open", lambda: self._open(song)), ("Rename", lambda: self._rename(song)),
                         ("Export…  (this device or a USB stick)", lambda: self._export(song))):
            b = M.mk_button(text, "flat", lambda _=False, f=fn: (d.accept(), f()))
            b.setFixedHeight(px(46))
            lay.addWidget(b)
        delete = M.mk_button("Delete", "flat")
        delete.setFixedHeight(px(46))
        armed = {"on": False}

        def on_delete():
            if not armed["on"]:
                armed["on"] = True
                delete.setText("Delete — tap again to confirm")
                return
            d.accept()
            gone = self.s.delete_song(song)
            self.win.toast(f"{song.title} deleted" if gone else f"Could not delete {song.title} (see the log)", 4000)
            self.refresh()
        delete.clicked.connect(on_delete)
        lay.addWidget(delete)
        lay.addStretch(1)
        lay.addWidget(M.mk_button("Cancel", None, d.reject))
        d.exec()

    def _rename(self, song: tr.Song) -> None:
        name = TextDialog.ask(self.win, "Name of this piece", song.title)
        if name:
            self.s.rename(name, song)
            self.refresh()

    def _export(self, song: tr.Song) -> None:
        if not song.tracks:
            self.win.toast("Nothing recorded in this piece")
            return
        run_dialog(ExportDialog(self.win, self.s, [song]))

    def _export_all(self) -> None:
        songs = [sg for sg in self.s.songs() if sg.tracks]
        if not songs:
            self.win.toast("Nothing recorded yet")
            return
        run_dialog(ExportDialog(self.win, self.s, songs))


class CrashReportDialog(QDialog):
    """The whole crash report on the panel, big enough to photograph: monospace, wrapped, scrolls by finger."""

    ready = Signal(str)          # the report text, from the worker thread to the screen

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.ready.connect(self._show)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setFixedSize(win.width() or px(800), win.height() or px(480))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(px(10), px(8), px(10), px(8))
        lay.setSpacing(px(6))
        head = QHBoxLayout()
        head.setSpacing(px(6))
        head.addWidget(heading("Crash report"))
        self.status_lbl = QLabel("")
        self.status_lbl.setObjectName("stat")
        self.status_lbl.setProperty("fit", "elide")
        self.status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head.addWidget(self.status_lbl, 1)
        head.addWidget(flat("Refresh", self.run, width=84))
        head.addWidget(flat("Share", self._share, width=76))
        head.addWidget(flat("Save", self._save, width=66))
        self.clear_btn = flat("Clear all", self._clear, width=88)
        head.addWidget(self.clear_btn)
        head.addWidget(M.mk_button("Close", "accent", self.accept, width=100))
        lay.addLayout(head)
        self._clear_armed = False
        self._status = "reading the log…"
        self.status_lbl.setText(self._status)
        shared = getattr(win, "report_shared", None)
        if shared is not None:
            shared.connect(self._shared)
        from PySide6.QtWidgets import QPlainTextEdit
        self.text = QPlainTextEdit()
        self.text.setObjectName("cmdlog")
        self.text.setReadOnly(True)
        self.text.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.text.verticalScrollBar().setStyleSheet(f"QScrollBar:vertical {{ width: {px(18)}px; }}")
        self.text.setStyleSheet(f"QPlainTextEdit {{ font-size: {px(13)}px; }}")
        QScroller.grabGesture(self.text.viewport(), QScroller.ScrollerGestureType.TouchGesture)
        QScroller.grabGesture(self.text.viewport(), QScroller.ScrollerGestureType.LeftMouseButtonGesture)
        lay.addWidget(self.text, 1)
        self._report = ""
        self.cleared = False
        QTimer.singleShot(50, self.run)

    def set_status(self, text: str) -> None:
        self._status = text
        fm = self.status_lbl.fontMetrics()
        self.status_lbl.setText(fm.elidedText(text, Qt.TextElideMode.ElideRight, max(self.status_lbl.width(), px(260))))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.set_status(self._status)

    def _share(self) -> None:
        """Send this report and the logs to the developer over the internet (reports.py); connects first if needed."""
        if self.win.share_report("manual"):
            self.set_status("sharing…")

    def _shared(self, ok: bool, msg: str) -> None:
        if msg:
            self.set_status(msg)

    def done(self, r: int) -> None:
        shared = getattr(self.win, "report_shared", None)
        if shared is not None:
            try:
                shared.disconnect(self._shared)
            except (RuntimeError, TypeError):
                pass
        super().done(r)

    def run(self) -> None:
        self.set_status("reading the log…")

        def work():
            try:
                text = health.crash_report(self.win.settings)
            except Exception as exc:  # noqa: BLE001
                text = f"could not build the report: {exc}"
            try:
                self.ready.emit(text)                  # a signal: a timer made in this thread would never fire
            except RuntimeError:                       # the dialog was closed before the log was read
                pass
        threading.Thread(target=work, name="crash-report", daemon=True).start()

    def _show(self, text: str) -> None:
        self._report = text
        self.text.setPlainText(text)
        n = sum(1 for ln in text.splitlines() if ln.startswith("== "))
        self.set_status(f"{len(text.splitlines())} lines · {n} sections")

    def _save(self) -> None:
        p = health.save_crash_report(self.win.settings)
        self.win.toast(f"Saved {p.name} in the Library (network share)" if p else "Could not save the report", 5000)

    def _clear(self) -> None:
        """Two taps: old crashes vanish from the report and the System check (a time mark; the record is removed)."""
        if not self._clear_armed:
            self._clear_armed = True
            self.clear_btn.setText("Sure?")
            QTimer.singleShot(3000, lambda: (setattr(self, "_clear_armed", False), self.clear_btn.setText("Clear all")))
            return
        self._clear_armed = False
        self.clear_btn.setText("Clear all")
        stamp = health.clear_crashes()
        self.cleared = True
        self.win.toast(f"All crashes up to {stamp[11:16]} cleared; new ones will show again", 4000)
        self.run()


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
        head.addWidget(flat("Crash report", self._crash_report, width=110))
        self.clear_btn = flat("Clear crashes", self._clear_crashes, width=120)
        head.addWidget(self.clear_btn)
        head.addWidget(flat("Save report", self._save, width=110))
        self._clear_armed = False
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
        try:
            from PySide6.QtGui import QInputDevice
            devices = [(d.name(), str(d.type()).rsplit(".", 1)[-1]) for d in QInputDevice.devices()]
        except Exception:  # noqa: BLE001
            devices = []
        ctx = {"settings": win.settings, "kits": list(win.kits), "engine_status": win.status, "engine": win.engine, "router": win.router, "looper": win.looper,
               "input_devices": devices, "touch_note": getattr(win, "touch_note", ""),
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

        def wrapped(txt: str, name: str | None = None) -> QLabel:
            lbl = QLabel(txt)
            if name:
                lbl.setObjectName(name)
            lbl.setWordWrap(True)
            sp = lbl.sizePolicy()                      # never push the row wider than the list: wrap instead
            sp.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
            lbl.setSizePolicy(sp)
            return lbl
        text.addWidget(wrapped(f"{c.area}: {c.title}"))
        if c.detail:
            text.addWidget(wrapped(c.detail, "stat"))
        if c.fix:
            text.addWidget(wrapped("→ " + c.fix, "value"))
        hl.addLayout(text, 1)
        action = {"download-kits": ("Download", self._download), "rescan": ("Rescan", self.win.rescan_library),
                  "crash-report": ("Details", self._crash_report),
                  "safe-mode": ("Leave now", self.win.leave_safe_mode), "screen": ("Re-init", self.win.screen_reset),
                  "update": ("Update", self.win.update_or_check), "import-usb": ("Import USB", self.win.import_usb),
                  "calibrate": ("Calibrate", lambda: self.win.start_calibration(first_run=False))}.get(c.action)
        if action:
            hl.addWidget(flat(action[0], action[1], width=110))
        return row

    def _download(self) -> None:
        self.win.download_kits(on_done=lambda _code: self.run())

    def _crash_report(self) -> None:
        d = CrashReportDialog(self.win)
        d.exec()
        if getattr(d, "cleared", False):
            self.run()                                   # the rows must follow the Clear

    def _clear_crashes(self) -> None:
        """Two taps: every crash, restart and warning up to now disappears from this page and the report."""
        if not self._clear_armed:
            self._clear_armed = True
            self.clear_btn.setText("Sure?")
            QTimer.singleShot(3000, lambda: (setattr(self, "_clear_armed", False), self.clear_btn.setText("Clear crashes")))
            return
        self._clear_armed = False
        self.clear_btn.setText("Clear crashes")
        stamp = health.clear_crashes()
        self.win.toast(f"All crashes up to {stamp[11:16]} cleared", 4000)
        self.run()

    def _save(self) -> None:
        p = health.save_report(self.checks, self.win.settings)
        self.win.toast(f"Report saved: {p.name} in the Library (network share)" if p else "Could not save the report", 5000)


__all__ = ["TracksPage", "DemosPage", "HealthPage", "TextDialog", "TrackDialog", "MasterDialog", "SourceDialog", "BusDialog", "TrimBar", "ChainDialog"]
