"""
SoundJam - RAM is there to be used: warm the page cache.

The kernel is told to read ahead (posix_fadvise WILLNEED) the files the next minutes will need: the last preset
of every library and its samples, the engines' binaries and plugin bundles, at boot the app's and Qt's libraries.
No copy, no CPU worth mentioning: the kernel reads in the background and a kit switch or a streamed sample then
comes from RAM instead of the disk (a spinning disk stalls a sampler; even an SSD is slower than RAM). What is not
used is the first thing the kernel lets go of again. Budget: a share of the memory that is free right now.

    python3 prewarm.py --boot        (the kiosk launcher, while PipeWire comes up): the app's own libraries
    prewarm.start(kits, settings)    (the app, after start and after a preset change): the presets
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

import config

log = logging.getLogger("soundjam.prewarm")

BUDGET_FRACTION = 0.6                 # of MemAvailable
MAX_FILE = 900 * 1024 * 1024          # a single file bigger than this is not worth the cache
ENGINE_FILES = ("/usr/local/bin/sfizz_jack", "/usr/bin/sfizz_jack", "/usr/bin/fluidsynth", "/usr/bin/drumgizmo",
                "/usr/lib/carla", "/usr/lib/x86_64-linux-gnu/carla", "/usr/lib/lv2", "/usr/local/lib/lv2",
                "/usr/lib/x86_64-linux-gnu/lv2")
QT_DIRS = ("/usr/lib/python3/dist-packages/PySide6", "/usr/lib/python3/dist-packages/shiboken6",
           "/usr/lib/x86_64-linux-gnu/qt6", "/usr/lib/x86_64-linux-gnu/libQt6Core.so.6", "/usr/lib/x86_64-linux-gnu/libQt6Gui.so.6",
           "/usr/lib/x86_64-linux-gnu/libQt6Widgets.so.6", "/usr/lib/x86_64-linux-gnu/libQt6WaylandClient.so.6")
_lock = threading.Lock()
_done: dict[str, float] = {}          # path -> when it was warmed (not again within an hour)


def mem_available() -> int:
    """Bytes the kernel could give out right now (MemAvailable), 0 when unknown."""
    try:
        for ln in Path("/proc/meminfo").read_text().splitlines():
            if ln.startswith("MemAvailable:"):
                return int(ln.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:  # noqa: BLE001
        return 0


def _advise(path: Path, budget: int) -> int:
    """Ask for one file; returns its size (0 when skipped)."""
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size <= 0 or size > MAX_FILE or size > budget:
        return 0
    if not hasattr(os, "posix_fadvise"):
        return size                                       # not Linux: pretend, so the budget logic still works
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_WILLNEED)
        finally:
            os.close(fd)
    except OSError:
        return 0
    return size


def warm(paths: list[Path | str], budget: int | None = None) -> tuple[int, int]:
    """Files and folders (walked), in order, until the budget is spent. Returns (files asked for, bytes)."""
    budget = mem_available() * BUDGET_FRACTION if budget is None else budget
    budget = int(budget)
    files = total = 0
    now = time.time()
    for p in paths:
        p = Path(os.path.expanduser(str(p)))
        key = str(p)
        with _lock:
            if now - _done.get(key, 0) < 3600:
                continue
            _done[key] = now
        if p.is_file():
            n = _advise(p, budget - total)
            if n:
                files, total = files + 1, total + n
        elif p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for name in sorted(names):
                    if total >= budget:
                        return files, total
                    n = _advise(Path(root) / name, budget - total)
                    if n:
                        files, total = files + 1, total + n
        if total >= budget:
            break
    return files, total


def kit_paths(kit: dict) -> list[Path]:
    """What a preset reads: the sample folder of an SFZ / DrumGizmo kit, the SoundFont file, a plugin bundle."""
    out: list[Path] = []
    raw = kit.get("path")
    if raw and "://" not in str(raw):
        p = Path(config.expand_path(str(raw)) or "")
        if p.is_file():
            if p.suffix.lower() in (".sfz", ".xml"):
                out.append(p.parent)                      # samples sit next to the kit file (or below it)
            else:
                out.append(p)
        elif p.is_dir():
            out.append(p)
    for key in ("requires", "midimap"):
        r = kit.get(key)
        if r and "://" not in str(r):
            out.append(Path(config.expand_path(str(r)) or ""))
    return [p for p in out if str(p)]


def start(kits: list[dict], settings: dict, current: dict | None = None) -> None:
    """In the background: the current preset's neighbours in its library, the last preset of every other library,
    then the engines. Never more than the budget; never the same folder twice in an hour."""
    if not hasattr(os, "posix_fadvise") or config.DEMO:
        return
    wanted: list[Path] = []
    last = settings.get("last_kit_by_type") or {}
    by_id = {k.get("id"): k for k in kits}
    for kid in last.values():
        if kid in by_id and by_id[kid] is not current:
            wanted += kit_paths(by_id[kid])
    if current is not None:
        same = [k for k in kits if k.get("type", "drums") == current.get("type", "drums") and k.get("available", True) and not k.get("hidden")]
        try:
            i = same.index(current)
        except ValueError:
            i = -1
        for j in (i + 1, i - 1, i + 2):
            if 0 <= j < len(same):
                wanted += kit_paths(same[j])
    for f in ENGINE_FILES:
        wanted.append(Path(f))

    def work() -> None:
        try:
            files, total = warm(wanted)
            if files:
                log.info("page cache warmed: %d files, %d MB (%d MB were free)", files, total // 1048576, mem_available() // 1048576)
        except Exception as exc:  # noqa: BLE001
            log.debug("prewarm: %s", exc)
    threading.Thread(target=work, name="prewarm", daemon=True).start()


def boot() -> int:
    """The launcher's early warm-up: the app and Qt, so the UI comes up from RAM."""
    if not hasattr(os, "posix_fadvise"):
        return 0
    files, total = warm([config.APP_DIR, *QT_DIRS], budget=600 * 1024 * 1024)
    print(f"prewarm: {files} files, {total // 1048576} MB asked for")
    return 0


if __name__ == "__main__":
    sys.exit(boot() if "--boot" in sys.argv else 0)
