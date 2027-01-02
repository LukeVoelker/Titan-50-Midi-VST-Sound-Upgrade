"""
SoundJam - "kill & swap" audio engine manager.

Only one sound engine runs at a time (4 GB RAM). Loading a preset:

    1. SIGTERM the running engine's process group, SIGKILL after a grace period
    2. spawn the new engine with PIPEWIRE_LATENCY=<frames>/<rate>
       (+ an optional effects chain: `carla-rack -n chain.carxp`, headless)
    3. poll `pw-dump` until the processes' JACK ports exist (matched by PID,
       so client names do not matter)
    4. pw-link   SoundJam_MIDI_Out        -> engine MIDI input
                 [audio source]         -> engine audio input      (guitar presets)
                 engine audio outputs   -> [fx chain] -> chosen sink (Titan 50 USB / 3.5 mm)
    5. keep watching: relink after USB re-plugs, restart a crashed engine

Supported engines (kits.json "engine"):
    sfizz       sfizz_jack <file.sfz>
    drumgizmo   drumgizmo -i jackmidi -I midimap=.. -o jackaudio [-s -S limit=..] <kit.xml>
    fluidsynth  fluidsynth -a jack -m jack <file.sf2>
    carla       carla-single native <lv2|vst2|vst3|clap> <uri|file>   (yabridge .so/.vst3 too)
    carla-rack  carla-rack -n <project.carxp>   (a whole plugin chain, e.g. guitar pedals)
    custom      any command line you like ("command": [...])

Preset options handled here:
    "fx":       "<chain name>" or "/path/chain.carxp" - effects inserted after the engine
    "audio_in": "guitar" | "titan" | "<regex>"         - route a capture device into the engine
    "audio_out": {"left": [...], "right": [...]}      - override the stereo mix-down
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from PySide6.QtCore import QObject, Signal

import carla_state
import fxchain
import pipewire as pw
import recovery
from config import (CARLA_STATE_DIR, DEMO, ENGINE_CLIENT_NAME, MIDI_PORT_NAME, carla_state_dir,
                    expand_path, find_chain, save_settings)

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None

log = logging.getLogger("soundjam.engine")

# Simulation hook: run engines as `python <script> <engine> <args...>` (tests/sim/fake_engine.py)
SIM_ENGINES = os.environ.get("SOUNDJAM_SIM_ENGINES")


EXTRA_BIN_DIRS = ("/usr/local/bin", os.path.expanduser("~/.local/bin"), os.path.expanduser("~/bin"), "/opt/soundjam/bin",
                  "/snap/bin", "/usr/bin", "/usr/local/lib/sfizz", os.path.expanduser("~/sfizz/build/clients"))


def find_binary(name: str) -> str | None:
    """Like shutil.which, but also looks where setup.sh and hand installs put things (the kiosk session's PATH
    is systemd's, which has been seen without /usr/local/bin after an upgrade)."""
    if os.path.isabs(name):
        return name if os.access(name, os.X_OK) else None
    exe = shutil.which(name)
    if exe:
        return exe
    for d in EXTRA_BIN_DIRS:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def resolve_argv(argv: list[str]) -> list[str] | None:
    """Absolute path for argv[0] (or the simulator wrapper); None if not installed."""
    if SIM_ENGINES:
        return [sys.executable, SIM_ENGINES, *argv]
    exe = find_binary(argv[0])
    if exe is None:
        return None
    return [exe, *argv[1:]]


class EngineState(str, Enum):
    IDLE = "idle"
    STOPPING = "stopping"
    STARTING = "starting"
    LOADING = "loading"          # process up, waiting for its ports
    PATCHING = "patching"
    RUNNING = "running"
    FAILED = "failed"
    RESTARTING_AUDIO = "restarting audio"

    @property
    def busy(self) -> bool:
        return self in (EngineState.STOPPING, EngineState.STARTING, EngineState.LOADING,
                        EngineState.PATCHING, EngineState.RESTARTING_AUDIO)


@dataclass
class EngineStatus:
    state: EngineState = EngineState.IDLE
    kit_id: str | None = None
    kit_name: str = ""
    engine: str = ""
    detail: str = ""
    sink_name: str = ""
    pid: int | None = None
    since: float = field(default_factory=time.monotonic)
    warning: str = ""
    fx: str = ""                 # active effects chain name ("" = none)

    def copy(self) -> "EngineStatus":
        return EngineStatus(**self.__dict__)


# --------------------------------------------------------------------------- #
# command building
# --------------------------------------------------------------------------- #

class KitError(RuntimeError):
    pass


_PLUGIN_FORMATS = {".so": "vst2", ".vst3": "vst3", ".clap": "clap", ".dll": "vst2"}


def guess_plugin_format(path: str) -> str:
    if "://" in path or path.startswith("urn:"):
        return "lv2"
    p = Path(path)
    if p.suffix.lower() == ".lv2":
        return "lv2"
    return _PLUGIN_FORMATS.get(p.suffix.lower(), "vst2")


_SIZE_CACHE: dict[str, tuple[float, int]] = {}


def folder_size_mb(folder: Path) -> int:
    """Size of a sample folder in MB (stat only, cached for ten minutes)."""
    key = str(folder)
    now = time.monotonic()
    hit = _SIZE_CACHE.get(key)
    if hit and now - hit[0] < 600:
        return hit[1]
    total = 0
    try:
        for root, _dirs, files in os.walk(folder):
            for f in files:
                try:
                    total += (Path(root) / f).stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    mb = total // (1024 * 1024)
    _SIZE_CACHE[key] = (now, mb)
    return mb


def kit_fits_in_ram(folder: Path, below_mb: int) -> bool:
    """A DrumGizmo kit loads whole (no streaming) when its folder is small enough and that much memory is free."""
    size = folder_size_mb(folder)
    if size <= 0 or size > below_mb:
        return False
    try:
        import prewarm
        free_mb = prewarm.mem_available() // (1024 * 1024)
    except Exception:  # noqa: BLE001
        free_mb = 0
    return free_mb == 0 or free_mb > size * 1.4 + 400


def find_drumgizmo_midimap(kit_xml: Path) -> Path | None:
    """DrumGizmo kits ship a midimap next to the kit xml, named inconsistently."""
    folder = kit_xml.parent
    candidates = sorted(folder.glob("*.xml"), key=lambda p: p.name.lower())
    maps = [c for c in candidates if "midimap" in c.name.lower() and c != kit_xml]
    if not maps:
        maps = [c for c in folder.rglob("*.xml") if "midimap" in c.name.lower()]
    if not maps:
        return None
    gm = [m for m in maps if "gm" in m.name.lower() or "general" in m.name.lower()]
    return (gm or maps)[0]


def kit_kind(kit: dict | None) -> str:
    """drums | keys | guitar: which block-size row a preset follows (anything that takes the guitar in is guitar)."""
    if not kit:
        return "drums"
    if kit.get("audio_in"):
        return "guitar"
    t = str(kit.get("type", "drums")).lower()
    return t if t in ("drums", "keys", "guitar") else "drums"


def auto_latency(kind: str, settings: dict) -> int:
    """What "auto" means for an instrument: the base latency, raised on a small CPU (SMALL_CPU_LATENCY) where
    samplers, amp simulators and neural captures cannot keep 2.7 ms blocks; drums stay tight."""
    from config import SMALL_CPU_LATENCY, small_cpu
    frames = int(settings.get("latency_frames", 128))
    if small_cpu():
        frames = max(frames, int(SMALL_CPU_LATENCY.get(kind, frames)))
    return frames


def effective_latency(kit: dict | None, settings: dict) -> int:
    """The block size a preset runs at: its instrument's row (Settings -> Drums / Keys / Guitar block size; "auto" =
    auto_latency), raised by the preset's own floor ("latency" in kits.json) and by what it was stepped up to by
    itself (latency_by_kit: dropouts, a rig too heavy for this computer). One of LATENCY_CHOICES."""
    from config import LATENCY_CHOICES
    frames = int(settings.get("latency_frames", 128))
    if kit:
        kind = kit_kind(kit)
        v = (settings.get("latency_by_type") or {}).get(kind, "auto")
        if v in (None, "", "auto"):
            frames = auto_latency(kind, settings)
        else:
            try:
                frames = int(v)
            except (TypeError, ValueError):
                frames = auto_latency(kind, settings)
        try:
            frames = max(frames, int(kit.get("latency") or 0))
        except (TypeError, ValueError):
            pass
        frames = max(frames, int((settings.get("latency_by_kit") or {}).get(str(kit.get("name", "")), 0) or 0))
    return next((c for c in sorted(LATENCY_CHOICES) if c >= frames), max(LATENCY_CHOICES))


ENGINE_NICE = -5       # engines run this much below the UI's own priority (the service is at -5): a plugin's helper
                       # threads (convolution tails, model loading) come before screen drawing and polling


def base_env(settings: dict, show_ui: bool = False, latency: int | None = None) -> dict:
    latency = int(latency or settings.get("latency_frames", 128))
    rate = int(settings.get("sample_rate", 48000))
    env = dict(os.environ)
    env["PIPEWIRE_LATENCY"] = f"{latency}/{rate}"
    env.setdefault("PIPEWIRE_QUANTUM", f"{latency}/{rate}")
    env["JACK_NO_START_SERVER"] = "1"
    # Engines never need a display; hiding it stops plugin GUIs from popping
    # over the kiosk UI. Carla presets can opt in with show_ui.
    if not show_ui:
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        # Carla puts DISPLAY=:0 back by itself when it is unset (which is why the Cage kiosk has no Xwayland any
        # more: setup.sh); Qt's offscreen platform keeps the engines' own windows off the compositor too
        env["QT_QPA_PLATFORM"] = "offscreen"
    home = str(Path.home())
    env.setdefault("LV2_PATH", f"{home}/.lv2:/usr/lib/lv2:/usr/local/lib/lv2:/usr/lib/x86_64-linux-gnu/lv2")
    env.setdefault("VST_PATH", f"{home}/.vst:{home}/.vst/yabridge:/usr/lib/vst:/usr/local/lib/vst:/usr/lib/x86_64-linux-gnu/vst")
    env.setdefault("VST3_PATH", f"{home}/.vst3:{home}/.vst3/yabridge:/usr/lib/vst3:/usr/local/lib/vst3")
    env.setdefault("CLAP_PATH", f"{home}/.clap:/usr/lib/clap:/usr/local/lib/clap")
    return env


def resolve_glob(path: str | None) -> str | None:
    """Allow wildcards in preset paths ("~/drumkits/DRSKit*/DRSKit.xml"): first match wins."""
    if path is None or "://" in path or not any(ch in path for ch in "*?["):
        return path
    import glob
    matches = sorted(glob.glob(path))
    if not matches:
        raise KitError(f"no file matches {path}")
    return matches[0]


def build_command(kit: dict, settings: dict, show_ui: bool = False) -> tuple[list[str], dict, str | None]:
    """Return (argv, environment, cwd) for the preset's engine. Raises KitError."""
    engine = kit["engine"]
    extra = [str(expand_path(a)) for a in kit.get("extra_args", [])]
    path = resolve_glob(expand_path(kit.get("path")))
    env = base_env(settings, show_ui, effective_latency(kit, settings))
    for k, v in (kit.get("env") or {}).items():
        env[str(k)] = str(expand_path(v))
    cwd: str | None = None

    if engine == "custom":
        argv = [str(expand_path(a)) for a in kit["command"]] + extra
        cwd = expand_path(kit.get("cwd")) if kit.get("cwd") else None
        return argv, env, cwd

    if path is None:
        raise KitError("preset has no path")

    if engine == "sfizz":
        cfg = {**settings.get("sfizz", {}), **(kit.get("sfizz") or {})}
        argv = ["sfizz_jack", "--client_name", ENGINE_CLIENT_NAME,
                "--preload_size", str(int(cfg.get("preload_size", 16384))),
                "--num_voices", str(int(cfg.get("num_voices", 64)))]
        argv += extra + [path]
        return argv, env, str(Path(path).parent)

    if engine == "drumgizmo":
        cfg = {**settings.get("drumgizmo", {}), **(kit.get("drumgizmo") or {})}
        kit_xml = Path(path)
        midimap = expand_path(kit.get("midimap")) if kit.get("midimap") else None
        if not midimap:
            found = find_drumgizmo_midimap(kit_xml) if kit_xml.exists() else None
            if found is None:
                raise KitError("DrumGizmo kit needs a midimap xml ('midimap' in kits.json)")
            midimap = str(found)
        argv = ["drumgizmo", "-i", "jackmidi", "-I", f"midimap={midimap}", "-o", "jackaudio"]
        if cfg.get("streaming", True) and not kit_fits_in_ram(kit_xml.parent, int(cfg.get("full_load_below_mb", 1400))):
            # Disk streaming keeps RAM bounded: only `limit` worth of sample heads stay resident, the tails stream
            # from disk. A kit that fits (most do, with 4 GB and one engine at a time) loads whole instead.
            argv += ["-s", "-S", f"limit={cfg.get('limit', '1536M')},chunk_size={int(cfg.get('chunk_size', 2048))}"]
        argv += extra + [path]
        return argv, env, str(kit_xml.parent)

    if engine == "fluidsynth":
        cfg = {**settings.get("fluidsynth", {}), **(kit.get("fluidsynth") or {})}
        cores = max(1, min(int(cfg.get("cpu_cores", 2)), os.cpu_count() or 1))   # pianos render on two cores
        argv = ["fluidsynth", "-a", "jack", "-m", "jack",
                "-o", f"audio.jack.id={ENGINE_CLIENT_NAME}",
                "-o", f"midi.jack.id={ENGINE_CLIENT_NAME}",
                "-o", "audio.jack.autoconnect=0",
                "-o", f"synth.polyphony={int(cfg.get('polyphony', 128))}",
                "-o", f"synth.cpu-cores={cores}",
                "-o", "synth.reverb.active=0", "-o", "synth.chorus.active=0",
                "-g", str(float(cfg.get("gain", 0.8)))]
        # NOTE: no "-i": with its shell reading our (never closed) stdin pipe
        # fluidsynth stays alive without opening the TCP command server.
        argv += extra + [path]
        return argv, env, None

    if engine == "carla":
        fmt = str(kit.get("plugin_format") or guess_plugin_format(path)).lower()
        if fmt == "vst":
            fmt = "vst2"
        arch = str(kit.get("arch") or "native")
        argv = ["carla-single", arch, fmt, path]
        if kit.get("label"):
            argv.append(str(kit["label"]))
        argv += extra
        env["CARLA_CLIENT_NAME"] = ENGINE_CLIENT_NAME    # state file = <client name>.carxs in cwd
        cwd = str(carla_state_dir(kit))
        if kit.get("carla_state"):
            # Presets that must start in a known plugin state (e.g. Omni-84's "mode")
            # get a generated *.carxs before the first start; a saved state wins.
            carla_state.ensure_state_files(kit, Path(cwd), ENGINE_CLIENT_NAME, path, fmt)
        return argv, env, cwd

    if engine in ("carla-rack", "chain"):
        if not (path.lower().endswith(".carxp") and Path(path).exists()):
            chain = find_chain(path)
            if chain is None:
                raise KitError(f"chain '{path}' not found (run scripts/make-chains.py)")
            path = str(chain)
        argv = ["carla-rack", "-n", path] + extra
        return argv, env, str(Path(path).parent)

    raise KitError(f"unknown engine {engine!r}")


SAFE_MODE = False          # set by main.py after repeated crashes (recovery.py): no master effects this run


def active_fx_name(kit: dict | None, settings: dict) -> str:
    """
    The preset's own chain wins; otherwise the master FX: either the generated
    echo+reverb chain ("master", see fxchain.py) or a named fx-* chain.
    """
    fx = (kit or {}).get("fx")
    if not fx:
        if SAFE_MODE:
            return ""
        fx = settings.get("master_fx") or ""
        if str(fx).lower() in ("", "off", "none"):
            m = settings.get("master") or {}
            if m.get("echo", "off") != "off" or m.get("reverb", "off") != "off":
                fx = "master"
    return "" if str(fx).lower() in ("", "off", "none") else str(fx)


def fx_display_name(fx: str) -> str:
    """'~/chains/my-rig.carxp' -> 'my-rig'; chain names pass through."""
    if not fx:
        return ""
    if "/" in fx or "\\" in fx or fx.lower().endswith(".carxp"):
        return Path(fx).stem
    return fx


def build_fx_command(kit: dict, settings: dict) -> tuple[list[str], dict, str | None] | None:
    """Optional effects chain process (carla-rack headless) after any engine."""
    fx = active_fx_name(kit, settings)
    if not fx:
        return None
    path = expand_path(str(fx))
    if not (path.lower().endswith(".carxp") and Path(path).exists()):
        chain = find_chain(str(fx))
        if chain is None:
            raise KitError(f"fx chain '{fx}' not found (run scripts/make-chains.py)")
        path = str(chain)
    env = base_env(settings, latency=effective_latency(kit, settings))
    # Live control of the running rack: a fixed OSC port in a private Carla config (Carla reads
    # $XDG_CONFIG_HOME/falkTX/Carla2.conf), and a client name of our own so the OSC paths are known.
    env["CARLA_CLIENT_NAME"] = FX_CLIENT_NAME
    xdg = fx_config_home()
    if xdg:
        env["XDG_CONFIG_HOME"] = xdg
    return ["carla-rack", "-n", path], env, str(Path(path).parent)


FX_CLIENT_NAME = "SoundJam_FX"
FX_OSC_PORT = 22770


def fx_config_home() -> str | None:
    """A private XDG_CONFIG_HOME for the effects rack with Carla's OSC server on a fixed UDP port."""
    try:
        home = Path(CARLA_STATE_DIR).parent / "carla-fx-config"
        d = home / "falkTX"
        d.mkdir(parents=True, exist_ok=True)
        conf = d / "Carla2.conf"
        text = ("[OSC]\nEnabled=true\nTCPEnabled=false\nTCPRandom=false\nUDPEnabled=true\n"
                f"UDPNumber={FX_OSC_PORT}\nUDPRandom=false\n")
        if not conf.exists() or conf.read_text() != text:
            conf.write_text(text)
        return str(home)
    except OSError:
        return None


def parse_udp_ports(ss_text: str, pid: int) -> list[int]:
    """UDP ports a process listens on, from `ss -lunp` output."""
    ports = []
    for line in ss_text.splitlines():
        if f"pid={pid}," not in line and f"pid={pid})" not in line:
            continue
        m = re.search(r":(\d+)\s+\S+\s+users:", line)
        if m:
            ports.append(int(m.group(1)))
    return ports


def udp_port_of_pid(pid: int) -> int | None:
    try:
        out = subprocess.run(["ss", "-lunp"], capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    ports = parse_udp_ports(out, pid)
    return ports[0] if ports else None


# --------------------------------------------------------------------------- #
# stereo mix-down of arbitrary port sets
# --------------------------------------------------------------------------- #

def _right_partner_names(name: str) -> list[str]:
    """Names the right channel of `name` could have, if `name` is a left channel."""
    out: list[str] = []
    if re.search(r"left", name, re.IGNORECASE):
        def swap(m: re.Match) -> str:
            s = m.group()
            return "RIGHT" if s.isupper() else ("Right" if s[0].isupper() else "right")
        out.append(re.sub(r"left", swap, name, flags=re.IGNORECASE))
    if re.search(r"(^|[^A-Za-z])[lL]$", name) or re.search(r"[A-Za-z]L$", name):
        out.append(name[:-1] + ("R" if name[-1] == "L" else "r"))
    if re.search(r"(^|[^A-Za-z])FL$", name):
        out.append(name[:-2] + "FR")
    # "audio-out1/2", "out_1/2", "Main 1/2" are stereo pairs; "Tom1/Tom2" are not.
    if re.search(r"(?i)(out|output|audio|main|master|mix|mono|ch|channel|port|playback|capture|in|input|stereo)[-_ ]*1$", name):
        out.append(name[:-1] + "2")
    return out


def classify_stereo(ports: list[pw.Port], override: dict | None = None) -> tuple[list[pw.Port], list[pw.Port]]:
    """
    Decide which ports belong to the left and right side of a stereo pair set.
    Pairs are detected by name (left/right, L/R, FL/FR, 1/2); anything unpaired
    is treated as mono and used on both sides. Works for outputs and inputs.
    A preset can override this with "audio_out": {"left": [regex...], "right": [regex...]}.
    """
    if not ports:
        return [], []
    if override and (override.get("left") or override.get("right")):
        def pick(patterns):
            res = []
            for pat in patterns or []:
                rx = re.compile(pat, re.IGNORECASE)
                res += [p for p in ports if rx.search(p.name) and p not in res]
            return res
        return pick(override.get("left")), pick(override.get("right"))

    ports = sorted(ports, key=lambda p: _natural_key(p.name))
    if len(ports) == 1:
        return [ports[0]], [ports[0]]
    by_name = {p.name: p for p in ports}
    left: list[pw.Port] = []
    right: list[pw.Port] = []
    used: set[int] = set()
    for p in ports:
        if p.id in used:
            continue
        for cand in _right_partner_names(p.name):
            partner = by_name.get(cand)
            if partner is not None and partner.id not in used and partner is not p:
                left.append(p)
                right.append(partner)
                used.update((p.id, partner.id))
                break
    rest = [p for p in ports if p.id not in used]
    if not left and len(rest) == 2:
        return [rest[0]], [rest[1]]
    for p in rest:          # mono channels (kick, snare, hi-hat mics) -> centre
        left.append(p)
        right.append(p)
    return left, right


def _natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# --------------------------------------------------------------------------- #
# managed processes
# --------------------------------------------------------------------------- #

@dataclass
class Managed:
    role: str                        # "engine" | "fx"
    proc: subprocess.Popen
    needs_midi_in: bool
    needs_audio_in: bool
    needs_audio_out: bool
    nodes: list[pw.Node] = field(default_factory=list)

    @property
    def pid(self) -> int:
        return self.proc.pid

    def midi_in(self) -> list[pw.Port]:
        return [p for n in self.nodes for p in n.midi_inputs()]

    def audio_in(self) -> list[pw.Port]:
        return [p for n in self.nodes for p in n.audio_inputs()]

    def audio_out(self) -> list[pw.Port]:
        return [p for n in self.nodes for p in n.audio_outputs()]

    def ready(self) -> bool:
        if self.needs_midi_in and not self.midi_in():
            return False
        if self.needs_audio_in and not self.audio_in():
            return False
        if self.needs_audio_out and not self.audio_out():
            return False
        return True


# --------------------------------------------------------------------------- #
# manager
# --------------------------------------------------------------------------- #

class EngineManager(QObject):
    status_changed = Signal(object)       # EngineStatus snapshot
    log_line = Signal(str)                # engine stdout/stderr lines
    sinks_changed = Signal(object)        # list[(node_id, name, description)]

    GRACE_TERM = 3.0
    GRACE_KILL = 2.0

    def __init__(self, settings: dict, parent: QObject | None = None):
        super().__init__(parent)
        self.settings = settings
        self.status = EngineStatus()
        self._kit: dict | None = None
        self._show_ui = False
        self._procs: list[Managed] = []
        self._proc_lock = threading.RLock()
        # Serialises start/stop sequences: two overlapping _run_start threads
        # could otherwise kill each other's freshly spawned engine.
        self._start_lock = threading.RLock()
        self._gen = 0                     # bumps on every start/stop; stale workers bail out
        self._log: deque[str] = deque(maxlen=400)
        self._health_lock = threading.Lock()
        self._tick = 0
        self._forced_quantum: int | None = None
        self.cpu_pct = 0.0                # the engine processes' CPU use, % of one core (the CPU watch)
        self.cpu_sampler = self._cpu_seconds   # replaceable (tests): cumulative CPU seconds of the engine processes
        self._cpu_last: tuple[float, float] | None = None
        self._cpu_heavy_since: float | None = None
        self._cpu_warned = False
        self._usb_checked = 0.0
        self._restart_times: deque[float] = deque(maxlen=5)
        self._crashes = 0                 # deaths in a row of the current preset's engine (forgotten after 2 good minutes)
        self._run_since: float | None = None
        self._retry: tuple[dict, float] | None = None   # (kit, monotonic time) of a restart that waits its turn
        self._pw_fail = 0                 # pw-dump failures in a row seen by the health tick
        self._last_pw_restart = 0.0
        self._xrun_hist: deque[tuple[float, int]] = deque(maxlen=200)   # (time, total dropouts) every ~6 s
        self._input_card: int | None = None      # the guitar interface's ALSA card, for a software replug
        self._input_name = ""
        self._input_seen = 0.0
        self._input_err = 0                      # its dropout counter at the last look
        self._replugs: deque[float] = deque(maxlen=8)
        self._replug_busy = False
        self._started = time.monotonic()
        self.xruns_10min = 0              # dropouts in the last ten minutes (System check, crash report)
        self.xrun_nodes: dict[str, int] = {}
        self._last_latency_bump = 0.0
        self._last_sink_id: int | None = None
        self._known_sinks: list[tuple[int, str, str]] = []

    # ---- status helpers ----------------------------------------------------
    def _set(self, state: EngineState | None = None, detail: str | None = None, **kw) -> None:
        if state is not None:
            self.status.state = state
            self.status.since = time.monotonic()
        if detail is not None:
            self.status.detail = detail
        for k, v in kw.items():
            setattr(self.status, k, v)
        self.status_changed.emit(self.status.copy())

    @property
    def current_kit(self) -> dict | None:
        return self._kit

    @property
    def ui_shown(self) -> bool:
        """True while the running preset was started with its plugin window (Carla presets, show_ui)."""
        return self._show_ui and self._kit is not None and self.status.state != EngineState.IDLE

    def recent_log(self, n: int = 40) -> list[str]:
        return list(self._log)[-n:]

    def known_sinks(self) -> list[tuple[int, str, str]]:
        return list(self._known_sinks)

    # ---- public actions (GUI thread) ----------------------------------------
    @staticmethod
    def same_process(a: dict | None, b: dict | None) -> bool:
        """True when two presets would spawn identical processes (hot-swappable)."""
        if not a or not b or a["engine"] != b["engine"]:
            return False
        if a["engine"] == "carla":
            return False                      # separate state dirs per preset
        keys = ("path", "extra_args", "env", "command", "cwd", "midimap", "sfizz", "drumgizmo",
                "fluidsynth", "fx", "audio_in", "audio_out")
        for k in keys:
            va, vb = a.get(k), b.get(k)
            if isinstance(va, str) or isinstance(vb, str):
                if expand_path(str(va)) != expand_path(str(vb)):
                    return False
            elif va != vb:
                return False
        return True

    def start_kit(self, kit: dict, show_ui: bool = False, force: bool = False) -> bool:
        """
        Load a preset. Returns True when the running processes could be reused
        (same engine + file, e.g. two GM programs of one soundfont): no restart,
        the caller only needs to push the new midi_map / program change.
        """
        if (not force and self.status.state == EngineState.RUNNING and not show_ui
                and self._show_ui == show_ui and self.same_process(self._kit, kit)):
            self._kit = kit
            self._set(detail=self.status.detail, kit_id=kit["id"], kit_name=kit.get("short") or kit["name"], engine=kit["engine"])
            self.settings["last_kit"] = kit["id"]
            save_settings(self.settings)
            log.info("hot-swapped to '%s' (engine reused)", kit["name"])
            return True
        self._gen += 1
        gen = self._gen
        self._kit = kit
        self._show_ui = show_ui
        self._set(EngineState.STARTING, "Starting...", kit_id=kit["id"], kit_name=kit.get("short") or kit["name"],
                  engine=kit["engine"], warning="", pid=None)
        threading.Thread(target=self._run_start, args=(kit, gen, show_ui),
                         name="engine-start", daemon=True).start()
        return False

    def stop(self, block: bool = True) -> None:
        self._gen += 1
        self._kit = None
        if block:
            self._stop_all_sync()
            self._set(EngineState.IDLE, "No preset loaded", kit_id=None, kit_name="", engine="", pid=None)
        else:
            self._set(EngineState.STOPPING, "Stopping...")
            threading.Thread(target=self._async_stop, name="engine-stop", daemon=True).start()

    def _async_stop(self) -> None:
        self._stop_all_sync()
        self._set(EngineState.IDLE, "No preset loaded", kit_id=None, kit_name="", engine="", pid=None)

    def restart_audio(self) -> None:
        """Panic button: stop everything, restart PipeWire + WirePlumber, reload the preset."""
        self._gen += 1
        gen = self._gen
        kit = self._kit
        self._set(EngineState.RESTARTING_AUDIO, "Restarting PipeWire...")
        threading.Thread(target=self._run_restart_audio, args=(kit, gen), name="audio-restart",
                         daemon=True).start()

    def set_latency(self, frames: int) -> None:
        """Settings -> Latency: the global block size; the per-preset step-ups are forgotten (the user took over)."""
        self.settings["latency_frames"] = int(frames)
        self.settings["latency_by_kit"] = {}
        save_settings(self.settings)
        self.apply_quantum()
        if self._kit is not None:
            self.start_kit(self._kit, force=True)          # never re-opens the plugin window

    def effective_latency(self, kit: dict | None = None) -> int:
        return effective_latency(kit if kit is not None else self._kit, self.settings)

    def set_type_latency(self, kind: str, value) -> None:
        """Settings -> Drums / Keys / Guitar block size: "auto" or a block size for every preset of that instrument;
        the per-preset step-ups are forgotten (the user took over); a playing preset of that kind restarts at the
        new size."""
        by_type = dict(self.settings.get("latency_by_type") or {})
        by_type[kind] = "auto" if str(value) == "auto" else int(value)
        self.settings["latency_by_type"] = by_type
        self.settings["latency_by_kit"] = {}
        save_settings(self.settings)
        self.apply_quantum()
        if self._kit is not None and kit_kind(self._kit) == kind:
            self.start_kit(self._kit, force=True)

    def apply_quantum(self) -> None:
        """Pin the graph to the running preset's block size (the global one with no preset)."""
        if self.settings.get("force_quantum", True):
            frames = self.effective_latency()
            pw.set_force_quantum(frames)
            self._forced_quantum = frames
        else:
            pw.set_force_quantum(None)
            self._forced_quantum = None

    def _bump_latency(self, frames: int, why: str, warning: str) -> None:
        """Step the block size up for the running preset only (remembered per preset in latency_by_kit): drums and
        keys keep their tight timing. With no preset the global setting moves."""
        from config import LATENCY_CHOICES
        if frames not in LATENCY_CHOICES:
            return
        recovery.note("audio", why)
        kit = self._kit
        if kit is not None:
            by = dict(self.settings.get("latency_by_kit") or {})
            by[str(kit.get("name", ""))] = int(frames)
            self.settings["latency_by_kit"] = by
        else:
            self.settings["latency_frames"] = int(frames)
        save_settings(self.settings)
        self._xrun_hist.clear()
        self._set(warning=warning)
        if kit is not None and self.status.state == EngineState.RUNNING and self._procs:
            self.start_kit(kit, force=True)
        else:
            self.apply_quantum()

    def set_audio_output(self, selection: str) -> None:
        """'titan' | 'analog' | explicit node.name"""
        self.settings["audio_output"] = selection
        save_settings(self.settings)
        self.relink_async()

    def relink_async(self) -> None:
        threading.Thread(target=self._relink_safe, name="relink", daemon=True).start()

    def reset_plugin_state(self) -> int:
        """Delete the current Carla preset's *.carxs files (saved or generated); returns the count."""
        kit = self._kit
        if not kit or kit.get("engine") != "carla":
            return 0
        return carla_state.reset_state_files(kit, carla_state_dir(kit), ENGINE_CLIENT_NAME)

    def save_plugin_state(self) -> bool:
        """Carla single-plugin presets: ask the bridge to write its *.carxs state file (SIGUSR1)."""
        with self._proc_lock:
            main = self._main()
            if main is None or main.proc.poll() is not None:
                return False
            if (self._kit or {}).get("engine") != "carla" or not hasattr(signal, "SIGUSR1"):
                return False
            try:
                for pid in self._pid_family(main.pid):
                    os.kill(pid, signal.SIGUSR1)
                self._set(detail="Plugin state saved")
                return True
            except OSError as exc:
                log.error("SIGUSR1 failed: %s", exc)
                return False

    def health_tick(self) -> None:
        """Called every ~2 s from a GUI QTimer; heavy work happens in a thread."""
        if not self._health_lock.acquire(blocking=False):
            return
        self._tick += 1
        threading.Thread(target=self._health_worker, name="engine-health", daemon=True).start()

    def engine_memory_mb(self) -> float:
        with self._proc_lock:
            procs = list(self._procs)
        if psutil is None:
            return 0.0
        total = 0
        for m in procs:
            if m.proc.poll() is not None:
                continue
            for pid in self._pid_family(m.pid):
                try:
                    total += psutil.Process(pid).memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        return total / (1024 * 1024)

    def shutdown(self) -> None:
        self._gen += 1
        self._stop_all_sync()

    # ---- workers -----------------------------------------------------------
    def _run_start(self, kit: dict, gen: int, show_ui: bool) -> None:
        with self._start_lock:
            if gen != self._gen:          # a newer request arrived while we waited
                return
            self._run_start_locked(kit, gen, show_ui)

    def _run_start_locked(self, kit: dict, gen: int, show_ui: bool) -> None:
        self._stop_all_sync()
        if gen != self._gen:
            return
        self.cpu_pct, self._cpu_last, self._cpu_heavy_since, self._cpu_warned = 0.0, None, None, False
        self.apply_quantum()                               # this preset's block size (its own floor, its step-ups)
        try:
            argv, env, cwd = build_command(kit, self.settings, show_ui)
            fx_cmd = build_fx_command(kit, self.settings)
        except KitError as exc:
            self._fail(f"{exc}")
            return

        # pre-flight checks give clear messages instead of a cryptic exit code
        for cmd in ([argv] + ([fx_cmd[0]] if fx_cmd else [])):
            if resolve_argv(cmd) is None and not DEMO:
                self._fail(f"'{cmd[0]}' is not installed (apt install it, see README)")
                return
        if kit["engine"] not in ("custom", "carla-rack") and "://" not in str(kit.get("path")):
            p = argv[-1] if kit["engine"] != "carla" else argv[3]
            if p and not DEMO and not Path(p).exists():
                self._fail(f"file not found: {p}")
                return

        self._log.clear()
        engine_midi = kit["engine"] not in ("carla-rack", "chain") or not kit.get("audio_in")
        try:
            self._spawn("engine", argv, env, cwd, needs_midi_in=engine_midi,
                        needs_audio_in=bool(kit.get("audio_in")))
            if fx_cmd:
                self._spawn("fx", fx_cmd[0], fx_cmd[1], fx_cmd[2], needs_midi_in=False, needs_audio_in=True)
        except OSError as exc:
            self._stop_all_sync()
            self._fail(f"could not start engine: {exc}")
            return
        main = self._main()
        assert main is not None
        self._set(EngineState.LOADING, "Loading samples...", pid=main.pid,
                  fx=fx_display_name(active_fx_name(kit, self.settings)))

        timeout = float(self.settings.get("engine_load_timeout_s", 240))
        graph = self._wait_ready(gen, timeout, "Loading samples...")
        if graph is None:
            return
        self._set(EngineState.PATCHING, "Connecting MIDI and audio...")
        detail, warning = self._ensure_links(graph)
        if gen != self._gen:
            return
        self._set(EngineState.RUNNING, detail, warning=warning)
        self.settings["last_kit"] = kit["id"]
        save_settings(self.settings)
        log.info("preset '%s' running (pid %s)", kit["name"], main.pid)

    def _spawn(self, role: str, cmd: list[str], env: dict, cwd: str | None,
               needs_midi_in: bool, needs_audio_in: bool) -> Managed:
        resolved = resolve_argv(cmd) or cmd
        if DEMO:
            resolved = [sys.executable, "-c", "import time\nwhile True: time.sleep(1)"]
        self._log.append("$ " + " ".join(cmd))
        self.log_line.emit(self._log[-1])
        popen_kw = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        env=env, cwd=cwd, text=True, bufsize=1)
        if os.name == "posix":
            popen_kw["start_new_session"] = True
            if not DEMO and shutil.which("nice"):
                # below the UI's own priority (limits.d gives the audio group nice -19; refused, nice just runs it)
                resolved = ["nice", "-n", str(ENGINE_NICE), *resolved]
        proc = subprocess.Popen(resolved, **popen_kw)
        managed = Managed(role, proc, needs_midi_in=needs_midi_in, needs_audio_in=needs_audio_in, needs_audio_out=True)
        with self._proc_lock:
            self._procs.append(managed)
        threading.Thread(target=self._pump_output, args=(proc, role), name=f"{role}-log", daemon=True).start()
        if DEMO:
            threading.Timer(1.5, pw.demo_register_engine, args=(proc.pid, True)).start()
        return managed

    def _wait_ready(self, gen: int, timeout: float, label: str) -> pw.Graph | None:
        """Poll pw-dump until every managed process has its ports. None = aborted/failed (state already set)."""
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        while time.monotonic() < deadline:
            if gen != self._gen:              # superseded by a newer start/stop
                self._stop_all_sync()
                return None
            dead = self._any_dead()
            if dead is not None:
                m, rc = dead
                self._stop_all_sync()
                what = "effects chain" if m.role == "fx" else "engine"
                self._fail(f"{what} exited with code {rc} while loading: {self._error_summary()}")
                return None
            try:
                graph = pw.dump()
            except pw.PipeWireError as exc:
                self._set(detail=f"Waiting for PipeWire ({exc})")
                time.sleep(1.0)
                continue
            self._attach_nodes(graph)
            with self._proc_lock:
                ready = all(m.ready() for m in self._procs)
            if ready:
                return graph
            elapsed = int(time.monotonic() - started)
            self._set(detail=f"{label} {elapsed}s" if elapsed > 2 else label)
            time.sleep(0.15 if elapsed < 3 else 0.4)
        self._stop_all_sync()
        self._fail(f"timed out after {int(timeout)}s waiting for the engine's ports")
        return None

    # ---- master FX (global effects chain) -----------------------------------
    # ---- live control of the effects rack (Carla OSC) -----------------------
    def fx_osc_target(self) -> tuple[str, int, str] | None:
        """(host, UDP port, OSC name) of the running master-effects rack, found from the process itself:
        the port it bound (ss) and its PipeWire client name (= Carla's OSC name). None when no rack runs."""
        with self._proc_lock:
            fx = next((m for m in self._procs if m.role == "fx"), None)
        if fx is None or fx.proc.poll() is not None:
            self._fx_osc = None
            return None
        cached = getattr(self, "_fx_osc", None)
        if cached and cached[0] == fx.pid:
            return cached[1]
        port = udp_port_of_pid(fx.pid)
        if not port:
            return None
        name = (fx.nodes[0].name if fx.nodes else "") or FX_CLIENT_NAME
        target = ("127.0.0.1", int(port), str(name))
        self._fx_osc = (fx.pid, target)
        return target

    def fx_live(self, plugin_index: int, params: dict[int, float], active: bool | None = None) -> bool:
        """Push parameter values (Carla parameter index -> value) and/or the bypass state to the running rack.
        Returns False when there is no rack to talk to (the caller restarts the chain instead)."""
        target = self.fx_osc_target()
        if target is None:
            return False
        host, port, name = target
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for idx, val in params.items():
                    sock.sendto(fxchain.osc_message(f"/{name}/{plugin_index}/set_parameter_value", [int(idx), float(val)]), (host, port))
                if active is not None:                    # mute = bypass (dry/wet 0), never "inactive" (that is silence)
                    sock.sendto(fxchain.osc_message(f"/{name}/{plugin_index}/set_drywet", [1.0 if active else 0.0]), (host, port))
            finally:
                sock.close()
        except OSError as exc:
            log.warning("fx live update failed: %s", exc)
            return False
        return True

    def set_master_fx(self, name: str | None) -> None:
        """Select the global effects chain ('off' = none). Swaps the fx process live."""
        self.settings["master_fx"] = name or "off"
        save_settings(self.settings)
        if self._kit is not None and self.status.state == EngineState.RUNNING:
            threading.Thread(target=self._swap_fx, name="fx-swap", daemon=True).start()

    def _swap_fx(self) -> None:
        with self._start_lock:
            kit = self._kit
            gen = self._gen
            if kit is None or self.status.state != EngineState.RUNNING:
                return
            with self._proc_lock:
                old = [m for m in self._procs if m.role == "fx"]
                self._procs = [m for m in self._procs if m.role != "fx"]
            # Gapless: first wire the instrument straight to the speakers again (the old effects still run for
            # a moment, so nothing goes quiet), then drop the old effects, load the new ones with the direct
            # path still up, and only then move the signal over (_ensure_links adds the new links before it
            # removes the direct one).
            self._relink_safe()
            for m in old:
                self._kill_process(m.proc)
            try:
                fx_cmd = build_fx_command(kit, self.settings)
            except KitError as exc:
                self._relink_safe()
                self._set(warning=str(exc), fx="")
                return
            if fx_cmd is None:
                self._set(fx="")
                self._relink_safe()
                return
            self._set(detail="Loading effects...", fx=fx_display_name(active_fx_name(kit, self.settings)))
            try:
                fx = self._spawn("fx", fx_cmd[0], fx_cmd[1], fx_cmd[2], needs_midi_in=False, needs_audio_in=True)
            except OSError as exc:
                self._set(warning=f"could not start effects: {exc}", fx="")
                self._relink_safe()
                return
            graph = self._wait_fx_ready(fx, gen, 30.0)
            if graph is None:
                return
            detail, warning = self._ensure_links(graph)
            if gen == self._gen:
                self._set(EngineState.RUNNING, detail, warning=warning)

    def _wait_fx_ready(self, fx: Managed, gen: int, timeout: float) -> pw.Graph | None:
        """Wait for the effects stage's ports. If it dies or never shows up, drop the effects stage only:
        the instrument keeps playing straight into the output (with a warning), instead of going silent."""
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            if gen != self._gen:
                return None
            if fx.proc.poll() is not None:
                break
            try:
                graph = pw.dump()
            except pw.PipeWireError:
                time.sleep(0.5)
                continue
            self._attach_nodes(graph)
            if fx.ready():
                return graph
            time.sleep(0.2)
        with self._proc_lock:
            self._procs = [m for m in self._procs if m is not fx]
        self._kill_process(fx.proc)
        why = self._error_summary() or "no ports after %ds" % int(timeout)
        log.warning("effects chain failed, playing without it: %s", why)
        self._set(EngineState.RUNNING, warning=f"effects off: {why}"[:160], fx="")
        self._relink_safe()
        return None

    def _run_restart_audio(self, kit: dict | None, gen: int) -> None:
        with self._start_lock:
            self._stop_all_sync()
            ok = pw.restart_audio_stack()
            if gen != self._gen:
                return
            if not ok:
                self._set(EngineState.FAILED, "PipeWire did not come back - check `systemctl --user status pipewire`")
                return
            time.sleep(0.8)
            self.apply_quantum()
            if kit is not None:
                self._kit = kit
                self._gen += 1
                self._set(EngineState.STARTING, "Audio restarted, reloading preset...")
                self._show_ui = False                      # the plugin window only opens on request
                self._run_start_locked(kit, self._gen, False)
            else:
                self._set(EngineState.IDLE, "Audio restarted", kit_id=None, kit_name="", engine="")

    def _health_worker(self) -> None:
        try:
            st = self.status.state
            now = time.monotonic()
            if st in (EngineState.RUNNING, EngineState.PATCHING):
                if self._run_since is None:
                    self._run_since = now
                dead = self._any_dead()
                if dead is not None:
                    m, rc = dead
                    tail = self._error_summary()
                    log.error("%s died (code %s): %s", m.role, rc, tail)
                    self._stop_all_sync()
                    kit = self._kit
                    if self._run_since is not None and now - self._run_since > 120:
                        self._crashes = 0                  # it played for a good while: a fresh problem, not a loop
                    self._run_since = None
                    if kit is not None and self.settings.get("engine_auto_restart", True):
                        # Restart with growing pauses (1.5 s three times, then 30 s, 2 min, 5 min, 10 min) instead of
                        # giving up after three: a kit that dies on load stops eating CPU, one that needed a moment
                        # (USB audio still settling) comes back by itself.
                        self._crashes += 1
                        n = self._crashes
                        delay = recovery.engine_retry_delay(n)
                        recovery.note("engine", f"{m.role} of '{kit.get('name', '?')}' died (code {rc}, time {n}): "
                                      + ("restarting" if delay <= 2 else f"trying again in {int(delay)} s")
                                      + (f" - {tail}" if tail else ""))
                        if delay <= 2:
                            self._set(EngineState.FAILED, f"{m.role} crashed (code {rc}) - restarting ({n})", pid=None)
                            time.sleep(delay)
                            if self._kit is kit:
                                # Without the plugin window: under the kiosk compositor it covers the whole screen
                                # and has no close button, and a plugin quitting when its window was closed would
                                # otherwise pop straight back up.
                                self._show_ui = False
                                self.start_kit(kit, force=True)
                            return
                        self._retry = (kit, now + delay)
                        self._set(EngineState.FAILED, f"{m.role} crashed {n} times (code {rc}) - trying again in {int(delay)} s", pid=None)
                        return
                    self._set(EngineState.FAILED, f"{m.role} exited (code {rc}): {tail}", pid=None)
                    return
            elif st == EngineState.FAILED and self._retry is not None:
                kit, due = self._retry
                if self._kit is not kit:
                    self._retry = None                         # another preset was chosen meanwhile
                elif now >= due:
                    self._retry = None
                    recovery.note("engine", f"trying '{kit.get('name', '?')}' again (time {self._crashes})")
                    self._show_ui = False
                    self.start_kit(kit, force=True)
                    return
                else:
                    detail = re.sub(r"trying again in \d+ s", f"trying again in {int(due - now)} s", self.status.detail or "")
                    if detail != self.status.detail:
                        self._set(detail=detail)
            if st == EngineState.RUNNING:
                self._watch_cpu(now)
            # every third tick (~6 s): verify links and refresh the sink list; every tick for the first 20 s of a
            # preset (a MIDI or audio port that shows up late is wired within 2 s, not 6); dropouts counted
            fresh = self._run_since is not None and now - self._run_since < 20
            settled = self._run_since is not None and now - self._run_since > 60
            every = 6 if settled else 3                  # pw-dump costs the daemon a graph walk: 12 s once settled
            if self._tick % every == 0 or fresh:
                self._relink_safe(refresh_sinks=self._tick % every == 0)
            if self._tick % every == 0:
                self._watch_xruns(now)
        finally:
            self._health_lock.release()

    XRUN_LIMIT = 6                        # dropouts in ten minutes (steady state) before the latency steps up by itself

    def _watch_xruns(self, now: float) -> None:
        """PipeWire's dropout counters, summed, once per ~6 s. Many within ten minutes at a tight latency -> the
        latency steps up one size by itself (Settings -> Latency puts it back), at most once per ten minutes."""
        try:
            counts = pw.xrun_counts()
        except Exception:  # noqa: BLE001
            return
        if not counts:
            return
        if self._run_since is None or now - self._run_since < 20:
            self._xrun_hist.clear()                      # a preset starting always costs a few: not counted
            return
        total = sum(counts.values())
        self._xrun_hist.append((now, total))
        while len(self._xrun_hist) > 2 and now - self._xrun_hist[0][0] > 600:
            self._xrun_hist.popleft()
        recent = max(0, total - self._xrun_hist[0][1])
        self.xruns_10min = recent
        self.xrun_nodes = {k: v for k, v in counts.items() if v}
        if recent >= self.XRUN_LIMIT and self.settings.get("latency_auto", True) and now - self._last_latency_bump > 600 \
                and self.status.state == EngineState.RUNNING:
            from config import LATENCY_CHOICES
            frames = int(self.settings.get("latency_frames", 128))
            bigger = next((c for c in sorted(LATENCY_CHOICES) if c > frames), None)
            if bigger:
                self._last_latency_bump = now
                self._bump_latency(bigger, f"{recent} dropouts in 10 min at {frames} samples: block size raised to {bigger} for this preset "
                                   f"(Settings -> Latency puts it back; worst: {', '.join(f'{k} {v}' for k, v in sorted(self.xrun_nodes.items(), key=lambda kv: -kv[1])[:3])})",
                                   f"{recent} dropouts: block size raised to {bigger} samples for this preset")

    # ---- the CPU watch: a rig too heavy for this computer ---------------------------------------------------
    CPU_HEAVY = 85.0                      # % of one core, sustained half a minute, before a preset counts as too heavy

    def _cpu_seconds(self) -> float | None:
        """Cumulative CPU time of every engine process (/proc, Linux); None when unknown."""
        if DEMO or not sys.platform.startswith("linux"):
            return None
        with self._proc_lock:
            pids = [m.proc.pid for m in self._procs]
        if not pids:
            return None
        ticks = 0
        for pid in pids:
            try:
                fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                ticks += int(fields[11]) + int(fields[12])          # utime + stime
            except (OSError, IndexError, ValueError):
                return None
        return ticks / float(os.sysconf("SC_CLK_TCK") or 100)

    def _watch_cpu(self, now: float) -> None:
        """Once per tick: the engine's CPU use. Above CPU_HEAVY % of one core for half a minute the preset is too
        heavy for this computer - its background parts (convolution tails, neural captures) fall behind, so the
        sound arrives later and later until it resets. Said once in the status line and the recovery log, and the
        block size steps up once for this preset (more slack per block); beyond that only a lighter rig helps."""
        secs = self.cpu_sampler()
        if secs is None or self._run_since is None or now - self._run_since < 20:
            self._cpu_last, self._cpu_heavy_since = None, None
            return
        if self._cpu_last is not None and now > self._cpu_last[0]:
            pct = max(0.0, 100.0 * (secs - self._cpu_last[1]) / (now - self._cpu_last[0]))
            self.cpu_pct = pct
            if pct < self.CPU_HEAVY:
                self._cpu_heavy_since = None
            elif self._cpu_heavy_since is None:
                self._cpu_heavy_since = now
            elif now - self._cpu_heavy_since >= 30 and not self._cpu_warned:
                from config import LATENCY_CHOICES
                self._cpu_warned = True
                name = (self._kit or {}).get("name", "the preset")
                frames = self.effective_latency()
                msg = f"{name} needs {pct:.0f} % of a core: too heavy for this computer"
                advice = "Lite captures, no oversampling, mono, fewer blocks, a short cab IR"
                bigger = next((c for c in sorted(LATENCY_CHOICES) if c > frames), None)
                if bigger and self.settings.get("latency_auto", True) and now - self._last_latency_bump > 600:
                    self._last_latency_bump = now
                    self._bump_latency(bigger, f"{msg} at {frames} samples: block size raised to {bigger} for this preset ({advice})",
                                       f"{msg} - block size raised to {bigger}; {advice}")
                else:
                    recovery.note("audio", f"{msg} at {frames} samples ({advice})")
                    self._set(warning=f"{msg} - {advice}")
        self._cpu_last = (now, secs)

    def _relink_safe(self, refresh_sinks: bool = False) -> None:
        try:
            graph = pw.dump()
        except pw.PipeWireError as exc:
            log.debug("relink skipped: %s", exc)
            # PipeWire not answering three looks in a row (about 20 s): restart the audio stack and the preset,
            # at most once per 10 minutes - the same as the Restart audio row, without a finger
            self._pw_fail += 1
            if (self._pw_fail >= 3 and time.monotonic() - self._last_pw_restart > 600
                    and self.status.state not in (EngineState.RESTARTING_AUDIO, EngineState.STARTING)):
                self._pw_fail = 0
                self._last_pw_restart = time.monotonic()
                recovery.note("audio", f"PipeWire has not answered for a while ({str(exc)[:80]}): restarting the audio stack and the preset")
                self.restart_audio()
            return
        self._pw_fail = 0
        if refresh_sinks:
            sinks = [(n.id, n.name, n.display_name) for n in graph.playable_sinks()]   # the chooser never offers a boxed-in jack
            if sinks != self._known_sinks:
                self._known_sinks = sinks
                self.sinks_changed.emit(sinks)
        if self.status.state != EngineState.RUNNING or self._any_dead() is not None or not self._procs:
            return
        detail, warning = self._ensure_links(graph)
        if detail != self.status.detail or warning != self.status.warning:
            self._set(detail=detail, warning=warning)
        try:
            self._watch_input(graph, time.monotonic())
        except Exception as exc:  # noqa: BLE001
            log.debug("input watch: %s", exc)

    # ---- the guitar interface: replugged by itself when it stops delivering --------------------------------
    def _watch_input(self, graph: pw.Graph, now: float) -> None:
        """Presets that take the guitar in: when the interface's stream stalls (its node in error or gone while
        the USB device is still there, USB errors in the kernel log, its dropout counter racing) the interface
        gets a software USB replug - what pulling the cable does by hand - and the links are made again."""
        kit = self._kit or {}
        if not kit.get("audio_in") or DEMO or not sys.platform.startswith("linux") or not self.settings.get("input_watchdog", True):
            return
        if now - self._started < 60 or (self._replugs and now - self._replugs[-1] < 40):
            return                                        # the start (the touch panel's own replug) and our own replugs are noise
        src, _note = self._resolve_source(graph, str(kit["audio_in"]))
        reasons: list[str] = []
        if src is not None:
            if src.card is not None:
                self._input_card, self._input_name = src.card, src.display_name
            self._input_seen = now
            if src.state == "error":
                reasons.append("its stream is in error")
            err = int(self.xrun_nodes.get(src.name, 0) or 0)
            if err - self._input_err >= 5:
                reasons.append(f"{err - self._input_err} dropouts on its stream in a few seconds")
            self._input_err = err
        elif self._input_card is not None and now - self._input_seen > 15:
            reasons.append("its stream disappeared")
        usb: list[str] = []
        if now - self._usb_checked >= 30:                  # journalctl is a process and a read: not every 2 s on a small CPU
            self._usb_checked = now
            usb = self._recent_usb_errors()
        if usb:
            reasons.append("USB errors: " + usb[-1][:90])
        if not reasons or self._input_card is None or self._replug_busy:
            return
        recent = [t for t in self._replugs if now - t < 600]
        if recent and (now - recent[-1] < 45 or len(recent) >= 3):
            return                                        # not again so soon: 45 s apart, three per ten minutes
        self._replugs.append(now)
        recovery.note("guitar input", f"{self._input_name or 'the interface'}: {'; '.join(reasons)} - replugging it over USB")
        self._set(warning="input stalled: replugging the interface…")
        threading.Thread(target=self._replug_input, args=(self._input_card,), name="usb-replug", daemon=True).start()

    def _recent_usb_errors(self) -> list[str]:
        try:
            r = subprocess.run(["journalctl", "-k", "--since", "-25s", "--no-pager", "-o", "cat"], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return []
        # real trouble only: failed transfers and protocol errors; a plain "reset ... USB device" or an info line from
        # snd_usb_audio also follows every replug, ours included, and must not start the next one
        return [ln for ln in r.stdout.splitlines()
                if re.search(r"cannot submit urb|urb status -|error -71|error -110|error -32\b|frame \d+ .*too late|"
                             r"snd_usb_audio.*(?:failed|error|invalid|timeout)|usb_set_interface failed|clock source .* not valid", ln, re.I)]

    def _replug_input(self, card: int) -> None:
        self._replug_busy = True
        try:
            r = subprocess.run(["sudo", "-n", "/usr/local/bin/soundjam-usbreset", "card", str(card)], capture_output=True, text=True, timeout=40)
            out = (r.stdout or r.stderr).strip().splitlines()
            recovery.note("guitar input", (out[-1] if out else f"replug exited {r.returncode}"))
            self._run_since = time.monotonic()            # the links are looked at every 2 s again while it comes back
            self._input_err = 0
            self._set(warning="" if r.returncode == 0 else "interface replug failed - see the recovery log")
        except (OSError, subprocess.SubprocessError) as exc:
            recovery.note("guitar input", f"replug failed: {exc}")
        finally:
            self._replug_busy = False

    def replug_input(self) -> str:
        """Settings / System check: replug the guitar interface now. Returns a line for the toast."""
        if DEMO:
            return "replugged the interface (demo)"
        card = self._input_card
        if card is None:
            try:
                g = pw.dump()
                usb = [n for n in g.sources() if n.name.startswith("alsa_input.usb-") and n.card is not None]
                if usb:
                    card = usb[0].card
                    self._input_name = usb[0].display_name
            except Exception:  # noqa: BLE001
                card = None
        if card is None:
            return "no USB audio interface to replug"
        self._replugs.append(time.monotonic())
        recovery.note("guitar input", f"replug asked from the screen: {self._input_name or card}")
        threading.Thread(target=self._replug_input, args=(card,), name="usb-replug", daemon=True).start()
        return f"Replugging {self._input_name or 'the interface'} over USB…"

    # ---- linking -----------------------------------------------------------
    def _resolve_sink(self, graph: pw.Graph, kit: dict | None = None) -> tuple[pw.Node | None, str]:
        """The output everything plays through (guitar presets included). The outputs built into USB input
        interfaces - the guitar interface's headphone jack, the Behringer's line out - sit inside the box with
        nothing plugged in, so the app never picks one by itself, never falls back to one and never honours a
        saved choice of one; Settings -> Audio output "titan" is the one deliberate exception."""
        pref = str(self.settings.get("audio_output", "auto"))
        patterns = self.settings.get("sink_patterns", {})
        playable = graph.playable_sinks()
        playable_ids = {n.id for n in playable}
        sink = None
        note = ""

        from config import DEFAULT_SETTINGS

        def first(key: str) -> pw.Node | None:
            pats = patterns.get(key) or DEFAULT_SETTINGS["sink_patterns"].get(key) or []
            for pat in (pats if isinstance(pats, list) else [pats]):
                hit = graph.find_sink(pat, playable)
                if hit is not None:
                    return hit
            return None

        if pref == "auto":
            # the jack when something is plugged into it (the analog route's jack sense), else the screen's speakers
            analog, hdmi = first("analog"), first("hdmi")
            state = graph.jack_state(analog)
            choice = hdmi if (state == "unplugged" and hdmi is not None) else (analog or hdmi)
            if choice is not None:
                where = "the screen's speakers (nothing in the jack)" if choice is hdmi and choice is not analog else "the jack"
                if choice.id != self._last_sink_id:
                    log.info("audio output auto: %s -> %s (jack %s)", where, choice.display_name, state)
                return choice, ""
            pref = "analog"
        if pref == "both":
            both = first("both")
            if both is not None:
                return both, ""
            note = "jack + screen together is not there yet (Settings -> Restart audio, or a reboot) - using the jack; "
            pref = "analog"
        pattern = patterns.get(pref)
        if pattern:
            pool = graph.sinks() if pref == "titan" else playable
            for pat in (pattern if isinstance(pattern, list) else [pattern]):
                sink = graph.find_sink(pat, pool)
                if sink is not None:
                    break
        else:
            sink = next((n for n in playable if n.name == pref), None) or graph.find_sink(re.escape(pref), playable)
        if sink is not None:
            return sink, note.rstrip("; ")
        label = {"titan": "Titan 50 USB audio", "analog": "3.5 mm jack", "hdmi": "screen speakers (HDMI)"}.get(pref, pref)
        boxed = next((n for n in graph.input_device_sinks() if n.name == pref), None)
        if boxed is not None:
            label = f"{boxed.display_name} (an input interface's own output: never used)"
        if self.settings.get("fallback_to_default_sink", True):
            fb = graph.default_sink()
            if fb is None or fb.id not in playable_ids:
                fb = playable[0] if playable else None
            if fb is not None:
                if fb.name.startswith("alsa_output.pci-") and pref in ("auto", "analog", "hdmi", "both"):
                    if fb.id != self._last_sink_id:
                        log.info("audio output '%s': nothing matched, the NUC's own card plays (%s)", pref, fb.display_name)
                    return fb, ""                          # the NUC's own card: nothing worth a banner
                return fb, f"{label} not found - using {fb.display_name}"
        return None, f"{label} not found - no audio output available"

    def _resolve_source(self, graph: pw.Graph, selection: str) -> tuple[pw.Node | None, str]:
        patterns = self.settings.get("source_patterns", {})
        pattern = patterns.get(selection, selection)
        src = graph.find_source(pattern)
        if src is None:
            label = {"guitar": "guitar interface", "titan": "Titan 50 USB audio"}.get(selection, selection)
            return None, f"{label} input not found"
        return src, ""

    @staticmethod
    def _want_links(outs: list[pw.Port], ins: list[pw.Port], override: dict | None = None) -> set[tuple[int, int]]:
        """Stereo-aware wiring between two port sets (mono sides are duplicated)."""
        ol, orr = classify_stereo(outs, override)
        il, ir = classify_stereo(ins)
        wanted: set[tuple[int, int]] = set()
        for o in ol:
            for i in il:
                wanted.add((o.id, i.id))
        for o in orr:
            for i in ir:
                wanted.add((o.id, i.id))
        return wanted

    def _ensure_links(self, graph: pw.Graph) -> tuple[str, str]:
        """Create any missing MIDI/audio links for the whole chain. Returns (detail, warning)."""
        self._attach_nodes(graph)
        with self._proc_lock:
            chain = list(self._procs)
        if not chain:
            return "no engine", ""
        kit = self._kit or {}
        main = chain[0]
        warnings: list[str] = []
        wanted: set[tuple[int, int]] = set()

        # MIDI: router -> engine
        if main.needs_midi_in:
            router_ports = graph.ports_matching(MIDI_PORT_NAME, direction="out", midi=True)
            if not router_ports:
                warnings.append("MIDI port not visible in PipeWire yet")
            elif not main.midi_in():
                warnings.append("engine has no MIDI input")
            else:
                wanted |= {(router_ports[0].id, dst.id) for dst in main.midi_in()}

        # audio in: capture device -> engine (guitar presets)
        if kit.get("audio_in"):
            src, note = self._resolve_source(graph, str(kit["audio_in"]))
            if src is None:
                warnings.append(note)
            elif not main.audio_in():
                warnings.append("engine has no audio inputs")
            else:
                wanted |= self._want_links(src.audio_outputs(), main.audio_in())

        # engine -> fx -> sink
        sink, note = self._resolve_sink(graph, kit)
        if note:
            warnings.append(note)
        sink_label = ""
        last_outs = main.audio_out()
        for stage in chain[1:]:
            if not stage.audio_in():
                warnings.append("effects chain has no audio inputs")
                break
            wanted |= self._want_links(last_outs, stage.audio_in(), kit.get("audio_out") if stage is chain[1] else None)
            last_outs = stage.audio_out()
        if sink is not None:
            sink_label = sink.display_name
            if not last_outs:
                warnings.append("engine has no audio outputs")
            else:
                left_in, right_in = pw.sink_stereo_inputs(sink)
                lefts, rights = classify_stereo(last_outs, kit.get("audio_out") if len(chain) == 1 else None)
                if left_in is not None:
                    wanted |= {(p.id, left_in.id) for p in lefts}
                if right_in is not None:
                    wanted |= {(p.id, right_in.id) for p in rights}
                if len(last_outs) > 2:
                    warnings.append(f"{len(last_outs)} engine channels summed to stereo")
            # drop audio links that point at some other sink (output switch / re-plug)
            for p in last_outs:
                for lnk in graph.links_from(p.id):
                    dst = graph.ports.get(lnk.in_port)
                    dst_node = graph.nodes.get(dst.node_id) if dst else None
                    if dst_node is not None and dst_node.is_sink and dst_node.id != sink.id:
                        pw.unlink(lnk.id)
            if sink.id != self._last_sink_id or graph.default_sink_name != sink.name:
                pw.set_default_sink(sink.id)
                self._last_sink_id = sink.id

        for out_id, in_id in sorted(wanted):
            if not graph.has_link(out_id, in_id):
                pw.link(out_id, in_id)
        if sink is not None and len(chain) > 1:
            # with an fx stage the dry engine must not also reach the sink - removed only now, after the path
            # through the effects exists, so a switch overlaps for a moment instead of going silent
            sink_ids = {n.id for n in graph.sinks()}
            for p in main.audio_out():
                for lnk in graph.links_from(p.id):
                    dst = graph.ports.get(lnk.in_port)
                    if dst is not None and dst.node_id in sink_ids:
                        pw.unlink(lnk.id)
        self.status.sink_name = sink_label
        detail = f"-> {sink_label}" if sink_label else "no audio output"
        if len(chain) > 1:
            detail = f"+{fx_display_name(active_fx_name(kit, self.settings)) or 'fx'} " + detail
        return detail, "; ".join(w for w in warnings if w)

    def output_ports(self) -> dict:
        """PipeWire port ids of what the listener hears: the last stage's (engine or master fx) outputs,
        split into left and right the same way they are linked to the sink. For the tracks recorder."""
        with self._proc_lock:
            chain = list(self._procs)
        if not chain:
            return {"left": [], "right": []}
        outs = chain[-1].audio_out()
        kit = self._kit or {}
        lefts, rights = classify_stereo(outs, kit.get("audio_out") if len(chain) == 1 else None)
        return {"left": [p.id for p in lefts], "right": [p.id for p in rights]}

    # ---- process helpers ---------------------------------------------------
    def _main(self) -> Managed | None:
        with self._proc_lock:
            return self._procs[0] if self._procs else None

    def _attach_nodes(self, graph: pw.Graph) -> None:
        with self._proc_lock:
            for m in self._procs:
                m.nodes = graph.nodes_for_pids(self._pid_family(m.pid))

    def _any_dead(self) -> tuple[Managed, int] | None:
        with self._proc_lock:
            for m in self._procs:
                rc = m.proc.poll()
                if rc is not None:
                    return m, rc
        return None

    def _pid_family(self, pid: int) -> list[int]:
        pids = [pid]
        if psutil is not None:
            try:
                pids += [c.pid for c in psutil.Process(pid).children(recursive=True)]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return pids

    # What a Carla rack prints when one of its plugins did not load (the rack keeps running without it): the
    # preset plays, minus a stage, and nothing on screen said so - "some failed" with no trace in the UI.
    PLUGIN_FAILURE_RX = re.compile(r"failed to (load|instantiate|add) (the )?plugin|plugin .* not found|could not find plugin|"
                                   r"unable to load plugin|Failed to load DLL|lilv_plugin_instantiate|Unknown plugin|"
                                   r"No such file or directory|state restore failed|failed to restore", re.I)

    def _pump_output(self, proc: subprocess.Popen, role: str) -> None:
        prefix = "" if role == "engine" else "[fx] "
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                self._log.append(prefix + line)
                self.log_line.emit(prefix + line)
                if self.PLUGIN_FAILURE_RX.search(line):
                    self._plugin_failure(prefix + line)
        except (ValueError, OSError):
            pass

    def _plugin_failure(self, line: str) -> None:
        """A plugin inside the chain failed: say so in the status warning (the top bar) and the log."""
        short = line.strip()
        if len(short) > 140:
            short = short[:137] + "..."
        log.warning("plugin trouble in '%s': %s", (self._kit or {}).get("name", "?"), short)
        warning = self.status.warning or ""
        if short not in warning:
            self._set(warning=(warning + "; " if warning else "") + "plugin failed: " + short)

    def _kill_process(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:                                    # dev box only: no process groups
                    self._terminate_tree_windows(proc, hard=False)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                proc.wait(timeout=self.GRACE_TERM)
            except subprocess.TimeoutExpired:
                log.warning("process %s ignored SIGTERM, sending SIGKILL", proc.pid)
                try:
                    if os.name == "posix":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        self._terminate_tree_windows(proc, hard=True)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=self.GRACE_KILL)
                except subprocess.TimeoutExpired:
                    log.error("process %s refuses to die", proc.pid)
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        if DEMO:
            pw.demo_register_engine(proc.pid, False)

    @staticmethod
    def _terminate_tree_windows(proc: subprocess.Popen, hard: bool) -> None:
        procs = []
        if psutil is not None:
            try:
                procs = psutil.Process(proc.pid).children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                procs = []
        for p in procs:
            try:
                p.kill() if hard else p.terminate()
            except Exception:
                pass
        proc.kill() if hard else proc.terminate()

    def _stop_all_sync(self) -> None:
        with self._start_lock:
            with self._proc_lock:
                procs = list(self._procs)
                self._procs = []
            if not procs:
                return
            self._set(EngineState.STOPPING, "Stopping previous engine...")
            for m in reversed(procs):
                self._kill_process(m.proc)
            self._last_sink_id = None

    def _error_summary(self, width: int = 160) -> str:
        """Most useful line of the recent process output (errors first, else the last line)."""
        lines = [ln for ln in list(self._log)[-15:] if ln and not ln.startswith("$ ")]
        if not lines:
            return "(no output)"
        rx = re.compile(r"error|fail|cannot|can't|could not|not found|no such|invalid|unable|denied|segmentation", re.I)
        hits = [ln for ln in lines if rx.search(ln)]
        line = (hits or lines)[-1].strip()
        return line if len(line) <= width else line[:width - 3] + "..."

    def _fail(self, message: str) -> None:
        log.error("engine failed: %s", message)
        self._set(EngineState.FAILED, message, pid=None)
