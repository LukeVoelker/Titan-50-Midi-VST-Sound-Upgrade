"""
Tracks: the audio layers behind the looper and the demo recorder.

A Song is a folder in the Library's Recordings folder (visible from a PC as \\\\soundjam\\SoundJam\\Recordings):

    Recordings/20270101-140502-demo-3/
        song.json            title, tempo, time signature, loop or song, trim, master effects, star
        01-drums-1.wav       one float32 stereo WAV per track, 48 kHz, nothing compressed
        Export/              mixdown and stems written by export_song()

A Track carries gain, pan, a 3-band EQ, mute and solo, and a timeline offset (a song-mode overdub can
start anywhere). This module is the offline half: the model, the files, the mixdown and the master
effects (compressor, echo, reverb: the same families as the live master effects, rendered in numpy at
export so no plugin is needed). The realtime half, recording and playing the WAVs in time, is
tracks_engine.py.

numpy is optional for the UI (the model loads and saves without it); touching audio needs numpy, and
scipy adds the EQ and the damped echo / reverb paths (without it those stages are skipped with a note).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    import numpy as np
except ImportError:  # pragma: no cover - the UI still runs, audio functions raise NeedsNumpy
    np = None
try:
    from scipy.signal import lfilter, sosfilt
except ImportError:  # pragma: no cover
    lfilter = sosfilt = None

import config
import library
from config import slugify

log = logging.getLogger("soundjam.tracks")

RATE = 48000
MAX_TRACKS = 10
RECORDINGS_DIRNAME = "Recordings"
SONG_FILE = "song.json"
INSTRUMENT_LABELS = {"drums": "Drums", "keys": "Keys", "guitar": "Guitar", "line": "Line in", "mic": "Mic"}
EQ_RANGE_DB = 12.0
EQ_LOW_HZ, EQ_MID_HZ, EQ_HIGH_HZ = 200.0, 1200.0, 5000.0

COMPRESSOR_TYPES = [("off", "Off"), ("gentle", "Gentle"), ("medium", "Medium"), ("hard", "Hard"), ("limit", "Limiter")]
ECHO_TYPES = [("off", "Off"), ("tape", "Tape Echo"), ("digital", "Digital Delay"),
              ("slapback", "Slapback"), ("pingpong", "Ping-Pong")]
REVERB_TYPES = [("off", "Off"), ("spring", "Spring"), ("room", "Room"), ("plate", "Plate"),
                ("hall", "Hall"), ("cathedral", "Cathedral"), ("ambience", "Ambience")]
DEFAULT_MASTER = {
    "gain_db": 0.0, "compressor": "off",
    "echo": "off", "echo_time_ms": 380, "echo_feedback": 35, "echo_mix": 25,
    "reverb": "off", "reverb_decay": 2.0, "reverb_mix": 25,
}
BUS_KEYS = ("a", "b")
DEFAULT_BUS = {"name": "Bus A", "gain_db": 0.0, "comp": "off", "send_echo": 0.0, "send_reverb": 0.0}


def default_buses() -> dict:
    return {"a": {**DEFAULT_BUS, "name": "Bus A", "fx": []}, "b": {**DEFAULT_BUS, "name": "Bus B", "fx": []}}


def default_master() -> dict:
    return {**DEFAULT_MASTER, "fx": []}


# threshold dB, ratio, attack s, release s, make-up dB
COMPRESSOR_PRESETS = {
    "gentle": (-18.0, 2.0, 0.020, 0.250, 2.0),
    "medium": (-20.0, 4.0, 0.010, 0.150, 4.0),
    "hard": (-24.0, 8.0, 0.005, 0.100, 6.0),
    "limit": (-6.0, 20.0, 0.001, 0.050, 0.0),
}
# Insert effects, in the order the player puts them: on a track, on a bus, on the master (before its compressor).
# An item is {"type", "on", ...params}; clean_fx() is the only way one gets into a song.
FX_TYPES = [("eq", "EQ"), ("comp", "Compressor"), ("chorus", "Chorus"), ("flanger", "Flanger"), ("phaser", "Phaser")]
FX_LABEL = dict(FX_TYPES)
FX_DEFAULTS = {
    "eq": {"low": 0.0, "mid": 0.0, "high": 0.0},
    "comp": {"kind": "medium"},
    "chorus": {"rate": 0.8, "depth": 50.0, "mix": 40.0},
    "flanger": {"rate": 0.3, "depth": 60.0, "feedback": 40.0, "mix": 50.0},
    "phaser": {"rate": 0.5, "depth": 70.0, "mix": 50.0},
}
FX_RANGES = {"rate": (0.05, 5.0), "depth": (0.0, 100.0), "mix": (0.0, 100.0), "feedback": (0.0, 90.0),
             "low": (-12.0, 12.0), "mid": (-12.0, 12.0), "high": (-12.0, 12.0)}
MAX_FX = 8

# comb scale, damping, pre-delay ms, decay multiplier, brightness (0 = dark feedback)
REVERB_PRESETS = {
    "spring": (0.45, 0.55, 4, 0.7), "room": (0.8, 0.5, 8, 1.0), "plate": (1.0, 0.15, 0, 1.0),
    "hall": (1.3, 0.35, 20, 1.2), "cathedral": (1.8, 0.25, 35, 1.6), "ambience": (0.5, 0.7, 0, 0.5),
}


class NeedsNumpy(RuntimeError):
    pass


class TracksFull(RuntimeError):
    pass


def _need_np() -> None:
    if np is None:
        raise NeedsNumpy("python3-numpy is not installed (sudo apt install python3-numpy python3-scipy)")


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def loop_frames(bpm: float, beats_per_bar: int, measures: int, rate: int = RATE) -> int:
    """Frames in one loop cycle."""
    return int(round(measures * beats_per_bar * 60.0 / float(bpm) * rate))


def fmt_duration(frames: int, rate: int = RATE) -> str:
    s = max(0, int(round(frames / float(rate))))
    return f"{s // 60}:{s % 60:02d}"


def now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- #
# WAV files: float32 writer (streams while recording), reader for anything common
# --------------------------------------------------------------------------- #
def wav_header(rate: int, channels: int, frames: int, float_fmt: bool = True, bits: int = 32) -> bytes:
    bps = bits // 8
    data_bytes = frames * channels * bps
    tag = 3 if float_fmt else 1
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, tag, channels, rate, rate * channels * bps, channels * bps, bits)
            + b"data" + struct.pack("<I", data_bytes))


class WavWriter:
    """float32 WAV that grows while you write; the header is fixed up on close()."""

    def __init__(self, path: str | Path, rate: int = RATE, channels: int = 2):
        _need_np()
        self.path = Path(path)
        self.rate, self.channels, self.frames = rate, channels, 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "wb")
        self._f.write(wav_header(rate, channels, 0))

    def write(self, data) -> int:
        a = np.asarray(data, dtype=np.float32)
        if a.ndim == 1:
            a = a[:, None]
        if a.shape[1] < self.channels:
            a = np.repeat(a[:, :1], self.channels, axis=1)
        elif a.shape[1] > self.channels:
            a = a[:, : self.channels]
        self._f.write(np.ascontiguousarray(a, dtype="<f4").tobytes())
        self.frames += len(a)
        return len(a)

    def close(self) -> int:
        if self._f is not None:
            self._f.seek(0)
            self._f.write(wav_header(self.rate, self.channels, self.frames))
            self._f.close()
            self._f = None
        return self.frames

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def wav_info(path: str | Path) -> dict:
    """rate, channels, frames, bits, float, data_offset of a RIFF/WAVE file (PCM or float, incl. extensible)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise ValueError(f"{path}: not a WAV file")
        info: dict = {}
        while True:
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
            if cid == b"fmt ":
                fmt = f.read(size)
                tag, ch, rate, _brate, _align, bits = struct.unpack("<HHIIHH", fmt[:16])
                if tag == 0xFFFE and len(fmt) >= 26:
                    tag = struct.unpack("<H", fmt[24:26])[0]
                info.update(rate=rate, channels=ch, bits=bits, float=(tag == 3))
                if tag not in (1, 3):
                    raise ValueError(f"{path}: unsupported WAV format tag {tag}")
            elif cid == b"data":
                info["data_offset"] = f.tell()
                end = os.fstat(f.fileno()).st_size
                size = min(size, end - f.tell()) if size else end - f.tell()
                info["data_bytes"] = size
                break
            else:
                f.seek(size + (size & 1), 1)
        if "rate" not in info or "data_offset" not in info:
            raise ValueError(f"{path}: incomplete WAV header")
        info["frames"] = info["data_bytes"] // max(1, info["channels"] * (info["bits"] // 8))
        return info


def read_wav(path: str | Path):
    """(frames x channels float32, rate). float32 files come back memory-mapped read-only (no copy, any size)."""
    _need_np()
    info = wav_info(path)
    n, ch, bits = info["frames"], info["channels"], info["bits"]
    if info["float"] and bits == 32:
        data = np.memmap(path, dtype="<f4", mode="r", offset=info["data_offset"], shape=(n, ch)) if n else np.zeros((0, ch), np.float32)
        return data, info["rate"]
    with open(path, "rb") as f:
        f.seek(info["data_offset"])
        raw = f.read(info["data_bytes"])
    if info["float"]:
        data = np.frombuffer(raw, dtype="<f8" if bits == 64 else "<f4").astype(np.float32)
    elif bits == 16:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif bits == 24:
        b = np.frombuffer(raw, dtype=np.uint8)
        b = b[: (len(b) // 3) * 3].reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = (v ^ 0x800000) - 0x800000
        data = v.astype(np.float32) / 8388608.0
    elif bits == 32:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif bits == 8:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"{path}: {bits}-bit WAV not supported")
    return data[: (len(data) // ch) * ch].reshape(-1, ch), info["rate"]


def write_pcm24(dst: str | Path, frames_iter, rate: int = RATE, channels: int = 2, gain: float = 1.0) -> int:
    """24-bit PCM WAV from an iterator of float32 blocks (the export format every DAW and player reads)."""
    _need_np()
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with open(dst, "wb") as f:
        f.write(wav_header(rate, channels, 0, float_fmt=False, bits=24))
        for block in frames_iter:
            a = np.asarray(block, dtype=np.float32) * gain
            ints = np.clip(np.rint(a * 8388607.0), -8388608, 8388607).astype("<i4")
            f.write(ints.view(np.uint8).reshape(-1, 4)[:, :3].tobytes())
            total += len(a)
        f.seek(0)
        f.write(wav_header(rate, channels, total, float_fmt=False, bits=24))
    return total


# --------------------------------------------------------------------------- #
# the model
# --------------------------------------------------------------------------- #
@dataclass
class EQ:
    low: float = 0.0     # dB, shelf at 200 Hz
    mid: float = 0.0     # dB, bell at 1.2 kHz
    high: float = 0.0    # dB, shelf at 5 kHz

    def is_flat(self) -> bool:
        return not (self.low or self.mid or self.high)

    @classmethod
    def from_dict(cls, d: dict | None) -> "EQ":
        d = d or {}
        return cls(*(float(clamp(float(d.get(k, 0.0) or 0.0), -EQ_RANGE_DB, EQ_RANGE_DB)) for k in ("low", "mid", "high")))

    def describe(self) -> str:
        parts = [f"{lbl} {v:+g}" for lbl, v in (("Lo", self.low), ("Mid", self.mid), ("Hi", self.high)) if v]
        return "  ".join(parts) if parts else "flat"


@dataclass
class Track:
    id: str
    name: str
    file: str                       # relative to the song folder
    instrument: str = "drums"       # drums / keys / guitar / line / mic
    source: str = ""                # what was captured: "instrument" or a PipeWire node name
    gain_db: float = 0.0
    pan: float = 0.0                # -1 left .. +1 right
    mute: bool = False
    solo: bool = False
    eq: EQ = field(default_factory=EQ)
    offset: int = 0                 # timeline frame of the file's first frame (a loop track: rotation)
    frames: int = 0
    created: str = ""
    comp: str = "off"               # insert compressor: off / gentle / medium / hard / limit
    send_echo: float = 0.0          # % of the track into the shared echo
    send_reverb: float = 0.0        # % of the track into the shared reverb
    bus: str = "master"             # master | a | b
    fx: list = field(default_factory=list)   # insert chain, in order: [{"type": "chorus", "on": True, ...}]

    @property
    def end(self) -> int:
        return self.offset + self.frames

    @property
    def instrument_label(self) -> str:
        return INSTRUMENT_LABELS.get(self.instrument, self.instrument.title())

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Track":
        t = cls(id=str(d.get("id") or uuid.uuid4().hex[:8]), name=str(d.get("name") or "Track"),
                file=str(d.get("file") or ""), instrument=str(d.get("instrument") or "drums"),
                source=str(d.get("source") or ""), gain_db=float(clamp(float(d.get("gain_db", 0.0) or 0.0), -40, 12)),
                pan=float(clamp(float(d.get("pan", 0.0) or 0.0), -1, 1)), mute=bool(d.get("mute", False)),
                solo=bool(d.get("solo", False)), eq=EQ.from_dict(d.get("eq")),
                offset=int(d.get("offset", 0) or 0), frames=max(0, int(d.get("frames", 0) or 0)),
                created=str(d.get("created") or ""),
                comp=str(d.get("comp") or "off") if str(d.get("comp") or "off") in COMPRESSOR_PRESETS or d.get("comp") in (None, "off") else "off",
                send_echo=float(clamp(float(d.get("send_echo", 0.0) or 0.0), 0.0, 100.0)),
                send_reverb=float(clamp(float(d.get("send_reverb", 0.0) or 0.0), 0.0, 100.0)),
                bus=str(d.get("bus") or "master") if d.get("bus") in ("master", "a", "b", None) else "master",
                fx=clean_fx(d.get("fx")))
        return t


@dataclass
class Song:
    folder: Path
    title: str
    mode: str = "loop"              # loop (fixed bars, repeats) | song (free length, trimmed afterwards)
    bpm: float = 100.0
    beats_per_bar: int = 4
    beat_unit: int = 4
    measures: int = 2
    start: int = 0                  # trim: first timeline frame that counts (song mode)
    end: int = 0                    # trim: frame after the last one that counts (0 = longest track)
    tracks: list = field(default_factory=list)
    master: dict = field(default_factory=default_master)
    buses: dict = field(default_factory=default_buses)
    starred: bool = False
    created: str = ""
    updated: str = ""
    notes: str = ""
    rate: int = RATE

    # ---- timeline ----------------------------------------------------------
    @property
    def id(self) -> str:
        return self.folder.name

    @property
    def is_loop(self) -> bool:
        return self.mode == "loop"

    @property
    def cycle_frames(self) -> int:
        return loop_frames(self.bpm, self.beats_per_bar, self.measures, self.rate)

    @property
    def bar_frames(self) -> int:
        return loop_frames(self.bpm, self.beats_per_bar, 1, self.rate)

    def length(self) -> int:
        """Frames of the piece: one cycle for a loop, the trimmed span (or the longest track) for a song."""
        if self.is_loop:
            return self.cycle_frames
        last = max((t.end for t in self.tracks), default=0)
        end = min(self.end, last) if self.end else last
        return max(0, end - self.start)

    def duration(self) -> str:
        return fmt_duration(self.length(), self.rate)

    def path_of(self, track: Track) -> Path:
        return self.folder / track.file

    # ---- tracks ------------------------------------------------------------
    def get(self, track_id: str) -> Track | None:
        return next((t for t in self.tracks if t.id == track_id), None)

    def any_solo(self) -> bool:
        return any(t.solo for t in self.tracks)

    def audible(self, track: Track) -> bool:
        return not track.mute and (track.solo or not self.any_solo())

    def next_track_name(self, instrument: str) -> str:
        base = INSTRUMENT_LABELS.get(instrument, instrument.title() or "Track")
        names = {t.name for t in self.tracks}
        n = 1 + sum(1 for t in self.tracks if t.instrument == instrument)
        while f"{base} {n}" in names:
            n += 1
        return f"{base} {n}"

    def new_track_file(self, name: str) -> str:
        used = {t.file for t in self.tracks}
        n = len(self.tracks) + 1
        while True:
            cand = f"{n:02d}-{slugify(name)}.wav"
            if cand not in used and not (self.folder / cand).exists():
                return cand
            n += 1

    def add_track(self, name: str | None, file: str, instrument: str = "drums", source: str = "",
                  offset: int = 0, frames: int = 0, track_id: str | None = None) -> Track:
        if len(self.tracks) >= MAX_TRACKS:
            raise TracksFull(f"{MAX_TRACKS} tracks is the maximum")
        t = Track(id=track_id or uuid.uuid4().hex[:8], name=name or self.next_track_name(instrument), file=file,
                  instrument=instrument, source=source, offset=offset, frames=frames, created=now_iso())
        self.tracks.append(t)
        self.touch()
        return t

    def remove_track(self, track_id: str, delete_file: bool = True) -> bool:
        t = self.get(track_id)
        if t is None:
            return False
        self.tracks.remove(t)
        if delete_file:
            try:
                self.path_of(t).unlink()
            except OSError:
                pass
        self.touch()
        return True

    def move_track(self, track_id: str, delta: int) -> None:
        t = self.get(track_id)
        if t is None:
            return
        i = self.tracks.index(t)
        j = clamp(i + delta, 0, len(self.tracks) - 1)
        self.tracks.insert(j, self.tracks.pop(i))
        self.touch()

    # ---- persistence -------------------------------------------------------
    def touch(self) -> None:
        self.updated = now_iso()

    def to_dict(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if k not in ("folder", "tracks")}
        d["tracks"] = [t.to_dict() for t in self.tracks]
        d["format"] = 1
        return d

    def save(self) -> Path:
        self.folder.mkdir(parents=True, exist_ok=True)
        if not self.created:
            self.created = now_iso()
        if not self.updated:
            self.updated = self.created
        tmp = self.folder / (SONG_FILE + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")
        os.replace(tmp, self.folder / SONG_FILE)
        return self.folder / SONG_FILE

    @classmethod
    def load(cls, folder: str | Path) -> "Song":
        folder = Path(folder)
        d = json.loads((folder / SONG_FILE).read_text(encoding="utf-8"))
        song = cls(folder=folder, title=str(d.get("title") or folder.name), mode=str(d.get("mode") or "loop"),
                   bpm=float(d.get("bpm", 100.0) or 100.0), beats_per_bar=int(d.get("beats_per_bar", 4) or 4),
                   beat_unit=int(d.get("beat_unit", 4) or 4), measures=int(d.get("measures", 2) or 2),
                   start=max(0, int(d.get("start", 0) or 0)), end=max(0, int(d.get("end", 0) or 0)),
                   tracks=[Track.from_dict(t) for t in d.get("tracks", [])],
                   master={**DEFAULT_MASTER, **(d.get("master") or {})},
                   buses={k: {**DEFAULT_BUS, "name": f"Bus {k.upper()}", **((d.get("buses") or {}).get(k) or {})} for k in BUS_KEYS},
                   starred=bool(d.get("starred", False)),
                   created=str(d.get("created") or ""), updated=str(d.get("updated") or ""),
                   notes=str(d.get("notes") or ""), rate=int(d.get("rate", RATE) or RATE))
        if song.mode not in ("loop", "song"):
            song.mode = "loop"
        return song


# --------------------------------------------------------------------------- #
# the library of recordings
# --------------------------------------------------------------------------- #
def recordings_dir(settings: dict | None = None) -> Path:
    d = library.library_dir(settings) / RECORDINGS_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_song(settings: dict | None, title: str | None = None, mode: str = "loop", bpm: float = 100.0,
             beats_per_bar: int = 4, beat_unit: int = 4, measures: int = 2) -> Song:
    root = recordings_dir(settings)
    stamp = _dt.datetime.now()
    if not title:
        n = 1 + sum(1 for p in root.iterdir() if (p / SONG_FILE).exists())
        title = f"Demo {n}"
    base = f"{stamp:%Y%m%d-%H%M%S}-{slugify(title)[:40]}"
    folder, k = root / base, 2
    while folder.exists():
        folder, k = root / f"{base}-{k}", k + 1
    song = Song(folder=folder, title=title, mode=mode, bpm=float(bpm), beats_per_bar=beats_per_bar,
                beat_unit=beat_unit, measures=measures)
    song.save()
    return song


def list_songs(settings: dict | None = None) -> list[Song]:
    """Starred first, then newest first."""
    out = []
    root = recordings_dir(settings)
    for p in root.iterdir():
        if (p / SONG_FILE).exists():
            try:
                out.append(Song.load(p))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                log.warning("recording %s unreadable: %s", p.name, exc)
    def newest(s: Song):
        try:
            mtime = (s.folder / SONG_FILE).stat().st_mtime_ns
        except OSError:
            mtime = 0
        return (s.updated or s.created, mtime, s.folder.name)

    starred = sorted([s for s in out if s.starred], key=newest, reverse=True)
    rest = sorted([s for s in out if not s.starred], key=newest, reverse=True)
    return starred + rest


def delete_song(song: Song) -> None:
    """Remove the piece's folder. Read-only files and a lingering Export folder do not stop it."""
    def on_error(func, path, _exc):
        try:
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass
    try:
        shutil.rmtree(song.folder, onexc=on_error)          # Python 3.12+
    except TypeError:
        shutil.rmtree(song.folder, onerror=lambda f, p, e: on_error(f, p, e))
    except OSError as exc:
        log.warning("delete %s: %s", song.folder, exc)


def song_size_bytes(song: Song) -> int:
    return sum(p.stat().st_size for p in song.folder.rglob("*") if p.is_file())


# --------------------------------------------------------------------------- #
# per-track DSP: gain, pan, EQ
# --------------------------------------------------------------------------- #
def db_to_gain(db: float) -> float:
    return float(10.0 ** (float(db) / 20.0))


def pan_gains(pan: float) -> tuple[float, float]:
    """Balance law: the centre is unity, turning towards one side only lowers the other (never louder)."""
    pan = clamp(float(pan), -1.0, 1.0)
    if pan <= 0:
        return 1.0, 1.0 + pan
    return 1.0 - pan, 1.0


def _shelf(kind: str, hz: float, db: float, rate: int) -> list[float]:
    A = 10.0 ** (db / 40.0)
    w0 = 2.0 * math.pi * hz / rate
    cs, sn = math.cos(w0), math.sin(w0)
    alpha = sn / 2.0 * math.sqrt(2.0)
    sa = 2.0 * math.sqrt(A) * alpha
    if kind == "low":
        b0 = A * ((A + 1) - (A - 1) * cs + sa)
        b1 = 2 * A * ((A - 1) - (A + 1) * cs)
        b2 = A * ((A + 1) - (A - 1) * cs - sa)
        a0 = (A + 1) + (A - 1) * cs + sa
        a1 = -2 * ((A - 1) + (A + 1) * cs)
        a2 = (A + 1) + (A - 1) * cs - sa
    else:
        b0 = A * ((A + 1) + (A - 1) * cs + sa)
        b1 = -2 * A * ((A - 1) + (A + 1) * cs)
        b2 = A * ((A + 1) + (A - 1) * cs - sa)
        a0 = (A + 1) - (A - 1) * cs + sa
        a1 = 2 * ((A - 1) - (A + 1) * cs)
        a2 = (A + 1) - (A - 1) * cs - sa
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def _peak(hz: float, db: float, q: float, rate: int) -> list[float]:
    A = 10.0 ** (db / 40.0)
    w0 = 2.0 * math.pi * hz / rate
    cs, sn = math.cos(w0), math.sin(w0)
    alpha = sn / (2.0 * q)
    b0, b1, b2 = 1 + alpha * A, -2 * cs, 1 - alpha * A
    a0, a1, a2 = 1 + alpha / A, -2 * cs, 1 - alpha / A
    return [b0 / a0, b1 / a0, b2 / a0, 1.0, a1 / a0, a2 / a0]


def eq_sos(eq: EQ, rate: int = RATE):
    """Second-order sections for the 3-band EQ, or None when flat (or scipy is missing)."""
    if eq is None or eq.is_flat() or sosfilt is None or np is None:
        return None
    rows = []
    if eq.low:
        rows.append(_shelf("low", EQ_LOW_HZ, eq.low, rate))
    if eq.mid:
        rows.append(_peak(EQ_MID_HZ, eq.mid, 0.8, rate))
    if eq.high:
        rows.append(_shelf("high", EQ_HIGH_HZ, eq.high, rate))
    return np.asarray(rows, dtype=np.float64)


class TrackDSP:
    """Gain, pan and EQ for one track, with filter state so blocks join seamlessly."""

    def __init__(self, track: Track, rate: int = RATE):
        _need_np()
        self.rate = rate
        self.update(track)

    def update(self, track: Track) -> None:
        self.gain = (np.asarray(pan_gains(track.pan), dtype=np.float32) * db_to_gain(track.gain_db)).astype(np.float32)
        sos = eq_sos(track.eq, self.rate)
        if sos is None:
            self.sos, self.zi = None, None
        else:
            if getattr(self, "sos", None) is None or self.sos.shape != sos.shape:
                self.zi = np.zeros((sos.shape[0], 2, 2))
            self.sos = sos

    def process(self, x):
        y = np.asarray(x, dtype=np.float32) * self.gain
        if self.sos is not None:
            y, self.zi = sosfilt(self.sos, y, axis=0, zi=self.zi)
            y = y.astype(np.float32, copy=False)
        return y


def read_span(data, start: int, n: int):
    """data[start:start+n] as float32 (frames x 2), zero-padded where the range leaves the file."""
    out = np.zeros((n, 2), dtype=np.float32)
    total = len(data)
    a, b = max(0, start), min(total, start + n)
    if b > a:
        seg = np.asarray(data[a:b], dtype=np.float32)
        if seg.ndim == 1:
            seg = seg[:, None]
        if seg.shape[1] == 1:
            seg = np.repeat(seg, 2, axis=1)
        out[a - start: a - start + (b - a)] = seg[:, :2]
    return out


def track_block(track: Track, data, pos: int, n: int, cycle: int = 0):
    """Timeline frames [pos, pos+n) of a track. A loop (cycle > 0) wraps at the cycle length and the track's
    offset rotates it (a nudge of +10 ms moves the whole loop later, its tail coming round to the front)."""
    if not cycle:
        return read_span(data, pos - track.offset, n)
    total = len(data)
    idx = (np.arange(pos, pos + n) - track.offset) % cycle
    out = np.zeros((n, 2), np.float32)
    valid = idx < total
    if valid.any():
        seg = np.asarray(data[idx[valid]], dtype=np.float32)
        if seg.ndim == 1:
            seg = seg[:, None]
        if seg.shape[1] == 1:
            seg = np.repeat(seg, 2, axis=1)
        out[valid] = seg[:, :2]
    return out


# --------------------------------------------------------------------------- #
# master effects (offline, block by block, stateful)
# --------------------------------------------------------------------------- #
def clean_fx(items) -> list[dict]:
    """A chain as it is saved: known types only, every parameter present and inside its range, at most MAX_FX."""
    out: list[dict] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        t = str(it.get("type", ""))
        if t not in FX_DEFAULTS:
            continue
        d: dict = {"type": t, "on": bool(it.get("on", True))}
        for k, dv in FX_DEFAULTS[t].items():
            v = it.get(k, dv)
            if k == "kind":
                d[k] = str(v) if str(v) in COMPRESSOR_PRESETS else "medium"
            else:
                lo, hi = FX_RANGES[k]
                try:
                    d[k] = float(clamp(float(v), lo, hi))
                except (TypeError, ValueError):
                    d[k] = float(dv)
        out.append(d)
    return out[:MAX_FX]


def describe_fx(items) -> str:
    parts = [FX_LABEL[it["type"]] + ("" if it.get("on", True) else " (off)") for it in clean_fx(items)]
    return " · ".join(parts)


def _frac_read(seg, idx):
    """seg[idx] with linear interpolation between samples; seg (L x 2), idx (n,) floats inside [0, L-1]."""
    i0 = np.floor(idx).astype(np.int64)
    i0 = np.clip(i0, 0, len(seg) - 1)
    i1 = np.minimum(i0 + 1, len(seg) - 1)
    f = (idx - i0)[:, None].astype(np.float32)
    return seg[i0] * (1.0 - f) + seg[i1] * f


class ModDelay:
    """A delay line swept by an LFO: the chorus (two voices a quarter turn apart, no feedback, the right channel a
    little behind the left for width) and the flanger (one short voice with feedback). Block by block, with the
    line's history kept, so blocks join without a seam; with feedback the block is walked in chunks no longer than
    the shortest delay, so every read lands before the chunk it is in."""

    def __init__(self, rate: int, kind: str, params: dict):
        self.rate = rate
        self.kind = kind
        self.phase = 0.0
        self.set(params)
        self.hist = np.zeros((self.max_delay + 8, 2), np.float32)

    def set(self, params: dict) -> None:
        self.lfo_hz = float(clamp(params.get("rate", 0.5), 0.05, 5.0))
        depth = float(clamp(params.get("depth", 50.0), 0.0, 100.0)) / 100.0
        self.mix = float(clamp(params.get("mix", 50.0), 0.0, 100.0)) / 100.0
        if self.kind == "chorus":
            self.base = 0.012 * self.rate                      # 12 ms
            self.depth = (0.002 + 0.008 * depth) * self.rate     # 2..10 ms of sweep
            self.feedback = 0.0
            self.voices = (0.0, np.pi / 2)
            self.spread = np.pi / 3                              # the right channel's LFO lags
        else:                                                    # flanger
            self.base = 0.0012 * self.rate                     # 1.2 ms
            self.depth = (0.0005 + 0.005 * depth) * self.rate    # 0.5..5.5 ms of sweep
            self.feedback = float(clamp(params.get("feedback", 40.0), 0.0, 90.0)) / 100.0
            self.voices = (0.0,)
            self.spread = 0.0
        self.max_delay = int(self.base + self.depth) + 2
        hist = getattr(self, "hist", None)
        if hist is not None and len(hist) < self.max_delay + 8:
            pad = np.zeros((self.max_delay + 8 - len(hist), 2), np.float32)
            self.hist = np.concatenate([pad, hist])

    def _delays(self, n: int):
        """(voices x n x 2) delays in samples for this block; advances the LFO."""
        ph = self.phase + 2.0 * np.pi * self.lfo_hz * np.arange(n) / self.rate
        out = np.empty((len(self.voices), n, 2), np.float64)
        for v, off in enumerate(self.voices):
            out[v, :, 0] = self.base + self.depth * (0.5 + 0.5 * np.sin(ph + off))
            out[v, :, 1] = self.base + self.depth * (0.5 + 0.5 * np.sin(ph + off + self.spread))
        self.phase = float((ph[-1] + 2.0 * np.pi * self.lfo_hz / self.rate) % (2.0 * np.pi))
        return out

    def process(self, x):
        x = np.asarray(x, dtype=np.float32)
        n = len(x)
        if n == 0:
            return x
        d = self._delays(n)
        M = len(self.hist)
        if self.feedback <= 0.0:
            seg = np.concatenate([self.hist, x])
            base_idx = M + np.arange(n)
            wet = np.zeros((n, 2), np.float32)
            for v in range(len(self.voices)):
                for ch in (0, 1):
                    wet[:, ch] += _frac_read(seg[:, ch:ch + 1], base_idx - d[v, :, ch])[:, 0]
            wet /= len(self.voices)
            self.hist = seg[-M:].copy()
        else:
            chunk = max(8, int(self.base) - 2)
            seg = self.hist.copy()
            wet = np.zeros((n, 2), np.float32)
            pos = 0
            while pos < n:
                m = min(chunk, n - pos)
                base_idx = len(seg) + np.arange(m)
                dd = np.zeros((m, 2), np.float32)
                for ch in (0, 1):
                    dd[:, ch] = _frac_read(seg[:, ch:ch + 1], base_idx - d[0, pos:pos + m, ch])[:, 0]
                z = x[pos:pos + m] + self.feedback * dd
                seg = np.concatenate([seg, z.astype(np.float32)])
                wet[pos:pos + m] = dd
                pos += m
            self.hist = seg[-M:].copy()
        return (x * (1.0 - self.mix) + wet * self.mix).astype(np.float32, copy=False)


class Phaser:
    """Four first-order all-pass stages swept together (300 Hz up to a few kHz), mixed with the dry signal; the
    sweep steps every 64 samples, the stages keep their state across blocks."""

    SUB = 64

    def __init__(self, rate: int, params: dict):
        self.rate = rate
        self.stages = 4
        self.zi = np.zeros((self.stages, 2, 1), np.float64)
        self.phase = 0.0
        self.set(params)

    def set(self, params: dict) -> None:
        self.lfo_hz = float(clamp(params.get("rate", 0.5), 0.05, 5.0))
        depth = float(clamp(params.get("depth", 70.0), 0.0, 100.0)) / 100.0
        self.mix = float(clamp(params.get("mix", 50.0), 0.0, 100.0)) / 100.0
        self.f_lo = 300.0
        self.f_hi = 300.0 + 400.0 + 3200.0 * depth              # 700 Hz .. 3.9 kHz at full depth

    def process(self, x):
        x = np.asarray(x, dtype=np.float32)
        n = len(x)
        if n == 0 or lfilter is None:
            return x
        wet = np.empty_like(x)
        pos = 0
        while pos < n:
            m = min(self.SUB, n - pos)
            f = self.f_lo * (self.f_hi / self.f_lo) ** (0.5 + 0.5 * np.sin(self.phase))
            t = np.tan(np.pi * min(f, self.rate * 0.45) / self.rate)
            a = (t - 1.0) / (t + 1.0)
            b, aa = np.array([a, 1.0]), np.array([1.0, a])
            seg = x[pos:pos + m].astype(np.float64)
            for s in range(self.stages):
                for ch in (0, 1):
                    seg[:, ch], self.zi[s, ch] = lfilter(b, aa, seg[:, ch], zi=self.zi[s, ch])
            wet[pos:pos + m] = seg
            self.phase = float((self.phase + 2.0 * np.pi * self.lfo_hz * m / self.rate) % (2.0 * np.pi))
            pos += m
        return (x * (1.0 - self.mix) + wet * self.mix).astype(np.float32, copy=False)


class EqInsert:
    """The three-band EQ as an insert (the same curves as a track's own EQ), with filter state."""

    def __init__(self, rate: int, params: dict):
        self.rate = rate
        self.sos = None
        self.zi = None
        self.set(params)

    def set(self, params: dict) -> None:
        sos = eq_sos(EQ.from_dict(params), self.rate)
        if sos is None:
            self.sos, self.zi = None, None
            return
        if self.sos is None or self.sos.shape != sos.shape:
            self.zi = np.zeros((sos.shape[0], 2, 2))
        self.sos = sos

    def process(self, x):
        if self.sos is None or sosfilt is None:
            return x
        y, self.zi = sosfilt(self.sos, np.asarray(x, dtype=np.float32), axis=0, zi=self.zi)
        return y.astype(np.float32, copy=False)


class FxChain:
    """An ordered chain of inserts for one track, bus or the master: items in, audio through. update() keeps the
    state of the units that did not change (the chorus keeps its sweep, the EQ its filters)."""

    def __init__(self, items, rate: int = RATE):
        self.rate = rate
        self.items: list[dict] = []
        self.units: list = []
        self.update(items)

    def _make(self, it: dict):
        t = it["type"]
        params = {k: v for k, v in it.items() if k not in ("type", "on")}
        if t in ("chorus", "flanger"):
            return ModDelay(self.rate, t, params)
        if t == "phaser":
            return Phaser(self.rate, params)
        if t == "eq":
            return EqInsert(self.rate, params)
        if t == "comp":
            return Compressor(it.get("kind", "medium"), self.rate)
        return None

    def update(self, items) -> None:
        new = clean_fx(items)
        units = []
        for i, it in enumerate(new):
            old = self.items[i] if i < len(self.items) else None
            unit = self.units[i] if i < len(self.units) else None
            if old is not None and unit is not None and old["type"] == it["type"]:
                params = {k: v for k, v in it.items() if k not in ("type", "on")}
                if it["type"] == "comp":
                    if old.get("kind") != it.get("kind"):
                        unit = Compressor(it.get("kind", "medium"), self.rate)
                elif hasattr(unit, "set"):
                    unit.set(params)
                units.append(unit)
            else:
                units.append(self._make(it))
        self.items, self.units = new, units

    @property
    def active(self) -> bool:
        return any(it.get("on", True) and u is not None for it, u in zip(self.items, self.units))

    def process(self, x):
        for it, u in zip(self.items, self.units):
            if u is not None and it.get("on", True):
                x = u.process(x)
        return x


class Compressor:
    HOP = 64

    def __init__(self, kind: str, rate: int = RATE):
        thr, ratio, att, rel, makeup = COMPRESSOR_PRESETS[kind]
        self.thr, self.ratio, self.makeup = thr, ratio, db_to_gain(makeup)
        self.a_att = math.exp(-self.HOP / (rate * att))
        self.a_rel = math.exp(-self.HOP / (rate * rel))
        self.g = 1.0

    def process(self, x):
        n = len(x)
        if n == 0:
            return x
        pad = (-n) % self.HOP
        peaks = np.abs(x).max(axis=1)
        if pad:
            peaks = np.concatenate([peaks, np.zeros(pad, np.float32)])
        hop_peak = peaks.reshape(-1, self.HOP).max(axis=1)
        level_db = 20.0 * np.log10(hop_peak + 1e-9)
        over = np.maximum(0.0, level_db - self.thr)
        target = 10.0 ** (-(over * (1.0 - 1.0 / self.ratio)) / 20.0)
        gains = np.empty(len(target))
        g = self.g
        for i, t in enumerate(target):
            a = self.a_att if t < g else self.a_rel
            g = a * g + (1.0 - a) * t
            gains[i] = g
        self.g = g
        centres = np.arange(len(gains)) * self.HOP + self.HOP / 2.0
        curve = np.interp(np.arange(n), np.concatenate([[-self.HOP / 2.0], centres]),
                          np.concatenate([[gains[0] if len(gains) else 1.0], gains]))
        return (x * (curve * self.makeup)[:, None]).astype(np.float32)

    @property
    def tail(self) -> int:
        return 0


class Echo:
    def __init__(self, kind: str, time_ms: float, feedback_pct: float, mix_pct: float, rate: int = RATE):
        self.kind = kind
        if kind == "slapback":
            time_ms, feedback_pct = 120.0, min(feedback_pct, 15.0)
        self.D = max(8, int(rate * clamp(float(time_ms), 20.0, 2000.0) / 1000.0))
        self.fb = clamp(float(feedback_pct) / 100.0, 0.0, 0.9)
        self.mix = clamp(float(mix_pct) / 100.0, 0.0, 1.0)
        self.damp = 0.6 if kind == "tape" else 0.0
        self.buf = np.zeros((self.D, 2), np.float32)
        self.idx = 0
        self.lp = np.zeros((1, 2))

    def wet(self, x):
        """The echo of x alone (100 % wet); for the send bus."""
        n = len(x)
        wet = np.empty((n, 2), np.float32)
        i = 0
        while i < n:
            m = min(n - i, self.D - self.idx)
            delayed = self.buf[self.idx: self.idx + m].copy()
            wet[i: i + m] = delayed
            fb_in = delayed
            if self.damp and lfilter is not None:
                fb_in, self.lp = lfilter([1.0 - self.damp], [1.0, -self.damp], delayed, axis=0, zi=self.lp)
                fb_in = fb_in.astype(np.float32)
            if self.kind == "tape":
                fb_in = np.tanh(fb_in * 1.5) / 1.5
            if self.kind == "pingpong":
                fb_in = fb_in[:, ::-1]
            self.buf[self.idx: self.idx + m] = x[i: i + m] + fb_in * self.fb
            self.idx = (self.idx + m) % self.D
            i += m
        return wet

    def process(self, x):
        return (x + self.wet(x) * self.mix).astype(np.float32)

    @property
    def tail(self) -> int:
        reps = 1 if self.fb <= 0 else min(12, int(math.log(0.01) / math.log(max(self.fb, 1e-3))) + 1)
        return self.D * reps


class Reverb:
    """Freeverb (8 combs + 4 allpasses per channel) processed in delay-sized chunks, so it is all numpy."""
    COMB = (1116, 1188, 1277, 1356, 1422, 1491, 1557, 1617)
    ALLP = (556, 441, 341, 225)
    SPREAD = 23

    def __init__(self, kind: str, decay_s: float, mix_pct: float, rate: int = RATE):
        scale, damp, pre_ms, decay_mult = REVERB_PRESETS[kind]
        self.rate = rate
        self.mix = clamp(float(mix_pct) / 100.0, 0.0, 1.0)
        self.decay = clamp(float(decay_s), 0.2, 12.0) * decay_mult
        self.damp = damp if lfilter is not None else 0.0
        k = scale * rate / 44100.0
        self.combs = []
        self.allps = []
        for ch in (0, 1):
            spread = self.SPREAD if ch else 0
            cs = []
            for d in self.COMB:
                D = max(16, int(d * k) + spread)
                fb = min(0.985, 10.0 ** (-3.0 * D / (rate * self.decay)))
                cs.append({"buf": np.zeros(D, np.float32), "idx": 0, "fb": fb, "lp": np.zeros(1)})
            self.combs.append(cs)
            self.allps.append([{"buf": np.zeros(max(8, int(d * k) + spread), np.float32), "idx": 0} for d in self.ALLP])
        P = int(rate * pre_ms / 1000.0)
        self.pre = np.zeros(max(1, P), np.float32) if P else None
        self.pre_idx = 0

    def _comb(self, c: dict, xin):
        n, D = len(xin), len(c["buf"])
        out = np.empty(n, np.float32)
        i = 0
        while i < n:
            m = min(n - i, D - c["idx"])
            sl = slice(c["idx"], c["idx"] + m)
            delayed = c["buf"][sl].copy()
            out[i: i + m] = delayed
            if self.damp:
                filt, c["lp"] = lfilter([1.0 - self.damp], [1.0, -self.damp], delayed, zi=c["lp"])
            else:
                filt = delayed
            c["buf"][sl] = xin[i: i + m] + filt * c["fb"]
            c["idx"] = (c["idx"] + m) % D
            i += m
        return out

    @staticmethod
    def _allpass(a: dict, xin):
        n, D = len(xin), len(a["buf"])
        out = np.empty(n, np.float32)
        i = 0
        while i < n:
            m = min(n - i, D - a["idx"])
            sl = slice(a["idx"], a["idx"] + m)
            delayed = a["buf"][sl].copy()
            out[i: i + m] = delayed - xin[i: i + m]
            a["buf"][sl] = xin[i: i + m] + delayed * 0.5
            a["idx"] = (a["idx"] + m) % D
            i += m
        return out

    def wet(self, x):
        """The reverb of x alone (100 % wet); for the send bus."""
        n = len(x)
        mono = (x.mean(axis=1) * 0.015).astype(np.float32)
        if self.pre is not None:
            P = len(self.pre)
            delayed = np.empty(n, np.float32)
            i = 0
            while i < n:
                m = min(n - i, P - self.pre_idx)
                sl = slice(self.pre_idx, self.pre_idx + m)
                delayed[i: i + m] = self.pre[sl]
                self.pre[sl] = mono[i: i + m]
                self.pre_idx = (self.pre_idx + m) % P
                i += m
            mono = delayed
        wet = np.empty((n, 2), np.float32)
        for ch in (0, 1):
            acc = np.zeros(n, np.float32)
            for c in self.combs[ch]:
                acc += self._comb(c, mono)
            for a in self.allps[ch]:
                acc = self._allpass(a, acc)
            wet[:, ch] = acc
        return wet * 1.5

    def process(self, x):
        return (x + self.wet(x) * self.mix).astype(np.float32)

    @property
    def tail(self) -> int:
        return int(self.rate * min(12.0, self.decay * 1.5))


class MasterChain:
    """gain -> compressor -> echo -> reverb, built from a song's master dict. Missing numpy/scipy parts are noted."""

    def __init__(self, master: dict, rate: int = RATE):
        _need_np()
        m = {**DEFAULT_MASTER, **(master or {})}
        self.gain = db_to_gain(m.get("gain_db", 0.0))
        self.stages = []
        self.notes: list[str] = []
        if m.get("compressor", "off") in COMPRESSOR_PRESETS:
            self.stages.append(Compressor(m["compressor"], rate))
        if m.get("echo", "off") != "off":
            self.stages.append(Echo(m["echo"], m.get("echo_time_ms", 380), m.get("echo_feedback", 35), m.get("echo_mix", 25), rate))
        if m.get("reverb", "off") in REVERB_PRESETS:
            self.stages.append(Reverb(m["reverb"], m.get("reverb_decay", 2.0), m.get("reverb_mix", 25), rate))
        if lfilter is None and any(isinstance(s, (Echo, Reverb)) for s in self.stages):
            self.notes.append("python3-scipy missing: echo/reverb rendered without damping")

    def process(self, x):
        y = x * self.gain if self.gain != 1.0 else x
        for s in self.stages:
            y = s.process(y)
        return y

    @property
    def tail(self) -> int:
        return max((s.tail for s in self.stages), default=0)

    @property
    def active(self) -> bool:
        return bool(self.stages) or self.gain != 1.0


def describe_master(master: dict) -> str:
    m = {**DEFAULT_MASTER, **(master or {})}
    parts = []
    if m.get("compressor", "off") != "off":
        parts.append("comp " + dict(COMPRESSOR_TYPES).get(m["compressor"], m["compressor"]))
    if m.get("echo", "off") != "off":
        parts.append(dict(ECHO_TYPES).get(m["echo"], m["echo"]) + f" {m.get('echo_mix', 25):g}%")
    if m.get("reverb", "off") != "off":
        parts.append(dict(REVERB_TYPES).get(m["reverb"], m["reverb"]) + f" {m.get('reverb_mix', 25):g}%")
    if m.get("gain_db"):
        parts.append(f"{m['gain_db']:+g} dB")
    chain = describe_fx(m.get("fx"))
    if chain:
        parts.append("chain: " + chain)
    return " · ".join(parts) if parts else "no master effects"


# --------------------------------------------------------------------------- #
# the mixer: the same code mixes live (tracks_engine) and at export
# --------------------------------------------------------------------------- #
def _echo_key(m: dict) -> tuple:
    return (m.get("echo", "off"), float(m.get("echo_time_ms", 380)), float(m.get("echo_feedback", 35)))


def _reverb_key(m: dict) -> tuple:
    return (m.get("reverb", "off"), float(m.get("reverb_decay", 2.0)))


class Mixer:
    """track -> gain/pan/EQ -> insert compressor -> its bus (A / B: gain, compressor) or straight to the master;
    echo and reverb are shared send effects (each track, bus and the whole mix can send into them);
    master -> compressor -> gain. Stateful, block by block; settings can change between blocks."""

    def __init__(self, rate: int = RATE):
        _need_np()
        self.rate = rate
        self.tracks: dict[str, dict] = {}
        self.buses = default_buses()
        self.bus_comp: dict[str, Compressor | None] = {k: None for k in BUS_KEYS}
        self.bus_chain: dict[str, FxChain] = {k: FxChain([], rate) for k in BUS_KEYS}
        self.master = default_master()
        self.master_comp: Compressor | None = None
        self.master_chain = FxChain([], rate)
        self.echo: Echo | None = None
        self.reverb: Reverb | None = None
        self.bypass_master = False
        self.set_master(DEFAULT_MASTER)

    # ---- configuration -----------------------------------------------------
    def set_track(self, tid: str, track) -> None:
        t = track if isinstance(track, Track) else Track.from_dict(dict(track, id=tid))
        e = self.tracks.get(tid)
        if e is None:
            e = {"cfg": t, "dsp": TrackDSP(t, self.rate), "comp": None, "comp_kind": "off", "chain": FxChain(t.fx, self.rate)}
            self.tracks[tid] = e
        else:
            e["cfg"] = t
            e["dsp"].update(t)
            e["chain"].update(t.fx)
        if t.comp != e["comp_kind"]:
            e["comp"] = Compressor(t.comp, self.rate) if t.comp in COMPRESSOR_PRESETS else None
            e["comp_kind"] = t.comp

    def remove_track(self, tid: str) -> None:
        self.tracks.pop(tid, None)

    def set_buses(self, buses: dict | None) -> None:
        for k in BUS_KEYS:
            b = {**self.buses.get(k, DEFAULT_BUS), **((buses or {}).get(k) or {})}
            old_kind = self.buses.get(k, {}).get("comp", "off")
            self.buses[k] = b
            if b.get("comp", "off") != old_kind or (self.bus_comp[k] is None and b.get("comp", "off") in COMPRESSOR_PRESETS):
                self.bus_comp[k] = Compressor(b["comp"], self.rate) if b.get("comp", "off") in COMPRESSOR_PRESETS else None
            self.bus_chain[k].update(b.get("fx"))

    def set_master(self, master: dict | None) -> None:
        m = {**self.master, **(master or {})}
        if self.echo is None or _echo_key(m) != _echo_key(self.master):
            self.echo = Echo(m["echo"], m.get("echo_time_ms", 380), m.get("echo_feedback", 35), 100, self.rate) if m.get("echo", "off") != "off" else None
        if self.reverb is None or _reverb_key(m) != _reverb_key(self.master):
            self.reverb = Reverb(m["reverb"], m.get("reverb_decay", 2.0), 100, self.rate) if m.get("reverb", "off") in REVERB_PRESETS else None
        if self.master_comp is None or m.get("compressor", "off") != self.master.get("compressor", "off"):
            self.master_comp = Compressor(m["compressor"], self.rate) if m.get("compressor", "off") in COMPRESSOR_PRESETS else None
        self.master_chain.update(m.get("fx"))
        self.master = m

    # ---- audio -------------------------------------------------------------
    def process(self, inputs: dict, n: int):
        """inputs: track id -> (n x 2) block (only the tracks that should sound). Returns the (n x 2) mix."""
        zeros = np.zeros((n, 2), np.float32)
        bus_sum = {k: zeros.copy() for k in BUS_KEYS}
        master = zeros.copy()
        echo_in = zeros.copy() if self.echo is not None and not self.bypass_master else None
        rev_in = zeros.copy() if self.reverb is not None and not self.bypass_master else None
        for tid, x in inputs.items():
            e = self.tracks.get(tid)
            if e is None:
                master += x
                continue
            cfg = e["cfg"]
            y = e["dsp"].process(x)
            if e["comp"] is not None:
                y = e["comp"].process(y)
            if e["chain"].active:
                y = e["chain"].process(y)
            if cfg.bus in bus_sum:
                bus_sum[cfg.bus] += y
            else:
                master += y
            if echo_in is not None and cfg.send_echo:
                echo_in += y * (cfg.send_echo / 100.0)
            if rev_in is not None and cfg.send_reverb:
                rev_in += y * (cfg.send_reverb / 100.0)
        for k in BUS_KEYS:
            b = self.buses[k]
            y = bus_sum[k]
            if not y.any():
                continue
            g = db_to_gain(b.get("gain_db", 0.0))
            if g != 1.0:
                y = y * g
            if self.bus_comp[k] is not None:
                y = self.bus_comp[k].process(y)
            if self.bus_chain[k].active:
                y = self.bus_chain[k].process(y)
            master += y
            if echo_in is not None and b.get("send_echo"):
                echo_in += y * (float(b["send_echo"]) / 100.0)
            if rev_in is not None and b.get("send_reverb"):
                rev_in += y * (float(b["send_reverb"]) / 100.0)
        if self.bypass_master:
            return master
        m = self.master
        if echo_in is not None:
            if m.get("echo_mix"):
                echo_in += master * (float(m["echo_mix"]) / 100.0)
            master = master + self.echo.wet(echo_in)
        if rev_in is not None:
            if m.get("reverb_mix"):
                rev_in += master * (float(m["reverb_mix"]) / 100.0)
            master = master + self.reverb.wet(rev_in)
        if self.master_chain.active:
            master = self.master_chain.process(master)
        if self.master_comp is not None:
            master = self.master_comp.process(master)
        g = db_to_gain(m.get("gain_db", 0.0))
        return (master * g if g != 1.0 else master).astype(np.float32, copy=False)

    def stem(self, tid: str, x):
        """One track as it sounds in the mix, dry (gain, pan, EQ, its compressor; no sends, no bus)."""
        e = self.tracks.get(tid)
        if e is None:
            return x
        y = e["dsp"].process(x)
        if e["comp"] is not None:
            y = e["comp"].process(y)
        if e["chain"].active:
            y = e["chain"].process(y)
        return y

    @property
    def tail(self) -> int:
        t = 0
        if self.echo is not None:
            t = max(t, self.echo.tail)
        if self.reverb is not None:
            t = max(t, self.reverb.tail)
        return 0 if self.bypass_master else t

    @property
    def active(self) -> bool:
        return not self.bypass_master and (self.echo is not None or self.reverb is not None or self.master_comp is not None
                                           or self.master_chain.active or self.master.get("gain_db", 0.0) != 0.0)


# --------------------------------------------------------------------------- #
# mixdown and export
# --------------------------------------------------------------------------- #
def _open_tracks(song: Song, only: list | None = None):
    opened = []
    for t in song.tracks:
        if only is not None and t not in only:
            continue
        p = song.path_of(t)
        if not p.exists() or t.frames <= 0:
            continue
        try:
            data, rate = read_wav(p)
        except (OSError, ValueError) as exc:
            log.warning("track %s unreadable: %s", t.name, exc)
            continue
        opened.append((t, data))
    return opened


def render_blocks(song: Song, tracks=None, with_master: bool = True, loop_repeats: int = 4, block: int = 32768,
                  mix_only: bool = False, start: int | None = None, end: int | None = None):
    """Yield float32 (n x 2) blocks of the mix: the trimmed song, or loop_repeats cycles of a loop, plus the
    effect tail. `tracks` limits the mix (a stem = one track); mix_only skips mute/solo logic (stems)."""
    _need_np()
    opened = _open_tracks(song, tracks)
    cycle = song.cycle_frames if song.is_loop else 0
    if start is None:
        start = 0 if song.is_loop else song.start
    if end is None:
        end = start + (cycle * max(1, loop_repeats) if song.is_loop else song.length())
    mixer = Mixer(song.rate)
    mixer.set_buses(song.buses)
    mixer.set_master(song.master)
    mixer.bypass_master = not with_master
    for t, _ in opened:
        mixer.set_track(t.id, t)
    tail = mixer.tail if with_master else 0
    block = max(256, min(block, cycle) if cycle else block)
    pos = start
    total_end = end + tail
    stem_id = opened[0][0].id if mix_only and len(opened) == 1 else None
    while pos < total_end:
        n = min(block, total_end - pos)
        inputs = {}
        live = min(n, end - pos) if pos < end else 0
        if live > 0:
            for t, data in opened:
                if not mix_only and not song.audible(t):
                    continue
                seg = track_block(t, data, pos, live, cycle)
                if live < n:
                    seg = np.concatenate([seg, np.zeros((n - live, 2), np.float32)])
                inputs[t.id] = seg
        if stem_id is not None:
            mix = mixer.stem(stem_id, inputs.get(stem_id, np.zeros((n, 2), np.float32)))
        else:
            mix = mixer.process(inputs, n)
        yield mix
        pos += n


def render_song(song: Song, out_path: str | Path, **kw) -> dict:
    """Render the mix to a float32 WAV. Returns {"path", "frames", "peak"}."""
    peak = 0.0
    with WavWriter(out_path, song.rate) as w:
        for blk in render_blocks(song, **kw):
            w.write(blk)
            if len(blk):
                peak = max(peak, float(np.abs(blk).max()))
    return {"path": Path(out_path), "frames": w.frames, "peak": peak}


def export_song(song: Song, dest: str | Path | None = None, fmt: str = "wav", stems: bool = True,
                loop_repeats: int = 4, progress=None) -> dict:
    """Mixdown (24-bit WAV or FLAC) and optional stems (24-bit WAV, with gain/pan/EQ, no master effects)
    into <song>/Export (or dest). Returns {"files": [...], "notes": [...]}. A mix that clips is scaled down."""
    _need_np()
    dest = Path(dest) if dest else song.folder / "Export"
    dest.mkdir(parents=True, exist_ok=True)
    files, notes = [], []
    base = slugify(song.title) or song.id
    tmp = dest / ".mix-float.wav"

    def report(msg):
        if progress:
            progress(msg)

    report("rendering the mix")
    res = render_song(song, tmp, with_master=True, loop_repeats=loop_repeats)
    gain = 1.0
    if res["peak"] > 0.999:
        gain = 0.99 / res["peak"]
        notes.append(f"mix was {20 * math.log10(res['peak']):.1f} dB over full scale: lowered to fit")
    data, _ = read_wav(tmp)
    blocks = (data[i: i + 65536] for i in range(0, len(data), 65536))
    if fmt == "flac" and shutil.which("ffmpeg"):
        mix24 = dest / ".mix-24.wav"
        write_pcm24(mix24, blocks, song.rate, gain=gain)
        out = dest / f"{base} - mix.flac"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mix24), "-c:a", "flac", str(out)],
                           capture_output=True, text=True)
        mix24.unlink(missing_ok=True)
        if r.returncode == 0 and out.exists():
            files.append(out)
        else:
            notes.append("ffmpeg could not write FLAC, WAV written instead")
            fmt = "wav"
            data, _ = read_wav(tmp)
            blocks = (data[i: i + 65536] for i in range(0, len(data), 65536))
    elif fmt == "flac":
        notes.append("FLAC needs ffmpeg (apt install ffmpeg); WAV written instead")
        fmt = "wav"
    if fmt == "wav":
        out = dest / f"{base} - mix.wav"
        write_pcm24(out, blocks, song.rate, gain=gain)
        files.append(out)
    del data
    tmp.unlink(missing_ok=True)
    if stems:
        for i, t in enumerate(song.tracks, 1):
            if not song.path_of(t).exists():
                continue
            report(f"stem {i}: {t.name}")
            out = dest / f"{base} - {i:02d} {slugify(t.name)}.wav"
            write_pcm24(out, render_blocks(song, tracks=[t], with_master=False, loop_repeats=loop_repeats, mix_only=True),
                        song.rate)
            files.append(out)
    (dest / "README.txt").write_text(
        f"{song.title}\n{song.duration()} · {song.bpm:g} BPM · {song.beats_per_bar}/{song.beat_unit}"
        f"{' · loop of ' + str(song.measures) + ' bars' if song.is_loop else ''}\n"
        f"master: {describe_master(song.master)}\n"
        "mix = all tracks with master effects; the numbered files are the separate tracks (gain, pan, EQ applied).\n",
        encoding="utf-8")
    return {"files": files, "notes": notes + [f"exported to {dest}"]}


__all__ = ["RATE", "MAX_TRACKS", "EQ", "Track", "Song", "TracksFull", "Mixer", "BUS_KEYS", "DEFAULT_BUS", "default_buses", "NeedsNumpy", "WavWriter", "read_wav", "wav_info",
           "write_pcm24", "loop_frames", "fmt_duration", "recordings_dir", "new_song", "list_songs", "delete_song",
           "TrackDSP", "MasterChain", "Compressor", "Echo", "Reverb", "render_blocks", "render_song", "export_song",
           "describe_master", "COMPRESSOR_TYPES", "ECHO_TYPES", "REVERB_TYPES", "DEFAULT_MASTER", "INSTRUMENT_LABELS",
           "FX_TYPES", "FX_LABEL", "FX_DEFAULTS", "FX_RANGES", "clean_fx", "describe_fx", "FxChain", "ModDelay", "Phaser", "EqInsert"]
