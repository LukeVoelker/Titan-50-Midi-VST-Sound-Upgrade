"""app/looper.py with a fake clock, router and click: count-in, recording, playback, overdub, score, tap tempo."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("SOUNDJAM_DEMO", "1")

import looper as lp  # noqa: E402


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class FakeRouter:
    def __init__(self, clock=None):
        self.out_listeners, self.note_listeners, self.intercept, self.sent = [], [], None, []
        self.clock = clock

    def add_output_listener(self, fn):
        self.out_listeners.append(fn)

    def add_note_listener(self, fn):
        self.note_listeners.append(fn)

    def send_raw(self, msg):
        self.sent.append(list(msg))

    # the router's path: intercept first, then (if not swallowed) note listeners + output listeners
    def hit(self, note, vel, now, channel=10, source="Simmons Titan 50"):
        if self.clock is not None and now > self.clock.t:      # the MIDI thread sees the hit at its own time
            self.clock.t = now
        msg = [0x90 | (channel - 1), note, vel]
        if self.intercept and self.intercept(msg, now, source):
            return False
        for fn in self.note_listeners:
            fn(note, vel, note)
        for fn in self.out_listeners:
            fn(msg, now)
        return True


class FakeClick:
    def __init__(self):
        self.beats = []

    def beat(self, kind="beat", volume=1.0):
        self.beats.append(kind)

    def stop(self):
        pass


class SlowClick(FakeClick):
    """A click synth that takes `warm` seconds to come up after prepare(), like fluidsynth on the NUC."""

    def __init__(self, clock, warm=0.8):
        super().__init__()
        self.clock, self.warm, self.ready_at, self.prepared = clock, warm, None, 0

    def prepare(self):
        self.prepared += 1
        if self.ready_at is None:
            self.ready_at = self.clock.t + self.warm
        return self.pending

    @property
    def pending(self):
        return self.ready_at is not None and self.clock.t < self.ready_at

    def beat(self, kind="beat", volume=1.0, tone="woodblock"):
        assert not self.pending, "a click before the synth was up"
        self.beats.append((round(self.clock.t, 3), kind))


def make(clock, **cfg):
    r, c = FakeRouter(clock), FakeClick()
    settings = {"looper": {"bpm": 120, "measures": 1, "beats_per_bar": 4, "beat_unit": 4, **cfg}}
    L = lp.Looper(r, c, settings, clock=clock)
    L._save = lambda: None
    L._ensure_thread = lambda: None       # tests drive tick() by hand
    return L, r, c


def run_until(L, clock, t_end, step=0.005):
    while clock.t < t_end:
        L.tick()
        clock.advance(step)


class Tempo(unittest.TestCase):
    def test_lengths(self):
        L, *_ = make(Clock())
        self.assertAlmostEqual(L.beat_len, 0.5)
        self.assertAlmostEqual(L.loop_len, 2.0)
        L.set_measures(4)
        self.assertAlmostEqual(L.loop_len, 8.0)
        self.assertTrue(L.set_time_signature(6, 8))
        self.assertEqual(L.total_beats, 24)
        self.assertEqual([L.accent(i) for i in range(6)], ["accent", "sub", "sub", "beat", "sub", "sub"])
        self.assertFalse(L.set_time_signature(9, 16))

    def test_tap_tempo(self):
        clock = Clock()
        L, *_ = make(clock)
        self.assertIsNone(L.tap())
        for _ in range(4):
            clock.advance(0.6)
            bpm = L.tap()
        self.assertAlmostEqual(bpm, 100.0, places=3)
        self.assertEqual(L.cfg.bpm, 100.0)
        L.set_bpm(99.6)
        self.assertEqual(L.cfg.bpm, 100.0)                  # whole numbers only
        self.assertEqual(lp.LoopSettings.from_dict({"bpm": 120.5}).bpm, 120.0)
        clock.advance(10)                       # a long pause starts a new tap series
        self.assertIsNone(L.tap())

    def test_settings_roundtrip(self):
        s = lp.LoopSettings.from_dict({"bpm": "95", "measures": 4, "beats_per_bar": 3, "beat_unit": 4, "control_note": 49, "bogus": 1})
        self.assertEqual((s.bpm, s.measures, s.beats_per_bar, s.control_note), (95.0, 3, 3, 49))   # 4 bars -> nearest 3/4 phrase
        self.assertEqual(lp.LoopSettings.from_dict({"measures": 3}).measures, 2)                     # 4/4: tie 2|4 -> smaller
        self.assertEqual(lp.LoopSettings.from_dict({"measures": 500}).measures, 64)

    def test_measure_choices_follow_the_time_signature(self):
        self.assertEqual(lp.measure_choices(4, 4), (1, 2, 4, 8, 16, 32, 64))
        self.assertEqual(lp.measure_choices(2, 4), (1, 2, 4, 8, 16, 32, 64))
        self.assertEqual(lp.measure_choices(6, 8), (1, 2, 4, 8, 16, 32, 64))   # felt in two
        self.assertEqual(lp.measure_choices(3, 4), (1, 3, 6, 12, 24, 48))
        self.assertEqual(lp.measure_choices(5, 4), (1, 5, 10, 20, 40))
        self.assertEqual(lp.measure_choices(7, 8), (1, 7, 14, 28, 56))
        self.assertEqual(lp.MEASURE_CHOICES, lp.measure_choices(4, 4))
        L, *_ = make(Clock())
        self.assertTrue(L.set_measures(64))
        self.assertTrue(L.set_time_signature(3, 4))
        self.assertEqual(L.cfg.measures, 48)                 # snapped to the nearest 3/4 phrase
        self.assertFalse(L.set_measures(4))                  # not a 3/4 phrase
        self.assertTrue(L.set_measures(12))
        self.assertEqual(L.total_beats, 36)


class Recording(unittest.TestCase):
    def test_count_in_then_record_then_play(self):
        clock = Clock()
        L, r, c = make(clock)
        L.record()
        self.assertEqual(L.state, lp.LoopState.COUNT_IN)
        run_until(L, clock, 1000.0 + 2.0 - 0.001)            # one bar of count-in (4 clicks)
        self.assertEqual(c.beats, ["accent", "beat", "beat", "beat"])
        self.assertEqual(L.position()[0], 0)
        run_until(L, clock, 1000.0 + 2.0 + 0.01)
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        t_rec = 1002.0
        # hits on beat 1 (exact), beat 2 + 30 ms, beat 3 - 10 ms
        r.hit(36, 100, t_rec + 0.000)
        r.hit(38, 100, t_rec + 0.530)
        r.hit(42, 90, t_rec + 0.990)
        sent_before = len(r.sent)
        run_until(L, clock, t_rec + 2.0 + 0.01)
        self.assertEqual(L.state, lp.LoopState.PLAYING)
        self.assertEqual(len(L.events), 3)
        self.assertEqual([round(t, 3) for t, _ in L.events], [0.0, 0.53, 0.99])
        self.assertEqual(c.beats.count("accent"), 3)          # count-in bar, recording bar, first playback bar
        self.assertIsNotNone(L.take_score)
        self.assertEqual(L.take_score.hits, 3)
        self.assertAlmostEqual(L.take_score.offsets_ms[1], 30.0, places=6)
        self.assertAlmostEqual(L.take_score.offsets_ms[2], -10.0, places=6)
        self.assertIn("hits", L.take_score.describe())
        # playback replays the three messages at the right moments, with clicks
        run_until(L, clock, t_rec + 2.0 + 0.55)
        self.assertEqual([m[1] for m in r.sent[sent_before:]], [36, 38])
        run_until(L, clock, t_rec + 4.0 + 0.02)
        self.assertEqual(L.cycle, 1)
        self.assertEqual([m[1] for m in r.sent[sent_before:]][:3], [36, 38, 42])
        self.assertGreaterEqual(c.beats.count("accent"), 3)

    def test_count_in_waits_for_the_click_synth_then_runs_evenly(self):
        """The first click of a boot used to fire before fluidsynth could sound and land late, the second on time:
        a lurch on beat one. The count-in (and the take announced with it) now starts when the synth is up."""
        clock = Clock()
        r, c = FakeRouter(clock), SlowClick(clock, warm=0.8)
        L = lp.Looper(r, c, {"looper": {"bpm": 120, "measures": 1, "beats_per_bar": 4, "beat_unit": 4}}, clock=clock)
        L._save = lambda: None
        L._ensure_thread = lambda: None
        announced = []

        class Audio:
            active = True
            def has_layers(self): return False
            def start_take(self, t0, first): announced.append(round(t0, 3)); return True
            def finish_take(self): pass
            def discard_take(self): pass
            def play(self, at, frm): pass
            def stop(self): pass
            def clear(self): pass
        L.audio = Audio()
        L.record()
        self.assertEqual(L.state, lp.LoopState.COUNT_IN)
        self.assertEqual(L.message, "Starting the click…")
        self.assertEqual(announced, [], "the take is announced when the count-in really starts")
        run_until(L, clock, 1000.0 + 0.5)
        self.assertEqual(c.beats, [], "no click while the synth loads")
        bar, beat, frac = L.position()
        self.assertEqual((bar, beat), (0, 1), "the count-in has not begun")
        self.assertLess(frac, 0.05)
        run_until(L, clock, 1000.0 + 0.8 + 2.0 + 0.01)
        self.assertEqual(L.message, "Recording")
        times = [t for t, _ in c.beats[:4]]
        self.assertEqual([k for _, k in c.beats[:4]], ["accent", "beat", "beat", "beat"])
        gaps = [round(b - a, 2) for a, b in zip(times, times[1:])]
        self.assertEqual(gaps, [0.5, 0.5, 0.5], "evenly spaced from the first click on")
        self.assertGreaterEqual(times[0], 1000.8)
        self.assertEqual(len(announced), 1)
        self.assertAlmostEqual(announced[0], times[0] + 2.0, places=2, msg="bar 1 of the take follows the count-in bar")
        self.assertEqual(L.state, lp.LoopState.RECORDING)

    def test_count_in_gives_up_waiting_for_a_click_that_never_comes(self):
        clock = Clock()
        r, c = FakeRouter(clock), SlowClick(clock, warm=60.0)
        L = lp.Looper(r, c, {"looper": {"bpm": 120, "measures": 1, "beats_per_bar": 4, "beat_unit": 4}}, clock=clock)
        L._save = lambda: None
        L._ensure_thread = lambda: None
        c.beat = lambda kind="beat", volume=1.0, tone="woodblock": c.beats.append(kind)   # it sounds late, but it sounds
        L.record()
        run_until(L, clock, 1000.0 + lp.CLICK_WAIT_MAX + 0.1)
        self.assertEqual(L.message, "Count-in")
        self.assertEqual(c.beats, ["accent"])
        L.stop()
        self.assertFalse(L._click_wait)

    def test_armed_starts_on_the_first_hit_without_a_click_on_it(self):
        clock = Clock()
        L, r, c = make(clock, count_in=False)
        L.arm()
        self.assertEqual(L.state, lp.LoopState.ARMED)
        clock.advance(3.3)
        self.assertTrue(r.hit(36, 110, clock.t), "a kick is not the hi-hat: it plays but does not start the take")
        self.assertEqual(L.state, lp.LoopState.ARMED)
        clock.advance(0.2)
        self.assertTrue(r.hit(42, 110, clock.t), "the starting hi-hat hit still reaches the drums")
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        self.assertAlmostEqual(L._t0, clock.t)
        run_until(L, clock, clock.t + 0.6)
        self.assertEqual(c.beats, ["beat"], "no click on top of the hit that started bar 1; beat 2 clicks")
        self.assertEqual(round(L.events[0][0], 4), 0.0)

    def test_start_trigger_any_and_hihat_as_foot_switch_off_the_drums(self):
        clock = Clock()
        L, r, c = make(clock, count_in=False, start_trigger="any")
        L.arm()
        self.assertTrue(r.hit(36, 100, clock.t))
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        L.stop()
        L.clear()
        L.set_option("start_trigger", "hihat")
        L.instrument = "keys"
        L.arm()
        clock.advance(1.0)
        self.assertFalse(r.hit(44, 100, clock.t), "on keys the hi-hat pedal is swallowed (no piano note) and starts")
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        self.assertFalse(r.hit(44, 100, clock.t + 0.3), "and keeps being swallowed while we play")
        self.assertTrue(r.hit(60, 100, clock.t + 0.3), "the keys themselves go through")
        L.set_option("start_trigger", "pad")
        L.stop()
        L.clear()
        L.arm()
        self.assertTrue(r.hit(42, 100, clock.t + 1))
        self.assertEqual(L.state, lp.LoopState.ARMED, "with the pad trigger only the control pad starts")

    def test_control_pad_is_swallowed_and_toggles(self):
        clock = Clock()
        L, r, c = make(clock, control_note=49, count_in=False)
        self.assertFalse(r.hit(49, 100, clock.t), "control pad hits never reach the engine")
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        r.hit(36, 100, clock.t + 0.01)
        clock.advance(0.5)
        self.assertFalse(r.hit(49, 100, clock.t))
        self.assertEqual(L.state, lp.LoopState.STOPPED, "a loop exists: stopped, not cleared")
        self.assertTrue(L.has_loop)
        self.assertFalse(r.hit(49, 100, clock.t))
        self.assertEqual(L.state, lp.LoopState.PLAYING)
        L.capture_control_pad()
        self.assertFalse(r.hit(51, 100, clock.t))
        self.assertEqual(L.cfg.control_note, 51)
        self.assertTrue(r.hit(49, 100, clock.t), "the old pad plays again")

    def test_keyboard_notes_are_never_swallowed(self):
        """D5 on the keyboard is note 74 like a pad could be: the control pad and the hi-hat rules are drums-only."""
        clock = Clock()
        L, r, c = make(clock, control_note=74, count_in=False, start_trigger="hihat")
        L.instrument = "keys"
        self.assertTrue(r.hit(74, 100, clock.t, channel=1, source="Keystation 49 MIDI 1"), "the keyboard's D5 plays")
        self.assertEqual(L.state, lp.LoopState.IDLE, "and does not toggle the looper")
        self.assertTrue(r.hit(44, 100, clock.t, channel=1, source="Keystation 49 MIDI 1"), "G#2 on the keys is not the hi-hat pedal")
        self.assertFalse(r.hit(74, 100, clock.t, channel=10), "the same note from the drums is the control pad")
        L.capture_control_pad()
        self.assertTrue(r.hit(60, 100, clock.t, channel=1, source="Keystation 49 MIDI 1"), "capture ignores the keyboard")
        self.assertEqual(L.cfg.control_note, 74)
        self.assertFalse(r.hit(38, 100, clock.t, channel=10))
        self.assertEqual(L.cfg.control_note, 38, "a drum pad is captured")
        self.assertFalse(r.hit(38, 100, clock.t, channel=1, source="Simmons Titan 50 MIDI 1"), "a drum port counts whatever its channel")

    def test_two_bar_count_in_and_click_tone(self):
        clock = Clock()
        L, r, c = make(clock, count_in=True)
        L.set_option("count_in_bars", 2)
        L.set_option("click_tone", "cowbell")
        L.record()
        self.assertEqual(L.state, lp.LoopState.COUNT_IN)
        one_bar = L.bar_len
        clock.advance(one_bar + 0.01)
        L.tick(clock.t)
        self.assertEqual(L.state, lp.LoopState.COUNT_IN, "two bars: still counting after one")
        clock.advance(one_bar)
        L.tick(clock.t)
        self.assertEqual(L.state, lp.LoopState.RECORDING)
        self.assertGreaterEqual(len(c.beats), 2 * L.cfg.beats_per_bar, "every count-in beat clicked")

    def test_removing_the_last_layer_unlocks_tempo_and_bars(self):
        """With audio layers the layers decide whether the piece is locked; leftover MIDI events do not."""
        clock = Clock()
        L, r, c = make(clock, count_in=False, start_trigger="any")

        class Audio:
            active = True
            layers = 1

            def has_layers(self):
                return self.layers > 0

            def start_take(self, t0, first):
                return True

            def finish_take(self):
                pass

            def discard_take(self):
                pass

            def play(self, at, frm):
                pass

            def stop(self):
                pass

            def clear(self):
                self.layers = 0
        audio = Audio()
        L.audio = audio
        L.events = [(0.1, [0x99, 36, 100])]                # what a take left behind
        self.assertTrue(L.has_loop)
        self.assertFalse(L.set_measures(4), "locked while a layer exists")
        audio.layers = 0
        L.layers_changed()
        self.assertFalse(L.has_loop, "no layers: not locked, whatever MIDI is still around")
        self.assertTrue(L.set_measures(4))
        self.assertEqual(L.state, lp.LoopState.IDLE)

    def test_overdub_and_stop_silences(self):
        clock = Clock()
        L, r, c = make(clock, count_in=False)
        L.record()
        r.hit(36, 100, clock.t)
        run_until(L, clock, clock.t + 2.01)
        self.assertEqual(L.state, lp.LoopState.PLAYING)
        # overdub in the second cycle at beat 3
        clock.advance(0.99)
        r.hit(38, 100, clock.t)
        self.assertEqual(len(L.events), 2)
        self.assertEqual([m[1][1] for m in L.events], [36, 38])
        L.set_option("overdub", False)
        r.hit(42, 100, clock.t)
        self.assertEqual(len(L.events), 2)
        # a held note from playback is released on stop
        L.events.append((1.5, [0x90, 60, 100]))
        L.events.sort()
        run_until(L, clock, L._t0 + 1.6)
        self.assertIn((0, 60), L._sounding)
        L.stop()
        self.assertIn([0x80, 60, 64], r.sent[-3:], "the held playback note is released")
        self.assertIn([0x89, 36, 64], r.sent[-3:], "so is the replayed pad hit that never got its note-off")
        self.assertEqual(L.state, lp.LoopState.STOPPED)
        L.clear()
        self.assertEqual(L.state, lp.LoopState.IDLE)
        self.assertFalse(L.has_loop)

    def test_score_math(self):
        s = lp.TimingScore([0.0, 5.0, -8.0])
        self.assertEqual(s.score, 100)
        s = lp.TimingScore([70.0, -80.0])
        self.assertEqual(s.score, 0)
        s = lp.TimingScore([40.0, 40.0])
        self.assertEqual(s.score, 50)
        self.assertAlmostEqual(s.bias_ms, 40.0)
        self.assertIn("late", s.describe())
        self.assertIn("early", lp.TimingScore([-30.0]).describe())

    def test_position_and_six_eight(self):
        clock = Clock()
        L, r, c = make(clock, count_in=False, beats_per_bar=6, beat_unit=8, measures=2)
        L.record()
        run_until(L, clock, clock.t + 0.5 * 7 + 0.01)        # 7 beats in: bar 2, beat 2
        bar, beat, frac = L.position()
        self.assertEqual((bar, beat), (2, 2))
        self.assertEqual(c.beats[:6], ["accent", "sub", "sub", "beat", "sub", "sub"])


if __name__ == "__main__":
    unittest.main()
