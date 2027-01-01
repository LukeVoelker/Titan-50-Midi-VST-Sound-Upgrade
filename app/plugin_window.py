"""
A plugin's own window over the kiosk UI (TONE3000 rig builder, Decent Sampler browser, a drum plugin's mixer),
without trapping the player on the touch panel.

Under the Cage kiosk compositor a plugin window is maximised over everything and has no close button. Two ways
back are kept, in this order:
  1. the plugin bar (plugin_bar.py, an X11 override-redirect helper the compositor draws above every window):
     − / + switch to the neighbouring preset of the same library, Back closes the window. Each tap on the bar
     also re-arms the safety timer;
  2. a timer: the window closes by itself after `minutes` (the bar's safety net, or the only way when the bar
     cannot run: no X display, no xcb Qt plugin).
Closing always saves the plugin's state (SIGUSR1 to the Carla bridge), restarts the preset headless (its window
unmaps, the compositor shows SoundJam again) and re-maps the SoundJam window in case anything else is on top.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

log = logging.getLogger("soundjam.plugin_window")

HELPER = Path(__file__).with_name("plugin_bar.py")
BAR_SAFETY_MINUTES = 30          # with the bar up: the window still closes after this long without a bar tap
READY_TIMEOUT_MS = 4000


def bar_possible() -> bool:
    """Can the override-redirect bar run here? It needs an X display that is a real X server: under the Wayland
    kiosk (Cage + XWayland) it is off, because Cage 0.2.1 dies with an assertion in xwayland_surface_destroy when
    such a window goes away (seen on the NUC, 2027-01-01: six crashes in a row). On the X11 kiosk (openbox) it
    is native and safe. SOUNDJAM_PLUGIN_BAR=1 forces it on for a test."""
    if os.environ.get("SOUNDJAM_PLUGIN_BAR") == "1":
        return True
    if os.environ.get("SOUNDJAM_PLUGIN_BAR") == "0":
        return False
    if sys.platform.startswith("linux"):
        if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
            return False
        return bool(os.environ.get("DISPLAY"))
    return True


class PluginWindow(QObject):
    """Owns the helper process and the return timer. The window (main.py) connects prev/next/back."""

    prev = Signal()
    next = Signal()
    back = Signal()
    closed = Signal()            # the window was taken down (timer, Back, or the preset stopped)

    def __init__(self, engine, parent: QObject | None = None):
        super().__init__(parent)
        self.engine = engine
        self.kit: dict | None = None
        self._proc: QProcess | None = None
        self._buf = ""
        self._ready = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.close("time is up"))

    # ---- state -----------------------------------------------------------
    @property
    def active(self) -> bool:
        return self.kit is not None and (self.timer.isActive() or self.engine.ui_shown)

    @property
    def bar_up(self) -> bool:
        return self._proc is not None and self._ready and self._proc.state() == QProcess.ProcessState.Running

    # ---- opening -----------------------------------------------------------
    def open(self, kit: dict, minutes: int | None = None, sub: str = "") -> str:
        """Start the preset with its window. Returns "bar" when the plugin bar is up, "timer" when only the
        return timer protects the player (then `minutes` or 5), "" when the preset has no window to show."""
        if not kit or kit.get("engine") != "carla":
            return ""
        self.kit = kit
        if self.engine.ui_shown and (self.engine.current_kit or {}).get("id") == kit["id"] and self.bar_up:
            self._send({"cmd": "title", "text": kit["name"], "sub": sub})
            self._arm(BAR_SAFETY_MINUTES)
            return "bar"
        if bar_possible() and not self.bar_up:
            self._start_bar(kit["name"])
        self.engine.start_kit(kit, show_ui=True)
        if self.bar_up:
            self._send({"cmd": "title", "text": kit["name"], "sub": sub})
            self._arm(BAR_SAFETY_MINUTES)
            return "bar"
        self._arm(max(1, int(minutes or 5)))
        return "timer"

    def _arm(self, minutes: int) -> None:
        self.timer.start(int(minutes) * 60_000)

    def _start_bar(self, title: str) -> None:
        self._stop_bar()
        proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        if sys.platform.startswith("linux"):
            env.insert("QT_QPA_PLATFORM", "xcb")          # override-redirect windows exist on X11 only
            env.remove("QT_WAYLAND_DISABLE_WINDOWDECORATION")
        env.insert("PYTHONUNBUFFERED", "1")
        proc.setProcessEnvironment(env)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        proc.readyReadStandardOutput.connect(self._on_stdout)
        self._bar_err: list[str] = []
        proc.readyReadStandardError.connect(lambda: self._bar_err.append(bytes(proc.readAllStandardError()).decode("utf-8", "replace").strip()))
        proc.finished.connect(self._on_finished)
        self._buf, self._ready = "", False
        proc.start(sys.executable, [str(HELPER), title])
        if not proc.waitForStarted(2000):
            log.warning("plugin bar did not start: %s", proc.errorString())
            self._proc = None
            return
        self._proc = proc
        # wait for "ready" (the windows are up) so the plugin window never appears without a way back
        deadline = READY_TIMEOUT_MS
        while not self._ready and deadline > 0 and proc.state() == QProcess.ProcessState.Running:
            if not proc.waitForReadyRead(200):
                deadline -= 200
                continue
            self._on_stdout()
        if not self._ready:
            log.warning("plugin bar not ready (exit %s) - falling back to the return timer: %s", proc.exitCode(),
                        " | ".join(x for x in self._bar_err if x)[-400:] or "no output")
            self._stop_bar()

    def _send(self, msg: dict) -> None:
        if self._proc is not None and self._proc.state() == QProcess.ProcessState.Running:
            self._proc.write((json.dumps(msg) + "\n").encode("utf-8"))

    def _on_stdout(self) -> None:
        if self._proc is None:
            return
        self._buf += bytes(self._proc.readAllStandardOutput()).decode("utf-8", "replace")
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            ev = msg.get("event")
            if ev == "ready":
                self._ready = True
            elif ev in ("prev", "next", "back"):
                self._arm(BAR_SAFETY_MINUTES)
                getattr(self, ev).emit()

    def _on_finished(self, *_a) -> None:
        if self.active and self._ready:
            log.warning("plugin bar quit while the plugin window is up - return timer takes over")
            self._ready = False
            self._arm(5)

    def _stop_bar(self) -> None:
        proc, self._proc = self._proc, None
        self._ready = False
        if proc is None:
            return
        try:
            proc.finished.disconnect(self._on_finished)
        except (RuntimeError, TypeError):
            pass
        if proc.state() == QProcess.ProcessState.Running:
            proc.write(b'{"cmd": "quit"}\n')
            proc.closeWriteChannel()
            if not proc.waitForFinished(1500):
                proc.kill()
                proc.waitForFinished(1000)

    # ---- closing -----------------------------------------------------------
    def release(self) -> None:
        """Forget the window without touching the engine (the preset is being replaced anyway)."""
        self.timer.stop()
        self._stop_bar()
        self.kit = None

    def close(self, why: str = "") -> bool:
        """Take the screen back. Returns True when a plugin window was actually up."""
        was_up = self.engine.ui_shown
        kit = self.engine.current_kit
        self.timer.stop()
        self._stop_bar()
        self.kit = None
        if was_up and kit is not None:
            log.info("closing the plugin window (%s)", why or "asked")
            self.engine.save_plugin_state()
            QTimer.singleShot(400, lambda: self.engine.start_kit(kit, show_ui=False, force=True))
        self.closed.emit()
        return was_up

    def shutdown(self) -> None:
        self.timer.stop()
        self._stop_bar()
