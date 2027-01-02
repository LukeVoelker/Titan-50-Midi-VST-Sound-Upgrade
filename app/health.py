"""
health.py: the system check behind Settings -> System check.

run_checks(ctx) looks at everything the appliance needs and returns a list of Check objects: what is broken
(fail), what still needs doing (todo), what to keep an eye on (warn), and what is fine (ok / info). No Qt in
here; the page runs it in a background thread. Every probe is wrapped so one failing probe never hides the rest.

ctx keys (all optional): settings, kits, engine_status, router, tracks (TracksSession), updates_text, library_root
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import config

try:
    import pipewire as pw
except Exception:  # noqa: BLE001  (pragma: no cover)
    pw = None

ORDER = {"fail": 0, "todo": 1, "warn": 2, "info": 3, "ok": 4}
LABELS = {"fail": "Fix", "todo": "To do", "warn": "Watch", "info": "Info", "ok": "OK"}

TOOLS = [
    ("pw-dump", "PipeWire control (the app cannot see audio devices without it)", "fail"),
    ("pw-link", "connecting instruments to the speakers", "fail"),
    ("wpctl", "volume control", "warn"),
    ("pw-cat", "looper audio layers and the demo recorder", "warn"),
    ("fluidsynth", "SoundFont kits and the looper click", "warn"),
    ("sfizz_jack", "SFZ instruments: pianos, Rhodes, Salamander drums, Mellotron", "warn"),
    ("drumgizmo", "DRSKit and Crocell drum kits", "warn"),
    ("carla-single", "plugins: TONE3000, MT Power Drum Kit, Omni-84, Decent Sampler", "warn"),
    ("carla-rack", "guitar chains and the live master effects", "warn"),
    ("jalv", "the guitar tuner", "warn"),
    ("ffmpeg", "FLAC export and the startup song", "warn"),
    ("rsync", "USB import", "warn"),
    ("git", "updates", "warn"),
    ("lv2ls", "finding effect plugins", "warn"),
    ("gh", "crash reports to the developer (Settings -> Share reports)", "warn"),
]
DOWNLOADS = [  # path marker in kits.json -> get-kits flag, label, size
    ("salamander", "--drums", "Salamander drum kit", "350 MB"),
    ("drskit", "--drumgizmo", "DRSKit (DrumGizmo)", "2.5 GB"),
    ("crocell", "--crocell", "Crocell kit (DrumGizmo)", "5.5 GB"),
    ("sforzatron", "--mellotron", "Mellotron tapes", "140 MB"),
    ("salamandergrand", "--piano", "Salamander grand piano", "1.3 GB"),
    ("jrhodes", "--rhodes", "jRhodes electric piano", "200 MB"),
]
PLUGIN_INSTALLS = [  # get-kits flag named in a preset's missing hint -> label (installed from the Library's Plugins folder)
    ("--tone3000", "TONE3000 amp player"),
    ("--decentsampler", "Decent Sampler"),
    ("--omni84", "Omni-84 Omnichord"),
]


@dataclass
class Check:
    status: str
    area: str
    title: str
    detail: str = ""
    fix: str = ""
    action: str = ""          # UI action key: download-kits, rescan, update, import-usb, calibrate, chains

    @property
    def rank(self) -> int:
        return ORDER.get(self.status, 9)


def _run(argv: list[str], timeout: float = 4.0) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _mb(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


# --------------------------------------------------------------------------- #
# probes
# --------------------------------------------------------------------------- #
def check_software(ctx: dict) -> list[Check]:
    out = []
    mods = [("PySide6", "the screen", "fail"), ("rtmidi", "MIDI from the Titan", "fail"), ("psutil", "RAM/CPU display", "warn"),
            ("numpy", "looper audio layers and the demo recorder", "warn"), ("scipy", "track EQ and echo/reverb damping", "warn")]
    missing = []
    for mod, why, sev in mods:
        try:
            m = __import__(mod)
            ver = getattr(m, "__version__", "")
            out.append(Check("ok", "Software", f"{mod} {ver}".strip()))
        except Exception:  # noqa: BLE001
            missing.append((mod, why, sev))
    for mod, why, sev in missing:
        apt = {"PySide6": "python3-pyside6.qtwidgets", "rtmidi": "python3-rtmidi", "psutil": "python3-psutil",
               "numpy": "python3-numpy", "scipy": "python3-scipy"}[mod]
        out.append(Check(sev, "Software", f"Python module {mod} missing", f"needed for {why}",
                         f"sudo apt install {apt}   (or: soundjam update)", "update"))
    out.append(Check("info", "Software", f"Python {sys.version.split()[0]} · {sys.executable}"))
    for tool, why, sev in TOOLS:
        path = shutil.which(tool)
        if path:
            problem = _binary_problem(path) if tool == "sfizz_jack" else ""
            if problem:
                out.append(Check("fail", "Software", f"{tool} is installed but does not run", f"{path}\n{problem}",
                                 "rebuild it:  sudo ./setup.sh --skip-apt --rebuild-sfizz   (a copy from elsewhere must be a 64-bit Linux build)"))
            else:
                out.append(Check("ok", "Software", tool + (f"  ({path})" if tool == "sfizz_jack" else "")))
        elif tool == "sfizz_jack" and _elsewhere(tool):
            where = _elsewhere(tool)
            problem = _binary_problem(where)
            out.append(Check("fail" if problem else "warn", "Software",
                             f"{tool} is installed but does not run" if problem else f"{tool} is installed but not on the app's PATH",
                             f"found at {where}" + (f"\n{problem}" if problem else f"\napp PATH: {os.environ.get('PATH', '')}"),
                             "rebuild it:  sudo ./setup.sh --skip-apt --rebuild-sfizz" if problem else
                             f"sudo ln -sf {where} /usr/local/bin/{tool}   then soundjam restart"))
        else:
            fix = "soundjam update (runs the installer again)"
            action = "update"
            detail = f"needed for {why}"
            if tool == "sfizz_jack":
                detail += "\nlooked along PATH " + os.environ.get("PATH", "") + " and in /usr/local/bin, ~/.local/bin, ~/bin"
                failed = Path("/var/cache/soundjam/sfizz-failed")
                if failed.exists():
                    fix = ("the sfizz build failed on this Ubuntu (compiler too new for sfizz 1.2.3): the next "
                           "soundjam update retries with work-arounds; by hand: sudo ./setup.sh --skip-apt --rebuild-sfizz")
                    sev = "fail"
                    errs = _first_errors(Path("/var/cache/soundjam/sfizz-build.log"))
                    if errs:
                        detail += "\n" + "\n".join(errs)
            out.append(Check(sev, "Software", f"{tool} not installed", detail, fix, action))
    if not (shutil.which("7z") or shutil.which("7zz")):
        out.append(Check("warn", "Software", "7z / 7zz not installed", "zipped kits dropped into the Library stay packed",
                         "sudo apt install 7zip", "update"))
    else:
        out.append(Check("ok", "Software", "7-Zip"))
    return out


def check_effects(ctx: dict) -> list[Check]:
    try:
        import fxchain
        uris = fxchain.installed_uris()
    except Exception as exc:  # noqa: BLE001
        return [Check("warn", "Software", "effect plugins unknown", str(exc)[:120])]
    fam = {"Calf": any("calf.sourceforge.net" in u for u in uris), "Dragonfly": any("dragonfly" in u for u in uris),
           "Guitarix": any("guitarix" in u for u in uris), "x42": any("x42" in u for u in uris)}
    have = [k for k, v in fam.items() if v]
    if not uris:
        return [Check("warn", "Software", "no LV2 effect plugins found", "master echo/reverb and guitar chains have nothing to use",
                      "sudo apt install calf-plugins dragonfly-reverb guitarix-lv2   (or: soundjam update)", "update")]
    return [Check("ok", "Software", f"{len(uris)} LV2 plugins ({', '.join(have) or 'other'})")]


def check_audio(ctx: dict) -> list[Check]:
    out = []
    if pw is None:
        return [Check("fail", "Audio", "PipeWire helper missing")]
    try:
        g = pw.dump()
    except Exception as exc:  # noqa: BLE001
        return [Check("fail", "Audio", "PipeWire is not answering", str(exc)[:140],
                      "Settings -> Restart Audio; if it stays dead:  systemctl --user restart pipewire wireplumber")]
    sinks = g.sinks()
    if not sinks:
        out.append(Check("fail", "Audio", "no audio output found", "", "plug in the Titan 50 USB cable or the HDMI/3.5 mm output, then Restart Audio"))
    else:
        d = g.default_sink()
        out.append(Check("ok", "Audio", f"output: {d.display_name if d else sinks[0].display_name}",
                         f"{len(sinks)} outputs: " + ", ".join(s.display_name for s in sinks[:4])))
    routes = pw.routes_text(g)
    if routes:
        mode = (ctx.get("settings") or {}).get("audio_output", "auto")
        out.append(Check("ok", "Audio", f"output mode: {mode} (Settings -> Audio output)", routes[:400]))
    titan = [n for n in g.nodes.values() if "titan" in n.name.lower() or "simmons" in n.name.lower()]
    if titan:
        out.append(Check("ok", "Audio", "Titan 50 USB audio connected"))
    else:
        out.append(Check("todo", "Audio", "Titan 50 USB audio not seen", "the module's speakers are not available as an output",
                         "connect the Titan 50 USB cable and switch it on (3.5 mm / HDMI output still works)"))
    sources = [n for n in g.sources() if n.audio_outputs()]
    usb_in = [n for n in sources if "usb" in n.name.lower()]
    if usb_in:
        out.append(Check("ok", "Audio", "audio inputs: " + ", ".join(f"{n.display_name} ({len(n.audio_outputs())} ch)" for n in usb_in[:3])))
    else:
        out.append(Check("info", "Audio", "no USB audio interface connected", "guitar and line recording need one (Behringer, mixer)"))
    # the outputs built into the USB input interfaces (the guitar interface's headphone jack, the Behringer's line
    # out) sit inside the box: the app never plays through them, whatever PipeWire would pick by itself
    boxed = g.input_device_sinks()
    if boxed:
        out.append(Check("ok", "Audio", "never played through: " + ", ".join(n.display_name for n in boxed[:3]),
                         "the outputs built into the USB input interfaces (headphone jacks inside the box); every sound goes to the chosen output"))
        d = g.default_sink()
        if d is not None and d.id in {n.id for n in boxed}:
            out.append(Check("warn", "Audio", f"PipeWire's default output is {d.display_name}",
                             "an input interface's own output; the app moves the default to the chosen output when a sound starts",
                             "select any sound once, or Settings -> Audio output"))
    usb_in = [n for n in g.sources() if n.name.startswith("alsa_input.usb-")]
    for n in usb_in[:2]:
        out.append(Check("info", "Audio", f"{n.display_name}: its clock and the NUC's card run apart",
                         "the guitar's delay can drift until a dropout resets it; the app replugs a stalled interface by itself"))
    eng = ctx.get("engine")
    xr = int(getattr(eng, "xruns_10min", 0) or 0) if eng is not None else 0
    if xr:
        frames = (ctx.get("settings") or {}).get("latency_frames", 128)
        worst = sorted((getattr(eng, "xrun_nodes", {}) or {}).items(), key=lambda kv: -kv[1])[:4]
        out.append(Check("warn" if xr < 20 else "fail", "Audio", f"{xr} dropout{'s' if xr != 1 else ''} (xruns) in the last 10 min at {frames} samples",
                         ", ".join(f"{k}: {v}" for k, v in worst),
                         "Settings -> Latency 256 (it steps up by itself after 20); a heavy plugin, a USB hub, or Wi-Fi scanning are the usual causes"))
    st = ctx.get("engine_status")
    if st is not None:
        state = getattr(st.state, "value", str(st.state))
        if state == "failed":
            out.append(Check("fail", "Audio", f"preset failed: {st.kit_name}", st.detail or "", "tap another preset; Settings -> System check after a Restart Audio"))
        elif state == "running":
            out.append(Check("ok", "Audio", f"playing {st.kit_name} {st.detail}".strip()))
            if st.warning:
                out.append(Check("warn", "Audio", st.warning, "", "Settings -> Restart Audio usually clears it"))
        else:
            out.append(Check("info", "Audio", f"engine {state}"))
    return out


def seq_clients() -> tuple[int, int, list[tuple[str, int]]]:
    """(current, maximum, [(owner name, count)...] most frequent first) of the ALSA sequencer's clients, from
    /proc/asound/seq/clients. When current nears maximum nothing MIDI can open ("Cannot allocate memory")."""
    try:
        text = Path("/proc/asound/seq/clients").read_text()
    except OSError:
        return 0, 0, []
    cur = int((re.search(r"cur\s+clients\s*:\s*(\d+)", text) or [0, 0])[1])
    mx = int((re.search(r"max\s+clients\s*:\s*(\d+)", text) or [0, 0])[1])
    names: dict[str, int] = {}
    for m in re.finditer(r"^Client\s+\d+\s*:\s*\"([^\"]*)\"", text, re.M):
        names[m.group(1)] = names.get(m.group(1), 0) + 1
    owners = sorted(names.items(), key=lambda kv: -kv[1])
    return cur, mx, owners


def check_midi(ctx: dict) -> list[Check]:
    router = ctx.get("router")
    if router is None:
        return []
    try:
        names = router.input_names()
    except Exception:  # noqa: BLE001
        names = []
    if not names:
        return [Check("todo", "MIDI", "no MIDI input", "nothing plays until a MIDI device is connected",
                      "plug the Titan 50's USB cable into the NUC (a powered hub is fine)")]
    out = [Check("ok", "MIDI", "inputs: " + ", ".join(names[:4]))]
    cur, mx, owners = seq_clients()
    if mx:
        top = ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in owners[:4])
        if cur >= mx - 8:
            out.append(Check("fail", "MIDI", f"ALSA MIDI clients: {cur} of {mx} - the table is full, nothing MIDI can open",
                             "most: " + top, "soundjam restart frees the app's; a program that keeps opening MIDI is named above"))
        elif cur > 40:
            out.append(Check("warn", "MIDI", f"ALSA MIDI clients: {cur} of {mx} (growing?)", "most: " + top))
        else:
            out.append(Check("ok", "MIDI", f"ALSA MIDI clients: {cur} of {mx}", "most: " + top))
    if not any("titan" in n.lower() or "simmons" in n.lower() for n in names):
        out.append(Check("info", "MIDI", "Titan 50 is not among the MIDI inputs"))
    return out


def missing_downloads(kits: list) -> list[tuple[str, str, str]]:
    """(flag, label, size) of what get-kits.sh can still fetch or install for the presets that are not available:
    the free kits kits.json expects in ~/drumkits or ~/instruments (size known) and the vendor plugins whose
    missing hint names a get-kits flag (size "plugin": they come from the Library's Plugins folder)."""
    out = []
    for k in kits or []:
        if k.get("available", True) or k.get("hidden"):
            continue
        p = str(k.get("path") or "").lower()
        for marker, flag, label, size in DOWNLOADS:
            if marker in p and (flag, label, size) not in out:
                out.append((flag, label, size))
        hint = str(k.get("missing_hint") or "")
        for flag, label in PLUGIN_INSTALLS:
            if flag in hint and (flag, label, "plugin") not in out:
                out.append((flag, label, "plugin"))
    return out


def _size_gb(size: str) -> float:
    try:
        num, unit = size.split()
        return float(num) * (1.0 if unit.upper().startswith("G") else 1 / 1024)
    except (ValueError, AttributeError):
        return 0.0


def describe_downloads(items: list[tuple[str, str, str]], short: bool = False) -> str:
    """'4 kits (8.7 GB) and 2 plugins' for a dialog title; short: '4 kits 8.7 GB + 2 plugins' for a Settings row."""
    kits = [i for i in items if i[2] != "plugin"]
    plugins = [i for i in items if i[2] == "plugin"]
    bits = []
    if kits:
        total = sum(_size_gb(s) for _f, _l, s in kits)
        size = f"{total:.1f} GB" if total >= 1 else f"{total * 1024:.0f} MB"
        n = f"{len(kits)} kit{'s' if len(kits) != 1 else ''}"
        bits.append(f"{n} {size}" if short else f"{n} ({size})")
    if plugins:
        bits.append(f"{len(plugins)} plugin{'s' if len(plugins) != 1 else ''}")
    return (" + " if short else " and ").join(bits) if bits else "nothing missing"


def check_presets(ctx: dict) -> list[Check]:
    kits = ctx.get("kits") or []
    if not kits:
        return [Check("warn", "Presets", "no presets loaded", "", "Settings -> Reload")]
    out = []
    by_type: dict[str, list] = {}
    for k in kits:
        by_type.setdefault(k.get("type", "drums"), []).append(k)
    for kind in ("drums", "keys", "guitar"):
        ks = by_type.get(kind, [])
        ok = [k for k in ks if k.get("available", True)]
        out.append(Check("ok" if ok else "todo", "Presets", f"{kind.title()}: {len(ok)} of {len(ks)} presets ready",
                         "" if ok else "nothing in this library yet",
                         "" if ok else "import the Library (USB stick) or download the free kits", "" if ok else "import-usb"))
    dl = [d for d in missing_downloads(kits) if d[2] != "plugin"]
    if dl:
        out.append(Check("todo", "Presets", "free kits not downloaded yet: " + ", ".join(f"{l} ({s})" for _f, l, s in dl),
                         "these are downloaded from the internet, they are not in the USB Library",
                         "tap Download below, or Settings -> Download free kits and plugins (needs internet; "
                         "the Crocell kit alone is 5.5 GB; it runs in the background)", "download-kits"))
    other = [k for k in kits if not k.get("available", True)
             and not any(m in str(k.get("path") or "").lower() for m, *_ in DOWNLOADS)]
    plugin_like = [k for k in other if k.get("engine") == "carla"]
    chains = [k for k in other if "chain not generated" in str(k.get("missing_hint") or "")]
    rest = [k for k in other if k not in plugin_like and k not in chains]
    if plugin_like:
        out.append(Check("todo", "Presets", "plugins not installed: " + ", ".join(k["name"] for k in plugin_like[:6]),
                         "the plugin folders come with the Library (Plugins) or from their vendors",
                         "Settings -> Library -> Rescan installs any plugin found in the Library's Plugins folder; "
                         "otherwise: " + (plugin_like[0].get("missing_hint") or ""), "rescan"))
    if chains:
        out.append(Check("todo", "Presets", f"{len(chains)} guitar chains not generated", "", "soundjam chains", "chains"))
    for k in rest[:8]:
        out.append(Check("todo", "Presets", f"{k['name']}: not ready", str(k.get("missing_hint") or ""), "", ""))
    return out


def check_library(ctx: dict) -> list[Check]:
    out = []
    try:
        import library
        root = Path(ctx.get("library_root") or library.library_dir(ctx.get("settings")))
    except Exception as exc:  # noqa: BLE001
        return [Check("warn", "Library", "library unknown", str(exc)[:120])]
    if not root.exists():
        return [Check("todo", "Library", f"Library folder missing: {root}", "", "Settings -> Library -> Rescan creates it", "rescan")]
    total = 0
    busy = []
    for kind in ("Drums", "Keys", "Guitar", "Plugins"):
        d = root / kind
        if not d.exists():
            out.append(Check("todo", "Library", f"{kind}: folder missing", "", "Settings -> Library -> Rescan", "rescan"))
            continue
        n_files = 0
        size = 0
        newest = 0.0
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [x for x in dirnames if not x.startswith(".")]
            for fn in filenames:
                try:
                    st = (Path(dirpath) / fn).stat()
                except OSError:
                    continue
                n_files += 1
                size += st.st_size
                newest = max(newest, st.st_mtime)
        total += size
        entries = [p.name for p in d.iterdir() if not p.name.startswith(".")]
        if n_files == 0:
            out.append(Check("todo", "Library", f"{kind}: empty", "", "copy the Library's %s folder onto a USB stick, then Settings -> Import from a USB stick" % kind, "import-usb"))
        else:
            if time.time() - newest < 120:
                busy.append(kind)
            out.append(Check("ok", "Library", f"{kind}: {len(entries)} items, {n_files} files, {_mb(size)}"))
    if busy:
        out.append(Check("warn", "Library", "files still arriving in " + ", ".join(busy), "a copy or unpack is in progress", "wait a minute, then Settings -> Library -> Rescan"))
    try:
        import tracks
        rec = tracks.recordings_dir(ctx.get("settings"))
        songs = [p for p in rec.iterdir() if (p / tracks.SONG_FILE).exists()]
        rsize = sum(f.stat().st_size for p in songs for f in p.rglob("*") if f.is_file())
        out.append(Check("info", "Library", f"Recordings: {len(songs)} pieces, {_mb(rsize)}"))
    except Exception:  # noqa: BLE001
        pass
    out.append(Check("info", "Library", f"{root} · {_mb(total)}"))
    return out


def _elsewhere(tool: str) -> str:
    """The binary outside the app's PATH: the folders setup.sh and hand installs use, then wherever a login
    shell of this user finds it (its PATH has ~/bin, ~/.local/bin, snap and whatever .profile adds)."""
    for d in ("/usr/local/bin", os.path.expanduser("~/.local/bin"), os.path.expanduser("~/bin"), "/opt/soundjam/bin",
              "/snap/bin", "/usr/local/lib/sfizz", os.path.expanduser("~/sfizz/build/clients"),
              os.path.expanduser("~/Soundjam/sfizz/build/clients")):
        cand = os.path.join(d, tool)
        if os.path.isfile(cand):
            return cand
    if sys.platform.startswith("linux"):
        found = _run(["bash", "-lc", f"command -v {tool}"], timeout=6)
        if found and os.path.isfile(found.strip().splitlines()[-1]):
            return found.strip().splitlines()[-1]
    return ""


def _binary_problem(path: str) -> str:
    """Why an installed program fails to start: wrong architecture, a missing shared library, not executable.
    'No such file or directory' for a file that is there is the kernel failing to load it (its dynamic loader or
    its architecture), which is what this makes readable."""
    if not sys.platform.startswith("linux"):
        return ""
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError as exc:
        return f"cannot read it: {exc.strerror}"
    if head[:2] == b"#!":
        return ""
    if head[:4] != b"\x7fELF":
        return "not a Linux program (wrong download: an archive, a Windows or macOS build?)"
    if head[4] != 2 or head[18:20] not in (b"\x3e\x00", b"\xb7\x00"):
        return "built for another processor or 32-bit: this NUC needs a 64-bit x86 build"
    if not os.access(path, os.X_OK):
        return "not executable:  sudo chmod 755 " + path
    missing = [ln.strip() for ln in _run(["ldd", path]).splitlines() if "not found" in ln]
    if missing:
        return "missing libraries: " + ", ".join(m.split()[0] for m in missing[:4]) + "   (sudo apt install the -dev packages, or rebuild)"
    try:
        r = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=6)
    except OSError as exc:
        return f"cannot start: {exc.strerror}"
    except subprocess.SubprocessError as exc:
        return f"did not answer --help: {type(exc).__name__}"
    if r.returncode not in (0, 1) and (r.stderr or "").strip():
        return "fails to start: " + (r.stderr.strip().splitlines()[-1])[:140]
    return ""


def _first_errors(log_path: Path, n: int = 3) -> list[str]:
    """The first compiler error lines of a build log, trimmed for the screen (a photo of the page shows the cause)."""
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        if "error" in line.lower() and "warning" not in line.lower():
            line = line.strip()
            if "/sfizz-src/" in line:
                line = line.split("/sfizz-src/", 1)[1]
            out.append(line[:150])
            if len(out) >= n:
                break
    return out


def check_startup(ctx: dict) -> list[Check]:
    """Boot splash, intro music and the console login: the appliance feel."""
    out = []
    if sys.platform.startswith("linux"):
        # which Plymouth theme is active: the alternatives link (Ubuntu's way), then plymouthd.conf
        theme = ""
        try:
            theme = os.path.basename(os.path.realpath("/etc/alternatives/default.plymouth")).replace(".plymouth", "")
        except OSError:
            theme = ""
        if not theme or theme == "default":
            try:
                m = re.search(r"^Theme\s*=\s*(\S+)", Path("/etc/plymouth/plymouthd.conf").read_text(), re.M)
                theme = m.group(1) if m else ""
            except OSError:
                pass
        have_plymouth = bool(shutil.which("plymouthd") or os.path.exists("/usr/sbin/plymouthd") or os.path.exists("/usr/bin/plymouthd"))
        if not have_plymouth:
            out.append(Check("info", "Startup", "no Plymouth boot splash (plymouth not installed)", "",
                             "soundjam update installs it unless setup.sh ran with --no-splash"))
        elif theme == "soundjam":
            initrd = Path(f"/boot/initrd.img-{os.uname().release}") if hasattr(os, "uname") else None
            inside = ""
            if initrd is not None and initrd.exists() and shutil.which("lsinitramfs"):
                inside = "soundjam.script" if "plymouth/themes/soundjam/soundjam.script" in _run(["lsinitramfs", str(initrd)], timeout=20) else "missing"
            if inside == "missing":
                out.append(Check("todo", "Startup", "boot splash: SoundJam theme chosen but not inside the boot image yet",
                                 "the early splash comes from the initramfs", "sudo update-initramfs -u  (or soundjam update)", "update"))
            else:
                out.append(Check("ok", "Startup", "boot splash: SoundJam logo" + (" (in the boot image)" if inside else "")))
        else:
            out.append(Check("todo", "Startup", f"boot splash theme is '{theme or 'Ubuntu default (bgrt: Intel logo + ubuntu)'}'", "",
                             "soundjam update (the installer registers the SoundJam theme and rebuilds the boot image)", "update"))
        try:
            grub = Path("/etc/default/grub").read_text()
        except OSError:
            grub = ""
        if grub:
            if "GRUB_THEME=/boot/grub/themes/soundjam" in grub and Path("/boot/grub/themes/soundjam/splash.png").exists():
                out.append(Check("ok", "Startup", "boot menu replaced by the SoundJam picture (GRUB theme)"))
            else:
                out.append(Check("todo", "Startup", "GRUB still shows its own menu text at boot", "",
                                 "soundjam update (setup.sh installs the GRUB theme)", "update"))
            cmdline = next((ln for ln in grub.splitlines() if ln.startswith("GRUB_CMDLINE_LINUX_DEFAULT=")), "")
            if "splash" not in cmdline:
                out.append(Check("todo", "Startup", "kernel command line has no 'splash': Plymouth stays hidden", "",
                                 "soundjam update (setup.sh adds it unless it ran with --no-kernel-tune / --no-splash)", "update"))
        flac = config.CONFIG_DIR / "startup.flac"
        m4a = [p for p in (config.APP_DIR / "assets" / "startup.m4a", config.CONFIG_DIR / "startup.m4a") if p.exists()]
        if flac.exists():
            out.append(Check("ok", "Startup", "intro music ready (startup.flac)", "starts when PipeWire is up, stops when the first preset is ready"))
        elif m4a:
            out.append(Check("todo", "Startup", "intro music not converted yet", "setup converts startup.m4a with ffmpeg",
                             "soundjam update (installs ffmpeg and converts it)", "update"))
        try:
            conf = Path("/etc/soundjam/kiosk.conf").read_text()
        except OSError:
            conf = ""
        backend = re.search(r"^BACKEND=['\"]?(\w+)", conf, re.M)
        chosen = re.search(r"^BACKEND_CHOSEN=['\"]?([\w-]+)", conf, re.M)
        be = backend.group(1) if backend else "?"
        ch = chosen.group(1) if chosen else ""
        if ch == "auto-x11-failed":
            out.append(Check("warn", "Startup", "screen system: Cage (Wayland) - the X11 kiosk crashed and was switched back by itself",
                             "plugin windows need the rebuilt Cage (the Recovery row says whether it is in place)"))
        elif be == "openbox":
            out.append(Check("ok", "Startup", "screen system: X11 (openbox) - plugin windows with the − / + / Back bar"))
        else:
            out.append(Check("ok", "Startup", f"screen system: {be} (Wayland)",
                             "plugin windows run on the rebuilt Cage with the X window fix (the Recovery row 'plugin windows' says whether it is in place)"))
        # touch: what the kernel / libinput has, and what Qt (the app) was given by the compositor
        li = _run(["libinput", "list-devices"], timeout=6) if shutil.which("libinput") else ""
        li_touch = []
        if li:
            for block in li.split("\n\n"):
                if re.search(r"Capabilities:.*touch", block):
                    m = re.search(r"Device:\s*(.*)", block)
                    li_touch.append(m.group(1).strip() if m else "?")
        qt_devs = ctx.get("input_devices") or []
        qt_touch = [n for n, t in qt_devs if "Touch" in t]
        if li and not li_touch:
            out.append(Check("fail", "Startup", "no touch screen at the input layer (libinput)",
                             "the panel's USB touch controller is not seen: cable / hub / port", "soundjam hw lists the USB devices"))
        elif qt_devs and not qt_touch and li_touch:
            out.append(Check("fail", "Startup", "touch screen exists but the app never got it from the compositor",
                             "libinput: " + ", ".join(li_touch)[:100] + "\nQt sees: " + ", ".join(n for n, _t in qt_devs)[:100],
                             "soundjam restart; if it stays: reboot (the compositor lost the seat's touch)"))
        elif li_touch or qt_touch:
            out.append(Check("ok", "Startup", "touch screen: " + ", ".join(qt_touch or li_touch)[:110],
                             str(ctx.get("touch_note") or "")))
        elif ctx.get("touch_note"):
            out.append(Check("warn", "Startup", str(ctx.get("touch_note")), "the app replugs the panel's USB every 5 s until touch appears"))
        if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY") and shutil.which("xinput"):
            xi = _run(["xinput", "list", "--name-only"])
            touch = [ln for ln in xi.splitlines() if re.search(r"touch|digitizer|xiita|hid", ln, re.I)]
            if touch:
                out.append(Check("ok", "Startup", "X11 sees the touch screen: " + ", ".join(t.strip() for t in touch[:2])[:120]))
            else:
                out.append(Check("fail", "Startup", "X11 does not list a touch screen",
                                 "devices X sees: " + ", ".join(ln.strip() for ln in xi.splitlines()[:6])[:140],
                                 "sudo ./setup.sh --skip-apt --cage brings the Wayland kiosk back; soundjam hw shows the USB device"))
        if "--keep-passwords" in conf:
            out.append(Check("info", "Startup", "console login asks for a name and password (installed with --keep-passwords)", "",
                             "once:  cd ~/Soundjam && sudo ./setup.sh --skip-apt   (logs the console in by itself, sudo without a password)"))
        else:
            out.append(Check("ok", "Startup", "console logs in by itself (Ctrl+Alt+F2), sudo asks no password"))
    return out


def check_system(ctx: dict) -> list[Check]:
    out = []
    try:
        import library
        root = library.library_dir(ctx.get("settings"))
        du = shutil.disk_usage(root if root.exists() else Path.home())
        free = du.free
        sev = "fail" if free < 1e9 else ("warn" if free < 5e9 else "ok")
        out.append(Check(sev, "System", f"disk: {_mb(free)} free of {_mb(du.total)}",
                         "" if sev == "ok" else "recordings and kit downloads need room", "" if sev == "ok" else "delete old recordings or kits"))
    except Exception:  # noqa: BLE001
        pass
    try:
        import psutil
        vm = psutil.virtual_memory()
        sev = "warn" if vm.percent > 85 else "ok"
        out.append(Check(sev, "System", f"RAM: {vm.percent:.0f}% used of {_mb(vm.total)}",
                         "" if sev == "ok" else "a smaller kit or a restart frees memory"))
    except Exception:  # noqa: BLE001
        pass
    temps = []
    for z in Path("/sys/class/thermal").glob("thermal_zone*/temp") if Path("/sys/class/thermal").exists() else []:
        try:
            temps.append(int(z.read_text().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    if temps:
        t = max(temps)
        out.append(Check("warn" if t >= 80 else "ok", "System", f"CPU temperature {t:.0f} °C", "" if t < 80 else "the NUC is hot", "" if t < 80 else "give it air; dust the fan"))
    try:
        load = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        out.append(Check("warn" if load > cpus * 1.5 else "ok", "System", f"load {load:.1f} on {cpus} cores"))
    except (OSError, AttributeError):
        pass
    if shutil.which("systemctl"):
        act = _run(["systemctl", "is-active", "soundjam-kiosk.service"])
        if act:
            out.append(Check("ok" if act == "active" else "info", "System", f"kiosk service: {act}"))
        smb = _run(["systemctl", "is-active", "smbd"])
        if smb:
            out.append(Check("ok" if smb == "active" else "warn", "System", f"network share: {smb}",
                             "" if smb == "active" else "\\\\soundjam\\SoundJam is not reachable", "" if smb == "active" else "soundjam update"))
        crashes = _run(["journalctl", "-b", "-q", "-u", "soundjam-kiosk.service", "-o", "cat"])
        if crashes:
            n = crashes.count("Main process exited")
            if n:
                out.append(Check("warn", "System", f"the screen app restarted {n}x since boot", "", "soundjam errors (SSH) shows why"))
    if shutil.which("timedatectl"):
        sync = _run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
        if sync == "no":
            out.append(Check("warn", "System", "clock not synchronised", "recordings get odd dates; updates may refuse", "connect to the internet once"))
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
        out.append(Check("info", "System", f"up {int(up // 3600)} h {int(up % 3600 // 60)} min"))
    except (OSError, ValueError):
        pass
    s = ctx.get("settings") or {}
    try:
        import calibration
        identity = list(calibration.IDENTITY)
    except Exception:  # noqa: BLE001
        identity = [1, 0, 0, 0, 1, 0]
    matrix = s.get("touch_matrix")
    if matrix and list(matrix) != identity:
        out.append(Check("ok", "System", "touch calibrated"))
    elif os.name == "posix":
        out.append(Check("todo", "System", "touch not calibrated", "taps may land beside the buttons", "Settings -> Calibrate touch", "calibrate"))
    return out


def check_network(ctx: dict) -> list[Check]:
    out = []
    try:
        import library
        host, ip = library.net_info()
    except Exception:  # noqa: BLE001
        host, ip = "soundjam", None
    if ip:
        out.append(Check("ok", "Network", f"{host}.local · {ip}", f"share: \\\\{host}\\SoundJam (user soundjam)"))
    else:
        out.append(Check("warn", "Network", "no network", "updates, the network share and kit downloads need one",
                         "Settings -> Wi-Fi picks a network on the panel (or: soundjam wifi \"SSID\" \"password\")"))
    txt = ctx.get("updates_text")
    if txt:
        low = str(txt).lower()
        sev = "todo" if ("available" in low or "behind" in low or "new" in low) and "up to date" not in low else "info"
        out.append(Check(sev, "Network", f"updates: {txt}", "", "Settings -> Check for updates" if sev == "todo" else "", "update" if sev == "todo" else ""))
    return out


CLEAR_MARK = "crashes-cleared"      # in the config dir: crashes older than this are not shown any more


def crashes_cleared_at() -> str:
    """'YYYY-MM-DD HH:MM:SS' of the last Clear, or ''."""
    try:
        return (config.CONFIG_DIR / CLEAR_MARK).read_text().strip()
    except OSError:
        return ""


def clear_crashes() -> str:
    """Clear old crashes from the report and the System check: a time mark from which the journal is read, and
    the crash handler's record removed (root owns it: sudo -n, allowed by sudoers; otherwise the mark hides it)."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (config.CONFIG_DIR / CLEAR_MARK).write_text(stamp)
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        try:
            subprocess.run(["sudo", "-n", "/usr/bin/rm", "-f", "/var/lib/soundjam/last-crash.txt"], capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            pass
    return stamp


def _record_is_old(record_lines: list[str]) -> bool:
    """The crash handler's record predates the last Clear."""
    mark = crashes_cleared_at()
    when = next((ln[6:].strip() for ln in record_lines if ln.startswith("when: ")), "")
    return bool(mark) and bool(when) and when <= mark


def _journal(args: list[str]) -> str:
    """The system journal as the kiosk user (setup.sh puts it in systemd-journal); sudo -n as a fallback.
    Only since the last Clear, when there was one."""
    if not sys.platform.startswith("linux") or not shutil.which("journalctl"):
        return ""
    mark = crashes_cleared_at()
    if mark and "--since" not in args:
        args = ["--since", mark, *args]
    for argv in (["journalctl", *args], ["sudo", "-n", "journalctl", *args]):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0 and r.stdout.strip() and "No journal files" not in r.stderr:
            return r.stdout
    return ""


def _strip_journal_prefix(line: str) -> str:
    # "2027-01-01T19:09:42+0000 host soundjam-kiosk[1234]: 2027-01-01 19:09:42,123 soundjam.engine WARNING text"
    m = re.search(r"\]: (.*)$", line)
    body = m.group(1) if m else line
    return re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ ", "", body).strip()


def check_crashes(ctx: dict) -> list[Check]:
    """What went wrong since boot, read from the journal: the last crash of the app (traceback), restarts of the
    screen, the last warnings. The same as `soundjam errors`, on the screen."""
    if not sys.platform.startswith("linux"):
        return []
    app_log = _journal(["-b", "-t", "soundjam-kiosk", "-n", "800", "--no-pager", "-o", "short-iso"])
    unit_log = _journal(["-b", "-u", "soundjam-kiosk.service", "-n", "300", "--no-pager", "-o", "short-iso"])
    if not app_log and not unit_log:
        return [Check("info", "Crashes", "the log is not readable from here", "",
                      "soundjam errors in a console; after soundjam update the screen can read it itself")]
    out = []
    rec = _read_tail("/var/lib/soundjam/last-crash.txt", 12)
    if rec and _record_is_old(rec):
        rec = []
    if rec:
        when = next((ln[6:] for ln in rec if ln.startswith("when: ")), "?")
        what = next((ln[6:] for ln in rec if ln.startswith("what: ")), "")
        action = next((ln[8:] for ln in rec if ln.startswith("action: ")), "")
        reason = [ln.strip() for ln in rec if ln.startswith("  ")]
        key = next((r for r in reversed(reason) if re.search(r"Assertion|Traceback|Error|failed|fatal", r)), reason[-1] if reason else "")
        out.append(Check("fail", "Crashes", f"{when}: {what}", (action + "\n" if action else "") + key[:150],
                         "Details shows the whole record and the rest of the story", "crash-report"))
    lines = app_log.splitlines()
    tb = [i for i, ln in enumerate(lines) if "Traceback (most recent call last)" in ln]
    if tb:
        i = tb[-1]
        block = [_strip_journal_prefix(ln) for ln in lines[i:i + 60]]
        exc = next((b for b in block[1:] if re.match(r"^[A-Za-z_.]*(Error|Exception|Exit)\b", b)), block[-1])
        where = [b for b in block if b.startswith('File "') and "/app/" in b]
        stamp = _stamp(lines[i]) or "?"
        out.append(Check("fail", "Crashes", f"the app crashed {stamp}: {exc[:110]}",
                         (where[-1][:150] if where else "") + ("\n" + where[-2][:150] if len(where) > 1 else ""),
                         "Details opens the crash report (photograph it); soundjam errors prints the same", "crash-report"))
    exits = [ln for ln in unit_log.splitlines() if "Main process exited" in ln or "Failed with result" in ln
             or "Start request repeated" in ln]
    if exits:
        last = exits[-1]
        out.append(Check("warn", "Crashes", f"the screen restarted {len(exits)} time{'s' if len(exits) != 1 else ''} since boot",
                         f"last {_stamp(last) or '?'}: {_strip_journal_prefix(last)[:130]}",
                         "a crash of the app or of the compositor: Details opens the crash report", "crash-report"))
    wd = [ln for ln in unit_log.splitlines() if "Watchdog timeout" in ln]
    if wd:
        out.append(Check("fail", "Crashes", f"the screen froze and the watchdog restarted it {_stamp(wd[-1]) or ''}".rstrip(),
                         _strip_journal_prefix(wd[-1])[:150], "the UI did not answer for three minutes; Details opens the crash report", "crash-report"))
    sig = [ln for ln in app_log.splitlines() if re.search(r"Assertion|Segmentation fault|core dumped|Aborted", ln)]
    if sig:
        out.append(Check("fail", "Crashes", f"a program died hard (assertion / segfault) {_stamp(sig[-1])}".rstrip(), _strip_journal_prefix(sig[-1])[:150],
                         "if it was cage: a compositor bug; Details opens the crash report", "crash-report"))
    warns = [_fmt(ln) for ln in lines if " WARNING " in ln or " ERROR " in ln]
    warns = [w for w in warns if w][-3:]
    if warns:
        out.append(Check("info", "Crashes", "last warnings (date, time)", "\n".join(w[:150] for w in warns)))
    if not out:
        mark = crashes_cleared_at()
        out.append(Check("ok", "Crashes", "no crash, no restart since boot" + (f" (cleared at {mark[11:16]})" if mark[:10] == time.strftime("%Y-%m-%d") else "")))
    return out


def check_looper(ctx: dict) -> list[Check]:
    """Settings of the looper that silently change what the pads do."""
    lp = ctx.get("looper")
    if lp is None:
        return []
    out = []
    note = getattr(lp.cfg, "control_note", None)
    if note is not None:
        out.append(Check("info", "Looper", f"control pad is drum note {note}: its hits start / stop the looper, never play",
                         "only on the drums; a keyboard's same note plays normally", "Loop page -> Settings -> No pad to clear it"))
    trig = getattr(lp.cfg, "start_trigger", "hihat")
    if trig == "hihat" and not getattr(lp.cfg, "count_in", True):
        out.append(Check("info", "Looper", "takes start with the hi-hat (drums only; on keys and guitar the pedal is swallowed)"))
    return out


def check_tracks(ctx: dict) -> list[Check]:
    sess = ctx.get("tracks")
    if sess is None:
        return []
    if not sess.available:
        return [Check("warn", "Looper", "audio layers off", sess.why, "soundjam update installs numpy/scipy and pipewire-bin", "update")]
    if not sess.started:
        return [Check("info", "Looper", "audio layers start with the Loop or Record page")]
    if not sess.active:
        return [Check("warn", "Looper", "audio layer engine not running", sess.error, "open the Loop or Record page again; soundjam errors shows the reason")]
    c = sess.client
    out = [Check("ok", "Looper", sess.status_text)]
    if c is not None and c.rt is not None and not c.rt_measured:
        out.append(Check("warn", "Looper", "layer alignment is estimated, not measured", "the loopback test did not run",
                         "Settings -> Restart audio, then open the Loop page again"))
    out.append(Check("info", "Looper", f"recording from: {sess.source_label()}"))
    return out


def check_recovery(ctx: dict) -> list[Check]:
    """What heals itself (app/recovery.py): safe mode and the crash handler's rounds, the frozen-screen watchdog,
    the display connectors, the last things that were put right."""
    import recovery
    out = []
    if sys.platform.startswith("linux") and not config.DEMO and os.environ.get("XDG_SESSION_TYPE") == "wayland":
        patched = Path("/usr/local/share/soundjam/cage.version").exists() and (shutil.which("cage") or "") == "/usr/local/bin/cage"
        if patched and shutil.which("Xwayland"):
            out.append(Check("ok", "Recovery", "plugin windows: the rebuilt Cage (X window fix) with Xwayland",
                             "the TONE3000 window opens from the Guitar page; Back saves the rig"))
        elif shutil.which("Xwayland"):
            out.append(Check("fail", "Recovery", "Xwayland is installed on the stock Cage kiosk",
                             "a plugin preset (TONE3000 and friends) opens an X window on it and Cage dies when that window goes",
                             "soundjam update rebuilds Cage with the fix (setup.sh); until then avoid the plugin windows", "update"))
        else:
            blog = Path("/var/cache/soundjam/cage-build.log")
            errs = _first_errors(blog)
            if errs:
                why = "the build failed: " + " | ".join(errs)
            elif blog.exists():
                why = "the build log holds no error line: the built cage did not run or the stamp was not written"
            else:
                why = "the build never ran: meson / ninja / wlroots 0.19 headers missing, or the source download failed (network)"
            out.append(Check("warn", "Recovery", "plugin windows off: Xwayland is put aside until Cage is rebuilt", why[:220],
                             "Software update tries the build again every time; the shared report carries the build log", "update"))
    sm = recovery.safe_mode()
    if sm:
        out.append(Check("warn", "Recovery", recovery.describe_safe_mode(sm),
                         "the last preset, plugin windows, master effects and the startup song stay off this run",
                         f"ends by itself after {recovery.QUIET_MINUTES} quiet minutes; Leave now ends it at once", "safe-mode"))
    r = recovery.rounds()
    if r and not sm:
        out.append(Check("info", "Recovery", f"crash round {r} of the handler is still counting",
                         "", f"forgotten after {recovery.QUIET_MINUTES} quiet minutes"))
    if sys.platform.startswith("linux") and not config.DEMO:
        usec = recovery.watchdog_usec()
        hb = recovery.heartbeat_path()
        if usec:
            out.append(Check("ok", "Recovery", f"frozen-screen watchdog on ({usec // 1000000} s)", f"heartbeat {hb}" if hb.exists() else ""))
        elif os.environ.get("SOUNDJAM_KIOSK"):
            out.append(Check("info", "Recovery", "frozen-screen watchdog off", "the kiosk service has no WatchdogSec yet",
                             "soundjam update installs the new service file; a reboot or soundjam restart turns it on"))
        conns = recovery.connectors()
        if conns:
            text = ", ".join(f"{c['name']} {c['status']}" for c in conns if c["status"] != "disconnected" or c["enabled"]) or "none connected"
            gone = [c["name"] for c in conns if c["enabled"] and c["status"] != "connected"]
            out.append(Check("warn" if gone else "ok", "Recovery", f"display: {text}",
                             "an enabled output reports itself gone" if gone else "", "Re-init re-detects it" if gone else "",
                             "screen" if gone else ""))
    lines = recovery.recent(4)
    if lines:
        out.append(Check("info", "Recovery", "what healed itself lately", "\n".join(ln[:150] for ln in lines)))
    if recovery.error_count():
        out.append(Check("info", "Recovery", f"{recovery.error_count()} programming error(s) caught this run", "",
                         "the app went on; the crash report has the traceback"))
    return out


def check_tuning(ctx: dict) -> list[Check]:
    """The no-dropout guards (setup.sh): the sound card never powers down, sound/USB interrupts first, nothing
    printed on the screen, no boot-time dead weight, Wi-Fi never dozes. One row: what is still missing."""
    if not sys.platform.startswith("linux") or config.DEMO:
        return []

    def small(path: str) -> str:
        try:
            return Path(path).read_text().strip()
        except OSError:
            return ""
    missing: list[str] = []
    ps = small("/sys/module/snd_hda_intel/parameters/power_save")
    if ps and ps not in ("0", "N"):
        missing.append("sound card power saving on")
    if shutil.which("rtirq") or Path("/etc/init.d/rtirq").exists():
        if _run(["systemctl", "is-active", "rtirq.service"]).strip() != "active":
            missing.append("rtirq not running")
    else:
        missing.append("rtirq-init not installed")
    if _run(["systemctl", "is-enabled", "irqbalance.service"]).strip() == "enabled":
        missing.append("irqbalance on")
    cmdline = small("/proc/cmdline")
    if "crashkernel=" in cmdline:
        missing.append("a crash kernel holds RAM (kdump)")
    if "loglevel=1" not in cmdline:
        missing.append("kernel lines can reach the screen")
    for unit, label in (("snapd.seeded.service", "snapd"), ("unattended-upgrades.service", "unattended upgrades"),
                        ("multipathd.service", "multipath"), ("ModemManager.service", "ModemManager"), ("apport.service", "apport")):
        if _run(["systemctl", "is-enabled", unit]).strip() == "enabled":
            missing.append(f"{label} enabled")
    for d in sorted(Path("/sys/class/net").glob("wl*")):
        if "on" in _run(["iw", "dev", d.name, "get", "power_save"]).lower().split("power save:")[-1][:6]:
            missing.append(f"Wi-Fi power saving on ({d.name})")
    for q in sorted(Path("/sys/block").glob("sd*")):
        if small(str(q / "queue" / "rotational")) == "1":
            sched = small(str(q / "queue" / "scheduler"))
            if "[bfq]" not in sched:
                missing.append(f"{q.name} is a spinning disk without bfq")
            try:
                if int(small(str(q / "bdi" / "read_ahead_kb")) or 0) < 2048:
                    missing.append(f"{q.name}: small read-ahead")
            except ValueError:
                pass
    if _run(["systemctl", "is-active", "rsyslog.service"]).strip() == "active":
        missing.append("rsyslog writes every log line twice")
    if missing:
        return [Check("warn", "Audio", f"dropout guards missing: {len(missing)}", "; ".join(missing)[:160],
                      "soundjam update applies them; the kernel ones need a reboot", "update")]
    return [Check("ok", "Audio", "dropout guards in place (card awake, IRQ priorities, quiet console, slim boot, Wi-Fi awake)")]


def cpu_info(text: str | None = None) -> dict:
    """Model name, core count and AVX2 (config.cpu_info): what this computer can carry."""
    return config.cpu_info(text)


def check_cpu(ctx: dict) -> list[Check]:
    """What the processor can carry. A small, old CPU (two cores, no AVX2) runs neural amp captures slowly: one Lite
    capture and a short cab IR, no oversampling, mono, 256 samples. Plus the running preset's own CPU use."""
    out: list[Check] = []
    info = cpu_info()
    if info["model"]:
        small = info["cores"] <= 2 or not info["avx2"]
        by_type = (ctx.get("settings") or {}).get("latency_by_type") or {}
        sizes = " / ".join(f"{k} {by_type.get(k, 'auto') if str(by_type.get(k, 'auto')) != 'auto' else 'auto ' + str(config.SMALL_CPU_LATENCY[k])}"
                           for k in config.LATENCY_KINDS)
        out.append(Check("info" if small else "ok", "Audio",
                         f"CPU: {info['model']} ({info['cores']} core{'s' if info['cores'] != 1 else ''}{'' if info['avx2'] else ', no AVX2'})",
                         f"small: a guitar rig fits as one Lite neural capture + a short cab IR, no oversampling, mono; block sizes {sizes} "
                         "(Settings -> Drums / Keys / Guitar block size)" if small else ""))
    eng = ctx.get("engine")
    pct = float(getattr(eng, "cpu_pct", 0.0) or 0.0) if eng is not None else 0.0
    if pct:
        heavy = pct >= 85
        out.append(Check("warn" if heavy else "ok", "Audio", f"the preset uses {pct:.0f} % of a core",
                         "too heavy for this computer: its sound falls behind (delay grows, then resets)" if heavy else "",
                         "lighter captures, no oversampling, fewer blocks in the rig" if heavy else ""))
    return out


PROBES = [check_software, check_effects, check_audio, check_midi, check_presets, check_library, check_system, check_startup,
          check_network, check_tracks, check_looper, check_crashes, check_recovery, check_tuning, check_cpu]


def run_checks(ctx: dict | None = None) -> list[Check]:
    ctx = ctx or {}
    out: list[Check] = []
    for probe in PROBES:
        try:
            out.extend(probe(ctx))
        except Exception as exc:  # noqa: BLE001
            out.append(Check("warn", "System", f"check {probe.__name__[6:]} crashed", f"{type(exc).__name__}: {exc}"[:160]))
    out.sort(key=lambda c: (c.rank, c.area, c.title))
    return out


def summarize(checks: list[Check]) -> str:
    n = {k: sum(1 for c in checks if c.status == k) for k in ORDER}
    parts = []
    if n["fail"]:
        parts.append(f"{n['fail']} to fix")
    if n["todo"]:
        parts.append(f"{n['todo']} to do")
    if n["warn"]:
        parts.append(f"{n['warn']} to watch")
    parts.append(f"{n['ok']} ok")
    return " · ".join(parts)


def report_text(checks: list[Check]) -> str:
    lines = [f"SoundJam system check  {time.strftime('%Y-%m-%d %H:%M')}", summarize(checks), ""]
    for c in checks:
        lines.append(f"[{LABELS.get(c.status, c.status):5}] {c.area}: {c.title}")
        if c.detail:
            lines.append(f"        {c.detail}")
        if c.fix:
            lines.append(f"        -> {c.fix}")
    return "\n".join(lines) + "\n"


def save_report(checks: list[Check], settings: dict | None = None) -> Path | None:
    try:
        import library
        root = library.library_dir(settings)
        root.mkdir(parents=True, exist_ok=True)
        p = root / "soundjam-system-check.txt"
        p.write_text(report_text(checks), encoding="utf-8")
        return p
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# the crash report: everything that went wrong, in one scrollable text made to be photographed
# --------------------------------------------------------------------------- #
WIDTH = 96          # characters per line on the 800 px panel at the report's font


def _wrap(line: str, width: int = WIDTH) -> list[str]:
    line = line.rstrip()
    if len(line) <= width:
        return [line]
    out = []
    while len(line) > width:
        cut = line.rfind(" ", 0, width)
        if cut < width // 2:
            cut = width
        out.append(line[:cut])
        line = "  " + line[cut:].lstrip()
    out.append(line)
    return out


def _tracebacks(lines: list[str], limit: int = 2, max_lines: int = 28) -> list[list[str]]:
    """The last `limit` Python tracebacks in journal lines (prefix stripped): each as its own block of lines,
    from 'Traceback' to the exception line, shortened in the middle when long."""
    starts = [i for i, ln in enumerate(lines) if "Traceback (most recent call last)" in ln]
    blocks = []
    for i in starts[-limit:]:
        block = [lines[i][:16].replace("T", " ") + "  " + _strip_journal_prefix(lines[i])]
        for ln in lines[i + 1:i + 80]:
            body = _strip_journal_prefix(ln)
            block.append(body)
            if re.match(r"^[A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt)\b", body) or body.startswith("SystemExit"):
                break
            if "Traceback (most recent call last)" in ln:
                break
        if len(block) > max_lines:
            block = block[:max_lines // 2] + ["   … " + str(len(block) - max_lines) + " lines left out …"] + block[-max_lines // 2:]
        blocks.append(block)
    return blocks


def _grep(lines: list[str], pattern: str, exclude: str | None = None, last: int = 12) -> list[str]:
    rx = re.compile(pattern, re.IGNORECASE)
    ex = re.compile(exclude, re.IGNORECASE) if exclude else None
    hits = [ln for ln in lines if rx.search(ln) and not (ex and ex.search(ln))]
    return hits[-last:]


def _stamp(line: str) -> str:
    """'2027-01-01 21:16' from a journal short-iso line (date and time: a crash from yesterday must say so)."""
    return line[:16].replace("T", " ") if len(line) > 16 and line[10] == "T" else ""


def _fmt(line: str) -> str:
    st = _stamp(line)
    return (st + "  " if st else "") + _strip_journal_prefix(line)


def _read_tail(path: str, n: int) -> list[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [ln.rstrip() for ln in fh.readlines()[-n:]]
    except OSError:
        return []


def crash_report(settings: dict | None = None) -> str:
    """The text of the crash report: sections for every way the appliance can go wrong, newest facts last in
    each. Readable on the panel (short lines), and what `soundjam errors` prints."""
    out: list[str] = []

    def section(title: str, body: list[str], empty: str = "nothing") -> None:
        out.append("")
        out.append(f"== {title} ==")
        if not body:
            out.append("   " + empty)
            return
        for ln in body:
            out.extend(_wrap(ln))

    try:
        import updates
        ver = updates.version_string()
    except Exception:  # noqa: BLE001
        ver = "?"
    up = ""
    try:
        with open("/proc/uptime") as fh:
            secs = float(fh.read().split()[0])
            up = f"up {int(secs // 3600)} h {int(secs % 3600 // 60)} min"
    except (OSError, ValueError):
        pass
    out.append(f"SoundJam crash report   {time.strftime('%Y-%m-%d %H:%M')}   {ver}   {up}".rstrip())
    if not sys.platform.startswith("linux"):
        out.append("(not on the device: the journal is read on the NUC only)")
        return "\n".join(out) + "\n"

    app_log = _journal(["-b", "-t", "soundjam-kiosk", "-n", "2000", "--no-pager", "-o", "short-iso"])
    unit_log = _journal(["-b", "-u", "soundjam-kiosk.service", "-n", "400", "--no-pager", "-o", "short-iso"])
    kern = _journal(["-b", "-k", "-n", "3000", "--no-pager", "-o", "short-iso"])
    user_audio = ""
    try:
        r = subprocess.run(["journalctl", "--user", "-b", "-u", "pipewire", "-u", "wireplumber", "-u", "pipewire-pulse",
                            "-p", "warning", "-n", "40", "--no-pager", "-o", "short-iso"], capture_output=True, text=True, timeout=8)
        user_audio = r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        pass
    last = _read_tail("/var/lib/soundjam/last-crash.txt", 40)
    if last and _record_is_old(last):
        last = []
    mark = crashes_cleared_at()
    if mark:
        out.append(f"(crashes before {mark} were cleared)")
    section("0. The last time the screen gave up (crash handler's record, survives reboots)", last,
            "never: the crash handler has not had to step in" + (" (since the last Clear)" if mark else ""))
    if not app_log and not unit_log:
        out.append("")
        out.append("The journal is not readable by this user yet (soundjam update fixes that; until then: soundjam errors).")
    al = app_log.splitlines()
    ul = unit_log.splitlines()
    kl = kern.splitlines()

    # 1. the app: Python tracebacks, whole
    tbs = _tracebacks(al)
    body = []
    for b in tbs:
        body.extend(b)
        body.append("")
    section("1. App crashes (Python tracebacks, last two)", body[:-1] if body else [], "no traceback since boot")

    # 2. the screen: service restarts and the compositor
    restarts = _grep(ul, r"Main process exited|Failed with result|Start request repeated|start limit|OnFailure|Triggering", last=10)
    hard = _grep(al, r"Assertion|Segmentation fault|core dumped|Aborted|wlr_|cage:|\[ERROR\]|failed to|XWayland|xwayland",
                 exclude=r"seatd|WLR_LIBINPUT|starting cage", last=12)
    # who is talking to X right now (under Cage that should be nobody: an X window going away kills Cage 0.2.1)
    xclients = []
    if os.path.exists("/tmp/.X11-unix"):
        ssx = _run(["ss", "-xp"], timeout=6)
        names = sorted({m.group(1) for ln in ssx.splitlines() if "X11-unix" in ln for m in re.finditer(r'"([^"]+)",pid=(\d+)', ln)})
        xclients = [f"X11 clients now: {', '.join(names)}" if names else "X11 clients now: none"]
    section("2. Screen restarts and the compositor (cage)", xclients + [_fmt(x) for x in restarts] + [_fmt(x) for x in hard],
            "no restart, nothing from the compositor")

    # 3. instruments and plugins
    eng = _grep(al, r"soundjam\.engine|carla|sfizz|drumgizmo|fluidsynth|died|crashed|exited \(code|effects off|could not start|"
                    r"timed out|no ports|hot-swapped|plugin bar|plugin window|PluginWindow|not installed",
                exclude=r" INFO .*running \(pid| DEBUG ", last=16)
    section("3. Instruments, effects and plugin windows", [_fmt(x) for x in eng], "no engine trouble logged")

    # 4. audio + MIDI
    aud = _grep(al + user_audio.splitlines(), r"pipewire|wireplumber|xrun|underrun|alsa|sink|wpctl|pw-|MIDI|rtmidi|re-?plug|port churn",
                exclude=r" INFO .*linked| DEBUG |relink skipped|UPower|bluez", last=14)
    cur, mx, owners = seq_clients()
    seq_line = ([f"ALSA MIDI clients now: {cur} of {mx}   owners: " + ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in owners[:6])]
                if mx else [])
    try:
        xr = pw.xrun_counts() if pw is not None else {}
    except Exception:  # noqa: BLE001
        xr = {}
    if xr:
        worst = sorted(((k, v) for k, v in xr.items() if v), key=lambda kv: -kv[1])[:6]
        seq_line.append(f"dropouts (xruns) since the nodes started: {sum(xr.values())} total"
                        + ("  worst: " + ", ".join(f"{k} {v}" for k, v in worst) if worst else ""))
    section("4. Audio (PipeWire) and MIDI", seq_line + [_fmt(x) for x in aud], "quiet")

    # 5. audio layers
    trk = _grep(al, r"tracks|audio layer|alignment|pw-cat|round trip|calibrat", exclude=r" DEBUG ", last=12)
    section("5. Audio layers (looper / recorder engine)", [_fmt(x) for x in trk], "nothing logged (the engine may not have started)")

    # 6. updates, installer, sfizz build
    upd = _read_tail("/var/log/soundjam-update.log", 400)
    starts = [i for i, ln in enumerate(upd) if ln.startswith("== ")]
    last_upd = upd[starts[-1]:] if starts else upd[-25:]
    interesting = [ln for ln in last_upd if re.search(r"^== |^-- |^!|warn|fail|error|rollback|sfizz|apt skipped|installed|Already up to date|done", ln, re.I)]
    if len(interesting) < len(last_upd) and len(interesting) < 4:
        interesting = last_upd[-25:]
    sf = []
    for pth in ("/var/cache/soundjam/sfizz-build.log", "/var/cache/soundjam/sfizz-cmake.log"):
        errs = _first_errors(Path(pth), 4)
        if errs:
            sf.append(pth.rsplit("/", 1)[-1] + ":")
            sf.extend("   " + e for e in errs)
    try:
        failed = Path("/var/cache/soundjam/sfizz-failed").read_text().strip()
        sf.insert(0, f"sfizz build marked failed ({failed})")
    except OSError:
        pass
    section("6. Last update and the sfizz build", interesting[-25:] + sf, "no update log")

    # 7. system: memory, OOM, disk, USB
    sysl = []
    try:
        import psutil
        vm = psutil.virtual_memory()
        sysl.append(f"memory now: {(vm.total - vm.available) / 1048576:,.0f} MB used of {vm.total / 1048576:,.0f} MB ({vm.percent:.0f} %)")
        for mp in ("/", str(config.CONFIG_DIR)):
            try:
                du = psutil.disk_usage(mp)
                sysl.append(f"disk {mp}: {du.free / 1e9:.1f} GB free of {du.total / 1e9:.1f} GB")
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        pass
    oom = _grep(kl + al, r"out of memory|oom-kill|killed process|earlyoom", last=6)
    usb = _grep(kl, r"usb \d+-[\d.]+: USB disconnect|new (high|full|low)-speed USB device|device descriptor read|over-current|reset (high|full)-speed", last=8)
    thermal = _grep(kl, r"thermal|throttl|cpu clock throttled|temperature above", last=3)
    section("7. System: memory, disk, USB, heat", sysl + [_fmt(x) for x in oom] + [_fmt(x) for x in usb] + [_fmt(x) for x in thermal])

    # 8. everything the app warned about
    warns = [ln for ln in al if " WARNING " in ln or " ERROR " in ln or " CRITICAL " in ln][-30:]
    section("8. Last warnings and errors of the app (oldest first)", [_fmt(x) for x in warns], "none")

    # 9. what healed itself
    try:
        import recovery
        heal = recovery.recent(20)
        sm = recovery.safe_mode()
        if sm:
            heal.append("now: " + recovery.describe_safe_mode(sm))
        wd = recovery.watchdog_usec()
        heal.append(f"frozen-screen watchdog: {'on, ' + str(wd // 1000000) + ' s' if wd else 'off'}")
    except Exception as exc:  # noqa: BLE001
        heal = [f"recovery log not readable: {exc}"]
    section("9. What healed itself (recovery log, oldest first)", heal, "nothing yet")
    return "\n".join(out) + "\n"


def save_crash_report(settings: dict | None = None) -> Path | None:
    try:
        import library
        root = library.library_dir(settings)
        root.mkdir(parents=True, exist_ok=True)
        p = root / "soundjam-crash-report.txt"
        p.write_text(crash_report(settings), encoding="utf-8")
        return p
    except Exception:  # noqa: BLE001
        return None


__all__ = ["Check", "run_checks", "summarize", "report_text", "save_report", "missing_downloads", "LABELS",
           "crash_report", "save_crash_report"]


if __name__ == "__main__":
    if "--crash-report" in sys.argv:
        print(crash_report(), end="")
    else:
        cs = run_checks({})
        print(report_text(cs), end="")
