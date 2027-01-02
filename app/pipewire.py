"""
SoundJam - thin, dependency-free wrappers around the PipeWire command line tools.

    pw-dump      -> Graph (nodes, ports, links, clients, default sink)
    pw-link      -> connect / disconnect ports
    wpctl        -> master volume, default sink
    pw-metadata  -> pin the graph quantum (latency)
    systemctl    -> restart the user's audio stack ("Restart Audio" panic button)

Everything here is synchronous and may block for a few tens of milliseconds
(pw-dump on a small graph), so engine_manager.py calls it from worker threads.
In DEMO mode (SOUNDJAM_DEMO=1) a fake graph is returned so the UI runs anywhere.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Iterable

from config import DEMO

log = logging.getLogger("soundjam.pipewire")

# Simulation hook: when SOUNDJAM_SIM_TOOLS points at a python script, every
# command line tool (pw-dump, pw-link, wpctl, pw-metadata, systemctl) is run as
# `python <script> <tool> <args...>` instead. See tests/sim/pwsim.py.
SIM_TOOLS = os.environ.get("SOUNDJAM_SIM_TOOLS")


def tool_argv(tool: str, args: list[str]) -> list[str]:
    if SIM_TOOLS:
        return [sys.executable, SIM_TOOLS, tool, *args]
    return [tool, *args]


def run_tool(tool: str, args: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess:
    """Run a command line tool; raises FileNotFoundError / TimeoutExpired like subprocess."""
    return subprocess.run(tool_argv(tool, args), capture_output=True, text=True, timeout=timeout)


class PipeWireError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# graph model
# --------------------------------------------------------------------------- #

@dataclass
class Port:
    id: int
    node_id: int
    name: str
    alias: str
    direction: str          # "in" | "out"
    is_midi: bool
    channel: str = ""       # audio.channel, e.g. FL / FR / MONO

    @property
    def label(self) -> str:
        return self.alias or self.name


@dataclass
class Node:
    id: int
    name: str
    description: str
    nick: str
    media_class: str
    client_id: int | None
    pid: int | None
    ports: list[Port] = field(default_factory=list)
    state: str = ""                      # running / idle / suspended / error
    card: int | None = None              # ALSA card number (api.alsa.card) for ALSA devices
    device_id: int | None = None         # PipeWire device object this node belongs to
    driver: bool = False                 # the node that drives the graph clock

    @property
    def device_key(self) -> str:
        """What identifies the physical device inside an ALSA node name: 'usb-BEHRINGER_UMC22-00' for both
        alsa_input.usb-BEHRINGER_UMC22-00.analog-stereo and alsa_output.usb-BEHRINGER_UMC22-00.analog-stereo."""
        m = re.match(r"^alsa_(?:input|output)\.(.+?)(?:\.[^.]*)?$", self.name)
        return m.group(1) if m else ""

    @property
    def is_sink(self) -> bool:
        return self.media_class == "Audio/Sink"

    @property
    def is_source(self) -> bool:
        return self.media_class in ("Audio/Source", "Audio/Source/Virtual")

    def audio_outputs(self) -> list[Port]:
        return [p for p in self.ports if p.direction == "out" and not p.is_midi]

    def audio_inputs(self) -> list[Port]:
        return [p for p in self.ports if p.direction == "in" and not p.is_midi]

    def midi_inputs(self) -> list[Port]:
        return [p for p in self.ports if p.direction == "in" and p.is_midi]

    def midi_outputs(self) -> list[Port]:
        return [p for p in self.ports if p.direction == "out" and p.is_midi]

    @property
    def display_name(self) -> str:
        return self.description or self.nick or self.name


@dataclass
class Link:
    id: int
    out_port: int
    in_port: int


@dataclass
class Graph:
    nodes: dict[int, Node] = field(default_factory=dict)
    ports: dict[int, Port] = field(default_factory=dict)
    links: list[Link] = field(default_factory=list)
    client_pids: dict[int, int] = field(default_factory=dict)   # client id -> pid
    default_sink_name: str | None = None
    routes: dict[int, list[dict]] = field(default_factory=dict)  # device id -> its routes (ports): name, direction, available, active

    # -- queries ------------------------------------------------------------
    def nodes_for_pids(self, pids: Iterable[int]) -> list[Node]:
        pidset = set(int(p) for p in pids)
        out = []
        for n in self.nodes.values():
            pid = n.pid
            if pid is None and n.client_id is not None:
                pid = self.client_pids.get(n.client_id)
            if pid is not None and pid in pidset:
                out.append(n)
        return out

    def sinks(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.is_sink]

    def default_sink(self) -> Node | None:
        if not self.default_sink_name:
            return None
        for n in self.sinks():
            if n.name == self.default_sink_name:
                return n
        return None

    def sources(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.is_source]

    def find_source(self, pattern: str) -> Node | None:
        """First capture device whose name/description matches the regex (case-insensitive)."""
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(pattern), re.IGNORECASE)
        for n in self.sources():
            if any(rx.search(s or "") for s in (n.name, n.description, n.nick)):
                return n
        return None

    def output_routes(self, sink: Node | None) -> list[dict]:
        """The output routes (ports) of the device behind a sink: headphones, line out, speaker, HDMI... with what
        the hardware reports about them (available yes / no / unknown = jack sense) and which one is active."""
        if sink is None or sink.device_id is None:
            return []
        return [r for r in self.routes.get(sink.device_id, []) if str(r.get("direction", "")).lower().startswith("out")]

    def jack_state(self, sink: Node | None) -> str:
        """'plugged' / 'unplugged' / 'unknown': is something in the analog jack? Only the route that is actually
        playing counts (a codec's idle headphone route saying "no" while its line-out plays must not silence it);
        "unknown" (no jack sense at all) is treated as plugged by the callers."""
        routes = self.output_routes(sink)
        active = [r for r in routes if r.get("active")]
        for r in active or routes:
            av = str(r.get("available", "unknown")).lower()
            if av == "yes":
                return "plugged"
            if av == "no" and active:
                return "unplugged"
        return "unknown"

    def input_device_sinks(self) -> list[Node]:
        """The outputs built into USB input interfaces: the guitar interface's headphone jack, the Behringer's
        line out, a USB microphone's headphone socket, the Titan 50's USB playback. They sit inside the box and
        nothing listens there, so SoundJam never plays through one by itself; only Settings -> Audio output
        naming the Titan reaches it. A USB speaker or DAC has no input and stays an ordinary output."""
        capture = {n.device_key for n in self.sources() if n.device_key.startswith("usb-")}
        return [n for n in self.sinks() if n.device_key and n.device_key in capture]

    def playable_sinks(self) -> list[Node]:
        """Every output the app may pick by itself (see input_device_sinks)."""
        boxed = {n.id for n in self.input_device_sinks()}
        return [n for n in self.sinks() if n.id not in boxed]

    def find_sink(self, pattern: str, nodes: list[Node] | None = None) -> Node | None:
        """First sink (of `nodes`; every sink when None) whose name/description/nick matches the regex
        (case-insensitive)."""
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(pattern), re.IGNORECASE)
        for n in (self.sinks() if nodes is None else nodes):
            if any(rx.search(s or "") for s in (n.name, n.description, n.nick)):
                return n
        return None

    def ports_matching(self, needle: str, direction: str | None = None,
                       midi: bool | None = None) -> list[Port]:
        out = []
        for p in self.ports.values():
            if direction and p.direction != direction:
                continue
            if midi is not None and p.is_midi != midi:
                continue
            if needle in p.name or needle in p.alias:
                out.append(p)
        return out

    def has_link(self, out_port: int, in_port: int) -> bool:
        return any(l.out_port == out_port and l.in_port == in_port for l in self.links)

    def links_from(self, out_port: int) -> list[Link]:
        return [l for l in self.links if l.out_port == out_port]


def sink_stereo_inputs(sink: Node) -> tuple[Port | None, Port | None]:
    """Return the (left, right) playback ports of a sink. Mono sinks give (m, m)."""
    ins = sink.audio_inputs()
    left = right = None
    for p in ins:
        ch = (p.channel or "").upper()
        if ch in ("FL", "L", "LEFT") or p.name.endswith("_FL"):
            left = p
        elif ch in ("FR", "R", "RIGHT") or p.name.endswith("_FR"):
            right = p
        elif ch in ("MONO",) and left is None and right is None:
            left = right = p
    if left is None and right is None and ins:
        left = ins[0]
        right = ins[1] if len(ins) > 1 else ins[0]
    elif left is None:
        left = right
    elif right is None:
        right = left
    return left, right


# --------------------------------------------------------------------------- #
# pw-dump parsing
# --------------------------------------------------------------------------- #

def _parse_dump(objects: list[dict]) -> Graph:
    g = Graph()
    for o in objects:
        typ = o.get("type", "")
        info = o.get("info") or {}
        props = info.get("props") or {}
        oid = o.get("id")
        if oid is None:
            continue
        if typ == "PipeWire:Interface:Client":
            pid = props.get("pipewire.sec.pid", props.get("application.process.id"))
            try:
                if pid is not None:
                    g.client_pids[int(oid)] = int(pid)
            except (TypeError, ValueError):
                pass
        elif typ == "PipeWire:Interface:Node":
            pid = props.get("application.process.id")
            try:
                pid = int(pid) if pid is not None else None
            except (TypeError, ValueError):
                pid = None
            cid = props.get("client.id")
            try:
                cid = int(cid) if cid is not None else None
            except (TypeError, ValueError):
                cid = None
            card = props.get("api.alsa.card")
            try:
                card = int(card) if card is not None else None
            except (TypeError, ValueError):
                card = None
            dev = props.get("device.id")
            try:
                dev = int(dev) if dev is not None else None
            except (TypeError, ValueError):
                dev = None
            g.nodes[int(oid)] = Node(
                id=int(oid),
                name=str(props.get("node.name", "")),
                description=str(props.get("node.description", "")),
                nick=str(props.get("node.nick", "")),
                media_class=str(props.get("media.class", "")),
                client_id=cid,
                pid=pid,
                state=str(info.get("state", "")),
                card=card,
                device_id=dev,
                driver=bool(props.get("node.driver", False)),
            )
        elif typ == "PipeWire:Interface:Device":
            params = info.get("params") or {}
            active = {str(r.get("name")) for r in (params.get("Route") or []) if isinstance(r, dict)}
            routes = []
            for r in (params.get("EnumRoute") or []):
                if not isinstance(r, dict):
                    continue
                routes.append({"name": str(r.get("name", "")), "description": str(r.get("description", "")),
                               "direction": str(r.get("direction", "")), "available": str(r.get("available", "unknown")),
                               "active": str(r.get("name")) in active})
            if routes:
                g.routes[int(oid)] = routes
        elif typ == "PipeWire:Interface:Port":
            direction = str(info.get("direction") or props.get("port.direction") or "")
            direction = "in" if direction.startswith("in") else "out"
            fmt = str(props.get("format.dsp", "")).lower()
            is_midi = ("midi" in fmt) or ("ump" in fmt) or ("control" in fmt)
            try:
                node_id = int(props.get("node.id"))
            except (TypeError, ValueError):
                continue
            g.ports[int(oid)] = Port(
                id=int(oid),
                node_id=node_id,
                name=str(props.get("port.name", "")),
                alias=str(props.get("port.alias", "")),
                direction=direction,
                is_midi=is_midi,
                channel=str(props.get("audio.channel", "")),
            )
        elif typ == "PipeWire:Interface:Link":
            try:
                g.links.append(Link(int(oid), int(info["output-port-id"]), int(info["input-port-id"])))
            except (KeyError, TypeError, ValueError):
                continue
        elif typ == "PipeWire:Interface:Metadata":
            mprops = o.get("props") or props
            if mprops.get("metadata.name") == "default":
                for entry in o.get("metadata") or []:
                    if entry.get("key") == "default.audio.sink":
                        val = entry.get("value")
                        if isinstance(val, dict):
                            g.default_sink_name = val.get("name")
                        elif isinstance(val, str):
                            g.default_sink_name = val
    for p in g.ports.values():
        n = g.nodes.get(p.node_id)
        if n is not None:
            n.ports.append(p)
    return g


def dump() -> Graph:
    """Snapshot the PipeWire graph. Raises PipeWireError if the daemon is unreachable."""
    if DEMO:
        return _demo_graph()
    try:
        res = run_tool("pw-dump", [], timeout=8)
    except FileNotFoundError:
        raise PipeWireError("pw-dump not found - is pipewire installed?")
    except subprocess.TimeoutExpired:
        raise PipeWireError("pw-dump timed out")
    if res.returncode != 0:
        raise PipeWireError(f"pw-dump failed: {res.stderr.strip() or res.returncode}")
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise PipeWireError(f"pw-dump returned invalid JSON: {exc}")
    if not isinstance(data, list):
        raise PipeWireError("pw-dump returned unexpected data")
    return _parse_dump(data)


def wait_for_daemon(timeout: float = 15.0) -> bool:
    """Block until pw-dump answers (used after a stack restart)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            dump()
            return True
        except PipeWireError:
            time.sleep(0.4)
    return False


# --------------------------------------------------------------------------- #
# linking
# --------------------------------------------------------------------------- #

def link(out_port: int, in_port: int) -> bool:
    """Connect two ports by id. An already existing link counts as success."""
    if DEMO:
        return True
    try:
        res = run_tool("pw-link", [str(out_port), str(in_port)])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("pw-link failed: %s", exc)
        return False
    if res.returncode == 0 or "exists" in (res.stderr + res.stdout).lower():
        return True
    log.warning("pw-link %s -> %s: %s", out_port, in_port, (res.stderr or res.stdout).strip())
    return False


def unlink(link_id: int) -> None:
    if DEMO:
        return
    try:
        run_tool("pw-link", ["-d", str(link_id)])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("pw-link -d failed: %s", exc)


# --------------------------------------------------------------------------- #
# volume / default sink (wpctl)
# --------------------------------------------------------------------------- #

_demo_volume = {"vol": 0.7, "muted": False}


def routes_text(graph: Graph) -> str:
    """One line per output route of the NUC's own outputs, for the System check and the report: what the hardware
    says about the jacks (the analog jack's sense, HDMI's presence) and which route each sink uses."""
    lines = []
    for n in sorted(graph.sinks(), key=lambda n: n.name):
        rs = graph.output_routes(n)
        if not rs:
            lines.append(f"{n.display_name} ({n.name}): no route information")
            continue
        parts = [f"{r['description'] or r['name']}: {'active, ' if r['active'] else ''}{r['available']}" for r in rs]
        lines.append(f"{n.display_name} ({n.name}): " + "; ".join(parts) + f"   jack: {graph.jack_state(n)}")
    return "\n".join(lines)


def set_default_sink(node_id: int) -> None:
    if DEMO:
        return
    try:
        run_tool("wpctl", ["set-default", str(node_id)])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("wpctl set-default failed: %s", exc)


def get_volume(target: str = "@DEFAULT_AUDIO_SINK@") -> tuple[float, bool]:
    """Return (volume 0..1, muted) of the default sink."""
    if DEMO:
        return _demo_volume["vol"], _demo_volume["muted"]
    try:
        res = run_tool("wpctl", ["get-volume", target])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0.0, False
    m = re.search(r"Volume:\s*([0-9.]+)", res.stdout)
    vol = float(m.group(1)) if m else 0.0
    return min(vol, 1.5), "MUTED" in res.stdout


def set_volume(frac: float, target: str = "@DEFAULT_AUDIO_SINK@") -> None:
    frac = max(0.0, min(1.0, float(frac)))
    if DEMO:
        _demo_volume["vol"] = frac
        return
    try:
        run_tool("wpctl", ["set-volume", target, f"{frac:.3f}"])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("wpctl set-volume failed: %s", exc)


def set_mute(muted: bool, target: str = "@DEFAULT_AUDIO_SINK@") -> None:
    if DEMO:
        _demo_volume["muted"] = muted
        return
    try:
        run_tool("wpctl", ["set-mute", target, "1" if muted else "0"])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("wpctl set-mute failed: %s", exc)


# --------------------------------------------------------------------------- #
# quantum / latency (pw-metadata)
# --------------------------------------------------------------------------- #

def set_force_quantum(frames: int | None) -> None:
    """
    Pin the global graph quantum so every client runs at exactly `frames`
    samples per period. None clears the pin.
    """
    if DEMO:
        return
    try:
        run_tool("pw-metadata", ["-n", "settings", "0", "clock.force-quantum", str(frames or 0)])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.warning("pw-metadata failed: %s", exc)


def set_force_rate(rate: int | None) -> None:
    if DEMO:
        return
    try:
        run_tool("pw-metadata", ["-n", "settings", "0", "clock.force-rate", str(rate or 0)])
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.warning("pw-metadata failed: %s", exc)


# --------------------------------------------------------------------------- #
# audio stack restart
# --------------------------------------------------------------------------- #

def restart_audio_stack(timeout: float = 20.0) -> bool:
    """Restart the user's PipeWire/WirePlumber services and wait for the daemon."""
    if DEMO:
        time.sleep(1.0)
        return True
    units = ["pipewire.service", "pipewire-pulse.service", "wireplumber.service"]
    try:
        run_tool("systemctl", ["--user", "restart", *units], timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        log.error("could not restart audio stack: %s", exc)
        return False
    return wait_for_daemon(timeout)


_FORMAT_TOKEN = re.compile(r"^(S8|U8|S16|S24|S24_32|S32|F32|F64|ALAW|ULAW)(LE|BE|P)?$|^(MIDI|DSP)$")


def parse_pw_top(text: str) -> dict[str, int]:
    """node name -> dropouts (the ERR column) from `pw-top -b` output. Columns: S ID QUANT RATE WAIT BUSY W/Q B/Q
    ERR FORMAT NAME; followers carry a '+ ' before the name; FORMAT is up to three tokens or nothing."""
    out: dict[str, int] = {}
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) < 9 or parts[0] not in ("S", "R", "I", "E", "C") or not parts[1].isdigit():
            continue
        try:
            err = int(parts[8])
        except ValueError:
            continue
        rest = parts[9:]
        if rest and _FORMAT_TOKEN.match(rest[0]):
            rest = rest[3:] if len(rest) >= 3 and rest[1].isdigit() else rest[1:]
        name = " ".join(rest).lstrip("+ ").strip() or f"node {parts[1]}"
        out[name] = out.get(name, 0) + err
    return out


def xrun_counts(timeout: float = 4.0) -> dict[str, int]:
    """Dropouts (xruns) per PipeWire node since the node started (pw-top); {} when pw-top is not there."""
    if DEMO:
        return {}
    try:
        res = run_tool("pw-top", ["-b", "-n", "1"], timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return {}
    return parse_pw_top(res.stdout or "") if res.returncode == 0 else {}


def system_power(action: str) -> bool:
    """action: 'poweroff' | 'reboot' (systemd; needs polkit/sudo-less permission for the kiosk user)."""
    if DEMO:
        return True
    try:
        subprocess.Popen(tool_argv("systemctl", [action]))
        return True
    except OSError as exc:
        log.error("systemctl %s failed: %s", action, exc)
        return False


def play_file(path: str, target: int | None = None, volume: float | None = None) -> subprocess.Popen | None:
    """Start playing an audio file (wav/flac/ogg/mp3) with pw-play; returns the process or None.
    volume: linear 0..1 (pw-play --volume)."""
    if DEMO:
        return None
    args = []
    if volume is not None:
        args += ["--volume", f"{max(0.0, min(1.0, float(volume))):.2f}"]
    if target is not None:
        args += ["--target", str(target)]
    args.append(path)
    try:
        return subprocess.Popen(tool_argv("pw-play", args), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        log.warning("pw-play failed: %s", exc)
        return None


def tools_available() -> dict[str, bool]:
    if SIM_TOOLS:
        return {t: True for t in ("pw-dump", "pw-link", "wpctl", "pw-metadata")}
    return {t: shutil.which(t) is not None for t in ("pw-dump", "pw-link", "wpctl", "pw-metadata")}


# --------------------------------------------------------------------------- #
# demo graph (no hardware)
# --------------------------------------------------------------------------- #

def _demo_graph() -> Graph:
    import os
    objs = [
        {"id": 1, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
         "metadata": [{"subject": 0, "key": "default.audio.sink", "type": "Spa:String:JSON",
                       "value": {"name": "alsa_output.usb-Simmons_Titan_50-00.analog-stereo"}}]},
        {"id": 40, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": "alsa_output.usb-Simmons_Titan_50-00.analog-stereo",
            "node.description": "Simmons Titan 50 USB Audio", "media.class": "Audio/Sink"}}},
        {"id": 41, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
            "node.id": 40, "port.name": "playback_FL", "audio.channel": "FL",
            "format.dsp": "32 bit float mono audio"}}},
        {"id": 42, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
            "node.id": 40, "port.name": "playback_FR", "audio.channel": "FR",
            "format.dsp": "32 bit float mono audio"}}},
        {"id": 50, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": "alsa_output.pci-0000_00_1f.3.analog-stereo",
            "node.description": "Built-in Audio Analog Stereo", "media.class": "Audio/Sink"}}},
        {"id": 51, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
            "node.id": 50, "port.name": "playback_FL", "audio.channel": "FL",
            "format.dsp": "32 bit float mono audio"}}},
        {"id": 52, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
            "node.id": 50, "port.name": "playback_FR", "audio.channel": "FR",
            "format.dsp": "32 bit float mono audio"}}},
        {"id": 60, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": "Midi-Bridge", "media.class": "Midi/Bridge"}}},
        {"id": 61, "type": "PipeWire:Interface:Port", "info": {"direction": "output", "props": {
            "node.id": 60, "port.name": "SoundJam:(capture_0) SoundJam_MIDI_Out",
            "port.alias": "SoundJam:SoundJam_MIDI_Out", "format.dsp": "8 bit raw midi"}}},
    ]
    # fake engine owned by every live child pid we know about (see engine_manager demo)
    for i, pid in enumerate(sorted(_demo_engine_pids)):
        base = 100 + i * 10
        objs += [
            {"id": base, "type": "PipeWire:Interface:Client", "info": {"props": {"pipewire.sec.pid": pid}}},
            {"id": base + 1, "type": "PipeWire:Interface:Node", "info": {"props": {
                "node.name": "SoundJam_Sampler", "client.id": base}}},
            {"id": base + 2, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
                "node.id": base + 1, "port.name": "input", "format.dsp": "8 bit raw midi"}}},
            {"id": base + 3, "type": "PipeWire:Interface:Port", "info": {"direction": "output", "props": {
                "node.id": base + 1, "port.name": "output_left", "format.dsp": "32 bit float mono audio"}}},
            {"id": base + 4, "type": "PipeWire:Interface:Port", "info": {"direction": "output", "props": {
                "node.id": base + 1, "port.name": "output_right", "format.dsp": "32 bit float mono audio"}}},
            {"id": base + 5, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
                "node.id": base + 1, "port.name": "audio-in1", "format.dsp": "32 bit float mono audio"}}},
            {"id": base + 6, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
                "node.id": base + 1, "port.name": "audio-in2", "format.dsp": "32 bit float mono audio"}}},
        ]
    _ = os
    return _parse_dump(objs)


_demo_engine_pids: set[int] = set()


def demo_register_engine(pid: int, present: bool) -> None:
    """Demo mode only: make a fake engine's ports appear/disappear in the graph."""
    if present:
        _demo_engine_pids.add(pid)
    else:
        _demo_engine_pids.discard(pid)
