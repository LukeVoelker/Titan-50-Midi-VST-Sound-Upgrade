#!/usr/bin/env python3
"""
The kiosk's main process (started by kiosk/soundjam-kiosk, which used to exec the compositor directly):

  - runs the compositor (or the app) as its child and exits with its code;
  - keeps systemd's watchdog fed (WATCHDOG=1 on NOTIFY_SOCKET) as long as the app's heartbeat file is fresh. The
    app writes it from its UI thread every 20 s (app/recovery.py); a frozen UI stops the heartbeat, the pings stop,
    systemd restarts the kiosk. Only the main PID's pings count (the kiosk's processes live in a login session,
    PAMName=login, not in the service's own cgroup), which is why this process exists;
  - on SIGTERM (systemctl stop / restart, an update, shutdown) ends the app first, so its engines and windows go
    away while the compositor is still alive and the compositor then exits on its own, cleanly.
Usage: supervise.py -- <command...>
"""
import os
import signal
import socket
import subprocess
import sys
import time

HEARTBEAT = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "soundjam-heartbeat")
STALE_S = 120          # no heartbeat this long -> the UI is stuck: stop feeding the watchdog
START_GRACE_S = 300    # at start the app needs a while before its first heartbeat (splash, USB, PipeWire)
STOP_WAIT_S = 9        # the app gets this long to close before the compositor is told to stop


def log(text: str) -> None:
    print(f"supervise: {text}", flush=True)


def notify(state: str) -> bool:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.send(state.encode())
        return True
    except OSError as exc:
        log(f"sd_notify failed: {exc}")
        return False


def heartbeat_age() -> float | None:
    try:
        return time.time() - os.stat(HEARTBEAT).st_mtime
    except OSError:
        return None


def app_pid() -> int:
    try:
        with open(HEARTBEAT, encoding="utf-8") as fh:
            return int(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        log("usage: supervise.py -- <command>")
        return 2
    try:
        os.unlink(HEARTBEAT)
    except OSError:
        pass
    child = subprocess.Popen(argv)
    usec = 0
    try:
        usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0) if os.environ.get("NOTIFY_SOCKET") else 0
    except ValueError:
        usec = 0
    interval = max(5.0, usec / 3e6) if usec else 0.0
    log(f"child pid {child.pid}: {argv[0]}; watchdog {'every %.0f s (limit %d s)' % (interval, usec // 1000000) if usec else 'off'}")
    stopping = {"now": False}

    def on_term(signum, _frame):
        if stopping["now"]:
            return
        stopping["now"] = True
        pid = app_pid()
        log(f"signal {signum}: closing the app (pid {pid or '?'}) first, then the compositor")
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + STOP_WAIT_S
        while child.poll() is None and time.time() < deadline:
            time.sleep(0.2)
        if child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    started = time.time()
    last_ping = 0.0
    said_stale = False
    while child.poll() is None:
        time.sleep(1.0)
        if not interval or time.time() - last_ping < interval:
            continue
        age = heartbeat_age()
        fresh = (age is not None and age < STALE_S) or (age is None and time.time() - started < START_GRACE_S)
        if fresh:
            notify("WATCHDOG=1")
            last_ping = time.time()
            said_stale = False
        elif not said_stale:
            log(f"no heartbeat from the app for {int(age) if age is not None else '?'} s: the watchdog is no longer fed "
                f"(systemd restarts the kiosk after its limit)")
            said_stale = True
    code = child.returncode if child.returncode is not None else 1
    log(f"child exited with {code}")
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
