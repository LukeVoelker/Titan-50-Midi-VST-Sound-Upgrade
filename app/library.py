#!/usr/bin/env python3
r"""
The SoundJam Library: one folder with four sub-folders, nothing to configure.

    ~/soundjam-library/        shared on the network as  \\<hostname>\SoundJam
        Drums/<Library>/       drum samples: Kontakt / Logic / Pianobook / plain WAV folders (or a .zip)
        Keys/<Library>/        pitched samples, Decent Sampler libraries, SFZ instruments (or a .zip)
        Guitar/                NAM captures (.nam) and impulse responses (.wav) for TONE3000
        Plugins/<Vendor>/      Linux plugin folders or zips (install.sh, or bare .vst3/.clap/.lv2/.so)

Whatever lands in there is picked up by the running app (LibraryWatcher: inotify plus a slow
poll), converted with scripts/import-library.py (an SFZ built from the file names, written next
to the samples) or installed with scripts/get-kits.sh --vendor, and the presets appear in
kits.json. A folder that disappears takes its presets with it. ~/.config/soundjam/library-state.json
remembers what was imported so nothing is done twice.

    python3 app/library.py            one pass: import what is new (setup.sh runs this; also: soundjam library)
    python3 app/library.py --list     what is in the library and what has been imported
    python3 app/library.py --force    import everything again (after editing a library by hand)
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

log = logging.getLogger("soundjam.library")

KINDS = ("Drums", "Keys", "Guitar", "Plugins")
SHARE_NAME = "SoundJam"
DEFAULT_DIRNAME = "soundjam-library"
README_NAME = "README.txt"
ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar", ".tar.gz", ".tgz", ".dslibrary")   # .dslibrary = Decent Sampler zip


def sevenzip() -> str | None:
    """The 7-Zip command: `7z` (p7zip, Ubuntu <= 24.04) or `7zz` (the 7zip package, Ubuntu 26.04 / Debian 13)."""
    return shutil.which("7z") or shutil.which("7zz")
PARTIAL_SUFFIXES = (".part", ".partial", ".crdownload", ".tmp", ".download", ".!ut")
JUNK_NAMES = {"thumbs.db", "desktop.ini", ".ds_store", "__macosx", README_NAME.lower()}
SETTLE_SECONDS = 3.0         # a file written this recently is still being copied
MIN_STABLE_SECONDS = 8.0     # a new folder must look the same for this long before it is imported
SCRIPTS_DIR = config.APP_DIR.parent / "scripts"
STATE_FILE = config.CONFIG_DIR / "library-state.json"

README_TEXT = """SoundJam Library
================
Drop things into these folders (from Windows: \\\\soundjam\\SoundJam, or a USB stick + Settings -> Import from a USB stick).
SoundJam notices within about half a minute, converts what it has to, and the presets appear on the screen.

  Drums/    one folder per drum kit: Kontakt / Logic / Pianobook / plain WAV folders, or the .zip you downloaded
            -> a drum kit preset (GM mapped, so the Titan pads just work)
  Keys/     one folder per instrument: pitched samples (C3.wav, F#4.wav ...), a Decent Sampler library,
            an SFZ instrument, or the .zip  -> instrument preset(s)
  Guitar/   NAM captures (.nam: pedals, heads, cabinets) and impulse responses (.wav) for TONE3000.
            Open them from the TONE3000 window (Settings -> Open the plugin window now), then Back.
  Plugins/  Linux plugin folders or zips (the vendor's install.sh, or bare .vst3 / .clap / .lv2 / .so files)
            -> installed for SoundJam; presets that need the plugin light up

Loose files in Drums/ or Keys/ are ignored: put them in a folder. Deleting a folder removes its presets.
Renaming an imported folder makes SoundJam import it again under the new name.
"""


# --------------------------------------------------------------------------- #
# where / what
# --------------------------------------------------------------------------- #

def library_dir(settings: dict | None = None) -> Path:
    """$SOUNDJAM_LIBRARY_DIR, settings["library_dir"], or ~/soundjam-library."""
    env = os.environ.get("SOUNDJAM_LIBRARY_DIR")
    if env:
        return Path(os.path.expanduser(env))
    if settings and settings.get("library_dir"):
        return Path(os.path.expanduser(str(settings["library_dir"])))
    return Path.home() / DEFAULT_DIRNAME


def ensure_layout(root: Path) -> None:
    for k in KINDS:
        (root / k).mkdir(parents=True, exist_ok=True)
    readme = root / README_NAME
    if not readme.exists():
        readme.write_text(README_TEXT, encoding="utf-8")


def is_ignored(name: str) -> bool:
    return name.startswith((".", "~$")) or name.lower() in JUNK_NAMES


@dataclass
class Entry:
    kind: str
    name: str
    path: Path
    is_file: bool
    digest: str
    size: int
    nfiles: int
    busy: bool

    @property
    def key(self) -> str:
        return f"{self.kind}/{self.name}"

    @property
    def is_archive(self) -> bool:
        return self.is_file and self.name.lower().endswith(ARCHIVE_SUFFIXES)


def snapshot(kind: str, path: Path, now: float | None = None) -> Entry:
    """Digest of (relative path, size, mtime) of every file: cheap, no audio is read."""
    now = time.time() if now is None else now
    h = hashlib.sha1()
    size = nfiles = 0
    busy = False

    def add(fp: Path, rel: str) -> None:
        nonlocal size, nfiles, busy
        try:
            st = fp.stat()
        except OSError:
            busy = True
            return
        if fp.name.lower().endswith(PARTIAL_SUFFIXES) or 0 <= now - st.st_mtime < SETTLE_SECONDS:
            busy = True            # (a file dated in the future - PC clock ahead of the NUC - is not "still copying")
        h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
        size += st.st_size
        nfiles += 1

    if path.is_file():
        add(path, path.name)
    else:
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = sorted(d for d in dirnames if not is_ignored(d))
            for fn in sorted(filenames):
                if is_ignored(fn):
                    continue
                fp = Path(dirpath) / fn
                add(fp, os.path.relpath(fp, path).replace(os.sep, "/"))
    name = "*" if kind == "Guitar" else path.name
    return Entry(kind, name, path, path.is_file(), h.hexdigest()[:16], size, nfiles, busy)


def scan(root: Path, now: float | None = None) -> dict[str, Entry]:
    """Everything in the library: one Entry per folder/archive in Drums, Keys, Plugins; Guitar as a whole."""
    out: dict[str, Entry] = {}
    for kind in KINDS:
        d = root / kind
        if not d.is_dir():
            continue
        if kind == "Guitar":
            e = snapshot(kind, d, now)
            if e.nfiles:
                out[e.key] = e
            continue
        try:
            kids = sorted(d.iterdir())
        except OSError:
            continue
        for p in kids:
            if is_ignored(p.name):
                continue
            if p.is_file() and not p.name.lower().endswith(ARCHIVE_SUFFIXES):
                continue                      # a loose sample: libraries are folders (or archives)
            e = snapshot(kind, p, now)
            out[e.key] = e
    return out


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

def load_state(path: Path = STATE_FILE) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    config._atomic_write_json(path, state)


def pending(entries: dict[str, Entry], state: dict, previous: dict[str, Entry] | None, previous_age: float,
            *, force: bool = False, min_stable: float | None = None) -> tuple[list[Entry], int]:
    """Entries to import now, and how many are new but still settling (copy in progress)."""
    min_stable = MIN_STABLE_SECONDS if min_stable is None else min_stable
    todo: list[Entry] = []
    waiting = 0
    for key, e in entries.items():
        rec = state.get(key) or {}
        if not force and rec.get("digest") == e.digest:
            if not (e.kind == "Guitar" and "presets" not in rec):
                continue                      # (a Guitar folder counted by an older version gets its presets now)
        if e.busy or previous is None:
            waiting += 1                      # first look, or files still being written: come back later
            continue
        prev = previous.get(key)
        if prev is None or prev.digest != e.digest or previous_age < min_stable:
            waiting += 1
            continue
        todo.append(e)
    return todo, waiting


# --------------------------------------------------------------------------- #
# importing
# --------------------------------------------------------------------------- #

_IMPORTER = None


def importer():
    """scripts/import-library.py as a module (its file name has a dash)."""
    global _IMPORTER
    if _IMPORTER is None:
        spec = importlib.util.spec_from_file_location("import_library", SCRIPTS_DIR / "import-library.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        _IMPORTER = mod
    return _IMPORTER


def archive_dest(archive: Path) -> Path:
    low = archive.name.lower()
    for suf in ARCHIVE_SUFFIXES:
        if low.endswith(suf):
            return archive.with_name(archive.name[:-len(suf)])
    return archive.with_suffix("")


def unpack(archive: Path, log_fn=log.info) -> Path | None:
    """Extract next to the archive into a folder of the same name; that folder is imported on the next pass."""
    dest = archive_dest(archive)
    if dest.exists():
        return dest
    tmp = dest.with_name(dest.name + ".unpacking")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    low = archive.name.lower()
    try:
        if low.endswith((".zip", ".dslibrary")):
            with zipfile.ZipFile(archive) as z:
                z.extractall(tmp)
        elif low.endswith((".tar.gz", ".tgz")):
            with tarfile.open(archive) as t:
                if hasattr(tarfile, "data_filter"):
                    t.extractall(tmp, filter="data")
                else:  # pragma: no cover
                    t.extractall(tmp)
        elif sevenzip():
            subprocess.run([sevenzip(), "x", "-y", f"-o{tmp}", str(archive)], check=True, capture_output=True, timeout=1800)
        else:
            log_fn(f"  cannot unpack {archive.name}: 7z is not installed (apt install 7zip)")
            shutil.rmtree(tmp, ignore_errors=True)
            return None
    except Exception as exc:  # noqa: BLE001 - whatever the archive did, report it and move on
        log_fn(f"  unpack failed for {archive.name}: {exc}")
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    # one level of zips inside the zip (a download that wraps the real kit archive plus a demo video)
    for inner in sorted(q for q in tmp.rglob("*") if q.is_file() and q.name.lower().endswith(ARCHIVE_SUFFIXES)
                        and len(q.relative_to(tmp).parts) <= 3 and not is_ignored(q.name)):
        inner_dest = archive_dest(inner)
        if inner_dest.exists():
            continue
        log_fn(f"  unpacking {inner.name} found inside {archive.name}")
        low = inner.name.lower()
        try:
            inner_dest.mkdir(parents=True)
            if low.endswith(".zip"):
                with zipfile.ZipFile(inner) as z:
                    z.extractall(inner_dest)
            elif low.endswith((".tar.gz", ".tgz")):
                with tarfile.open(inner) as t:
                    t.extractall(inner_dest, filter="data") if hasattr(tarfile, "data_filter") else t.extractall(inner_dest)
            elif sevenzip():
                subprocess.run([sevenzip(), "x", "-y", f"-o{inner_dest}", str(inner)], check=True, capture_output=True, timeout=1800)
            else:
                shutil.rmtree(inner_dest, ignore_errors=True)
                continue
            inner.unlink()
        except Exception as exc:  # noqa: BLE001
            log_fn(f"  inner unpack failed for {inner.name}: {exc}")
            shutil.rmtree(inner_dest, ignore_errors=True)
    os.replace(tmp, dest)
    return dest


AUDIO_SUFFIXES = (".wav", ".flac", ".aif", ".aiff", ".ogg")


def sample_fingerprint(folder: Path) -> str:
    """Hash of (file name, size) of every sample: the same kit unpacked twice under different folder names matches."""
    h = hashlib.sha1()
    n = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if not is_ignored(d))
        for fn in sorted(filenames):
            if fn.lower().endswith(AUDIO_SUFFIXES) and not is_ignored(fn):
                try:
                    size = (Path(dirpath) / fn).stat().st_size
                except OSError:
                    continue
                h.update(f"{fn.lower()}|{size}\n".encode("utf-8", "surrogateescape"))
                n += 1
    return f"{n}:{h.hexdigest()[:16]}" if n else ""


def import_entry(e: Entry, *, kits_file: Path, log_fn=log.info, run=subprocess.run) -> dict:
    """Do whatever the entry's folder asks for. Returns {"result": ok|extracted|empty|error, "summary": ...}."""
    if e.kind == "Guitar":
        import namlib
        return namlib.sync(Path(kits_file), e.path, log_fn=log_fn)
    if e.kind == "Plugins":
        argv = ["bash", str(SCRIPTS_DIR / "get-kits.sh"), "--vendor", str(e.path)]
        env = {**os.environ, "APP_DIR": str(config.APP_DIR.parent)}
        try:
            cp = run(argv, capture_output=True, text=True, timeout=1800, env=env)
            out = (cp.stdout or "") + (cp.stderr or "")
            ok = cp.returncode == 0
        except Exception as exc:  # noqa: BLE001
            out, ok = str(exc), False
        for line in out.strip().splitlines()[-12:]:
            log_fn("  " + line)
        if ok:
            try:                                           # the plugin list is cached for a day: a new plugin must show now
                import fxchain
                fxchain.installed_uris(refresh=True)
            except Exception as exc:  # noqa: BLE001
                log_fn(f"  plugin list not refreshed: {exc}")
        return {"result": "ok" if ok else "error",
                "summary": f"{e.name} {'installed' if ok else 'could not be installed'}", "log": out[-4000:]}
    if e.is_archive:
        dest = unpack(e.path, log_fn)
        return {"result": "extracted" if dest else "error",
                "summary": f"{e.name} {'unpacked' if dest else 'could not be unpacked'}"}
    imp = importer()
    kind = e.kind.lower()
    entries = imp.import_root(e.path, mode="in-place", out_dir=None, dest_drums=e.path.parent, dest_keys=e.path.parent,
                              kits_file=kits_file, hint=f"copy the folder back into the SoundJam Library ({e.kind})",
                              dry_run=False, log=log_fn, force_kind=kind)
    names = [k["name"] for _, k in entries]
    if not names:
        return {"result": "empty", "summary": f"{e.name}: nothing playable found"}
    shown = ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
    return {"result": "ok", "summary": f"{shown} ({e.kind})", "presets": names}


def _is_under(path: str | None, folder: Path) -> bool:
    if not path:
        return False
    a = os.path.normcase(os.path.abspath(os.path.expanduser(path)))
    b = os.path.normcase(os.path.abspath(str(folder))).rstrip("\\/")
    return a == b or a.startswith(b + os.sep) or a.startswith(b + "/")


def remove_presets_under(kits_file: Path, folder: Path) -> list[str]:
    """Drop every preset whose file (or source library) lived in `folder`."""
    try:
        doc = json.loads(kits_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    removed: list[str] = []
    for key in ("kits", "keys", "guitar"):
        lst = doc.get(key)
        if not isinstance(lst, list):
            continue
        keep = []
        for k in lst:
            if isinstance(k, dict) and (_is_under(k.get("path"), folder) or _is_under(k.get("source"), folder)):
                removed.append(str(k.get("name", "?")))
            else:
                keep.append(k)
        doc[key] = keep
    if removed:
        config._atomic_write_json(kits_file, doc)
    return removed


def sync(root: Path, *, kits_file: Path | None = None, state_file: Path | None = None,
         previous: dict[str, Entry] | None = None, previous_time: float | None = None, force: bool = False,
         min_stable: float | None = None, log_fn=log.info, run=subprocess.run,
         now: float | None = None) -> tuple[list[dict], dict[str, Entry], float, int]:
    """
    One pass over the library. Returns (results, snapshot, time, waiting): `results` are the
    imports / removals done, `waiting` counts new entries that are still being copied.
    """
    now = time.time() if now is None else now
    kits_file = kits_file or config.ensure_user_kits_file()
    state_file = state_file or STATE_FILE
    entries = scan(root, now)
    state = load_state(state_file)
    age = (now - previous_time) if previous_time else 0.0
    todo, waiting = pending(entries, state, previous, age, force=force, min_stable=min_stable)
    results: list[dict] = []
    for e in todo:
        log_fn(f"library: {e.key}")
        fp = sample_fingerprint(e.path) if (e.kind in ("Drums", "Keys") and not e.is_file) else ""
        twin = next((k for k, rec in state.items() if fp and rec.get("fp") == fp and k != e.key and k in entries
                     and rec.get("result") in ("ok", "duplicate")), None)
        try:
            if twin:
                res = {"result": "duplicate", "summary": f"{e.name}: same samples as {twin.split('/', 1)[1]}, skipped"}
            else:
                res = import_entry(e, kits_file=kits_file, log_fn=log_fn, run=run)
            if fp:
                res["fp"] = fp
        except SystemExit as exc:
            res = {"result": "error", "summary": f"{e.name}: {exc}"}
        except Exception as exc:  # noqa: BLE001
            log.exception("library import of %s failed", e.key)
            res = {"result": "error", "summary": f"{e.name}: {exc}"}
        fresh = snapshot(e.kind, e.path) if e.path.exists() else e      # the .sfz files we just wrote count as imported
        state[e.key] = {"digest": fresh.digest, "when": datetime.now().isoformat(timespec="seconds"),
                        **{k: v for k, v in res.items() if k != "log"}}
        results.append({"key": e.key, **res})
    for key in [k for k in state if k not in entries]:
        kind, _, name = key.partition("/")
        if kind == "Guitar":
            import namlib
            removed = ["generated"] * namlib.remove_generated(Path(kits_file))
        else:
            removed = remove_presets_under(kits_file, root / kind / name) if kind in ("Drums", "Keys") else []
        del state[key]
        if removed:
            results.append({"key": key, "result": "removed",
                            "summary": f"{name} removed ({len(removed)} preset{'s' if len(removed) != 1 else ''})"})
        else:
            results.append({"key": key, "result": "forgotten", "summary": f"{name} is gone"})
    if todo or results:
        save_state(state, state_file)
    return results, entries, now, waiting


# --------------------------------------------------------------------------- #
# network info for the Settings page
# --------------------------------------------------------------------------- #

def net_info() -> tuple[str, str | None]:
    host = socket.gethostname().split(".")[0] or "soundjam"
    ip = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.2)
            s.connect(("10.255.255.255", 1))      # no packet is sent; picks the outgoing interface
            ip = s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        pass
    return host, ip


def share_path(host: str | None = None) -> str:
    return f"\\\\{host or net_info()[0]}\\{SHARE_NAME}"


def network_summary() -> str:
    host, ip = net_info()
    return f"{host}.local" + (f" · {ip}" if ip else " · no network") + f" · {share_path(host)}"


# --------------------------------------------------------------------------- #
# the watcher (Qt)
# --------------------------------------------------------------------------- #

try:
    from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal
except ImportError:  # pragma: no cover - CLI use on a machine without Qt
    QObject = object  # type: ignore[misc,assignment]
    Signal = None  # type: ignore[assignment]

if Signal is not None:
    class LibraryWatcher(QObject):
        """Watches the library folders and imports new things in a background thread."""
        imported = Signal(list)    # summaries of what was added / installed / removed
        failed = Signal(list)      # summaries of what went wrong
        MAX_WAIT_ROUNDS = 20       # a copy still in progress: re-check every MIN_STABLE_SECONDS, this many times

        def __init__(self, root: Path, parent=None, *, poll_ms: int = 30000, settle_ms: int = 6000,
                     kits_file: Path | None = None, state_file: Path | None = None):
            super().__init__(parent)
            self.root = Path(root)
            self.kits_file = kits_file
            self.state_file = state_file
            self.last_results: list[dict] = []
            self._prev: dict[str, Entry] | None = None
            self._prev_time: float | None = None
            self._thread: threading.Thread | None = None
            self._force = False
            self._again = False
            self._fsw = QFileSystemWatcher(self)
            self._fsw.directoryChanged.connect(self._dir_changed)
            self._debounce = QTimer(self)
            self._debounce.setSingleShot(True)
            self._debounce.setInterval(settle_ms)
            self._debounce.timeout.connect(self.rescan)
            self._poll = QTimer(self)
            self._poll.setInterval(poll_ms)
            self._poll.timeout.connect(self.rescan)

        def start(self) -> bool:
            if not self.root.exists():
                if config.DEMO:
                    log.info("library: %s does not exist (demo) - watcher off", self.root)
                    return False
                try:
                    ensure_layout(self.root)
                except OSError as exc:
                    log.warning("library: cannot create %s: %s", self.root, exc)
                    return False
            self._watch_paths()
            self._poll.start()
            QTimer.singleShot(1500, self.rescan)
            return True

        def stop(self) -> None:
            self._poll.stop()
            self._debounce.stop()

        def _watch_paths(self) -> None:
            want = [str(self.root)] + [str(self.root / k) for k in KINDS if (self.root / k).is_dir()]
            have = set(self._fsw.directories())
            new = [p for p in want if p not in have]
            if new:
                self._fsw.addPaths(new)

        def _dir_changed(self, _path: str) -> None:
            self._watch_paths()
            self._debounce.start()

        def rescan(self, force: bool = False) -> None:
            """Run a pass in the background (coalesces with a pass already running)."""
            self._force = self._force or bool(force)
            if self._thread is not None and self._thread.is_alive():
                self._again = True
                return
            self._thread = threading.Thread(target=self._run, name="library-sync", daemon=True)
            self._thread.start()

        def _run(self) -> None:
            rounds = 0
            while True:
                force, self._force, self._again = self._force, False, False
                try:
                    if force and self._prev_time and time.time() - self._prev_time < MIN_STABLE_SECONDS:
                        time.sleep(MIN_STABLE_SECONDS - (time.time() - self._prev_time))
                    results, snap, t, waiting = sync(self.root, kits_file=self.kits_file, state_file=self.state_file,
                                                     previous=self._prev, previous_time=self._prev_time, force=force)
                    self._prev, self._prev_time = snap, t
                    self.last_results = results
                    ok = [r["summary"] for r in results if r["result"] in ("ok", "extracted", "removed", "duplicate")]
                    bad = [r["summary"] for r in results if r["result"] in ("error", "empty")]
                    if ok:
                        self.imported.emit(ok)
                    if bad:
                        self.failed.emit(bad)
                except Exception:  # noqa: BLE001
                    log.exception("library sync failed")
                    waiting = 0
                if waiting and rounds < self.MAX_WAIT_ROUNDS:
                    rounds += 1
                    time.sleep(MIN_STABLE_SECONDS)       # something is being copied in: look again soon
                    continue
                if self._again:
                    continue
                return


# --------------------------------------------------------------------------- #
# command line
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help=f"library folder (default: $SOUNDJAM_LIBRARY_DIR or ~/{DEFAULT_DIRNAME})")
    ap.add_argument("--kits", help="kits.json to update (default: the SoundJam user config)")
    ap.add_argument("--list", action="store_true", help="show the library and what has been imported")
    ap.add_argument("--force", action="store_true", help="import everything again")
    ap.add_argument("--wait", type=float, default=2.0, help="seconds between the two scans that prove a folder is complete")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    root = Path(os.path.expanduser(args.root)) if args.root else library_dir(config.load_settings())
    ensure_layout(root)
    kits_file = Path(os.path.expanduser(args.kits)) if args.kits else config.ensure_user_kits_file()
    state = load_state()
    first = scan(root)
    if args.list:
        print(f"Library: {root}   ({share_path()})")
        for key, e in first.items():
            rec = state.get(key) or {}
            status = "new" if rec.get("digest") != e.digest else rec.get("result", "?")
            print(f"  {key:45.45} {e.nfiles:5d} files {e.size / 1e6:8.0f} MB  {status}  {rec.get('summary', '')}")
        return 0
    t0 = time.time()
    new = [e for e in first.values() if args.force or (state.get(e.key) or {}).get("digest") != e.digest]
    if new:
        time.sleep(args.wait)
    results, _, _, waiting = sync(root, kits_file=kits_file, previous=first, previous_time=t0, force=args.force,
                                  min_stable=min(args.wait, MIN_STABLE_SECONDS), log_fn=print)
    for r in results:
        print(f"{r['result']:>9}: {r['summary']}")
    if waiting:
        print(f"{waiting} item(s) still being copied; they are imported when the copy finishes")
    if not results and not waiting:
        print("library: nothing new")
    return 0


if __name__ == "__main__":
    sys.exit(main())
