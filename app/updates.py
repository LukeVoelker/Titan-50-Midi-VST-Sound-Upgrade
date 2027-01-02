"""
Over-the-air update check: is GitHub (origin) ahead of the checkout setup.sh installed from?

setup.sh records the checkout in /etc/soundjam/kiosk.conf (SRC_DIR) and writes /opt/soundjam/VERSION
("build 44 · 56cb8ab · 2026-12-31"). The app fetches origin in the background (at start, hourly, and when
Settings opens), counts the commits it is behind, and the Settings page shows the version, an
"Update now (N)" button and a dot on the gear. The update itself is soundjam-update (git pull + setup.sh).
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import config

log = logging.getLogger("soundjam.updates")

KIOSK_CONF = Path("/etc/soundjam/kiosk.conf")
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new",
           "LC_ALL": "C"}


def read_conf(path: Path = KIOSK_CONF) -> dict[str, str]:
    """KEY=VALUE lines of a shell-style config file (comments and quotes ignored)."""
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*?)\s*$", line)
            if m:
                out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def source_dir() -> Path | None:
    """The git checkout updates come from: $SOUNDJAM_SRC_DIR, kiosk.conf SRC_DIR, or the repo this app runs from."""
    env = os.environ.get("SOUNDJAM_SRC_DIR")
    if env and (Path(env) / ".git").exists():
        return Path(env)
    conf = read_conf().get("SRC_DIR")
    if conf and (Path(conf) / ".git").exists():
        return Path(conf)
    here = config.APP_DIR.parent
    if (here / ".git").exists():
        return here
    return None


def _git(src: Path, *args: str, timeout: float = 20) -> str:
    cp = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=timeout, env={**os.environ, **GIT_ENV})
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or f"git {args[0]} failed").strip().splitlines()[-1][:160])
    return cp.stdout.strip()


def version_string(app_dir: Path | None = None) -> str:
    """'build 44 · 56cb8ab · 2026-12-31' from VERSION (written by setup.sh) or from git, else 'dev'."""
    app_dir = app_dir or config.APP_DIR
    for cand in (app_dir / "VERSION", app_dir.parent / "VERSION"):
        try:
            text = cand.read_text(encoding="utf-8").strip().splitlines()[0].strip()
            if text:
                return text
        except (OSError, IndexError):
            pass
    src = source_dir()
    if src is not None:
        try:
            count = _git(src, "rev-list", "--count", "HEAD", timeout=10)
            short = _git(src, "log", "-1", "--format=%h|%cs", timeout=10)
            return f"build {count} · " + " · ".join(short.split("|"))
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass
    return "dev"


def check(src: Path | None = None, timeout: float = 25) -> dict:
    """
    Fetch origin and compare. Returns {"ok", "behind", "subjects", "error", "local", "remote", "branch", "when"};
    ok=False with an error text when offline, no checkout, or a private repo without a key.
    """
    src = src or source_dir()
    res = {"ok": False, "behind": 0, "subjects": [], "error": None, "local": "", "remote": "", "branch": "", "when": time.time()}
    if src is None:
        res["error"] = "no git checkout to update from"
        return res
    try:
        branch = _git(src, "rev-parse", "--abbrev-ref", "HEAD", timeout=10) or "main"
        res["branch"] = branch
        _git(src, "fetch", "--quiet", "origin", timeout=timeout)
        res["local"] = _git(src, "rev-parse", "--short", "HEAD", timeout=10)
        res["remote"] = _git(src, "rev-parse", "--short", f"origin/{branch}", timeout=10)
        res["behind"] = int(_git(src, "rev-list", "--count", f"HEAD..origin/{branch}", timeout=10) or 0)
        if res["behind"]:
            subjects = _git(src, "log", "--format=%s", f"HEAD..origin/{branch}", timeout=10).splitlines()
            res["subjects"] = [s.strip()[:90] for s in subjects[:5]]
        res["ok"] = True
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        res["error"] = str(exc)[:160] or "update check failed"
    return res


def describe(res: dict | None) -> str:
    """One line for the Settings page."""
    if not res:
        return "not checked yet"
    stamp = time.strftime("%H:%M", time.localtime(res.get("when", time.time())))
    if not res.get("ok"):
        return f"check failed {stamp}: {res.get('error') or 'offline'}"
    n = res.get("behind", 0)
    if n:
        return f"{n} new change{'s' if n != 1 else ''} on GitHub (checked {stamp})"
    return f"up to date (checked {stamp})"


try:
    from PySide6.QtCore import QObject, QTimer, Signal
except ImportError:  # pragma: no cover
    QObject = object  # type: ignore[misc,assignment]
    Signal = None  # type: ignore[assignment]

if Signal is not None:
    class UpdateChecker(QObject):
        """Runs check() in a thread: once shortly after start, then every 15 minutes (a fetch of a small repository),
        plus on demand - and always right before an update, so the version installed is the newest one."""
        result = Signal(dict)

        def __init__(self, parent=None, *, first_delay_ms: int = 45000, interval_ms: int = 900000):
            super().__init__(parent)
            self.last: dict | None = None
            self._thread: threading.Thread | None = None
            self._timer = QTimer(self)
            self._timer.setInterval(interval_ms)
            self._timer.timeout.connect(self.check_now)
            self._first = QTimer(self)
            self._first.setSingleShot(True)
            self._first.setInterval(first_delay_ms)
            self._first.timeout.connect(self.check_now)

        def start(self) -> None:
            self._first.start()
            self._timer.start()

        def check_now(self) -> None:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="update-check", daemon=True)
            self._thread.start()

        def stale(self, seconds: float = 300) -> bool:
            return self.last is None or time.time() - self.last.get("when", 0) > seconds

        def _run(self) -> None:
            res = check()
            self.last = res
            if res["ok"]:
                log.info("update check: %s (local %s, origin %s)", describe(res), res["local"], res["remote"])
            else:
                log.info("update check: %s", res["error"])
            self.result.emit(res)
