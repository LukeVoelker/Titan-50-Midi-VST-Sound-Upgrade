"""
SoundJam - self-healing: what the instrument puts right by itself, and the record of it.

  - a frozen screen: the app pings systemd's watchdog (soundjam-kiosk.service: WatchdogSec) from its UI thread;
    when that thread hangs, systemd restarts the kiosk (the player sees the splash, then the UI, within a minute)
  - crash loops: after repeated crashes the crash handler (kiosk/soundjam-kiosk-failed) puts the app into *safe
    mode* (no last preset, no plugin windows, no master effects, no startup song), then undoes an update that is
    younger than a day, then keeps trying every few minutes instead of leaving a login prompt on the screen for
    good; ten quiet minutes end safe mode (mark_healthy)
  - instruments: an engine that dies is started again with growing pauses (engine_manager) instead of giving up
  - audio: PipeWire not answering for a while -> the audio stack is restarted and the preset reloaded
  - the screen: a display connector that reports itself gone is re-detected (DisplayWatch + the touch/screen
    helper), the touch panel is replugged (main.py)
  - programming errors in the UI are logged with their traceback (the crash report finds them) and the app goes on
  - leftover engine processes of a previous run are ended at start
Every action is one line in the recovery log: System check -> Recovery, crash report section "What healed itself",
`soundjam recovery`.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import config

log = logging.getLogger("soundjam.recovery")

LINUX = sys.platform.startswith("linux")
SYSTEM_STATE_DIR = Path("/var/lib/soundjam/recovery")     # made by setup.sh, owned by the kiosk user; root writes too
LOG_NAME = "recovery.log"
SAFE_MODE_FILE = "safe-mode"
ROUNDS_FILE = "rounds"
LOG_KEEP = 300
QUIET_MINUTES = 10                  # this long without a crash ends safe mode and the round count
ENGINE_BACKOFF = (1.5, 1.5, 1.5, 30.0, 120.0, 300.0, 600.0)   # pause before the n-th restart of a dying engine
DRM_DIR = Path(os.environ.get("SOUNDJAM_DRM_DIR") or "/sys/class/drm")
SCREEN_RESETS_PER_HOUR = 3
TOUCHRESET = "/usr/local/bin/soundjam-touchreset"


# --------------------------------------------------------------------------- #
# the state folder and the log
# --------------------------------------------------------------------------- #

def state_dir() -> Path:
    """/var/lib/soundjam/recovery when it exists and we may write there (setup.sh), otherwise ~/.config/soundjam/
    recovery (the PC, tests, an install that has not run the new setup.sh yet). SOUNDJAM_STATE_DIR overrides."""
    env = os.environ.get("SOUNDJAM_STATE_DIR")
    if env:
        p = Path(env)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if LINUX and not config.DEMO and SYSTEM_STATE_DIR.is_dir() and os.access(SYSTEM_STATE_DIR, os.W_OK):
        return SYSTEM_STATE_DIR
    p = config.CONFIG_DIR / "recovery"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def note(area: str, text: str) -> None:
    """One line in the recovery log (and the app log): what was put right, when."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {area}: {text}"
    log.info("recovery - %s: %s", area, text)
    try:
        p = state_dir() / LOG_NAME
        old = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.exists() else []
        old.append(line)
        p.write_text("\n".join(old[-LOG_KEEP:]) + "\n", encoding="utf-8")
    except OSError as exc:
        log.debug("recovery log not writable: %s", exc)


def recent(n: int = 10) -> list[str]:
    try:
        lines = (state_dir() / LOG_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [ln for ln in lines if ln.strip()][-n:]


# --------------------------------------------------------------------------- #
# safe mode and crash rounds (written by the crash handler, ended here)
# --------------------------------------------------------------------------- #

def safe_mode() -> dict | None:
    """{'since': ..., 'round': n, 'reason': ...} while the crash handler's safe mode is on, else None."""
    p = state_dir() / SAFE_MODE_FILE
    if not p.exists():
        return None
    out: dict = {"since": "", "round": 0, "reason": ""}
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            k, _, v = ln.partition("=")
            k, v = k.strip(), v.strip()
            if k == "round":
                try:
                    out["round"] = int(v)
                except ValueError:
                    pass
            elif k in out:
                out[k] = v
    except OSError:
        pass
    return out


def rounds() -> int:
    try:
        return int((state_dir() / ROUNDS_FILE).read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def describe_safe_mode(sm: dict | None = None) -> str:
    sm = sm if sm is not None else safe_mode()
    if not sm:
        return ""
    since = sm.get("since", "")[11:16] or sm.get("since", "")
    why = sm.get("reason", "")
    return f"safe mode since {since} (round {sm.get('round') or '?'}" + (f": {why[:90]}" if why else "") + ")"


def leave_safe_mode(why: str = "asked from the screen") -> bool:
    """End safe mode and the round count. True when there was something to end."""
    d = state_dir()
    was = False
    for name in (SAFE_MODE_FILE, ROUNDS_FILE):
        p = d / name
        if p.exists():
            was = True
            try:
                p.unlink()
            except OSError as exc:
                log.warning("could not remove %s: %s", p, exc)
    if was:
        note("safe mode", f"ended ({why}): the last preset, plugin windows, master effects and the startup song are back at the next start")
    return was


def mark_healthy() -> bool:
    """Ten quiet minutes: the crash episode is over."""
    return leave_safe_mode(f"{QUIET_MINUTES} minutes without a crash")


# --------------------------------------------------------------------------- #
# systemd's watchdog: "the screen is not frozen"
# --------------------------------------------------------------------------- #

def watchdog_usec() -> int:
    try:
        return int(os.environ.get("WATCHDOG_USEC", "0") or 0) if os.environ.get("NOTIFY_SOCKET") else 0
    except ValueError:
        return 0


def watchdog_interval_ms() -> int:
    """Ping three times per period (systemd's recommendation is at least twice)."""
    usec = watchdog_usec()
    return max(1000, usec // 3000) if usec else 0


HEARTBEAT_S = 20              # the UI thread writes the heartbeat this often


def heartbeat_path() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TEMP") or "/tmp") / "soundjam-heartbeat"


def heartbeat() -> None:
    """'The UI thread is alive': the kiosk's main process (kiosk/supervise.py) feeds systemd's watchdog only while
    this file is fresh. Written every 20 s from a GUI timer; its content is our pid, so a stop can end the app
    first."""
    try:
        p = heartbeat_path()
        p.write_text(f"{os.getpid()} {int(time.time())}\n", encoding="utf-8")
    except OSError as exc:
        log.debug("heartbeat not written: %s", exc)


def sd_notify(state: str = "WATCHDOG=1") -> bool:
    """Tell systemd something (a datagram on NOTIFY_SOCKET; an '@' address is in the abstract namespace)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.send(state.encode("utf-8"))
        return True
    except OSError as exc:
        log.debug("sd_notify failed: %s", exc)
        return False


# --------------------------------------------------------------------------- #
# the display: connectors that report themselves gone are re-detected
# --------------------------------------------------------------------------- #

def connectors() -> list[dict]:
    """[{'name': 'HDMI-A-1', 'status': 'connected', 'enabled': True}, ...] from sysfs (no root needed)."""
    out: list[dict] = []
    try:
        entries = sorted(DRM_DIR.iterdir())
    except OSError:
        return out
    for d in entries:
        st = d / "status"
        if not st.exists() or not re.match(r"card\d+-", d.name):
            continue
        try:
            status = st.read_text().strip()
            enabled = (d / "enabled").read_text().strip() == "enabled" if (d / "enabled").exists() else False
        except OSError:
            continue
        out.append({"name": d.name.split("-", 1)[1], "status": status, "enabled": enabled})
    return out


class DisplayWatch:
    """A connector that was connected when the app started and says 'disconnected' on two looks in a row gets
    re-detected (at most a few times an hour); when it is back, that is noted too. Pure bookkeeping: testable."""

    def __init__(self, baseline: list[dict] | None = None, per_hour: int = SCREEN_RESETS_PER_HOUR):
        self.watched = {c["name"] for c in (baseline or []) if c["status"] == "connected"}
        self.per_hour = per_hour
        self.missing: dict[str, int] = {}
        self.resets: list[float] = []
        self.lost: set[str] = set()

    def observe(self, conns: list[dict], now: float | None = None) -> str | None:
        """Returns 'reset <name>' when a re-detect is due, 'back <name>' when a lost one returned, else None."""
        now = time.monotonic() if now is None else now
        status = {c["name"]: c["status"] for c in conns}
        for name in sorted(self.watched):
            st = status.get(name, "missing")
            if st == "connected":
                self.missing.pop(name, None)
                if name in self.lost:
                    self.lost.discard(name)
                    return f"back {name}"
                continue
            self.missing[name] = self.missing.get(name, 0) + 1
            if self.missing[name] < 2:
                continue
            self.resets = [t for t in self.resets if now - t < 3600]
            if len(self.resets) >= self.per_hour:
                continue
            self.resets.append(now)
            self.missing[name] = 0
            self.lost.add(name)
            return f"reset {name}"
        return None


def screen_reset(x11: bool | None = None) -> str:
    """Re-detect the display connectors and replug the touch controller (root helper), and on the X11 kiosk cycle
    the output with xrandr so the panel gets a fresh mode. Returns one line for the log / toast."""
    if not LINUX or config.DEMO:
        return "screen re-init (demo)"
    parts: list[str] = []
    try:
        r = subprocess.run(["sudo", "-n", TOUCHRESET, "--display"], capture_output=True, text=True, timeout=25)
        out = (r.stdout or r.stderr).strip().splitlines()
        parts.append(out[-1] if out else f"helper exited {r.returncode}")
    except (OSError, subprocess.SubprocessError) as exc:
        parts.append(f"helper failed: {exc}")
    if (x11 if x11 is not None else bool(os.environ.get("DISPLAY"))) and _which("xrandr"):
        try:
            q = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, timeout=8)
            outs = [ln.split()[0] for ln in q.stdout.splitlines() if " connected" in ln]
            for name in outs[:1]:
                subprocess.run(["xrandr", "--output", name, "--off"], capture_output=True, timeout=8)
                time.sleep(0.6)
                subprocess.run(["xrandr", "--output", name, "--auto"], capture_output=True, timeout=8)
                parts.append(f"xrandr cycled {name}")
        except (OSError, subprocess.SubprocessError) as exc:
            parts.append(f"xrandr failed: {exc}")
    return "; ".join(parts)


def _which(name: str) -> str | None:
    import shutil
    return shutil.which(name)


# --------------------------------------------------------------------------- #
# engines: restart with growing pauses
# --------------------------------------------------------------------------- #

def engine_retry_delay(crash_number: int) -> float:
    """Seconds to wait before restart number n of an engine that keeps dying (1-based)."""
    n = max(1, int(crash_number))
    return ENGINE_BACKOFF[min(n, len(ENGINE_BACKOFF)) - 1]


# --------------------------------------------------------------------------- #
# programming errors do not take the app down
# --------------------------------------------------------------------------- #

_error_count = 0


def install_excepthook(on_error=None) -> None:
    """Unhandled exceptions (Qt slots, threads) are logged with their traceback - the crash report picks the
    'Traceback' lines up - and noted; `on_error(text)` may show a toast. The app keeps running."""

    def report(exc_type, exc, tb, where: str = "") -> None:
        global _error_count
        _error_count += 1
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        log.error("unhandled error%s (the app goes on):\n%s", f" in {where}" if where else "", text.rstrip())
        short = f"{exc_type.__name__}: {exc}"[:150]
        note("app", f"unhandled error{' in ' + where if where else ''}: {short}")
        if on_error is not None:
            try:
                on_error(short)
            except Exception:  # noqa: BLE001
                pass

    def hook(exc_type, exc, tb):
        report(exc_type, exc, tb)

    def thread_hook(args):
        report(args.exc_type, args.exc_value, args.exc_traceback, getattr(args.thread, "name", "") or "a thread")

    sys.excepthook = hook
    threading.excepthook = thread_hook


def error_count() -> int:
    return _error_count


# --------------------------------------------------------------------------- #
# leftovers of a previous run
# --------------------------------------------------------------------------- #

LEFTOVER_MARKERS = ("SoundJam_Sampler", "SoundJam_FX", "carla-fx-config", "SoundJam_scan", "soundjam-tracks")


def kill_leftovers(markers: tuple[str, ...] = LEFTOVER_MARKERS) -> list[str]:
    """End engine processes of an earlier run that outlived it (a crash leaves them holding the audio ports and
    ALSA client slots). Only this user's processes that carry one of our markers in their command line or
    environment; never our own tree. Returns what was ended."""
    if not LINUX or config.DEMO:
        return []
    try:
        import psutil
    except ImportError:
        return []
    me = os.getpid()
    mine = {me}
    try:
        mine.update(p.pid for p in psutil.Process(me).children(recursive=True))
        mine.add(psutil.Process(me).ppid())
    except psutil.Error:
        pass
    ended: list[str] = []
    for p in psutil.process_iter(["pid", "name", "username", "cmdline"]):
        try:
            if p.pid in mine or p.info["username"] != psutil.Process(me).username():
                continue
            hay = " ".join(p.info["cmdline"] or [])
            hit = any(m in hay for m in markers)
            if not hit and p.info["name"] in ("carla-single", "carla-rack", "carla-bridge-native"):
                try:
                    env = p.environ()
                    hit = any(m in v for m in markers for v in env.values())
                except psutil.Error:
                    hit = False
            if not hit:
                continue
            p.terminate()
            ended.append(f"{p.info['name']} (pid {p.pid})")
        except psutil.Error:
            continue
    if ended:
        gone, alive = psutil.wait_procs([psutil.Process(int(re.search(r"pid (\d+)", e).group(1))) for e in ended
                                         if psutil.pid_exists(int(re.search(r"pid (\d+)", e).group(1)))], timeout=3)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
        note("engine", "ended leftover processes of the previous run: " + ", ".join(ended))
    return ended


# --------------------------------------------------------------------------- #
# command line: soundjam recovery [leave]
# --------------------------------------------------------------------------- #

def _main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "leave":
        print("safe mode ended" if leave_safe_mode("soundjam recovery leave") else "safe mode was not on")
        return 0
    if cmd == "note" and len(argv) >= 3:
        note(argv[1], " ".join(argv[2:]))
        return 0
    sm = safe_mode()
    print(f"state folder: {state_dir()}")
    print(describe_safe_mode(sm) if sm else "safe mode: off")
    print(f"crash rounds: {rounds()}")
    usec = watchdog_usec()
    print(f"frozen-screen watchdog: {'on, ' + str(usec // 1000000) + ' s' if usec else 'off (not started by systemd here)'}")
    conns = connectors()
    if conns:
        print("display: " + ", ".join(f"{c['name']} {c['status']}{' (enabled)' if c['enabled'] else ''}" for c in conns))
    lines = recent(20)
    print("recovery log:" + ("" if lines else " empty"))
    for ln in lines:
        print("  " + ln)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
