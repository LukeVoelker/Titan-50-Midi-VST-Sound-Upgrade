"""
tracks_session.py: the glue between the looper (transport, click, MIDI), the tracks engine (audio layers)
and the song on disk.

    looper  --audio hook-->  TracksSession  --commands-->  TracksClient / tracks_engine.py
                                  |  owns the current Song (tracks.py), saves it after every change,
                                  |  picks the capture source (the instrument you hear, or an interface input),
                                  |  turns "recorded" events into tracks, exports, previews the master effects.

Everything the UI needs to do with layers and demos goes through this object. Callbacks (`on_change`,
`on_message`) may fire on engine threads; the UI marshals them.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path

import config
import tracks as tr
from tracks_client import TracksClient, engine_available

try:
    import pipewire as pw
except Exception:  # noqa: BLE001  (pragma: no cover)
    pw = None

log = logging.getLogger("soundjam.tracks_session")


def _mix_kwargs(t: tr.Track) -> dict:
    return {"gain_db": t.gain_db, "pan": t.pan, "mute": t.mute, "solo": t.solo,
            "eq": {"low": t.eq.low, "mid": t.eq.mid, "high": t.eq.high}, "offset": t.offset, "name": t.name,
            "comp": t.comp, "send_echo": t.send_echo, "send_reverb": t.send_reverb, "bus": t.bus, "fx": t.fx}


def usable_source(node_name: str, display_name: str = "") -> bool:
    """Inputs worth offering: USB interfaces and microphones. Not the NUC's own analog jack (nothing is ever
    plugged into it and its name means nothing to a player), not the Titan's USB capture (its own sounds:
    the instrument source covers the drums), not monitors or virtual sources."""
    n = (node_name or "").lower()
    d = (display_name or "").lower()
    if ".monitor" in n or n.startswith("alsa_input.pci") or "hdmi" in n:
        return False
    if any(w in n + " " + d for w in ("simmons", "titan")):
        return False
    return "usb" in n or "usb" in d or any(w in d for w in ("mic", "yeti", "snowball", "interface", "umc", "behringer", "focusrite", "scarlett"))


class TracksSession:
    def __init__(self, settings: dict, looper, engine=None, *, fake: bool = False, on_change=None, on_message=None):
        self.settings = settings
        self.looper = looper
        self.engine = engine                      # EngineManager (for "record what you hear") or None
        self.fake = fake
        self.on_change = on_change or (lambda: None)
        self.on_message = on_message or (lambda text: None)
        self.client: TracksClient | None = None
        self.song: tr.Song | None = None
        self.lock = threading.RLock()
        self.pending: dict[str, dict] = {}        # engine track id -> take info
        self.replace_id: str | None = None        # the next take re-records this track
        self.error = ""
        self.rt_note = ""
        self.started = False
        self._loaded: set[str] = set()
        st = settings.setdefault("tracks", {})
        self.source_key = str(st.get("source") or "instrument")
        self.available, self.why = (True, "") if fake else engine_available()
        self.busy = ""                            # "exporting" / "preview" while a background job runs
        self.monitoring = False
        self._monitor_links: list = []
        self.link_note = ""                       # the engine's last word on the capture links ("2 links", "nothing to record from")
        self.link_count: int | None = None
        self.stalls = 0
        self._link_retries = 0

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> bool:
        """Start the engine (once) and open the current song. False = audio layers unavailable (MIDI loop only)."""
        if self.started:
            return self.active
        self.started = True
        if not self.available:
            self.error = self.why
            self._open_current()
            return False
        self.client = TracksClient(tr.RATE, on_event=self._on_event, fake=self.fake)
        if not self.client.start():
            self.error = self.client.last_error or "tracks engine did not start"
            self.client = None
            self._open_current()
            return False
        self.looper.audio = self
        self.looper.clock = self.client.clock.now
        self.looper.mono_to_clock = self.client.clock.from_mono
        self.client.calibrate()
        self._open_current()
        self.apply_links()
        self.auto_monitor()
        return True

    def shutdown(self) -> None:
        if self.client is not None:
            self.client.shutdown()

    @property
    def active(self) -> bool:
        return self.client is not None and self.client.alive

    @property
    def status_text(self) -> str:
        if not self.started:
            return ""
        if not self.active:
            return self.error or "audio layers off"
        rt = self.client.rt
        if rt is None:
            return "aligning audio…"
        text = f"audio layers on · {'measured' if self.client.rt_measured else 'estimated'} alignment {rt / tr.RATE * 1000:.0f} ms"
        if self.link_count is not None:
            text += f" · input {self.link_note}" if self.link_count else " · input not connected"
        if self.stalls:
            text += f" · {self.stalls} input stall{'s' if self.stalls != 1 else ''}"
        return text

    # ---- the current song --------------------------------------------------
    def _open_current(self) -> None:
        name = (self.settings.get("tracks") or {}).get("current")
        song = None
        if name:
            folder = tr.recordings_dir(self.settings) / str(name)
            if (folder / tr.SONG_FILE).exists():
                try:
                    song = tr.Song.load(folder)
                except Exception as exc:  # noqa: BLE001
                    log.warning("could not open %s: %s", folder, exc)
        if song is None:
            song = self._fresh_song()
        self._apply_song(song)

    def _fresh_song(self, mode: str | None = None, title: str | None = None) -> tr.Song:
        cfg = self.looper.cfg
        mode = mode or (self.song.mode if self.song else "loop")
        return tr.new_song(self.settings, title, mode=mode, bpm=cfg.bpm, beats_per_bar=cfg.beats_per_bar,
                           beat_unit=cfg.beat_unit, measures=cfg.measures)

    def _apply_song(self, song: tr.Song) -> None:
        """Make `song` the current one: looper settings follow it, the engine gets its tracks."""
        with self.lock:
            old = self.song
            self.song = song
            lp = self.looper
            if song.tracks:
                lp.cfg.bpm, lp.cfg.beats_per_bar, lp.cfg.beat_unit = float(song.bpm), song.beats_per_bar, song.beat_unit
                lp.cfg.measures = song.measures
            else:
                song.bpm, song.beats_per_bar, song.beat_unit, song.measures = lp.cfg.bpm, lp.cfg.beats_per_bar, lp.cfg.beat_unit, lp.cfg.measures
                song.save()
            lp.free = not song.is_loop
            lp.song_end = (song.length() + song.start) / song.rate if lp.free else 0.0
            lp.play_from = song.start / song.rate if lp.free else 0.0
            if self.client is not None:
                for tid in list(self._loaded):
                    self.client.unload(tid)
                self._loaded.clear()
                self.client.set_loop(song.cycle_frames if song.is_loop else 0)
                self.client.set_region(song.start, song.end or (song.length() + song.start) if not song.is_loop else 0)
                self.client.buses(song.buses)
                self.client.master(song.master)
                for t in song.tracks:
                    if song.path_of(t).exists():
                        self.client.load(t.id, song.path_of(t), **_mix_kwargs(t))
                        self._loaded.add(t.id)
            st = self.settings.setdefault("tracks", {})
            st["current"] = song.id
            st["current_" + song.mode] = song.id          # the Loop and Record pages each remember their piece
            self._save_settings()
            if old is not None and old.folder != song.folder and not old.tracks and not old.starred \
                    and old.title.startswith("Demo "):
                tr.delete_song(old)                  # an untouched empty demo leaves no trace
        self.looper.layers_changed()
        self.on_change()

    def _save_settings(self) -> None:
        try:
            config.save_settings(self.settings)
        except Exception:  # noqa: BLE001
            pass

    def sync_song_settings(self) -> None:
        """The looper's tempo / signature / bars changed (only possible while the song is empty)."""
        with self.lock:
            song, cfg = self.song, self.looper.cfg
            if song is None or song.tracks:
                return
            song.bpm, song.beats_per_bar, song.beat_unit, song.measures = cfg.bpm, cfg.beats_per_bar, cfg.beat_unit, cfg.measures
            song.save()
            if self.client is not None:
                self.client.set_loop(song.cycle_frames if song.is_loop else 0)

    # ---- audio hook for the looper (looper lock held) ----------------------
    def has_layers(self) -> bool:
        return bool(self.song and self.song.tracks)

    def _take_instrument(self) -> tuple[str, str]:
        if self.source_key != "instrument":
            return "line", self.source_key
        kit = self.engine.current_kit if self.engine is not None else None
        kind = (kit or {}).get("type", self.looper.instrument or "drums")
        return str(kind), "instrument"

    def start_take(self, t0: float, first: bool) -> bool:
        with self.lock:
            song, client = self.song, self.client
            if song is None or client is None:
                return False
            replace = song.get(self.replace_id) if self.replace_id else None
            if replace is None and len(song.tracks) >= tr.MAX_TRACKS:
                self.on_message(f"{tr.MAX_TRACKS} tracks is the maximum: delete one first")
                return False
            instrument, source = self._take_instrument()
            if replace is not None:
                name, tid = replace.name, replace.id
                fname = song.new_track_file(name + "-take")
            else:
                name = song.next_track_name(instrument)
                tid = uuid.uuid4().hex[:8]
                fname = song.new_track_file(name)
            path = song.folder / fname
            frm = 0 if song.is_loop else song.start
            frames = song.cycle_frames if song.is_loop else 0
            if not song.is_loop and not first:
                client.set_region(song.start, 0)         # an overdub may run past the old end
                client.play(frm, at=t0)
            ok = client.record(tid, path, frm, frames, at=t0)
            if ok:
                self.pending[tid] = {"name": name, "instrument": instrument if replace is None else replace.instrument,
                                     "source": source, "path": path, "replace": replace is not None, "discard": False}
            self.replace_id = None
            return ok

    def finish_take(self) -> None:
        if self.client is not None:
            self.client.record_stop()

    def discard_take(self) -> None:
        with self.lock:
            for info in self.pending.values():
                info["discard"] = True
        if self.client is not None:
            self.client.record_stop()

    def play(self, at: float, frm_seconds: float) -> None:
        song, client = self.song, self.client
        if song is None or client is None:
            return
        if not song.is_loop:
            client.set_region(song.start, song.end or (song.length() + song.start))
        client.play(int(round(frm_seconds * song.rate)), at=at)

    def stop(self) -> None:
        if self.client is not None:
            self.client.stop()

    def clear(self) -> None:
        """Throw the current piece away and start an empty one with the same settings (the looper's Clear)."""
        with self.lock:
            song = self.song
            if song is None:
                return
            if self.client is not None:
                self.client.stop()
            mode = song.mode
            tr.delete_song(song)
            self._loaded.clear()
            self._apply_song(self._fresh_song(mode))

    # ---- engine events (engine thread) -------------------------------------
    def _on_event(self, ev: dict) -> None:
        kind = ev.get("ev")
        try:
            if kind == "recorded":
                self._recorded(ev)
            elif kind == "end":
                self.looper.stop()
            elif kind == "calibrated":
                ms = float(ev.get("rt", 0)) / tr.RATE * 1000.0
                self.rt_note = f"{'measured' if ev.get('ok') else 'estimated'} {ms:.0f} ms"
                if not ev.get("ok"):
                    log.warning("tracks alignment estimated: %s", ev.get("note"))
                self.on_change()
            elif kind == "gone":
                self.error = "the audio layer engine stopped"
                self.on_message(self.error)
                self.on_change()
            elif kind == "links":
                self._links_made(int(ev.get("n", 0) or 0), str(ev.get("note") or ""))
            elif kind == "stall":
                self.stalls = int(ev.get("n", self.stalls + 1) or 0)
                log.warning("tracks capture stalled %.2f s (stall %d)", float(ev.get("seconds", 0) or 0), self.stalls)
                self.on_change()
            elif kind == "error" and ev.get("msg"):
                log.warning("tracks engine: %s", ev["msg"])
                if ev.get("id") in self.pending:
                    self.pending.pop(ev["id"], None)
                    self.on_message(f"Recording failed: {ev['msg']}")
        except Exception as exc:  # noqa: BLE001
            log.exception("tracks event %s: %s", kind, exc)

    def _recorded(self, ev: dict) -> None:
        tid = str(ev.get("id"))
        with self.lock:
            info = self.pending.pop(tid, None)
            song = self.song
            if info is None or song is None:
                return
            frames = int(ev.get("frames", 0))
            path = Path(ev.get("path") or info["path"])
            if info["discard"] or frames <= 0:
                if not info["replace"] and self.client is not None:
                    self.client.unload(tid)
                    self._loaded.discard(tid)
                try:
                    path.unlink()
                except OSError:
                    pass
                if info["replace"] and self.client is not None:
                    t = song.get(tid)
                    if t is not None and song.path_of(t).exists():
                        self.client.load(tid, song.path_of(t), **_mix_kwargs(t))   # back to the old take
                self.looper.layers_changed()
                self.on_change()
                return
            offset = int(ev.get("offset", 0))
            if info["replace"]:
                t = song.get(tid)
                if t is None:
                    return
                old = song.path_of(t)
                t.file, t.frames, t.offset = path.name, frames, offset
                if old != path:
                    try:
                        old.unlink()
                    except OSError:
                        pass
                song.touch()
            else:
                t = song.add_track(info["name"], path.name, info["instrument"], info["source"], offset=offset,
                                   frames=frames, track_id=tid)
            song.save()
            self._loaded.add(tid)
            if self.client is not None:
                self.client.mix(tid, **_mix_kwargs(t))
            if not song.is_loop:
                self.looper.song_end = (song.length() + song.start) / song.rate
                if self.client is not None:
                    self.client.set_region(song.start, song.end or (song.length() + song.start))
            if ev.get("note"):
                self.on_message(str(ev["note"]))
        self.looper.layers_changed()
        self.on_change()

    # ---- tracks ------------------------------------------------------------
    def set_track(self, tid: str, save: bool = True, **kw) -> None:
        """Change a track's mix settings (live in the engine); save=False while a slider is being dragged."""
        with self.lock:
            song = self.song
            t = song.get(tid) if song else None
            if t is None:
                return
            if "eq" in kw and isinstance(kw["eq"], dict):
                t.eq = tr.EQ.from_dict({**{"low": t.eq.low, "mid": t.eq.mid, "high": t.eq.high}, **kw.pop("eq")})
            for k, v in kw.items():
                if k == "gain_db":
                    t.gain_db = float(tr.clamp(float(v), -40.0, 12.0))
                elif k == "pan":
                    t.pan = float(tr.clamp(float(v), -1.0, 1.0))
                elif k in ("mute", "solo"):
                    setattr(t, k, bool(v))
                elif k == "name":
                    t.name = str(v).strip()[:40] or t.name
                elif k == "comp":
                    t.comp = str(v) if str(v) in tr.COMPRESSOR_PRESETS else "off"
                elif k in ("send_echo", "send_reverb"):
                    setattr(t, k, float(tr.clamp(float(v), 0.0, 100.0)))
                elif k == "bus":
                    t.bus = str(v) if str(v) in ("master",) + tr.BUS_KEYS else "master"
                elif k == "offset":
                    t.offset = int(v)
                elif k == "fx":
                    t.fx = tr.clean_fx(v)
            song.touch()
            if save:
                song.save()
            if self.client is not None:
                self.client.mix(tid, **_mix_kwargs(t))
        if save:
            self.on_change()

    def save_song(self) -> None:
        with self.lock:
            if self.song is not None:
                self.song.save()
        self.on_change()

    def remove_track(self, tid: str) -> None:
        with self.lock:
            song = self.song
            if song is None:
                return
            if self.client is not None:
                self.client.unload(tid)
            self._loaded.discard(tid)
            song.remove_track(tid, delete_file=True)
            song.save()
            if not song.is_loop:
                self.looper.song_end = (song.length() + song.start) / song.rate
        self.looper.layers_changed()
        self.on_change()

    def rerecord(self, tid: str) -> None:
        """The next take (Arm / Record) replaces this track's audio and keeps its name and settings."""
        with self.lock:
            self.replace_id = tid

    def move_track(self, tid: str, delta: int) -> None:
        with self.lock:
            if self.song is not None:
                self.song.move_track(tid, delta)
                self.song.save()
        self.on_change()

    # ---- songs -------------------------------------------------------------
    def songs(self) -> list[tr.Song]:
        return tr.list_songs(self.settings)

    def new_song(self, mode: str | None = None, title: str | None = None) -> tr.Song:
        self.looper.stop()
        song = self._fresh_song(mode, title)
        self._apply_song(song)
        return song

    def open_song(self, song: tr.Song) -> None:
        self.looper.stop()
        self._apply_song(song)

    def ensure_mode(self, mode: str) -> tr.Song | None:
        """The Loop page wants a loop, the Record page a song: bring back the piece that page last had, or a
        fresh one. Nothing happens when the current piece already is of that mode."""
        if mode not in ("loop", "song"):
            return self.song
        song = self.song
        if song is not None and song.mode == mode:
            return song
        if song is not None and not song.tracks and not song.starred and song.title.startswith("Demo "):
            self.set_mode(mode)                           # an untouched empty piece simply changes kind
            return self.song
        name = (self.settings.get("tracks") or {}).get("current_" + mode)
        if name:
            folder = tr.recordings_dir(self.settings) / str(name)
            if (folder / tr.SONG_FILE).exists():
                try:
                    self.open_song(tr.Song.load(folder))
                    return self.song
                except Exception as exc:  # noqa: BLE001
                    log.warning("could not reopen %s: %s", folder, exc)
        return self.new_song(mode)

    def set_mode(self, mode: str) -> bool:
        with self.lock:
            song = self.song
            if song is None or mode not in ("loop", "song") or mode == song.mode:
                return song is not None and mode == song.mode
            if song.tracks:
                self.on_message("This piece has tracks: start a new one to switch between Loop and Song")
                return False
            song.mode = mode
            song.save()
        self._apply_song(song)
        return True

    def rename(self, title: str, song: tr.Song | None = None) -> None:
        song = song or self.song
        if song is None:
            return
        song.title = title.strip()[:60] or song.title
        song.touch()
        song.save()
        self.on_change()

    def star(self, song: tr.Song, flag: bool) -> None:
        song.starred = bool(flag)
        song.save()
        self.on_change()

    def delete_song(self, song: tr.Song) -> bool:
        """Delete a piece. When it is the open one, the engine drops its layers and no piece is open until a page
        needs one (it used to make a fresh 'Demo N' at once, which looked exactly like the one just deleted).
        Returns False when the folder is still there (then the message says so instead of pretending)."""
        current = self.song is not None and song.folder == self.song.folder
        if current:
            self.looper.stop()
            with self.lock:
                if self.client is not None:
                    for tid in list(self._loaded):
                        self.client.unload(tid)
                    self.client.set_loop(0)
                self._loaded.clear()
                self.song = None
                self.looper.free = False
                self.looper.song_end = 0.0
                self.looper.play_from = 0.0
            self.looper.clear()
            st = self.settings.setdefault("tracks", {})
            for key in ("current", "current_" + song.mode):
                if st.get(key) == song.id:
                    st.pop(key, None)
            self._save_settings()
        tr.delete_song(song)
        gone = not song.folder.exists()
        if not gone:
            log.warning("could not delete %s (still there)", song.folder)
        self.on_change()
        return gone

    def set_trim(self, start_s: float | None = None, end_s: float | None = None) -> None:
        with self.lock:
            song = self.song
            if song is None or song.is_loop:
                return
            last = max((t.end for t in song.tracks), default=0)
            if start_s is not None:
                song.start = int(tr.clamp(round(start_s * song.rate), 0, max(0, last - song.rate)))
            if end_s is not None:
                song.end = int(tr.clamp(round(end_s * song.rate), 0, last)) if end_s > 0 else 0
            if song.end and song.end <= song.start:
                song.end = 0
            song.touch()
            song.save()
            self.looper.play_from = song.start / song.rate
            self.looper.song_end = (song.length() + song.start) / song.rate
            if self.client is not None:
                self.client.set_region(song.start, song.end or (song.length() + song.start))
        self.on_change()

    def set_master(self, save: bool = True, **kw) -> None:
        with self.lock:
            if self.song is None:
                return
            if "fx" in kw:
                kw["fx"] = tr.clean_fx(kw["fx"])
            self.song.master.update(kw)
            self.song.touch()
            if save:
                self.song.save()
            if self.client is not None:
                self.client.master(self.song.master)
        if save:
            self.on_change()

    def set_bus(self, key: str, save: bool = True, **kw) -> None:
        with self.lock:
            song = self.song
            if song is None or key not in tr.BUS_KEYS:
                return
            b = song.buses.setdefault(key, {**tr.DEFAULT_BUS, "name": f"Bus {key.upper()}", "fx": []})
            for k, v in kw.items():
                if k == "gain_db":
                    b["gain_db"] = float(tr.clamp(float(v), -40.0, 12.0))
                elif k == "comp":
                    b["comp"] = str(v) if str(v) in tr.COMPRESSOR_PRESETS else "off"
                elif k == "fx":
                    b["fx"] = tr.clean_fx(v)
                elif k in ("send_echo", "send_reverb"):
                    b[k] = float(tr.clamp(float(v), 0.0, 100.0))
                elif k == "name":
                    b["name"] = str(v).strip()[:24] or b["name"]
            song.touch()
            if save:
                song.save()
            if self.client is not None:
                self.client.buses(song.buses)
        if save:
            self.on_change()

    def nudge(self, tid: str, ms: float) -> None:
        """Move a track by a few milliseconds (a loop track rotates; a song track shifts, not before 0)."""
        with self.lock:
            song = self.song
            t = song.get(tid) if song else None
            if t is None:
                return
            frames = int(round(ms / 1000.0 * song.rate))
            if song.is_loop:
                t.offset = (t.offset + frames) % max(1, song.cycle_frames)
                if t.offset > song.cycle_frames // 2:
                    t.offset -= song.cycle_frames          # keep it as a small +/- number
            else:
                t.offset = max(0, t.offset + frames)
            song.touch()
            song.save()
            if self.client is not None:
                self.client.mix(tid, **_mix_kwargs(t))
        self.on_change()

    # ---- input monitoring (hear the mic / line input while recording) ------
    def monitor(self, on: bool) -> bool:
        """Link the chosen input straight to the speakers (dry, no latency worth mentioning). Off for the
        instrument source (you hear it anyway)."""
        if pw is None:
            self.monitoring = bool(on) and self.fake
            return self.monitoring
        try:
            g = pw.dump()
        except Exception:  # noqa: BLE001
            return False
        for lid in getattr(self, "_monitor_links", []):
            try:
                pw.unlink(lid)
            except Exception:  # noqa: BLE001
                pass
        self._monitor_links = []
        self.monitoring = False
        if not on or self.source_key == "instrument":
            return False
        ports = None
        for s_ in self.sources():
            if s_["key"] == self.source_key:
                ports = s_
                break
        sink = g.default_sink()
        if sink is None or sink.id in {n.id for n in g.input_device_sinks()}:
            sink = next(iter(g.playable_sinks()), None)      # never an interface's own output (inside the box)
        if ports is None or sink is None:
            return False
        left_in, right_in = pw.sink_stereo_inputs(sink)
        pairs = [(o, left_in.id) for o in ports["left"] if left_in is not None] + \
                [(o, right_in.id) for o in ports["right"] if right_in is not None]
        made = 0
        for o, i in pairs:
            if pw.link(o, i):
                made += 1
        try:
            g2 = pw.dump()
            ins = {left_in.id if left_in else -1, right_in.id if right_in else -1}
            self._monitor_links = [lnk.id for o in ports["left"] + ports["right"] for lnk in g2.links_from(o) if lnk.in_port in ins]
        except Exception:  # noqa: BLE001
            pass
        self.monitoring = made > 0
        return self.monitoring

    # ---- export and preview (background threads) ---------------------------
    def export(self, fmt: str = "wav", stems: bool = True, on_done=None) -> bool:
        song = self.song
        if song is None or not song.tracks or self.busy:
            return False
        self.busy = "exporting"
        self.on_change()

        def work():
            try:
                res = tr.export_song(song, fmt=fmt, stems=stems)
            except Exception as exc:  # noqa: BLE001
                res = {"files": [], "notes": [f"export failed: {exc}"]}
            self.busy = ""
            self.on_change()
            if on_done:
                on_done(res)

        threading.Thread(target=work, name="tracks-export", daemon=True).start()
        return True

    def export_many(self, songs: list, dest_root, fmt: str = "wav", stems: bool = True, on_progress=None, on_done=None,
                    stick: dict | None = None) -> bool:
        """Export several pieces, one after another, into dest_root/<piece title>/ (a USB stick's
        SoundJam/Recordings, or None for each piece's own Export folder). Off the UI thread; on_done(results)."""
        songs = [sg for sg in songs if sg.tracks]
        if not songs or self.busy:
            return False
        self.busy = "exporting"
        self.on_change()

        def work():
            results = []
            try:
                for i, sg in enumerate(songs, 1):
                    if on_progress:
                        on_progress(f"{i} of {len(songs)}: {sg.title}")
                    dest = None
                    if dest_root is not None:
                        dest = Path(dest_root) / (tr.slugify(sg.title) or sg.id)
                    try:
                        res = tr.export_song(sg, dest=dest, fmt=fmt, stems=stems)
                    except Exception as exc:  # noqa: BLE001
                        res = {"files": [], "notes": [f"export failed: {exc}"]}
                    results.append((sg, res))
                if stick is not None:
                    try:
                        import usbdrive
                        usbdrive.unmount(stick)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                self.busy = ""
                self.on_change()
            if on_done:
                on_done(results)

        threading.Thread(target=work, name="tracks-export-many", daemon=True).start()
        return True

    def preview_master(self, seconds: float = 15.0, on_done=None) -> bool:
        """Render the first `seconds` of the mix with the master effects and play them (the layers are stopped)."""
        song = self.song
        if song is None or not song.tracks or self.busy or pw is None:
            return False
        self.looper.stop()
        self.busy = "preview"
        self.on_change()

        def work():
            note = ""
            try:
                out = config.CONFIG_DIR / "master-preview.wav"
                n = int(seconds * song.rate)
                start = 0 if song.is_loop else song.start
                with tr.WavWriter(out, song.rate) as w:
                    for blk in tr.render_blocks(song, with_master=True, start=start, end=start + n):
                        w.write(blk)
                proc = pw.play_file(str(out))
                if proc is None:
                    note = "could not play the preview (pw-play)"
                else:
                    proc.wait(timeout=seconds + 15)
            except Exception as exc:  # noqa: BLE001
                note = f"preview failed: {exc}"
            self.busy = ""
            self.on_change()
            if on_done:
                on_done(note)

        threading.Thread(target=work, name="tracks-preview", daemon=True).start()
        return True

    # ---- capture source ----------------------------------------------------
    def sources(self) -> list[dict]:
        """Where a take can be recorded from: the instrument you hear, then every audio input, in stereo pairs
        (and single inputs) - e.g. a Behringer interface's inputs 1+2, 3+4, or input 1 alone."""
        out = [{"key": "instrument", "label": "The instrument you hear (drums / keys / guitar)", "left": [], "right": []}]
        if pw is None:
            return out
        try:
            g = pw.dump()
        except Exception:  # noqa: BLE001
            return out
        for node in g.sources():
            ports = node.audio_outputs()
            if not ports or not usable_source(node.name, node.display_name):
                continue
            name = node.display_name
            for i in range(0, len(ports), 2):
                pair = ports[i: i + 2]
                if len(pair) == 2:
                    label = f"{name} — inputs {i + 1}+{i + 2}" if len(ports) > 2 else f"{name} — stereo"
                    out.append({"key": f"{node.name}|{i}", "label": label, "left": [pair[0].id], "right": [pair[1].id]})
            for i, p in enumerate(ports):
                out.append({"key": f"{node.name}|m{i}", "label": f"{name} — input {i + 1} (mono)", "left": [p.id], "right": [p.id]})
        return out

    @staticmethod
    def source_kind(label: str) -> str:
        """'mic' for USB microphones (Yeti, Snowball, plug-and-play mics), 'interface' for the rest."""
        low = label.lower()
        if any(w in low for w in ("mic", "yeti", "snowball", "at2020", "samson", "fifine", "webcam", "headset")):
            return "mic"
        return "interface"

    def input_peak(self) -> float:
        """Loudest sample of the chosen input since the last report (0..1), from the recorder's capture."""
        if self.client is None or self.source_key == "instrument":
            return 0.0
        lv = getattr(self.client, "levels_in", None) or [0.0, 0.0]
        try:
            return float(max(lv))
        except (TypeError, ValueError):
            return 0.0

    def _source_node(self):
        if pw is None or self.source_key == "instrument":
            return None
        name = self.source_key.split("|")[0]
        try:
            g = pw.dump()
        except Exception:  # noqa: BLE001
            return None
        return next((n for n in g.sources() if n.name == name), None)

    def input_gain(self) -> float | None:
        """The input's capture volume (0..1.5) as PipeWire has it, None when unknown."""
        node = self._source_node()
        if node is None:
            return None
        try:
            vol, _muted = pw.get_volume(str(node.id))
            return float(vol)
        except Exception:  # noqa: BLE001
            return None

    def set_input_gain(self, frac: float) -> bool:
        node = self._source_node()
        if node is None:
            return False
        try:
            pw.set_volume(max(0.0, min(1.5, float(frac))), str(node.id))
            return True
        except Exception:  # noqa: BLE001
            return False

    def source_label(self) -> str:
        if self.source_key == "instrument":
            return "Instrument"
        for s in self.sources():
            if s["key"] == self.source_key:
                return s["label"]
        return self.source_key.split("|")[0]

    def set_source(self, key: str) -> None:
        if self.monitoring:
            self.monitor(False)
        self.source_key = key or "instrument"
        self.settings.setdefault("tracks", {})["source"] = self.source_key
        self._save_settings()
        self.apply_links()
        self.auto_monitor()
        self.on_change()

    def auto_monitor(self) -> None:
        """A mic or line input is heard through the speakers whenever it is the source (the instrument is heard
        anyway): nothing to switch on."""
        want = self.active and self.source_key != "instrument"
        if want and not self.monitoring:
            if not self.monitor(True):
                self.on_message("Could not route the input to the speakers")
        elif not want and self.monitoring:
            self.monitor(False)

    def _links_made(self, n: int, note: str) -> None:
        """The engine linked (or could not link) its record stream. Nothing linked while recording the instrument
        means a take of silence: the engine's ports may simply not be up yet, so try again a few times, then say so."""
        self.link_count, self.link_note = n, note
        log.info("tracks capture input: %s (%s)", note or n, self.source_label())
        if n == 0 and self.source_key == "instrument" and self.engine is not None and self.active:
            self._link_retries += 1
            if self._link_retries <= 3:
                threading.Timer(2.0 * self._link_retries, self.apply_links).start()
            elif self._link_retries == 4:
                self.on_message("Nothing to record from yet: the instrument has no audio output in PipeWire (" + (note or "no links") + ")")
        else:
            self._link_retries = 0
        self.on_change()

    def apply_links(self) -> None:
        """(Re)connect the engine's capture input to the chosen source. Call again when the instrument changes."""
        if self.client is None:
            return
        if self.source_key == "instrument":
            ports = self.engine.output_ports() if self.engine is not None else {"left": [], "right": []}
        else:
            ports = {"left": [], "right": []}
            for s in self.sources():
                if s["key"] == self.source_key:
                    ports = {"left": s["left"], "right": s["right"]}
                    break
            else:
                self.on_message("Recording input not found: recording the instrument instead")
                self.source_key = "instrument"
                ports = self.engine.output_ports() if self.engine is not None else ports
        self.client.links(ports)


__all__ = ["TracksSession"]
