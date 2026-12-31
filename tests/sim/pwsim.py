#!/usr/bin/env python3
"""
Fake PipeWire tool chain for SoundJam simulations.

Emulates the command line tools SoundJam shells out to (pw-dump, pw-link, wpctl,
pw-metadata, systemctl) on top of a JSON state file, so the real subprocess
code paths in app/pipewire.py and app/engine_manager.py get exercised without
PipeWire or audio hardware. Point the app at it with:

    SOUNDJAM_SIM_STATE=/tmp/sim.json SOUNDJAM_SIM_TOOLS=tests/sim/pwsim.py \\
    SOUNDJAM_SIM_ENGINES=tests/sim/fake_engine.py python3 app/main.py --windowed

State knobs (edit the JSON or use the Python API from tests):
    titan_present / analog_present   hot-plug the USB and on-board sinks
    router_port                      whether the ALSA-seq bridge shows SoundJam_MIDI_Out
    down_until                       pw-dump fails until this monotonic timestamp
"""
from __future__ import annotations

import json
import os
import sys
import time

STATE_PATH = os.environ.get("SOUNDJAM_SIM_STATE") or os.path.join(os.path.dirname(__file__), "sim-state.json")

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None

TITAN_NAME = "alsa_output.usb-Simmons_Titan_50-00.analog-stereo"
ANALOG_NAME = "alsa_output.pci-0000_00_1f.3.analog-stereo"
IDS = {"titan": 40, "analog": 50, "bridge": 60, "guitar": 70}
GUITAR_NAME = "alsa_input.usb-BEHRINGER_UMC202HD-00.analog-stereo"
ENGINE_BASE, ENGINE_STRIDE = 100, 32


def default_state() -> dict:
    return {
        "titan_present": True,
        "analog_present": True,
        "guitar_present": False,
        "default_sink": "titan",
        "router_port": True,
        "volume": 0.7,
        "muted": False,
        "metadata": {},
        "engines": {},           # pid -> {"slot": n, "name": str, "ports": [{"name","dir","midi"}]}
        "next_slot": 0,
        "links": [],             # [id, out_port_id, in_port_id]
        "next_link_id": 1000,
        "down_until": 0.0,
        "restarts": 0,
        "events": [],
    }


# --------------------------------------------------------------------------- #
# state file with a crude cross-platform lock
# --------------------------------------------------------------------------- #

class Locked:
    def __init__(self, path: str = STATE_PATH):
        self.path = path
        self.lock = path + ".lock"
        self.state: dict = {}

    def __enter__(self) -> dict:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.lock) > 3.0:   # stale lock
                        os.unlink(self.lock)
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError("sim state lock timeout")
                time.sleep(0.005)
        self.state = load_state(self.path)
        return self.state

    def __exit__(self, *exc) -> None:
        try:
            if exc[0] is None:
                save_state(self.state, self.path)
        finally:
            try:
                os.unlink(self.lock)
            except OSError:
                pass


def load_state(path: str = STATE_PATH) -> dict:
    # On Windows a reader can catch the file mid-rename (missing for a moment, or a writer's
    # half-written temp just swapped in): retry briefly instead of pretending the graph is empty.
    data = None
    for attempt in range(8):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            break
        except (OSError, json.JSONDecodeError):
            if attempt == 7 or not any(f.startswith(os.path.basename(path)) for f in os.listdir(os.path.dirname(path) or ".")):
                break
            time.sleep(0.01 * (attempt + 1))
    if data is None:
        data = default_state()
    base = default_state()
    base.update(data)
    return base


def save_state(state: dict, path: str = STATE_PATH) -> None:
    # Several fake engines write concurrently; on Windows a rename can hit a reader's open
    # handle (PermissionError) for a moment, so retry briefly instead of killing the engine.
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.02 * (attempt + 1))


def reset(path: str = STATE_PATH, **overrides) -> None:
    st = default_state()
    st.update(overrides)
    save_state(st, path)


def set_knob(key: str, value, path: str = STATE_PATH) -> None:
    with Locked(path) as st:
        st[key] = value
        _prune(st)


def event_log(path: str = STATE_PATH) -> list:
    return load_state(path)["events"]


# --------------------------------------------------------------------------- #
# graph construction
# --------------------------------------------------------------------------- #

def _prune(st: dict) -> None:
    """Drop engines whose process died (PipeWire removes dead clients) and dangling links."""
    alive = {}
    for pid, eng in st["engines"].items():
        ok = True
        if psutil is not None:
            ok = psutil.pid_exists(int(pid))
        if ok:
            alive[pid] = eng
    st["engines"] = alive
    valid = set(_all_port_ids(st))
    st["links"] = [l for l in st["links"] if l[1] in valid and l[2] in valid]


def engine_port_ids(eng: dict) -> list[tuple[int, dict]]:
    base = ENGINE_BASE + eng["slot"] * ENGINE_STRIDE
    return [(base + 2 + i, p) for i, p in enumerate(eng["ports"])]


def _all_port_ids(st: dict) -> list[int]:
    ids = []
    if st["titan_present"]:
        ids += [IDS["titan"] + 1, IDS["titan"] + 2]
    if st["analog_present"]:
        ids += [IDS["analog"] + 1, IDS["analog"] + 2]
    if st["router_port"]:
        ids.append(IDS["bridge"] + 1)
    if st.get("guitar_present"):
        ids += [IDS["guitar"] + 1, IDS["guitar"] + 2]
    for eng in st["engines"].values():
        ids += [pid for pid, _ in engine_port_ids(eng)]
    return ids


def build_dump(st: dict) -> list[dict]:
    objs: list[dict] = []
    default_name = TITAN_NAME if st["default_sink"] == "titan" else ANALOG_NAME
    objs.append({"id": 1, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
                 "metadata": [{"subject": 0, "key": "default.audio.sink", "type": "Spa:String:JSON",
                               "value": {"name": default_name}}]})
    for key, name, desc, present in (("titan", TITAN_NAME, "Simmons Titan 50 USB Audio", st["titan_present"]),
                                     ("analog", ANALOG_NAME, "Built-in Audio Analog Stereo", st["analog_present"])):
        if not present:
            continue
        nid = IDS[key]
        objs.append({"id": nid, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": name, "node.description": desc, "media.class": "Audio/Sink"}}})
        for off, ch in ((1, "FL"), (2, "FR")):
            objs.append({"id": nid + off, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {
                "node.id": nid, "port.name": f"playback_{ch}", "audio.channel": ch,
                "format.dsp": "32 bit float mono audio"}}})
    if st.get("guitar_present"):
        gid = IDS["guitar"]
        objs.append({"id": gid, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": GUITAR_NAME, "node.description": "UMC202HD Analog Stereo", "media.class": "Audio/Source"}}})
        for off, ch in ((1, "FL"), (2, "FR")):
            objs.append({"id": gid + off, "type": "PipeWire:Interface:Port", "info": {"direction": "output", "props": {
                "node.id": gid, "port.name": f"capture_{ch}", "audio.channel": ch,
                "format.dsp": "32 bit float mono audio"}}})
    objs.append({"id": IDS["bridge"], "type": "PipeWire:Interface:Node", "info": {"props": {
        "node.name": "Midi-Bridge", "media.class": "Midi/Bridge"}}})
    if st["router_port"]:
        objs.append({"id": IDS["bridge"] + 1, "type": "PipeWire:Interface:Port", "info": {"direction": "output", "props": {
            "node.id": IDS["bridge"], "port.name": "SoundJam:(capture_0) SoundJam_MIDI_Out",
            "port.alias": "SoundJam:SoundJam_MIDI_Out", "format.dsp": "8 bit raw midi"}}})
    for pid, eng in st["engines"].items():
        base = ENGINE_BASE + eng["slot"] * ENGINE_STRIDE
        objs.append({"id": base, "type": "PipeWire:Interface:Client", "info": {"props": {
            "pipewire.sec.pid": int(pid), "application.process.id": int(pid), "application.name": eng["name"]}}})
        objs.append({"id": base + 1, "type": "PipeWire:Interface:Node", "info": {"props": {
            "node.name": eng["name"], "client.id": base}}})
        for port_id, p in engine_port_ids(eng):
            objs.append({"id": port_id, "type": "PipeWire:Interface:Port", "info": {
                "direction": "input" if p["dir"] == "in" else "output",
                "props": {"node.id": base + 1, "port.name": p["name"], "port.alias": f"{eng['name']}:{p['name']}",
                          "format.dsp": "8 bit raw midi" if p.get("midi") else "32 bit float mono audio"}}})
    for lid, out_id, in_id in st["links"]:
        objs.append({"id": lid, "type": "PipeWire:Interface:Link", "info": {"output-port-id": out_id, "input-port-id": in_id}})
    return objs


# --------------------------------------------------------------------------- #
# engine registration (used by fake_engine.py)
# --------------------------------------------------------------------------- #

def register_engine(pid: int, name: str, ports: list[dict], path: str = STATE_PATH) -> None:
    with Locked(path) as st:
        _prune(st)
        slot = st["next_slot"]
        st["next_slot"] = slot + 1
        st["engines"][str(pid)] = {"slot": slot, "name": name, "ports": ports}
        st["events"].append(["engine-up", name, pid])


def unregister_engine(pid: int, path: str = STATE_PATH) -> None:
    with Locked(path) as st:
        st["engines"].pop(str(pid), None)
        _prune(st)
        st["events"].append(["engine-down", pid])


# --------------------------------------------------------------------------- #
# query helpers for tests
# --------------------------------------------------------------------------- #

def describe_links(path: str = STATE_PATH) -> list[tuple[str, str]]:
    """Human readable (out, in) pairs, e.g. ('SoundJam_sfizz:output_left', 'titan:playback_FL')."""
    st = load_state(path)
    _prune(st)
    names: dict[int, str] = {}
    if st["titan_present"]:
        names[IDS["titan"] + 1] = "titan:playback_FL"
        names[IDS["titan"] + 2] = "titan:playback_FR"
    if st["analog_present"]:
        names[IDS["analog"] + 1] = "analog:playback_FL"
        names[IDS["analog"] + 2] = "analog:playback_FR"
    names[IDS["bridge"] + 1] = "router:SoundJam_MIDI_Out"
    names[IDS["guitar"] + 1] = "guitar:capture_FL"
    names[IDS["guitar"] + 2] = "guitar:capture_FR"
    for eng in st["engines"].values():
        for port_id, p in engine_port_ids(eng):
            names[port_id] = f"{eng['name']}:{p['name']}"
    return sorted((names.get(o, str(o)), names.get(i, str(i))) for _, o, i in st["links"])


def engine_pids(path: str = STATE_PATH) -> list[int]:
    st = load_state(path)
    _prune(st)
    return [int(p) for p in st["engines"]]


# --------------------------------------------------------------------------- #
# command line emulation
# --------------------------------------------------------------------------- #

def _sink_id_by_name(st: dict, name: str) -> int | None:
    return {TITAN_NAME: IDS["titan"], ANALOG_NAME: IDS["analog"]}.get(name)


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: pwsim.py <tool> [args]", file=sys.stderr)
        return 2
    tool, args = argv[0], argv[1:]
    with Locked(STATE_PATH) as st:
        st["events"].append([tool, *args])
        if tool != "systemctl" and time.time() < st["down_until"]:
            print("Error: Connection refused (daemon restarting)", file=sys.stderr)
            return 1
        _prune(st)

        if tool == "pw-dump":
            print(json.dumps(build_dump(st)))
            return 0

        if tool == "pw-link":
            if args and args[0] == "-d":
                lid = int(args[1])
                st["links"] = [l for l in st["links"] if l[0] != lid]
                return 0
            out_id, in_id = int(args[0]), int(args[1])
            valid = set(_all_port_ids(st))
            if out_id not in valid or in_id not in valid:
                print("failed to link ports: No such file or directory", file=sys.stderr)
                return 1
            if any(l[1] == out_id and l[2] == in_id for l in st["links"]):
                print("failed to link ports: File exists", file=sys.stderr)
                return 1
            st["links"].append([st["next_link_id"], out_id, in_id])
            st["next_link_id"] += 1
            return 0

        if tool == "wpctl":
            sub = args[0] if args else ""
            if sub == "set-default":
                nid = int(args[1])
                if nid == IDS["titan"] and st["titan_present"]:
                    st["default_sink"] = "titan"
                elif nid == IDS["analog"] and st["analog_present"]:
                    st["default_sink"] = "analog"
                else:
                    print("Object not found", file=sys.stderr)
                    return 1
                return 0
            if sub == "get-volume":
                print(f"Volume: {st['volume']:.2f}" + (" [MUTED]" if st["muted"] else ""))
                return 0
            if sub == "set-volume":
                v = args[2]
                st["volume"] = float(v[:-1]) / 100 if v.endswith("%") else float(v)
                return 0
            if sub == "set-mute":
                st["muted"] = args[2] in ("1", "true", "yes")
                return 0
            print(f"unknown wpctl command {sub}", file=sys.stderr)
            return 1

        if tool == "pw-play":
            st["events"].append(["PLAY", args[-1] if args else ""])
            return 0

        if tool == "pw-metadata":
            # pw-metadata -n settings 0 key value
            if len(args) >= 5:
                st["metadata"][args[3]] = args[4]
            return 0

        if tool == "systemctl":
            if args[:2] == ["--user", "restart"]:
                st["restarts"] += 1
                st["engines"] = {}
                st["links"] = []
                st["down_until"] = time.time() + 0.8
                return 0
            if args and args[0] in ("poweroff", "reboot"):
                st["events"].append(["POWER", args[0]])
                return 0
            return 0

    print(f"pwsim: unknown tool {tool}", file=sys.stderr)
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
