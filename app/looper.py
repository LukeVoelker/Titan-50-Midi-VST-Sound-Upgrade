"""
MIDI looper / transport with a metronome and a timing score.

Record a fixed number of bars from the pads or keys, hear it loop, play over it, see how on-the-beat the
playing was. Two kinds of loop:

* MIDI only (no audio engine): what the router sends to the engine is captured with a timestamp and replayed
  through router.send_raw(), so the loop plays whatever preset is loaded.
* Audio layers (tracks_session.TracksSession installed as `audio`): every take is recorded as audio by the
  tracks engine and played back by it, so drums, keys, guitar and line inputs can be layered one after another
  (up to 10 layers) and re-recorded one at a time. The looper then only keeps the transport, the click, the
  timing score and the MIDI capture; playback of the layers is the engine's job. In "free" (song) mode the
  recording runs until stopped and playback has an end instead of a wrap.

Starting:  Arm (the first hi-hat hit - or any hit, or the control pad - starts bar 1 on that hit), Count-in
           (one bar of clicks, then record), or the control pad (a pad you pick; its hits are swallowed and
           start / stop the looper). The hi-hat trigger is swallowed when the instrument is not the drums,
           so the pedal works as a foot switch for keys and guitar.

Timing score: every hit is compared with the nearest grid line (eighths by default); 100 = within 10 ms,
0 = 70 ms or more off; the average early / late bias is shown too.

All timing goes through an injectable clock so the behaviour is unit-testable without threads; with audio
layers the clock is the engine's (tracks_client.AudioClock), so clicks and layers never drift apart.
"""
from __future__ import annotations

import logging
import statistics
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum

import config

log = logging.getLogger("soundjam.looper")

TIME_SIGNATURES = ((2, 4), (3, 4), (4, 4), (5, 4), (6, 8), (7, 8))
MAX_MEASURES = 64
START_TRIGGERS = (("hihat", "Hi-hat"), ("any", "Any hit"), ("pad", "Control pad"))
DEFAULT_HIHAT_NOTES = frozenset({42, 44, 46, 22, 26, 23, 86})
DRUM_PORT_RE = re.compile(r"titan|simmons|drum|e-?kit|td-|alesis|roland.*td", re.IGNORECASE)   # MIDI ports that are drums
PLAY_DELAY = 0.3              # audio playback starts this much after the tap (the pipes need a moment)
CLICK_WAIT_MAX = 4.0          # a count-in waits at most this long for the click synth to come up
BPM_MIN, BPM_MAX = 40.0, 240.0
NOTE_OFF, NOTE_ON = 0x80, 0x90


def pulses_per_bar(beats: int, unit: int) -> int:
    """Felt beats in a bar: 6/8 is two groups of three (9/8 three, 12/8 four), everything else counts its beats."""
    if unit == 8 and beats >= 6 and beats % 3 == 0:
        return beats // 3
    return beats


def measure_choices(beats: int, unit: int) -> tuple[int, ...]:
    """Bar counts offered for a time signature: 1 bar, then whole phrases that keep doubling, up to 64.
    4/4 -> 1 2 4 8 16 32 64,  3/4 -> 1 3 6 12 24 48,  5/4 -> 1 5 10 20 40,  7/8 -> 1 7 14 28 56,
    2/4 and 6/8 (felt in two) -> 1 2 4 8 16 32 64."""
    p = pulses_per_bar(beats, unit)
    out = {1}
    if p % 2 == 0:
        out.add(p // 2)
    n = p
    while n <= MAX_MEASURES:
        out.add(n)
        n *= 2
    return tuple(sorted(out))


def nearest_measures(n: int, beats: int, unit: int) -> int:
    """The offered bar count closest to n (the smaller one on a tie)."""
    return min(measure_choices(beats, unit), key=lambda c: (abs(c - n), c))


MEASURE_CHOICES = measure_choices(4, 4)      # the 4/4 list; use measure_choices() for other signatures


class LoopState(str, Enum):
    IDLE = "idle"            # nothing recorded, not listening
    ARMED = "armed"          # the first hit starts recording
    COUNT_IN = "count_in"    # one bar of clicks, then recording
    RECORDING = "recording"
    PLAYING = "playing"
    STOPPED = "stopped"      # a loop exists, not playing

    @property
    def running(self) -> bool:
        return self in (LoopState.COUNT_IN, LoopState.RECORDING, LoopState.PLAYING)


@dataclass
class LoopSettings:
    bpm: float = 100.0
    beats_per_bar: int = 4
    beat_unit: int = 4
    measures: int = 2
    metronome: bool = True        # click while recording
    play_click: bool = True       # click while the loop plays
    click_volume: float = 1.0
    click_tone: str = "woodblock" # see click.TONES
    count_in: bool = True         # the Record button counts a bar in first
    count_in_bars: int = 1        # 1 or 2 bars of count-in
    overdub: bool = True          # MIDI-only loops: hits during playback are added to the loop
    control_note: int | None = None
    grid: int = 2                 # grid lines per beat for the timing score (2 = eighths, 4 = sixteenths)
    start_trigger: str = "hihat"  # what starts an armed take: hihat | any | pad

    @classmethod
    def from_dict(cls, d: dict | None) -> "LoopSettings":
        base = cls()
        for k, v in (d or {}).items():
            if hasattr(base, k) and v is not None:
                try:
                    setattr(base, k, type(getattr(base, k))(v) if getattr(base, k) is not None else v)
                except (TypeError, ValueError):
                    pass
        base.bpm = float(max(BPM_MIN, min(BPM_MAX, round(float(base.bpm)))))
        if (base.beats_per_bar, base.beat_unit) not in TIME_SIGNATURES:
            base.beats_per_bar, base.beat_unit = 4, 4
        base.measures = nearest_measures(int(base.measures), base.beats_per_bar, base.beat_unit)
        if base.start_trigger not in dict(START_TRIGGERS):
            base.start_trigger = "hihat"
        base.count_in_bars = 2 if int(base.count_in_bars) >= 2 else 1
        base.click_volume = max(0.0, min(1.0, float(base.click_volume)))
        return base


@dataclass
class TimingScore:
    offsets_ms: list[float] = field(default_factory=list)

    def add(self, off_ms: float) -> None:
        self.offsets_ms.append(off_ms)
        if len(self.offsets_ms) > 2000:
            del self.offsets_ms[:1000]

    @property
    def hits(self) -> int:
        return len(self.offsets_ms)

    @property
    def score(self) -> int:
        """100 = every hit within 10 ms of the grid, 0 = all 70 ms or more off."""
        if not self.offsets_ms:
            return 0
        vals = [max(0.0, min(1.0, 1.0 - (abs(o) - 10.0) / 60.0)) for o in self.offsets_ms]
        return int(round(100 * sum(vals) / len(vals)))

    @property
    def bias_ms(self) -> float:
        return statistics.fmean(self.offsets_ms) if self.offsets_ms else 0.0

    @property
    def spread_ms(self) -> float:
        return statistics.fmean(abs(o) for o in self.offsets_ms) if self.offsets_ms else 0.0

    def tight_share(self, within_ms: float = 20.0) -> float:
        return (sum(1 for o in self.offsets_ms if abs(o) <= within_ms) / len(self.offsets_ms)) if self.offsets_ms else 0.0

    def describe(self) -> str:
        if not self.offsets_ms:
            return "no hits yet"
        bias = self.bias_ms
        side = "late" if bias > 2 else ("early" if bias < -2 else "on it")
        return f"{self.score}% · {self.hits} hits · avg {self.spread_ms:.0f} ms · {abs(bias):.0f} ms {side}"


class Looper:
    """State machine + scheduler. tick(now) does the work; a thread calls it while the loop runs.

    `audio` (optional) is an object with: active (bool), has_layers(), start_take(t0, first) -> bool,
    finish_take(), discard_take(), play(at, frm_seconds), stop(), clear(). All times are clock seconds."""

    def __init__(self, router, click, settings: dict | None = None, *, clock=time.monotonic, on_change=None):
        self.router = router
        self.click = click
        self.clock = clock
        self.mono_to_clock = lambda m: m      # router timestamps (time.monotonic) -> clock seconds
        self.app_settings = settings if settings is not None else {}
        self.cfg = LoopSettings.from_dict(self.app_settings.get("looper"))
        self.state = LoopState.IDLE
        self.events: list[tuple[float, list[int]]] = []     # (seconds into the loop, message)
        self.score = TimingScore()
        self.take_score: TimingScore | None = None            # the score of the recording pass
        self.cycle = 0
        self.message = ""
        self.on_change = on_change
        self.audio = None
        self.instrument = "drums"      # what the router's MIDI plays right now (hi-hat trigger swallowing)
        self.free = False              # song mode: record until stopped, play to an end instead of wrapping
        self.song_end = 0.0            # free mode: seconds where playback stops (0 = the audio says when)
        self.play_from = 0.0           # free mode: seconds where playback / an overdub starts
        self.hihat_notes: frozenset[int] = DEFAULT_HIHAT_NOTES
        self._t0 = 0.0                 # clock time of bar 1 (count-in bar, loop cycle, or song position 0)
        self._play_idx = 0
        self._next_beat = 0            # index of the next click inside the current phase
        self._taps: list[float] = []
        self._sounding: set[tuple[int, int]] = set()        # (channel, note) started by MIDI playback
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._capture_pad = False
        self._last_change = 0.0
        self._click_wait = False       # count-in requested, click synth still coming up: bar 1 has not started
        self._click_wait_until = 0.0
        if router is not None:
            router.add_output_listener(self._on_output)
            router.add_note_listener(self._on_note)
            router.intercept = self._intercept

    # ---- tempo & grid ------------------------------------------------------
    @property
    def beat_len(self) -> float:
        return 60.0 / self.cfg.bpm

    @property
    def bar_len(self) -> float:
        return self.beat_len * self.cfg.beats_per_bar

    @property
    def loop_len(self) -> float:
        return self.bar_len * self.cfg.measures

    @property
    def total_beats(self) -> int:
        return self.cfg.beats_per_bar * self.cfg.measures

    @property
    def audio_active(self) -> bool:
        return self.audio is not None and bool(getattr(self.audio, "active", False))

    @property
    def has_layers(self) -> bool:
        return self.audio is not None and bool(self.audio.has_layers())

    @property
    def has_loop(self) -> bool:
        """Something to play (and the reason tempo / signature / length lock). With audio layers the layers
        decide: the MIDI events of a take whose layer was removed must not keep the piece locked."""
        if self.audio_active:
            return self.has_layers
        return bool(self.events) or self.has_layers

    @property
    def count_in_len(self) -> float:
        return self.bar_len * (2 if int(self.cfg.count_in_bars) >= 2 else 1)

    def accent(self, beat_in_bar: int) -> str:
        """Click flavour for beat n (0-based) of a bar."""
        if beat_in_bar == 0:
            return "accent"
        if self.cfg.beat_unit == 8 and self.cfg.beats_per_bar in (6, 7, 9, 12):
            return "beat" if beat_in_bar % 3 == 0 else "sub"
        return "beat"

    def position(self, now: float | None = None) -> tuple[int, int, float]:
        """(bar 1-based, beat 1-based, fraction of the beat) of the current phase; (0, 0, 0) when idle."""
        if not self.state.running:
            return 0, 0, 0.0
        now = self.clock() if now is None else now
        t = max(0.0, now - self._t0)
        if self.state == LoopState.COUNT_IN:
            beat = int(t / self.beat_len)
            return 0, min(self.cfg.beats_per_bar, beat + 1), (t / self.beat_len) % 1.0
        if not self.free:
            t %= self.loop_len
        beat_idx = int(t / self.beat_len)
        return beat_idx // self.cfg.beats_per_bar + 1, beat_idx % self.cfg.beats_per_bar + 1, (t / self.beat_len) % 1.0

    def elapsed(self, now: float | None = None) -> float:
        """Seconds into the piece (free mode) or into the cycle."""
        if not self.state.running or self.state == LoopState.COUNT_IN:
            return 0.0
        now = self.clock() if now is None else now
        t = max(0.0, now - self._t0)
        return t if self.free else t % self.loop_len

    # ---- settings ----------------------------------------------------------
    def set_bpm(self, bpm: float) -> None:
        """Whole BPM only: a tapped 99.6 becomes 100, and the number never changes width on screen."""
        self.cfg.bpm = float(max(BPM_MIN, min(BPM_MAX, round(float(bpm)))))
        self._save()

    def set_time_signature(self, beats: int, unit: int) -> bool:
        if (beats, unit) not in TIME_SIGNATURES or self.has_loop:
            return False
        self.cfg.beats_per_bar, self.cfg.beat_unit = beats, unit
        self.cfg.measures = nearest_measures(self.cfg.measures, beats, unit)
        self._save()
        return True

    @property
    def measure_choices(self) -> tuple[int, ...]:
        return measure_choices(self.cfg.beats_per_bar, self.cfg.beat_unit)

    def set_measures(self, n: int) -> bool:
        if n not in self.measure_choices or self.has_loop:
            return False
        self.cfg.measures = n
        self._save()
        return True

    def set_option(self, key: str, value) -> None:
        if hasattr(self.cfg, key):
            setattr(self.cfg, key, value)
            self._save()

    def set_hihat_notes(self, notes) -> None:
        self.hihat_notes = frozenset(int(n) for n in notes) or DEFAULT_HIHAT_NOTES

    def tap(self, now: float | None = None) -> float | None:
        """Tap tempo: the average of the last taps (within 3 s) becomes the BPM."""
        now = self.clock() if now is None else now
        self._taps = [t for t in self._taps if now - t < 3.0] + [now]
        if len(self._taps) < 2:
            return None
        taps = self._taps[-5:]
        gaps = [b - a for a, b in zip(taps, taps[1:]) if b - a > 0.05]
        if not gaps:
            return None
        bpm = 60.0 / statistics.fmean(gaps)
        if BPM_MIN <= bpm <= BPM_MAX and not self.has_loop:
            self.set_bpm(bpm)
        return bpm

    def _save(self) -> None:
        self.app_settings["looper"] = asdict(self.cfg)
        try:
            config.save_settings(self.app_settings)
        except Exception:  # noqa: BLE001
            pass

    # ---- transport ---------------------------------------------------------
    def arm(self) -> None:
        """The next hit (hi-hat, any pad, or the control pad: `start_trigger`) starts bar 1, on that hit."""
        with self._lock:
            if self.state.running:
                return
            if not self.audio_active:
                self.clear()
            self.state = LoopState.ARMED
            trig = dict(START_TRIGGERS).get(self.cfg.start_trigger, "a pad")
            self.message = {"hihat": "Hi-hat starts bar 1", "any": "Hit a pad to start bar 1",
                            "pad": "Control pad starts bar 1"}.get(self.cfg.start_trigger, f"{trig} starts bar 1")
        self._changed()

    def record(self) -> None:
        """Record from the screen: a count-in bar first (unless turned off), then the take."""
        with self._lock:
            if self.state.running:
                return
            if not self.audio_active:
                self.clear()
            now = self.clock()
            if self.cfg.count_in:
                self.state = LoopState.COUNT_IN
                self._t0 = now
                self._next_beat = 0
                self.score = TimingScore()
                # The click synth starts on first use and takes a moment on the NUC: a count-in that began before
                # it could sound had its first click late and its second on time - a lurch on beat one. The
                # count-in (and the take announced with it) now begins when the synth is up, CLICK_WAIT_MAX at most.
                self._click_wait = bool(self.cfg.metronome) and self._click_prepare()
                self._click_wait_until = now + CLICK_WAIT_MAX
                if self._click_wait:
                    self.message = "Starting the click…"
                else:
                    self.message = "Count-in"
                    self._announce_take(now + self.count_in_len)
            else:
                self._start_recording(now + (PLAY_DELAY if self.audio_active and self.has_layers else 0.0), announce=True)
        self._changed()
        self._ensure_thread()

    def _click_prepare(self) -> bool:
        """Start the click synth if needed; True while it is still coming up."""
        prep = getattr(self.click, "prepare", None)
        if not callable(prep):
            return False
        try:
            return bool(prep())
        except Exception:  # noqa: BLE001
            return False

    def _click_pending(self) -> bool:
        return bool(getattr(self.click, "pending", False))

    def _announce_take(self, t0: float) -> None:
        """Tell the audio side when the take will start (count-in end) so it can line up the recording."""
        if self.audio_active:
            if not self.audio.start_take(t0, first=not self.has_layers):
                self.message = "Recording failed to start"

    def _start_recording(self, t0: float, announce: bool = False, first_beat_hit: bool = False) -> None:
        """Enter RECORDING with bar 1 at t0 (clock seconds). Caller holds the lock."""
        self.state = LoopState.RECORDING
        self.message = "Recording"
        self._t0 = t0 - (self.play_from if self.free else 0.0)
        self._next_beat = (int(round(self.play_from / self.beat_len)) if self.free else 0) + (1 if first_beat_hit else 0)
        self.score = TimingScore()
        if announce:
            self._announce_take(t0)
        self._changed()
        self._ensure_thread()

    def play(self) -> None:
        with self._lock:
            if not self.has_loop or self.state.running:
                return
            self.state = LoopState.PLAYING
            self.message = "Playing"
            now = self.clock()
            start = now + (PLAY_DELAY if self.audio_active else 0.0)
            self._t0 = start - (self.play_from if self.free else 0.0)
            self._play_idx = 0
            self._next_beat = int(round(self.play_from / self.beat_len)) if self.free else 0
            if self.audio_active:
                self.audio.play(start, self.play_from if self.free else 0.0)
        self._changed()
        self._ensure_thread()

    def stop(self) -> None:
        with self._lock:
            was = self.state
            if was == LoopState.RECORDING:
                if self.events:
                    self._finish_take()
                if self.audio_active:
                    if self.free:
                        self.audio.finish_take()
                    else:
                        self.audio.discard_take()        # a loop layer stopped early is thrown away
            elif (was == LoopState.PLAYING or was == LoopState.COUNT_IN) and self.audio_active:
                if was == LoopState.COUNT_IN:
                    self.audio.discard_take()
                self.audio.stop()
            self._click_wait = False
            self.state = LoopState.STOPPED if self.has_loop else LoopState.IDLE
            self.message = "Stopped" if self.has_loop else ""
            self._silence()
        if was.running or was == LoopState.ARMED:
            self._changed()

    def toggle(self) -> None:
        """What the control pad does: start (count-in or play), or stop."""
        if self.state.running:
            self.stop()
        elif self.state == LoopState.ARMED:
            self.stop()
        elif self.has_loop:
            self.play()
        else:
            self.record()

    def clear(self) -> None:
        """Forget the MIDI loop (and, with audio, every layer: the session starts a fresh piece)."""
        with self._lock:
            self._silence()
            self.events = []
            self.take_score = None
            self.score = TimingScore()
            self.cycle = 0
            self._play_idx = 0
            if self.audio is not None and self.has_layers:
                self.audio.clear()
            if not self.state.running:
                self.state = LoopState.IDLE
                self.message = ""
        self._changed()

    def layers_changed(self) -> None:
        """The audio side added / removed layers: keep the idle state in step."""
        with self._lock:
            if not self.state.running:
                self.state = LoopState.STOPPED if self.has_loop else LoopState.IDLE
                if not self.has_loop:
                    self.message = ""
        self._changed(force=True)

    def capture_control_pad(self) -> None:
        """The next pad hit becomes the control pad (swallowed from then on)."""
        self._capture_pad = True
        self.message = "Hit the pad that should start / stop the looper"
        self._changed()

    def clear_control_pad(self) -> None:
        self._capture_pad = False
        self.cfg.control_note = None
        self._save()
        self._changed()

    # ---- MIDI hooks (router thread) ----------------------------------------
    def _intercept(self, msg: list[int], now: float, source: str = "") -> bool:
        if len(msg) < 3:
            return False
        st = msg[0] & 0xF0
        note, vel = msg[1], msg[2]
        is_on = st == NOTE_ON and vel > 0
        # The control pad and the hi-hat foot switch are drum pads: only notes from the drums (channel 10, or
        # a port that is a drum module) count. A keyboard's D5 is note 74 too and must keep playing.
        from_drums = (msg[0] & 0x0F) == 9 or bool(DRUM_PORT_RE.search(source or ""))
        if self._capture_pad and is_on and from_drums:
            self._capture_pad = False
            self.cfg.control_note = note
            self.message = f"Control pad: note {note}"
            self._save()
            self._changed()
            return True
        if from_drums and self.cfg.control_note is not None and note == self.cfg.control_note and st in (NOTE_ON, NOTE_OFF):
            if is_on:
                self.toggle()
            return True
        hihat_trigger = from_drums and self.cfg.start_trigger == "hihat" and note in self.hihat_notes
        if is_on and self.state == LoopState.ARMED:
            trig = self.cfg.start_trigger
            if trig == "pad" or (trig == "hihat" and not hihat_trigger):
                return False
            with self._lock:
                self._start_recording(self.mono_to_clock(now), announce=True, first_beat_hit=True)
        # off the drums, the hi-hat is the looper's foot switch and must not play the piano
        return hihat_trigger and self.instrument != "drums" and st in (NOTE_ON, NOTE_OFF)

    def _on_output(self, msg: list[int], now: float) -> None:
        """Everything the engine receives, stamped: recorded while recording (and, MIDI-only, overdubbing)."""
        if not msg or (msg[0] & 0xF0) in (0xC0, 0xF0):
            return
        now = self.mono_to_clock(now)
        with self._lock:
            overdub = self.state == LoopState.PLAYING and self.cfg.overdub and not self.audio_active
            if self.state == LoopState.RECORDING or overdub:
                t = now - self._t0
                if not self.free:
                    t %= self.loop_len
                self.events.append((t, list(msg)))
                if overdub:
                    self.events.sort(key=lambda e: e[0])

    def _on_note(self, note: int, vel: int, _out: int) -> None:
        """Timing score for every hit against the grid while recording or playing."""
        if self.state not in (LoopState.RECORDING, LoopState.PLAYING):
            return
        if self.cfg.control_note is not None and note == self.cfg.control_note:
            return
        now = self.clock()
        t = now - self._t0
        if not self.free:
            t %= self.loop_len
        grid = self.beat_len / max(1, self.cfg.grid)
        off = t - round(t / grid) * grid
        self.score.add(off * 1000.0)

    # ---- the scheduler -----------------------------------------------------
    def tick(self, now: float | None = None) -> float:
        """Advance: fire due clicks and events, roll phases. Returns the time of the next thing to do."""
        now = self.clock() if now is None else now
        with self._lock:
            st = self.state
            if not st.running:
                return now + 1.0
            if st == LoopState.COUNT_IN:
                if self._click_wait:
                    if self._click_pending() and now < self._click_wait_until:
                        self._t0 = now                      # bar 1 has not started: the count-in slides with now
                        return now + 0.05
                    self._click_wait = False
                    self._t0 = now
                    self._next_beat = 0
                    self.message = "Count-in"
                    self._announce_take(now + self.count_in_len)
                    self._changed(force=True)
                self._fire_clicks(now, self.cfg.beats_per_bar * (2 if int(self.cfg.count_in_bars) >= 2 else 1), self.cfg.metronome)
                if now >= self._t0 + self.count_in_len:
                    self._start_recording(self._t0 + self.count_in_len)
                return self._next_due(now)
            if st == LoopState.RECORDING:
                if self.free:
                    self._fire_clicks(now, 1 << 30, self.cfg.metronome)
                    return self._next_due(now)
                self._fire_clicks(now, self.total_beats, self.cfg.metronome)
                if now >= self._t0 + self.loop_len:
                    self._finish_take()
                    self._t0 += self.loop_len
                    self._next_beat = 0
                    self._play_idx = 0
                    if self.audio_active:
                        self.state = LoopState.PLAYING        # the engine plays the layer, we keep the grid
                        self.message = "Playing"
                    else:
                        self.state = LoopState.PLAYING if self.events else LoopState.IDLE
                        self.message = "Playing" if self.events else "Nothing played: loop cleared"
                    self._changed()
                return self._next_due(now)
            # PLAYING
            if self.free:
                self._fire_clicks(now, 1 << 30, self.cfg.play_click)
                if self.song_end and now >= self._t0 + self.song_end:
                    self.state = LoopState.STOPPED
                    self.message = "End of the song"
                    if self.audio_active:
                        self.audio.stop()
                    self._changed(force=True)
                return self._next_due(now)
            self._fire_clicks(now, self.total_beats, self.cfg.play_click)
            t = now - self._t0
            if not self.audio_active:
                while self._play_idx < len(self.events) and self.events[self._play_idx][0] <= t:
                    self._send(self.events[self._play_idx][1])
                    self._play_idx += 1
            if t >= self.loop_len:
                self._t0 += self.loop_len
                self._play_idx = 0
                self._next_beat = 0
                self.cycle += 1
                self._changed()
            return self._next_due(now)

    def _fire_clicks(self, now: float, n_beats: int, audible: bool) -> None:
        while self._next_beat < n_beats and now >= self._t0 + self._next_beat * self.beat_len:
            if audible and self.click is not None:
                try:
                    self.click.beat(self.accent(self._next_beat % self.cfg.beats_per_bar), self.cfg.click_volume, self.cfg.click_tone)
                except TypeError:                       # a click without tones (tests, older builds)
                    self.click.beat(self.accent(self._next_beat % self.cfg.beats_per_bar), self.cfg.click_volume)
            self._next_beat += 1
            self._changed(force=True)
            if n_beats >= (1 << 30) and self._next_beat * self.beat_len < now - self._t0 - 2 * self.beat_len:
                self._next_beat = int((now - self._t0) / self.beat_len)     # never loop through a long silence

    def _next_due(self, now: float) -> float:
        cands = []
        n_beats = (self.cfg.beats_per_bar * (2 if int(self.cfg.count_in_bars) >= 2 else 1)
                   if self.state == LoopState.COUNT_IN else self.total_beats)
        if self.free and self.state != LoopState.COUNT_IN:
            n_beats = 1 << 30
        if self._next_beat < n_beats:
            cands.append(self._t0 + self._next_beat * self.beat_len)
        if self.state == LoopState.PLAYING and not self.audio_active and self._play_idx < len(self.events):
            cands.append(self._t0 + self.events[self._play_idx][0])
        if self.free and self.state != LoopState.COUNT_IN:
            if self.song_end and self.state == LoopState.PLAYING:
                cands.append(self._t0 + self.song_end)
        else:
            phase_len = self.count_in_len if self.state == LoopState.COUNT_IN else self.loop_len
            cands.append(self._t0 + phase_len)
        return max(now, min(cands)) if cands else now + 0.05

    def _finish_take(self) -> None:
        self.take_score = TimingScore(list(self.score.offsets_ms))
        self.events.sort(key=lambda e: e[0])

    def _send(self, msg: list[int]) -> None:
        st = msg[0] & 0xF0
        if st == NOTE_ON and len(msg) > 2 and msg[2] > 0:
            self._sounding.add((msg[0] & 0x0F, msg[1]))
        elif st in (NOTE_OFF, NOTE_ON) and len(msg) > 1:
            self._sounding.discard((msg[0] & 0x0F, msg[1]))
        if self.router is not None:
            self.router.send_raw(list(msg))

    def _silence(self) -> None:
        for ch, note in list(self._sounding):
            if self.router is not None:
                self.router.send_raw([NOTE_OFF | ch, note, 64])
        self._sounding.clear()

    def _changed(self, force: bool = False) -> None:
        if self.on_change is not None:
            now = self.clock()
            if force or now - self._last_change > 0.05:
                self._last_change = now
                try:
                    self.on_change()
                except Exception:  # noqa: BLE001
                    pass

    # ---- the worker thread -------------------------------------------------
    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="looper", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            with self._lock:
                running = self.state.running
            if not running:
                return
            nxt = self.tick()
            wait = nxt - self.clock()
            if wait > 0:
                # close to the next beat: 4 ms steps; far from it: 20 ms - a fifth of the wake-ups on a small CPU
                time.sleep(min(0.004 if wait < 0.04 else 0.02, wait))

    def shutdown(self) -> None:
        self.stop()
        if self.click is not None:
            self.click.stop()


__all__ = ["Looper", "LoopSettings", "LoopState", "TimingScore", "TIME_SIGNATURES", "MEASURE_CHOICES", "MAX_MEASURES",
           "START_TRIGGERS", "DEFAULT_HIHAT_NOTES", "PLAY_DELAY", "CLICK_WAIT_MAX", "measure_choices", "nearest_measures",
           "pulses_per_bar"]
