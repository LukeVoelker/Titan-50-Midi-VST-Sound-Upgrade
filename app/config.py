"""
SoundJam - paths, persistent settings and kit definitions.

Everything user-editable lives in ~/.config/soundjam/:
    kits.json      the kit list (copied from app/kits.json on first run)
    settings.json  UI/audio settings written by the app itself
    carla/<kit>/   per-kit working directory for Carla plugin state (*.carxs)

Set SOUNDJAM_DEMO=1 to run the UI on a machine without PipeWire/MIDI hardware
(all backends are faked) - handy for previewing the interface on a laptop.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("soundjam.config")

APP_NAME = "SoundJam"
APP_DIR = Path(__file__).resolve().parent
DEMO = os.environ.get("SOUNDJAM_DEMO") == "1"

CONFIG_DIR = Path(os.environ.get("SOUNDJAM_CONFIG_DIR") or (Path.home() / ".config" / "soundjam"))
KITS_FILE = Path(os.environ.get("SOUNDJAM_KITS") or (CONFIG_DIR / "kits.json"))
SETTINGS_FILE = CONFIG_DIR / "settings.json"
SAMPLE_KITS_FILE = APP_DIR / "kits.json"
CARLA_STATE_DIR = CONFIG_DIR / "carla"

# Name of the ALSA sequencer client and of the virtual output port created by
# midi_router.py. PipeWire exposes the port through its ALSA-seq bridge, and
# engine_manager.py links it to whichever sampler is running.
MIDI_CLIENT_NAME = "SoundJam"
MIDI_PORT_NAME = "SoundJam_MIDI_Out"

# JACK client name we ask every engine to use (where the engine lets us).
ENGINE_CLIENT_NAME = "SoundJam_Sampler"

ENGINES = ("sfizz", "drumgizmo", "fluidsynth", "carla", "carla-rack", "chain", "custom")
PRESET_TYPES = ("drums", "keys", "guitar")
CHAINS_DIR = CONFIG_DIR / "chains"
BUNDLED_CHAINS_DIR = APP_DIR.parent / "presets" / "chains"

LATENCY_CHOICES = (64, 128, 256, 512, 1024)
LATENCY_KINDS = ("drums", "keys", "guitar")
SMALL_CPU_LATENCY = {"drums": 128, "keys": 256, "guitar": 256}   # "auto" on a small CPU: drums stay tight, samplers and
                                                                 # amp simulators get 5.3 ms blocks

_CPU_INFO: dict | None = None


def cpu_info(text: str | None = None) -> dict:
    """Model name, core count and AVX2 from /proc/cpuinfo (or the given text): what this computer can carry."""
    global _CPU_INFO
    if text is None:
        if _CPU_INFO is not None:
            return dict(_CPU_INFO)
        try:
            text = Path("/proc/cpuinfo").read_text()
        except OSError:
            text = ""
    model, cores, flags = "", 0, ""
    for ln in text.splitlines():
        if ln.startswith("model name") and not model:
            model = ln.split(":", 1)[1]
        elif ln.startswith("processor"):
            cores += 1
        elif ln.startswith("flags") and not flags:
            flags = ln.split(":", 1)[1]
    model = model.split("@")[0].replace("(R)", "").replace("(TM)", "").replace(" CPU", "")
    info = {"model": " ".join(model.split()), "cores": cores, "avx2": " avx2 " in f" {flags} "}
    if text and _CPU_INFO is None and model:
        _CPU_INFO = dict(info)
    return info


def small_cpu() -> bool:
    """Two cores or no AVX2 (the Celeron N2830 of the first NUC): neural captures and amp simulators need bigger
    blocks here. Unknown hardware does not count as small."""
    info = cpu_info()
    return bool(info["model"]) and (info["cores"] <= 2 or not info["avx2"])

DEFAULT_SETTINGS: dict[str, Any] = {
    # ---- audio -----------------------------------------------------------
    "latency_frames": 128,          # 64 ... 1024 (see LATENCY_CHOICES); a preset's own "latency" floor and latency_by_kit raise it
    "latency_by_kit": {},           # preset name -> block size it was stepped up to by itself (dropouts, a rig too heavy for
                                    # this CPU); Settings -> Latency clears it
    "latency_by_type": {"drums": "auto", "keys": "auto", "guitar": "auto"},   # block size per instrument (Settings ->
                                    # Drums / Keys / Guitar block size): "auto" = latency_frames, raised to SMALL_CPU_LATENCY
                                    # on a small CPU; or one of LATENCY_CHOICES
    "sample_rate": 48000,
    "force_quantum": True,          # pin the PipeWire graph quantum to latency_frames
    "latency_auto": False,          # the block size never changes by itself (the CPU watch still says when a preset is too heavy)
    "latency_auto_off_once": False,
    # Fixed on the NUC's 3.5 mm jack ("analog"); "titan" or an explicit PipeWire
    # node.name are still accepted in settings.json for other setups.
    "audio_output": "analog",
    "audio_output_auto_once": False,    # (an earlier build moved "analog" to "auto" once; audio_output_auto_undone puts it back)
    "audio_output_auto_undone": False,
    "sink_patterns": {
        # Regular expressions (case-insensitive) against node.name / description /
        # nick; a list is tried in order.
        "titan": r"simmons|titan",
        "analog": [r"alsa_output\.pci-.*analog", r"alsa_output\.pci-(?!.*hdmi)", r"alsa_output\.(?!usb)(?!.*hdmi)"],
        "hdmi": [r"alsa_output\.pci-.*hdmi", r"alsa_output\..*hdmi"],          # the screen's speakers
        "both": [r"^soundjam_both$"],                                        # config/pipewire/30-soundjam-both.conf
    },
    # audio_output: "auto" = the jack when something is plugged into it, else the screen's speakers over HDMI;
    # "analog" = the 3.5 mm jack; "hdmi" = the screen; "both" = jack + screen together; "titan"; or a node name
    "fallback_to_default_sink": True,   # if the preferred sink is absent, use the default one
    "master_fx": "off",                 # global effects chain name (fx-*.carxp) or "off"
    # ---- startup -----------------------------------------------------------
    "startup_sound": "auto",            # "auto" = first of ~/.config/soundjam/startup.* or app/assets/startup.*, "" = none
    "startup_sound_volume": 0.2,             # 0..1 linear (0.5 was "way too loud")
    "startup_sound_follows_splash": True,    # starts with the loading splash, fades out as the splash fades
    "startup_sound_stop_when_ready": True,   # without a splash: stop once the first preset is playing (else play out)
    "startup_sound_stop_on_tap": False,      # ...or only when you tap a preset yourself
    # Capture devices for presets with "audio_in" (guitar chains)
    "source_patterns": {
        "guitar": r"alsa_input\.usb-(?!.*(simmons|titan))",   # any USB audio interface that is not the Titan
        "titan": r"simmons|titan",
    },
    "volume_step": 0.05,
    # ---- MIDI ------------------------------------------------------------
    # Every hardware MIDI input matching this regex is merged (Titan 50, a
    # keyboard, both). "." = everything except loopback/virtual ports.
    "midi_input_pattern": ".",
    "midi_input_exact": "",                   # exact port name chosen in Settings (wins if set)
    "keyboard_drums": "simple",               # a drum kit from a keyboard: "simple" layout on every octave, or "gm" (notes as sent)
    # ---- engines ---------------------------------------------------------
    "engine_load_timeout_s": 240,   # big DrumGizmo kits can take a while to open
    "engine_auto_restart": True,    # relaunch an engine that crashed (max 3 times / minute)
    # RAM is there to be used (4 GB, one engine at a time): big sample heads in sfizz, a big DrumGizmo cache
    "drumgizmo": {"streaming": True, "limit": "1536M", "chunk_size": 2048},
    "sfizz": {"preload_size": 32768, "num_voices": 64},
    "fluidsynth": {"gain": 0.8, "polyphony": 128, "cpu_cores": 2},
    # ---- UI --------------------------------------------------------------
    "mode": "drums",                # "drums" | "keys" - which preset library the grid shows
    "autoload_last_kit": True,
    "last_kit": None,
    "hide_cursor": True,
    "kits_per_page": 4,
    "view_mode": "grid",            # "grid" | "list" preset browser
    "show_visualizer": True,
    "plugin_ui_auto": False,        # every tap on a plugin preset opens its own window (plugin bar on top)
    "plugin_ui_minutes": 5,         # without the plugin bar, the window closes by itself after this long
    "favourites": [],               # preset ids shown on the ★ tab, in order; MIDI program change n picks favourite n
    "midi_program_favourites": True,
    # ---- crash reports to the developer (reports.py) -----------------------
    "share_auto": True,             # after a crash, a report (crash report + logs) goes to the private GitHub repository by itself
    # ---- library -----------------------------------------------------------
    "library_dir": "",              # "" = ~/soundjam-library (Drums/Keys/Guitar/Plugins, shared as \\<host>\SoundJam)
}

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def expand_path(p: str | os.PathLike | None) -> str | None:
    """
    Expand ~ and $VARS. URIs (lv2 plugins) are returned untouched. A relative
    path that exists inside the SoundJam tree (e.g. presets/sfz/omnichord/x.sfz)
    is made absolute so bundled instruments work from any working directory.
    """
    if p is None:
        return None
    s = str(p)
    if "://" in s:
        return s
    s = os.path.expandvars(os.path.expanduser(s))
    if not os.path.isabs(s) and "/" in s and not s.startswith("-"):
        bundled = APP_DIR.parent / s
        if bundled.exists():
            return str(bundled)
    return s


def slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()
    return s or "kit"


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


_WRITE_LOCK = threading.Lock()


def _atomic_write_json(path: Path, data: Any) -> None:
    """Serialise first (a snapshot: the GUI may mutate the dict meanwhile), write a private temp file next to the
    target, fsync, then rename. Several threads save settings; the lock keeps their files apart."""
    text = json.dumps(copy.deepcopy(data), indent=2, ensure_ascii=False) + "\n"
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #

def load_settings() -> dict[str, Any]:
    data: dict[str, Any] = {}
    try:
        if SETTINGS_FILE.exists():
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                data = json.load(fh) or {}
    except Exception as exc:  # corrupt file: fall back to defaults, keep a copy
        log.error("settings.json unreadable (%s); using defaults", exc)
        try:
            shutil.copy(SETTINGS_FILE, SETTINGS_FILE.with_suffix(".broken"))
        except OSError:
            pass
    merged = deep_merge(DEFAULT_SETTINGS, data)
    if merged["latency_frames"] not in LATENCY_CHOICES:
        merged["latency_frames"] = 128
    by_kit: dict[str, int] = {}
    for k, v in (merged.get("latency_by_kit") or {}).items() if isinstance(merged.get("latency_by_kit"), dict) else []:
        try:
            if int(v) in LATENCY_CHOICES:
                by_kit[str(k)] = int(v)
        except (TypeError, ValueError):
            pass
    merged["latency_by_kit"] = by_kit
    raw_types = merged.get("latency_by_type") if isinstance(merged.get("latency_by_type"), dict) else {}
    by_type = {}
    for kind in LATENCY_KINDS:
        v = raw_types.get(kind, "auto")
        try:
            by_type[kind] = int(v) if str(v) != "auto" and int(v) in LATENCY_CHOICES else "auto"
        except (TypeError, ValueError):
            by_type[kind] = "auto"
    merged["latency_by_type"] = by_type
    if merged.get("audio_output") == "auto" and merged.get("audio_output_auto_once") and not merged.get("audio_output_auto_undone"):
        merged["audio_output"] = "analog"                   # that move silenced a jack whose sense said "nothing plugged in"
    merged["audio_output_auto_once"] = True
    merged["audio_output_auto_undone"] = True
    if not merged.get("latency_auto_off_once"):
        merged["latency_auto"] = False                      # the automatic step-up was taken out of Settings (the user's call)
        merged["latency_auto_off_once"] = True
    if merged.get("startup_sound_volume") == 0.5:          # the old default, saved into every settings.json: too loud
        merged["startup_sound_volume"] = DEFAULT_SETTINGS["startup_sound_volume"]
    if (merged.get("sfizz") or {}).get("preload_size") in (8192, 16384):   # the old defaults, saved: the new ones drop out less
        merged["sfizz"]["preload_size"] = 32768
    if (merged.get("drumgizmo") or {}).get("limit") == "768M":
        merged["drumgizmo"]["limit"] = "1536M"
        merged["drumgizmo"]["chunk_size"] = max(int(merged["drumgizmo"].get("chunk_size", 1024)), 2048)
    if (merged.get("fluidsynth") or {}).get("polyphony") == 64:
        merged["fluidsynth"]["polyphony"] = 128
    return merged


def save_settings(settings: dict[str, Any]) -> None:
    try:
        _atomic_write_json(SETTINGS_FILE, settings)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        log.error("could not save settings: %s", exc)


# --------------------------------------------------------------------------- #
# kits
# --------------------------------------------------------------------------- #

def ensure_user_kits_file() -> Path:
    """First run: copy the sample kits.json next to the app into ~/.config."""
    if not KITS_FILE.exists():
        KITS_FILE.parent.mkdir(parents=True, exist_ok=True)
        if SAMPLE_KITS_FILE.exists():
            shutil.copy(SAMPLE_KITS_FILE, KITS_FILE)
            log.info("created %s from sample", KITS_FILE)
        else:
            _atomic_write_json(KITS_FILE, {"kits": []})
    return KITS_FILE


# Short names for the lists (one or two words): the full name stays in kits.json, in dialogs and in the logs.
SHORT_TITLES = {
    "MT Power Drum Kit 2": "MT Power", "GM Studio Kit": "Studio Kit", "AVL Black Pearl": "Black Pearl", "AVL Red Zeppelin": "Red Zeppelin",
    "Salamander Kit": "Salamander", "DRSKit (DrumGizmo)": "DRSKit", "Crocell Kit (DrumGizmo)": "Crocell", "Lorenzo's Drums V1": "Lorenzo's",
    "DK Cassette Drums": "Cassette Drums", "Omni-84 Rhythm Box": "Rhythm Box", "My VST Kit (example)": "My VST Kit",
    "Matt's Fender Rhodes": "Rhodes", "Arctic Pad: Digitone Fjord": "Digitone Fjord", "Arctic Pad: Op1 Antartide": "Op1 Antartide",
    "Omni-84 Chords": "Omni Chords", "Omni-84 Chords (Looped)": "Omni Looped", "Omni-84 SonicStrings": "Omni Strings",
    "Omni-84 AutoStrum": "Omni Strum", "Omni-84 Keyboard": "Omni Keys", "Omni-84 Bass": "Omni Bass",
    "Omnichord Strum (synth)": "Synth Strum", "Omnichord Chords (synth)": "Synth Chords", "Omnichord Sonic Strings (synth)": "Synth Strings",
    "Mellotron M300 Strings": "M300 Strings", "E-Piano + Chorus": "E-Piano Chorus", "setBfree Organ (LV2)": "setBfree",
    "ZynAddSubFX (LV2)": "Zyn", "Salamander Grand (SFZ)": "Salamander Grand", "TONE3000 NAM Rig": "TONE3000", "Your own chain": "Own chain",
    "Clean + Chorus": "Clean Chorus", "Lead + Delay": "Lead Delay", "Bass DI + Comp": "Bass DI",
}
_SKIP_WORDS = re.compile(r"^(the|a|of|and|with|for|by|v\d+|lv2|vst3?|sfz|synth|example|kit|drumkit|library|pack|edition|free|demo)$", re.I)


def short_title(name: str, kind: str = "") -> str:
    """One or two words for a preset: the curated name, else the name without brackets, prefixes ("Arctic Pad:")
    and filler words, cut to two words."""
    if name in SHORT_TITLES:
        return SHORT_TITLES[name]
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", name)
    if ":" in text:
        text = text.split(":", 1)[1]
    text = re.sub(r"\s*[+·•|/]\s*", " ", text)
    words = [w for w in text.split() if not _SKIP_WORDS.match(w)]
    if len(words) > 2 and kind == "drums":
        words = [w for w in words if w.lower() not in ("drums", "drum", "kit", "kits")] or words
    if len(words) > 2 and kind == "keys":
        words = [w for w in words if w.lower() not in ("piano", "keys", "keyboard")] or words
    short = " ".join(words[:2]) if words else name
    return short if len(short) <= 18 else short[:17].rstrip() + "…"


def _normalise_kit(raw: dict, index: int, default_type: str = "drums") -> dict | None:
    """Validate one preset entry; returns None (and logs) if it is unusable."""
    if not isinstance(raw, dict):
        log.warning("kit #%d is not an object - skipped", index)
        return None
    kit = copy.deepcopy(raw)
    kit.setdefault("name", f"Kit {index + 1}")
    kit["type"] = str(kit.get("type") or default_type).lower()
    if kit["type"] not in PRESET_TYPES:
        kit["type"] = default_type
    engine = str(kit.get("engine", "")).lower()
    if engine not in ENGINES:
        log.warning("kit %r: unknown engine %r - skipped", kit["name"], engine)
        return None
    kit["engine"] = engine
    if engine != "custom" and not kit.get("path"):
        log.warning("kit %r: missing 'path' - skipped", kit["name"])
        return None
    if engine in ("carla-rack", "chain"):
        kit["engine"] = "carla-rack"
    if engine == "custom" and not kit.get("command"):
        log.warning("kit %r: custom engine needs a 'command' list - skipped", kit["name"])
        return None
    kit.setdefault("extra_args", [])
    if not isinstance(kit["extra_args"], list):
        kit["extra_args"] = [str(kit["extra_args"])]
    kit.setdefault("midi_map", {})
    kit.setdefault("env", {})
    kit["id"] = kit.get("id") or slugify(kit["name"])
    kit["short"] = str(kit.get("short") or short_title(str(kit["name"]), kit["type"]))
    kit["available"], kit["missing_hint"] = preset_availability(kit)
    return kit


DOWNLOAD_HINTS = (
    ("omni-84", "soundjam kits --omni84  (Omni-84 folder in vendor/, ~/Downloads or a USB stick)"),
    ("sforzatron", "soundjam kits --mellotron"),
    ("salamandergrand", "soundjam kits --piano"),
    ("jrhodes", "soundjam kits --rhodes"),
    ("salamander", "soundjam kits --drums"),
    ("drskit", "soundjam kits --drumgizmo"),
    ("crocell", "soundjam kits --crocell"),
)


def preset_availability(kit: dict) -> tuple[bool, str]:
    """
    Is the preset's file on disk? Returns (available, hint-for-the-user).
    Optional per-preset keys: "requires" (a path or list of paths that must exist, e.g. the
    LV2 bundle of a plugin addressed by URI) and "hint" (what to run to get it).
    """
    import glob as _glob
    engine = kit.get("engine")
    if engine == "custom":
        return True, ""
    own_hint = str(kit.get("hint") or "")
    req = kit.get("requires")
    for r in ([req] if isinstance(req, str) else (req or [])):
        rp = expand_path(r) or ""
        if not rp or (not _glob.glob(rp) if any(ch in rp for ch in "*?[") else not os.path.exists(rp)):
            return False, "not installed: " + (own_hint or rp)
    path = expand_path(kit.get("path"))
    if not path:
        return False, "no path"
    if "://" in path or path.startswith("urn:"):
        return True, ""                       # LV2 URI: the engine reports a missing plugin
    if engine == "carla-rack":
        if (path.lower().endswith(".carxp") and os.path.exists(path)) or find_chain(path) is not None:
            return True, ""
        return False, "chain not generated yet: soundjam chains"
    if any(ch in path for ch in "*?["):
        if _glob.glob(path):
            return True, ""
    elif os.path.exists(path):
        return True, ""
    if own_hint:
        return False, "not downloaded: " + own_hint
    low = path.lower().replace("\\", "/")
    for key, hint in DOWNLOAD_HINTS:
        if key in low:
            return False, "not downloaded: " + hint
    return False, "file not found"


def save_kit_order(preset_type: str, ordered_ids: list[str]) -> bool:
    """Persist a new order of one library (drums/keys/guitar) into kits.json."""
    path = ensure_user_kits_file()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as exc:
        log.error("kits.json unreadable: %s", exc)
        return False
    if not isinstance(doc, dict):
        return False
    key = {"drums": "kits", "keys": "keys", "guitar": "guitar"}[preset_type]
    entries = doc.get(key) or []
    rank = {kid: i for i, kid in enumerate(ordered_ids)}

    def ident(raw: dict) -> str:
        return raw.get("id") or slugify(raw.get("name", ""))
    entries.sort(key=lambda raw: rank.get(ident(raw), len(rank)))
    doc[key] = entries
    try:
        _atomic_write_json(path, doc)
        return True
    except OSError as exc:
        log.error("could not write kits.json: %s", exc)
        return False


def load_kits() -> list[dict]:
    path = ensure_user_kits_file()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as exc:
        log.error("kits.json unreadable: %s", exc)
        return []
    if isinstance(doc, dict):
        # "kits" are drum presets, "keys" are keyboard/instrument presets;
        # either list may also carry an explicit "type".
        raw_entries = [(k, "drums") for k in (doc.get("kits") or [])] + \
                      [(k, "keys") for k in (doc.get("keys") or [])] + \
                      [(k, "guitar") for k in (doc.get("guitar") or [])]
    else:
        raw_entries = [(k, "drums") for k in (doc or [])]
    kits: list[dict] = []
    seen: set[str] = set()
    for i, (raw, default_type) in enumerate(raw_entries):
        kit = _normalise_kit(raw, i, default_type)
        if kit is None:
            continue
        # make ids unique so the UI can address kits reliably
        base, n = kit["id"], 2
        while kit["id"] in seen:
            kit["id"] = f"{base}-{n}"
            n += 1
        seen.add(kit["id"])
        kits.append(kit)
    # two presets with the same short name: the second and later ones get a word back from their full names
    shorts: dict[str, int] = {}
    for kit in kits:
        shorts[kit["short"]] = shorts.get(kit["short"], 0) + 1
    seen_short: dict[str, int] = {}
    for kit in kits:
        if shorts[kit["short"]] > 1:
            n = seen_short.get(kit["short"], 0)
            seen_short[kit["short"]] = n + 1
            if n:
                extra = [w for w in re.sub(r"[()\[\]]", " ", str(kit["name"])).split() if w.lower() not in kit["short"].lower().split()]
                kit["short"] = f"{kit['short']} {extra[0]}" if extra else f"{kit['short']} {n + 1}"
    return kits


def update_kit_midi_notes(kit_id: str, note_in: int, note_out: int | None) -> bool:
    """
    Persist a single note remap (or remove it when note_out is None) into the
    user's kits.json. Used by the MIDI monitor's "map pad" feature.
    """
    path = ensure_user_kits_file()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as exc:
        log.error("kits.json unreadable: %s", exc)
        return False
    kits = (doc.get("kits", []) + doc.get("keys", []) + doc.get("guitar", [])) if isinstance(doc, dict) else doc
    for raw in kits:
        if not isinstance(raw, dict):
            continue
        if (raw.get("id") or slugify(raw.get("name", ""))) != kit_id:
            continue
        mm = raw.setdefault("midi_map", {})
        notes = mm.setdefault("notes", {})
        if note_out is None:
            notes.pop(str(note_in), None)
        else:
            notes[str(note_in)] = int(note_out)
        try:
            _atomic_write_json(path, doc)
            return True
        except OSError as exc:
            log.error("could not write kits.json: %s", exc)
            return False
    log.warning("kit %s not found in kits.json", kit_id)
    return False


def carla_state_dir(kit: dict) -> Path:
    """Working directory for a Carla kit; the bridge stores <client>.carxs here."""
    custom = kit.get("cwd")
    if custom:
        d = Path(expand_path(custom))
    else:
        d = CARLA_STATE_DIR / kit["id"]
    d.mkdir(parents=True, exist_ok=True)
    return d


def find_chain(name: str) -> Path | None:
    """
    Resolve an effects/pedal chain by name or path: ~/.config/soundjam/chains/<name>.carxp
    (generated on the device by scripts/make-chains.py), then the bundled presets dir.
    """
    p = Path(expand_path(name))
    if p.suffix.lower() == ".carxp" and p.exists():
        return p
    stem = p.stem if p.suffix.lower() == ".carxp" else p.name
    for folder in (CHAINS_DIR, BUNDLED_CHAINS_DIR):
        cand = folder / f"{stem}.carxp"
        if cand.exists():
            return cand
    return None


def list_fx_chains() -> list[tuple[str, str]]:
    """(key, title) of the selectable master-FX chains: fx-*.carxp in the chains dirs."""
    found: dict[str, str] = {}
    for folder in (BUNDLED_CHAINS_DIR, CHAINS_DIR):
        index = folder / "index.json"
        titles: dict[str, str] = {}
        try:
            if index.exists():
                titles = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            titles = {}
        if folder.exists():
            for f in sorted(folder.glob("fx-*.carxp")):
                key = f.stem
                found[key] = titles.get(key) or key[3:].replace("-", " ").title()
    return sorted(found.items(), key=lambda kv: kv[1])


STARTUP_SOUND_EXTS = (".wav", ".flac", ".ogg", ".mp3", ".oga", ".opus")      # what pw-play decodes
STARTUP_CONVERT_EXTS = (".m4a", ".aac", ".mp4", ".wma", ".aif", ".aiff")      # converted with ffmpeg


def _converted_copy(src: Path) -> str | None:
    """ffmpeg-convert an AAC/M4A clip to FLAC once, cached in the config dir."""
    dst = CONFIG_DIR / "startup.flac"
    try:
        if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            return str(dst)
        if shutil.which("ffmpeg") is None:
            log.warning("startup sound %s needs ffmpeg to convert (apt install ffmpeg)", src.name)
            return None
        dst.parent.mkdir(parents=True, exist_ok=True)
        import subprocess
        res = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ar", "48000", "-ac", "2", str(dst)],
                             capture_output=True, text=True, timeout=120)
        if res.returncode == 0 and dst.exists():
            return str(dst)
        log.warning("ffmpeg conversion failed: %s", res.stderr.strip()[:200])
    except Exception as exc:
        log.warning("startup sound conversion failed: %s", exc)
    return None


def find_startup_sound(settings: dict | None = None) -> str | None:
    """The song played with the splash: user config dir first, then the bundled assets."""
    choice = (settings or {}).get("startup_sound", "auto")
    if choice in ("", None, "off", "none"):
        return None
    if choice != "auto":
        p = expand_path(str(choice))
        if not p or not os.path.exists(p):
            return None
        return _converted_copy(Path(p)) if Path(p).suffix.lower() in STARTUP_CONVERT_EXTS else p
    for folder in (CONFIG_DIR, APP_DIR / "assets"):
        for ext in STARTUP_SOUND_EXTS:
            cand = folder / f"startup{ext}"
            if cand.exists():
                return str(cand)
    for folder in (CONFIG_DIR, APP_DIR / "assets"):
        for ext in STARTUP_CONVERT_EXTS:
            cand = folder / f"startup{ext}"
            if cand.exists():
                return _converted_copy(cand)
    return None
