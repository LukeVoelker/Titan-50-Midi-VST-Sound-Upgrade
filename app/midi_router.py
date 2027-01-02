"""
SoundJam - software MIDI remapper.

Titan 50 / MIDI keyboard (USB-MIDI, ALSA seq) ---> MidiRouter ---> "SoundJam_MIDI_Out" (virtual ALSA port)
                                                                       |
                                             PipeWire ALSA-seq bridge  |  pw-link (engine_manager.py)
                                                                       v
                                                              active sampler's MIDI input

Every connected hardware MIDI input is merged (plug in the Titan, a keyboard,
or both), rewritten according to the active preset's `midi_map`, and written
to one persistent virtual output port, so swapping presets never disturbs the
physical inputs.

midi_map schema (every key optional):

    "notes":        {"38": 40, ...}          input note -> output note
    "transpose":    0                        semitones added after remapping (keys presets)
    "force_channel": 10                      rewrite the channel of every channel message (1-16)
    "program": 4, "bank": 0, "bank_lsb": 0  sent to the engine when the preset becomes active
    "velocity":     {"curve": "linear|soft|hard|fixed", "exponent": 1.0,
                     "gain": 1.0, "min": 1, "max": 127, "fixed": 110}
    "hihat":        {"pad_notes": [46, 42, 26, 22],   notes the hi-hat pad sends
                     "cc": 4, "out_cc": 4, "invert": false,
                     "closed_threshold": 100, "half_threshold": 60,
                     "closed_note": 42, "half_note": null, "open_note": 46,
                     "mode": "cc" | "notes" | "both",
                     "pedal_note": 44, "pedal_note_from_cc": false}
        mode "cc":    forward the pedal CC (translated to out_cc) and leave the
                      notes alone - for SFZ/DrumGizmo kits that read CC4.
        mode "notes": pick closed/half/open note from the pedal position - for
                      GM soundfonts and plugins that only know fixed notes.
        mode "both":  do both.
    "choke":        {"mode": "passthrough|noteoff|note|drop", "threshold": 64,
                     "to_note": {"49": 57}}
        Cymbal chokes arrive as polyphonic aftertouch on the cymbal's note.
        "noteoff" turns them into a note-off (DrumGizmo choke), "note" fires a
        different note (kits with a dedicated choke trigger), "passthrough"
        forwards the aftertouch, "drop" discards it.
    "drop":         ["aftertouch", "program", "pitchbend", "channel_pressure"]

The processing path (rtmidi callback -> table lookups -> send_message) adds
only a few microseconds; no Qt objects are touched on that thread.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from config import DEMO, MIDI_CLIENT_NAME, MIDI_PORT_NAME
import recovery  # noqa: E402

log = logging.getLogger("soundjam.midi")

try:  # python-rtmidi is only needed on the real device
    import rtmidi  # type: ignore
except ImportError:  # pragma: no cover - demo / non-Linux preview
    rtmidi = None

# ALSA clients that are never a drum pad or keyboard
DRUM_PORT_RE = re.compile(r"titan|simmons|drum|e-?kit|td-|alesis|roland.*td", re.IGNORECASE)   # MIDI ports that are drums
# a drum kit from a keyboard: the pitch class of any key -> a General MIDI drum note (the kit's own map then applies)
KEYBOARD_DRUM_LAYOUT = {0: 36, 1: 39, 2: 38, 3: 37, 4: 42, 5: 46, 6: 49, 7: 45, 8: 51, 9: 47, 10: 53, 11: 50}
IGNORED_INPUTS = ("Midi Through", MIDI_CLIENT_NAME, "RtMidi", "Virtual Raw MIDI", "VirMIDI", "PipeWire")

# General MIDI percussion names (for the monitor / visualiser)
GM_DRUM_NAMES = {
    35: "Kick 2", 36: "Kick", 37: "Side Stick", 38: "Snare", 39: "Clap", 40: "Snare Rim",
    41: "Floor Tom Lo", 42: "HH Closed", 43: "Floor Tom", 44: "HH Pedal", 45: "Tom Lo",
    46: "HH Open", 47: "Tom Lo-Mid", 48: "Tom Hi-Mid", 49: "Crash 1", 50: "Tom Hi",
    51: "Ride", 52: "China", 53: "Ride Bell", 54: "Tambourine", 55: "Splash",
    56: "Cowbell", 57: "Crash 2", 58: "Vibraslap", 59: "Ride 2", 60: "Bongo Hi",
    61: "Bongo Lo", 62: "Conga Mute", 63: "Conga Open", 64: "Conga Lo",
    22: "HH Edge Closed", 23: "HH Half Open", 26: "HH Edge Open", 21: "HH Splash",
    85: "HH Splash", 86: "HH Semi Open",
}
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def note_name(n: int) -> str:
    return GM_DRUM_NAMES.get(int(n), "")


def pitch_name(n: int) -> str:
    """Scientific pitch name: 60 -> C4."""
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 1}"


# --------------------------------------------------------------------------- #
# route table (immutable per preset)
# --------------------------------------------------------------------------- #

def _clamp7(v: float) -> int:
    return max(0, min(127, int(round(v))))


def build_velocity_table(cfg: dict | None) -> list[int]:
    cfg = cfg or {}
    curve = str(cfg.get("curve", "linear")).lower()
    exponent = float(cfg.get("exponent", {"soft": 0.7, "hard": 1.4}.get(curve, 1.0)))
    gain = float(cfg.get("gain", 1.0))
    vmin = int(cfg.get("min", 1))
    vmax = int(cfg.get("max", 127))
    fixed = cfg.get("fixed")
    table = [0]
    for v in range(1, 128):
        if curve == "fixed" and fixed is not None:
            out = int(fixed)
        else:
            out = 127.0 * ((v / 127.0) ** exponent) * gain
        table.append(max(vmin, min(vmax, _clamp7(out))) if out > 0 else vmin)
    return table


@dataclass
class HiHatConfig:
    pad_notes: frozenset[int]
    cc: int
    out_cc: int
    invert: bool
    closed_threshold: int
    half_threshold: int
    closed_note: int
    half_note: int | None
    open_note: int
    mode: str
    pedal_note: int
    pedal_note_from_cc: bool

    @classmethod
    def from_dict(cls, d: dict | None) -> "HiHatConfig | None":
        if not d:
            return None
        return cls(
            pad_notes=frozenset(int(n) for n in d.get("pad_notes", [46, 42, 26, 22, 23, 86])),
            cc=int(d.get("cc", 4)),
            out_cc=int(d.get("out_cc", d.get("cc", 4))),
            invert=bool(d.get("invert", False)),
            closed_threshold=int(d.get("closed_threshold", 100)),
            half_threshold=int(d.get("half_threshold", 60)),
            closed_note=int(d.get("closed_note", 42)),
            half_note=(int(d["half_note"]) if d.get("half_note") is not None else None),
            open_note=int(d.get("open_note", 46)),
            mode=str(d.get("mode", "cc")).lower(),
            pedal_note=int(d.get("pedal_note", 44)),
            pedal_note_from_cc=bool(d.get("pedal_note_from_cc", False)),
        )

    def pick_note(self, pos: int) -> int:
        if pos >= self.closed_threshold:
            return self.closed_note
        if self.half_note is not None and pos >= self.half_threshold:
            return self.half_note
        return self.open_note


@dataclass
class ChokeConfig:
    mode: str = "passthrough"
    threshold: int = 64
    to_note: dict[int, int] | None = None

    @classmethod
    def from_dict(cls, d: dict | None) -> "ChokeConfig":
        d = d or {}
        to_note = {int(k): int(v) for k, v in (d.get("to_note") or {}).items()}
        return cls(mode=str(d.get("mode", "passthrough")).lower(),
                   threshold=int(d.get("threshold", 64)), to_note=to_note)


class RouteTable:
    """Pre-computed lookup tables for one preset's midi_map."""

    def __init__(self, midi_map: dict | None):
        mm = midi_map or {}
        transpose = int(mm.get("transpose", 0) or 0)
        self.note_out = list(range(128))
        for k, v in (mm.get("notes") or {}).items():
            try:
                self.note_out[int(k)] = _clamp7(int(v))
            except (TypeError, ValueError):
                log.warning("bad note mapping %r -> %r", k, v)
        if transpose:
            self.note_out = [_clamp7(n + transpose) for n in self.note_out]
        self.velocity = build_velocity_table(mm.get("velocity"))
        fc = mm.get("force_channel")
        self.force_channel: int | None = None
        if fc is not None:
            self.force_channel = max(0, min(15, int(fc) - 1))
        self.hihat = HiHatConfig.from_dict(mm.get("hihat"))
        self.choke = ChokeConfig.from_dict(mm.get("choke"))
        self.drop = {str(x).lower() for x in (mm.get("drop") or [])}
        self.program = mm.get("program")
        self.bank = mm.get("bank")
        self.bank_lsb = mm.get("bank_lsb")
        self.is_identity = not mm


# --------------------------------------------------------------------------- #
# monitor events
# --------------------------------------------------------------------------- #

@dataclass
class MonitorEvent:
    t: float
    kind: str              # "on" | "off" | "cc" | "at" | "pb" | "pc" | "other"
    channel: int           # 1-16
    data1: int
    data2: int
    out_data1: int | None
    out_data2: int | None
    out_channel: int | None

    def describe(self) -> str:
        if self.kind == "on":
            nm = note_name(self.data1) or pitch_name(self.data1)
            s = f"NOTE {self.data1:3d} vel {self.data2:3d}"
            if self.out_data1 is not None and (self.out_data1 != self.data1 or self.out_data2 != self.data2):
                s += f" -> {self.out_data1:3d} vel {self.out_data2:3d}"
            return s + (f"  {nm}" if nm else "")
        if self.kind == "off":
            return f"off  {self.data1:3d}" + (f" -> {self.out_data1}" if self.out_data1 not in (None, self.data1) else "")
        if self.kind == "cc":
            s = f"CC {self.data1:3d} = {self.data2:3d}"
            if self.out_data1 is not None and (self.out_data1, self.out_data2) != (self.data1, self.data2):
                s += f" -> CC {self.out_data1} = {self.out_data2}"
            return s
        if self.kind == "at":
            return f"CHOKE/AT {self.data1:3d} = {self.data2:3d}"
        if self.kind == "pb":
            return f"PITCH {self.data1 + self.data2 * 128 - 8192:+d}"
        if self.kind == "pc":
            return f"PROGRAM {self.data1}"
        return f"msg {self.data1:3d} {self.data2:3d}"


# --------------------------------------------------------------------------- #
# router
# --------------------------------------------------------------------------- #

class MidiRouter(QObject):
    """
    Owns the virtual output port, follows every hardware MIDI input across USB
    re-plugs, and applies the active RouteTable in the rtmidi callback thread.
    """

    input_changed = Signal(str)          # comma separated connected device names, "" when none
    status = Signal(str)                 # human readable status for the UI

    def __init__(self, settings: dict, parent: QObject | None = None):
        super().__init__(parent)
        self._settings = settings
        self._table = RouteTable(None)
        self._kit_type: str | None = None
        self._lock = threading.Lock()
        self._midi_out = None
        self._inputs: dict[str, object] = {}        # port name -> rtmidi.MidiIn
        self._events: deque[MonitorEvent] = deque(maxlen=200)
        self._send_lock = threading.Lock()
        self._last_ports: list[str] = []
        self._probe = None                         # ONE scanning handle for the life of the process (see _ports)
        self._probe_lock = threading.Lock()
        self._note_listeners: list[Callable[[int, int, int], None]] = []
        self._event_listeners: list[Callable[[str, int, int], None]] = []
        self._output_listeners: list[Callable[[list[int], float], None]] = []   # every message sent to the engine
        self.intercept: Callable[..., bool] | None = None      # (msg, now, source port name) looks at raw input first; True = swallow
        self.program_hook: Callable[[int, int], bool] | None = None            # fn(program, channel): True = handled
        self._active_out: dict[int, int] = {}       # input note -> output note currently sounding
        self._hh_pos = 0
        self._hh_prev_pos = 0
        self._hh_prev_t = 0.0
        self._last_note_on: tuple[int, int] | None = None
        self._poll = QTimer(self)
        self._poll.setInterval(1500)
        self._poll.timeout.connect(self._poll_inputs)
        self._scan_failures = 0
        self._poll_ms = self._poll.interval() or 1500
        self._demo_timer: QTimer | None = None
        self._demo_mode = "drums"
        self.available = rtmidi is not None and not DEMO

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if DEMO or rtmidi is None:
            log.warning("MIDI running in demo mode (python-rtmidi %s)",
                        "not installed" if rtmidi is None else "disabled")
            self.status.emit("MIDI: demo mode")
            self._start_demo()
            return
        try:
            self._midi_out = rtmidi.MidiOut(rtapi=self._api(), name=MIDI_CLIENT_NAME)
            self._midi_out.open_virtual_port(MIDI_PORT_NAME)
            log.info("virtual MIDI output '%s:%s' created", MIDI_CLIENT_NAME, MIDI_PORT_NAME)
        except Exception as exc:
            log.error("could not create virtual MIDI port: %s", exc)
            self.status.emit(f"MIDI out error: {exc}")
        self._poll_inputs()
        self._poll.start()

    def stop(self) -> None:
        self._poll.stop()
        if self._demo_timer:
            self._demo_timer.stop()
        for name in list(self._inputs):
            self._close_input(name)
        if self._midi_out is not None:
            try:
                self._midi_out.close_port()
            except Exception:
                pass
            self._midi_out = None
        with self._probe_lock:
            probe, self._probe = self._probe, None
        try:
            if probe is not None and hasattr(probe, "delete"):
                probe.delete()
        except Exception:
            pass

    @staticmethod
    def _api() -> int:
        if rtmidi is None:
            return 0
        return getattr(rtmidi, "API_LINUX_ALSA", getattr(rtmidi, "API_UNSPECIFIED", 0))

    # ---- public API --------------------------------------------------------
    def set_map(self, midi_map: dict | None, kit_type: str | None = None) -> None:
        table = RouteTable(midi_map)
        with self._lock:
            self._table = table
            self._active_out.clear()
            if kit_type is not None:
                self._kit_type = kit_type
        log.info("route table updated (identity=%s, %s)", table.is_identity, self._kit_type or "?")

    def keyboard_drum_note(self, note: int, source: str) -> int:
        """A drum kit played from a keyboard (any MIDI input that is not a drum controller): the kit's main sounds on
        every octave - C kick, D snare, E closed hat, F open hat, G A B toms, black keys clap / rim / crash / ride /
        bell - instead of the General MIDI spread a keyboard player would have to hunt for. Settings: keyboard_drums
        'simple' (this) or 'gm' (notes as sent). Drum controllers (Titan, e-kits) are never touched."""
        if self._kit_type != "drums" or self._settings.get("keyboard_drums", "simple") != "simple":
            return note
        if DRUM_PORT_RE.search(source or ""):
            return note
        return KEYBOARD_DRUM_LAYOUT[note % 12]

    def send_preset_change(self, midi_map: dict | None = None) -> None:
        """Bank select + program change for presets that pick a sound inside the engine."""
        t = self._table if midi_map is None else RouteTable(midi_map)
        if t.program is None and t.bank is None:
            return
        ch = t.force_channel if t.force_channel is not None else 0
        if t.bank is not None:
            self._send([0xB0 | ch, 0, _clamp7(int(t.bank))])
            self._send([0xB0 | ch, 32, _clamp7(int(t.bank_lsb or 0))])
        if t.program is not None:
            self._send([0xC0 | ch, _clamp7(int(t.program))])
            self._events.append(MonitorEvent(time.monotonic(), "pc", ch + 1, int(t.program), 0, None, None, ch + 1))

    def all_notes_off(self) -> None:
        for ch in range(16):
            self._send([0xB0 | ch, 123, 0])
            self._send([0xB0 | ch, 64, 0])

    def recent(self, n: int = 12) -> list[MonitorEvent]:
        evs = list(self._events)
        return evs[-n:][::-1]

    def last_note_on(self) -> tuple[int, int] | None:
        return self._last_note_on

    def clear_monitor(self) -> None:
        self._events.clear()
        self._last_note_on = None

    def add_note_listener(self, fn: Callable[[int, int, int], None]) -> None:
        """fn(note_in, velocity_in, note_out) on every note-on, from the MIDI thread - keep it tiny."""
        self._note_listeners.append(fn)

    def add_output_listener(self, fn: Callable[[list[int], float], None]) -> None:
        """fn(message, monotonic_time) for everything routed to the engine (not for send_raw), MIDI thread."""
        self._output_listeners.append(fn)

    def _raw_send(self, msg: list[int]) -> None:
        """The one place that talks to rtmidi's output: its ALSA encoder is not thread-safe and the router thread,
        the looper thread and the GUI all send."""
        out = self._midi_out
        if out is None:
            return
        with self._send_lock:
            try:
                out.send_message(msg)
            except Exception as exc:
                log.error("send failed: %s", exc)

    def send_raw(self, msg: list[int]) -> None:
        """Send straight to the engine, bypassing the route table and the listeners (the looper's playback)."""
        self._raw_send(msg)

    def add_event_listener(self, fn: Callable[[str, int, int], None]) -> None:
        """fn(kind, a, b): ('on', note, vel) ('off', note, 0) ('cc', cc, val) ('pb', bend14, 0)."""
        self._event_listeners.append(fn)

    @property
    def input_name(self) -> str:
        return ", ".join(n.split(":")[0] for n in self._inputs) if self._inputs else ""

    @property
    def input_names(self) -> list[str]:
        return list(self._inputs)

    @property
    def hihat_position(self) -> int:
        return self._hh_pos

    def _ports(self) -> list[str] | None:
        """The input ports on the system, read through one long-lived handle. A handle per scan (every 1.5 s) was
        how it used to be done; on the NUC those handles were not all freed and after a few minutes the ALSA
        sequencer had no client slots left ("open /dev/snd/seq failed: Cannot allocate memory") - no MIDI at all.
        None when even that fails (the handle is dropped and made again next time)."""
        with self._probe_lock:
            try:
                if self._probe is None:
                    self._probe = rtmidi.MidiIn(rtapi=self._api(), name=MIDI_CLIENT_NAME + "_scan")
                return list(self._probe.get_ports())
            except Exception as exc:
                log.error("MIDI port scan failed: %s", exc)
                probe, self._probe = self._probe, None
                try:
                    if probe is not None and hasattr(probe, "delete"):
                        probe.delete()
                except Exception:
                    pass
                return None

    def available_inputs(self) -> list[str]:
        if rtmidi is None or DEMO:
            return ["Titan 50:Titan 50 MIDI 1 24:0 (demo)", "Keystation 49:Keystation 49 MIDI 1 28:0 (demo)"]
        ports = self._ports()
        if ports is None:
            return []
        return [p for p in ports if not any(x in p for x in IGNORED_INPUTS)]

    def set_input_selection(self, exact_name: str | None, pattern: str | None = None) -> None:
        """Called from Settings: pick one exact port, or '' for every device matching the pattern."""
        self._settings["midi_input_exact"] = exact_name or ""
        if pattern:
            self._settings["midi_input_pattern"] = pattern
        for name in list(self._inputs):
            self._close_input(name)
        self._poll_inputs()

    def send_test_note(self, note: int = 38, velocity: int = 100) -> None:
        """Fire one note through the full chain (UI 'test' button)."""
        self._route([0x99, note & 0x7F, velocity & 0x7F])
        self._route([0x89, note & 0x7F, 0])

    def set_demo_mode(self, mode: str) -> None:
        self._demo_mode = mode

    # ---- input management --------------------------------------------------
    def _matches(self, port_name: str) -> bool:
        exact = self._settings.get("midi_input_exact") or ""
        if exact:
            return port_name == exact or port_name.rsplit(" ", 1)[0] == exact.rsplit(" ", 1)[0]
        pattern = self._settings.get("midi_input_pattern") or "."
        try:
            return re.search(pattern, port_name, re.IGNORECASE) is not None
        except re.error:
            return pattern.lower() in port_name.lower()

    def _poll_inputs(self) -> None:
        if rtmidi is None or DEMO:
            return
        if self._midi_out is None:                 # the output could not be made at start: try again now and then
            try:
                out = rtmidi.MidiOut(rtapi=self._api(), name=MIDI_CLIENT_NAME)
                out.open_virtual_port(MIDI_PORT_NAME)
                self._midi_out = out
                log.info("virtual MIDI output '%s:%s' created (late)", MIDI_CLIENT_NAME, MIDI_PORT_NAME)
            except Exception as exc:
                log.debug("MIDI output still not possible: %s", exc)
        ports = self._ports()
        if ports is None:
            # a scan that keeps failing (ALSA out of client slots, a driver gone) is tried every 10 s instead of
            # every 1.5 s, and said once in the recovery log; the normal pace is back when it works again
            self._scan_failures += 1
            if self._scan_failures == 3:
                recovery.note("midi", "the MIDI port scan keeps failing: one try per 10 s until it works again")
                self._poll.setInterval(10000)
            return
        if self._scan_failures:
            if self._scan_failures >= 3:
                recovery.note("midi", f"the MIDI port scan works again after {self._scan_failures} failures")
                self._poll.setInterval(self._poll_ms)
            self._scan_failures = 0
        candidates = [p for p in ports if not any(x in p for x in IGNORED_INPUTS)]
        changed = False
        # devices that vanished (USB unplug): rtmidi does not tell us, so compare names. A device that dropped and
        # came back between two polls keeps its name but lost its subscription: any churn in the list re-opens all.
        churn = ports != self._last_ports
        self._last_ports = list(ports)
        for name in list(self._inputs):
            if name not in ports or churn:
                if name not in ports:
                    log.warning("MIDI input '%s' disappeared", name)
                self._close_input(name, emit=False)
                changed = True
        for idx, name in enumerate(ports):
            if name in candidates and name not in self._inputs and self._matches(name):
                if self._open_input(idx, name):
                    changed = True
        if changed or not self._inputs:
            self.input_changed.emit(self.input_name)
            if self._inputs:
                self.status.emit("MIDI: " + self.input_name)
            elif candidates:
                self.status.emit(f"MIDI: {len(candidates)} device(s) seen, none selected")
            else:
                self.status.emit("MIDI: waiting for a device...")

    def _open_input(self, idx: int, name: str) -> bool:
        try:
            midi_in = rtmidi.MidiIn(rtapi=self._api(), name=MIDI_CLIENT_NAME)
            midi_in.ignore_types(sysex=True, timing=True, active_sense=True)
            midi_in.open_port(idx, name=f"in_{len(self._inputs)}")
            midi_in.set_callback(self._on_midi, name)
            self._inputs[name] = midi_in
            log.info("MIDI input connected: %s", name)
            return True
        except Exception as exc:
            log.error("could not open MIDI input %r: %s", name, exc)
            return False

    def _close_input(self, name: str, emit: bool = True) -> None:
        midi_in = self._inputs.pop(name, None)
        if midi_in is not None:
            try:
                midi_in.cancel_callback()
            except Exception:
                pass
            try:
                midi_in.close_port()
            except Exception:
                pass
            try:
                if hasattr(midi_in, "delete"):
                    midi_in.delete()               # free the ALSA client now, not when the garbage collector feels like it
            except Exception:
                pass
        if emit:
            self.input_changed.emit(self.input_name)

    # ---- real-time path ----------------------------------------------------
    def _on_midi(self, event, data=None) -> None:
        msg, _delta = event
        try:
            self._route(list(msg), str(data or ""))
        except Exception as exc:  # never let an exception kill the MIDI thread
            log.error("route error for %s: %s", msg, exc)

    def _send(self, msg: list[int]) -> None:
        self._raw_send(msg)
        if self._output_listeners:
            now = time.monotonic()
            for fn in self._output_listeners:
                try:
                    fn(msg, now)
                except Exception:
                    pass

    def _notify(self, kind: str, a: int, b: int) -> None:
        for fn in self._event_listeners:
            try:
                fn(kind, a, b)
            except Exception:
                pass

    def _route(self, msg: list[int], source: str = "") -> None:
        if not msg:
            return
        hook = self.intercept
        if hook is not None:
            try:
                try:
                    swallowed = hook(msg, time.monotonic(), source)
                except TypeError:                      # a hook with the old (msg, now) signature
                    swallowed = hook(msg, time.monotonic())
                if swallowed:
                    return
            except Exception:
                pass
        t = self._table
        status = msg[0]
        if status >= 0xF0:               # system messages: pass straight through
            self._send(msg)
            return
        st = status & 0xF0
        ch = status & 0x0F
        out_ch = t.force_channel if t.force_channel is not None else ch
        now = time.monotonic()

        if st in (0x90, 0x80) and len(msg) >= 3:
            note, vel = msg[1], msg[2]
            is_on = st == 0x90 and vel > 0
            if is_on:
                base = self.keyboard_drum_note(note, source)
                if t.hihat and note in t.hihat.pad_notes and t.hihat.mode in ("notes", "both"):
                    base = t.hihat.pick_note(self._hh_pos)
                out_note = t.note_out[base]
                out_vel = t.velocity[vel]
                self._active_out[note] = out_note
                self._send([0x90 | out_ch, out_note, out_vel])
                self._last_note_on = (note, vel)
                self._events.append(MonitorEvent(now, "on", ch + 1, note, vel, out_note, out_vel, out_ch + 1))
                for fn in self._note_listeners:
                    fn(note, vel, out_note)
                if self._event_listeners:
                    self._notify("on", note, vel)
            else:
                out_note = self._active_out.pop(note, t.note_out[note])
                self._send([0x80 | out_ch, out_note, msg[2] if st == 0x80 else 64])
                self._events.append(MonitorEvent(now, "off", ch + 1, note, msg[2], out_note, None, out_ch + 1))
                if self._event_listeners:
                    self._notify("off", note, 0)
            return

        if st == 0xB0 and len(msg) >= 3:
            cc, val = msg[1], msg[2]
            hh = t.hihat
            if hh is not None and cc == hh.cc:
                pos = 127 - val if hh.invert else val
                self._hh_prev_pos, self._hh_pos = self._hh_pos, pos
                sent: tuple[int, int] | None = None
                if hh.pedal_note_from_cc and self._hh_prev_pos < hh.closed_threshold <= pos:
                    dt = max(1e-3, now - self._hh_prev_t)
                    speed_vel = _clamp7(127 * min(1.0, 0.04 / dt))
                    pn = t.note_out[hh.pedal_note]
                    self._send([0x90 | out_ch, pn, max(20, speed_vel)])
                    self._send([0x80 | out_ch, pn, 64])
                    self._events.append(MonitorEvent(now, "on", ch + 1, hh.pedal_note, speed_vel, pn, speed_vel, out_ch + 1))
                    for fn in self._note_listeners:
                        fn(hh.pedal_note, speed_vel, pn)
                self._hh_prev_t = now
                if hh.mode in ("cc", "both"):
                    self._send([0xB0 | out_ch, hh.out_cc, pos])
                    sent = (hh.out_cc, pos)
                self._events.append(MonitorEvent(now, "cc", ch + 1, cc, val,
                                                 sent[0] if sent else None, sent[1] if sent else None, out_ch + 1))
                return
            self._send([0xB0 | out_ch, cc, val])
            self._events.append(MonitorEvent(now, "cc", ch + 1, cc, val, cc, val, out_ch + 1))
            if self._event_listeners:
                self._notify("cc", cc, val)
            return

        if st == 0xA0 and len(msg) >= 3:          # polyphonic aftertouch = choke
            note, pressure = msg[1], msg[2]
            self._events.append(MonitorEvent(now, "at", ch + 1, note, pressure, None, None, out_ch + 1))
            if "aftertouch" in t.drop:
                return
            mode = t.choke.mode
            out_note = self._active_out.get(note, t.note_out[note])
            if mode == "passthrough":
                self._send([0xA0 | out_ch, out_note, pressure])
            elif mode == "noteoff":
                if pressure >= t.choke.threshold:
                    self._send([0x80 | out_ch, out_note, 64])
                    self._active_out.pop(note, None)
            elif mode == "note":
                if pressure >= t.choke.threshold:
                    target = (t.choke.to_note or {}).get(note)
                    if target is not None:
                        self._send([0x90 | out_ch, target, 100])
                        self._send([0x80 | out_ch, target, 64])
            return

        if st == 0xD0:
            if "channel_pressure" in t.drop:
                return
            self._send([0xD0 | out_ch] + msg[1:2])
            return
        if st == 0xC0:
            if "program" in t.drop:
                return
            if self.program_hook is not None and len(msg) > 1:
                try:
                    if self.program_hook(msg[1], ch):
                        self._events.append(MonitorEvent(now, "pc", ch + 1, msg[1], 0, None, None, out_ch + 1))
                        return
                except Exception:
                    pass
            self._send([0xC0 | out_ch] + msg[1:2])
            self._events.append(MonitorEvent(now, "pc", ch + 1, msg[1] if len(msg) > 1 else 0, 0, None, None, out_ch + 1))
            return
        if st == 0xE0:
            if "pitchbend" in t.drop:
                return
            self._send([0xE0 | out_ch] + msg[1:3])
            if len(msg) >= 3:
                self._events.append(MonitorEvent(now, "pb", ch + 1, msg[1], msg[2], None, None, out_ch + 1))
                if self._event_listeners:
                    self._notify("pb", msg[1] + msg[2] * 128, 0)
            return
        self._send(msg)

    # ---- demo --------------------------------------------------------------
    def _start_demo(self) -> None:
        import random
        drums = [36, 42, 38, 42, 36, 36, 42, 38, 46, 49, 51, 45, 43]
        chords = [(60, 64, 67), (57, 60, 64), (53, 57, 60), (55, 59, 62)]
        state = {"i": 0, "pos": 0, "held": ()}

        def tick():
            if self._demo_mode == "keys":
                for n in state["held"]:
                    self._route([0x80, n, 0])
                chord = chords[state["i"] % len(chords)]
                state["held"] = chord
                for n in chord:
                    self._route([0x90, n, random.randint(50, 110)])
                self._route([0xB0, 64, 127 if state["i"] % 2 else 0])
            else:
                note = drums[state["i"] % len(drums)]
                vel = random.randint(60, 127)
                if note in (42, 46):
                    state["pos"] = 110 if note == 42 else 20
                    self._route([0xB9, 4, state["pos"]])
                self._route([0x99, note, vel])
                self._route([0x89, note, 0])
            state["i"] += 1

        self._demo_timer = QTimer(self)
        self._demo_timer.setInterval(380)
        self._demo_timer.timeout.connect(tick)
        self._demo_timer.start()
        self._inputs = {"Titan 50 (demo):0": None}
        self.input_changed.emit(self.input_name)
