#!/usr/bin/env python3
"""
Fake sampler engine for SoundJam simulations.

Invoked as `python fake_engine.py <engine-binary> <args...>` through the
SOUNDJAM_SIM_ENGINES hook. It behaves like a JACK client: prints some loading
output, registers its ports in the pwsim state after a delay, then idles until
SIGTERM (or until its parent disappears on Windows).

Behaviour knobs (environment):
    SIM_LOAD_DELAY=0.4      seconds before the ports appear
    SIM_FAIL_LOAD=1         exit 3 with an error message instead of loading
    SIM_CRASH_AFTER=2       exit 9 that many seconds after becoming ready
    SIM_IGNORE_SIGTERM=1    keep running after SIGTERM (POSIX) to test SIGKILL
    SIM_PORTS=stereo|dg     port layout (default depends on the engine name)
"""
from __future__ import annotations

import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pwsim  # noqa: E402

try:
    import psutil  # type: ignore
except ImportError:  # pragma: no cover
    psutil = None

PORT_LAYOUTS = {
    "sfizz_jack": ("SoundJam_sfizz", [{"name": "input", "dir": "in", "midi": True},
                                    {"name": "output_left", "dir": "out"}, {"name": "output_right", "dir": "out"}]),
    "fluidsynth": ("SoundJam_Sampler", [{"name": "midi_00", "dir": "in", "midi": True},
                                      {"name": "left", "dir": "out"}, {"name": "right", "dir": "out"}]),
    "carla-single": ("SoundJam_Sampler", [{"name": "events-in", "dir": "in", "midi": True},
                                        {"name": "events-out", "dir": "out", "midi": True},
                                        {"name": "audio-out1", "dir": "out"}, {"name": "audio-out2", "dir": "out"}]),
    "carla-rack": ("Carla", [{"name": "events-in", "dir": "in", "midi": True},
                             {"name": "events-out", "dir": "out", "midi": True},
                             {"name": "audio-in1", "dir": "in"}, {"name": "audio-in2", "dir": "in"},
                             {"name": "audio-out1", "dir": "out"}, {"name": "audio-out2", "dir": "out"}]),
    "drumgizmo": ("DrumGizmo", [{"name": "drumgizmo_midiin", "dir": "in", "midi": True}] + [
        {"name": n, "dir": "out"} for n in ("AmbL", "AmbR", "Kdrum_back", "Kdrum_front", "Hihat", "OHL", "OHR",
                                             "Ride", "Snare_bottom", "Snare_top", "Tom1", "Tom2", "Tom3", "Tom4")]),
}


def main() -> int:
    engine = os.path.basename(sys.argv[1]) if len(sys.argv) > 1 else "sfizz_jack"
    args = sys.argv[2:]
    name, ports = PORT_LAYOUTS.get(engine, PORT_LAYOUTS["sfizz_jack"])
    if os.environ.get("SIM_PORTS") == "dg":
        name, ports = PORT_LAYOUTS["drumgizmo"]
    elif os.environ.get("SIM_PORTS") == "stereo":
        name, ports = PORT_LAYOUTS["sfizz_jack"]
    pid = os.getpid()
    registered = False

    def unregister() -> None:
        nonlocal registered
        if registered:
            registered = False
            try:
                pwsim.unregister_engine(pid)
            except Exception:
                pass

    def on_term(_sig, _frm) -> None:
        if os.environ.get("SIM_IGNORE_SIGTERM") == "1":
            print(f"{engine}: ignoring SIGTERM", flush=True)
            return
        print(f"{engine}: SIGTERM, shutting down", flush=True)
        unregister()
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, lambda *_: print(f"{engine}: state saved (SIGUSR1)", flush=True))

    print(f"{engine}: starting with args {args}", flush=True)
    print(f"{engine}: PIPEWIRE_LATENCY={os.environ.get('PIPEWIRE_LATENCY')} cwd={os.getcwd()}", flush=True)
    if os.environ.get("SIM_FAIL_LOAD") == "1":
        print(f"{engine}: error: could not load '{args[-1] if args else '?'}': No such file", flush=True)
        return 3

    delay = float(os.environ.get("SIM_LOAD_DELAY", "0.4"))
    parent = os.getppid()
    t0 = time.monotonic()
    while time.monotonic() - t0 < delay:
        time.sleep(0.05)
        if not parent_alive(parent):
            return 0
    pwsim.register_engine(pid, name, ports)
    registered = True
    print(f"{engine}: ready ({len(ports)} ports)", flush=True)

    crash_after = os.environ.get("SIM_CRASH_AFTER")
    ready_t = time.monotonic()
    try:
        while True:
            time.sleep(0.1)
            if crash_after and time.monotonic() - ready_t > float(crash_after):
                print(f"{engine}: segmentation fault (simulated)", flush=True)
                unregister()
                return 9
            if not parent_alive(parent):
                unregister()
                return 0
    finally:
        unregister()


def parent_alive(ppid: int) -> bool:
    if os.name == "posix":
        return os.getppid() == ppid          # re-parented to init => parent gone
    if psutil is None:
        return True
    return psutil.pid_exists(ppid)


if __name__ == "__main__":
    sys.exit(main())
