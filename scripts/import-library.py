#!/usr/bin/env python3
"""
Import a folder of sample libraries into SoundJam: build SFZ instruments from the
samples (no Kontakt / Logic needed: the WAV files and their names are enough), copy
them next to the other kits and add presets to kits.json.

    soundjam import "/mnt/usb/Audio Plugins"          # copy to ~/drumkits + ~/instruments, write SFZ, add presets
    scripts/import-library.py DIR --list              # only show what would be imported
    scripts/import-library.py DIR --out /tmp/sfz --no-kits   # SFZ files elsewhere, samples stay where they are

What it recognises:
  * Decent Sampler libraries (.dspreset)   -> converted with ds2sfz (same folder)
  * SFZ libraries (.sfz)                    -> used as they are
  * drum kits: pieces named in the file / folder names with dynamics and round robins,
    multi-mic folders are layered:  Kick f RR1.wav, CassetteDrums_Snare_L3_RR2.wav,
    Overhead Mic/Hat (OH)/RR2/Hat mf RR2.wav  (GM notes, so the Titan plays them as is)
  * pitched instruments: files named by note with dynamics / round robins / release samples:
    Steinway_C#4_Dyn2_RR1.wav, A#2-mf.wav, TB_Op1_Antartide_C3_FRK.wav
    (several instruments sharing one folder are split into one preset each)
  * anything else: one sample per key from C2 upwards
Plugin bundles (install.sh, *.vst3, *.clap ...) are reported, not imported: soundjam kits --vendor <folder>.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ds2sfz  # noqa: E402  (scripts/ds2sfz.py)

AUDIO = {".wav", ".flac", ".aif", ".aiff", ".ogg"}
INSTRUMENT_FILES = {".dspreset", ".sfz", ".nki", ".nkm", ".exs", ".sf2"}
PLUGIN_SUFFIXES = {".vst3", ".clap", ".lv2"}
NOTE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
PITCH_RX = re.compile(r"(?<![a-z])([a-g])(#|b|s)?(-?\d)(?!\d)", re.IGNORECASE)
MIDI_RX = re.compile(r"(?:^|[_\-\s])(\d{2,3})(?=[_\-\s.]|$)")
VEL_RX = re.compile(r"(?:^|[_\-\s])(?:(v|vel|dyn|layer|l)(\d{1,2})|(pp|p|mp|mf|f|ff|fff|soft|med|medium|hard|loud))(?=[_\-\s.]|$)",
                    re.IGNORECASE)
RR_RX = re.compile(r"(?:^|[_\-\s(])(?:rr|r)\s?(\d{1,2})(?=[_\-\s.)]|$)", re.IGNORECASE)
HAT_OPEN_LEVEL_RX = re.compile(r"(?:^|[_\-\s])o(\d)(?=[_\-\s.]|$)", re.IGNORECASE)
RELEASE_RX = re.compile(r"(?:^|[_\-\s])(release|rel|rls)(?=[_\-\s.]|$)", re.IGNORECASE)
VEL_ORDER = {"pp": 1, "p": 2, "mp": 3, "mf": 4, "f": 5, "ff": 6, "fff": 7, "soft": 2, "med": 4, "medium": 4, "hard": 6, "loud": 6}
MIC_RX = re.compile(r"\b(mic|mics|oh|overheads?|room|close|direct|di|amb|ambient|ambience|top|bottom|in|out|sub)\b", re.IGNORECASE)
GM_TOMS = [50, 48, 47, 45, 43, 41]          # high -> low
LOOP_HINT_RX = re.compile(r"pad|drone|texture|ambien|atmos|swell|choir|string", re.IGNORECASE)
PIANO_HINT_RX = re.compile(r"piano|grand|rhodes|wurli|clav|keys|harp|marimba|vibra|bell|organ", re.IGNORECASE)

# Drum pieces: (id, regex on the cleaned file/folder context, GM notes). Order matters.
PIECES = [
    ("xstick",    r"(cross|side|x)[ -]?stick|\bstick\b|rim ?click|\bclick\b", [37]),
    ("flam",      r"\bflam", [40]),
    ("press",     r"\b(press|roll|buzz|ruff|drag)", [39]),
    ("rimshot",   r"\brim ?shot|\brim\b", [40]),
    ("snare",     r"\b(snare|snr|sn|sd)\b", [38]),
    ("kick",      r"\b(kick|kik|bd|bass ?drum)\b", [36]),
    ("hat_pedal", r"\b(pedal|foot|chick|stomp)\b", [44]),
    ("hat_open",  r"\b(hats?|hh|hi ?hat)\s?open\b|\bopen\s?(hats?|hh|hi ?hat)\b|\bhatsopen\b", [46]),
    ("hat",       r"\b(hat|hats|hh|hihat|hi ?hat|hatsclosed|hatclosed)\b|hats?closed", [42]),
    ("tom",       r"\b(tom|toms|t)\s?\d\b|\b(hi|high|mid|lo|low|floor|rack)\s?toms?\b|\btoms?\s?(hi|high|mid|lo|low|floor)\b|\btoms?\b", None),
    ("china",     r"\bchina", [52]),
    ("splash",    r"\bsplash", [55]),
    ("ridebell",  r"\b(ride)?-?\s?bell\b", [53]),
    ("ride",      r"\bride", [51]),
    ("crash",     r"\bcrash", None),
    ("clap",      r"\bclap", [39]),
    ("cowbell",   r"\bcow ?bell", [56]),
    ("tamb",      r"\btamb", [54]),
    ("shaker",    r"\bshaker|\bmaraca|\bcabasa", [70]),
    ("conga",     r"\bconga|\bbongo|\bdjembe", [63]),
]
DRUM_KEYWORDS = re.compile("|".join(p[1] for p in PIECES), re.IGNORECASE)


# --------------------------------------------------------------------------- helpers
def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", "").replace("\u2019", "")).strip("-") or "library"


GENERIC_DIR_RX = re.compile(r"^(gm|ex|sfz|exs|exs24|kontakt|logic|samples?|programs?|instruments?|presets?|audio|wavs?|"
                            r"multisamples?)(?:[ _-]+(versions?|format|files?|folder|kit|mapping))?$", re.I)


def clean_text(n: str) -> str:
    n = re.sub(r"^\d{3,6}[_ -]+", "", n)                                   # Pianobook download ids "3832_"
    n = re.sub(r"[_ -]\d{8}-\d{6}$", "", n)                                # timestamps
    n = re.sub(r"[\s_-]+v?\d+(\.\d+)+$", "", n, flags=re.I)                  # trailing versions "v1.3", "1.2"
    n = re.sub(r"(?i)[_ -]*\b(kontakt( ?\d)?|pianobook|decent ?sampler|sfz|samples|library)\b[_ -]*", " ", n)
    n = n.replace("_", " ")
    return re.sub(r"\s+", " ", n).strip(" -")


def clean_name(folder: Path, root: Path | None = None) -> str:
    """
    A readable library name. Folders called "GM Versions", "SFZ Format", "Samples"... take the name of the
    first real folder above them (never above the import root), with a GM / EX tag kept.
    """
    n = folder.name.strip()
    if GENERIC_DIR_RX.match(n):
        m = re.match(r"^(gm|ex)\b", n, re.I)
        tag = m.group(1).upper() if m else ""
        p = folder.parent
        while GENERIC_DIR_RX.match(p.name.strip()) and (root is None or p != root) and p != p.parent:
            p = p.parent
        base = clean_text(p.name)
        if base:
            return f"{base} {tag}".strip()
    return clean_text(n) or folder.name


def tidy_path(p: Path) -> str:
    """Prefer ~ for paths inside the home folder (kits.json stays portable)."""
    try:
        return "~/" + p.resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return p.resolve().as_posix()


def is_junk(p: Path) -> bool:
    return p.name.startswith("._") or p.name == ".DS_Store" or "__MACOSX" in p.parts


def audio_files(d: Path) -> list[Path]:
    return sorted(p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO and not is_junk(p))


def pitch_of(stem: str) -> int | None:
    m = PITCH_RX.search(stem)
    if m:
        n = NOTE[m.group(1).lower()]
        acc = (m.group(2) or "").lower()
        n += 1 if acc in ("#", "s") else (-1 if acc == "b" else 0)
        v = (int(m.group(3)) + 1) * 12 + n
        if 0 <= v <= 127:
            return v
    m = MIDI_RX.search(stem)
    if m and 12 <= int(m.group(1)) <= 120:
        return int(m.group(1))
    return None


def vel_token(text: str) -> tuple[int, str] | None:
    """(rank, token) of the dynamic marker, or None."""
    m = VEL_RX.search(text)
    if not m:
        return None
    if m.group(2):
        return int(m.group(2)), m.group(0).strip("_- ")
    tok = m.group(3).lower()
    return VEL_ORDER.get(tok, 0), tok


def rr_of(stem: str, folders: list[str]) -> int:
    for text in [stem] + folders:
        m = RR_RX.search(text)
        if m:
            return int(m.group(1))
    return 0


def strip_tokens(stem: str) -> str:
    """The name without pitch / dynamic / round-robin / release markers (groups several instruments)."""
    s = PITCH_RX.sub(" ", norm(stem))
    s = VEL_RX.sub(" ", s)
    s = RR_RX.sub(" ", s)
    s = RELEASE_RX.sub(" ", s)
    s = re.sub(r"(?i)\b(frk|smp|sample|wav)\b", " ", s)
    s = re.sub(r"[_\-\s]+", " ", s).strip()
    return s


def fmt_sfz_path(p: str) -> str:
    return p.replace("\\", "/")


# --------------------------------------------------------------------------- discovery
def is_plugin_bundle(d: Path) -> bool:
    """A plugin folder: the bundle itself (x.vst3), a vendor download with install.sh, or a folder holding only plugin files."""
    if d.suffix.lower() in PLUGIN_SUFFIXES:
        return True
    try:
        kids = list(d.iterdir())
    except OSError:
        return False
    if any(k.name == "install.sh" for k in kids):
        return True
    if not any(k.suffix.lower() in PLUGIN_SUFFIXES or k.suffix.lower() == ".so" for k in kids):
        return False
    # a plugin dropped into a folder full of sample libraries does not make that folder a plugin
    musical = any(k.is_file() and k.suffix.lower() in (INSTRUMENT_FILES | AUDIO) for k in kids) or \
        any(k.is_dir() and k.suffix.lower() not in PLUGIN_SUFFIXES and k.name != "__MACOSX" and audio_files(k) for k in kids)
    return not musical


def folder_facts(d: Path) -> dict:
    kids = sorted(d.iterdir())
    files = [k for k in kids if k.is_file() and not is_junk(k)]
    dirs = [k for k in kids if k.is_dir()]
    return {"instr": [f.name for f in files if f.suffix.lower() in INSTRUMENT_FILES],
            "audio": [f.name for f in files if f.suffix.lower() in AUDIO],
            "sample_dirs": [k.name for k in dirs if re.search(r"sample|audio|wav|multisample", k.name, re.I) and audio_files(k)]}


def find_libraries(root: Path) -> tuple[list[Path], list[Path]]:
    """Library folders (deepest folder that holds an instrument file, a Samples/ folder or audio) and plugin bundles."""
    libs: list[Path] = []
    plugins: list[Path] = []

    def walk(d: Path) -> None:
        if d.name == "__MACOSX" or (d.name.startswith(".") and d != root):
            return
        if is_plugin_bundle(d):
            plugins.append(d)
            return
        try:
            kids = sorted(d.iterdir())
        except OSError:
            return
        files = [k for k in kids if k.is_file() and not is_junk(k)]
        dirs = [k for k in kids if k.is_dir()]
        for k in [k for k in dirs if k.suffix.lower() in PLUGIN_SUFFIXES]:      # x.vst3 next to the kits
            plugins.append(k)
            dirs.remove(k)
        has_instr = any(f.suffix.lower() in INSTRUMENT_FILES for f in files)
        has_audio = any(f.suffix.lower() in AUDIO for f in files)
        sample_dirs = [k for k in dirs if re.search(r"sample|audio|wav|multisample", k.name, re.I) and audio_files(k)]
        if (has_instr and audio_files(d)) or has_audio:
            libs.append(d)
            # kits unpacked next to a loose .sfz (a messy download folder): each one with its own instrument
            # file and samples is still its own library
            for k in dirs:
                if k not in sample_dirs and k.name != "__MACOSX" and not k.name.startswith(".") \
                        and any(f.suffix.lower() in INSTRUMENT_FILES for f in k.rglob("*") if f.is_file() and not is_junk(f)) \
                        and audio_files(k):
                    walk(k)
            return
        before = len(libs)
        for k in dirs:
            if k not in sample_dirs:
                walk(k)
        if len(libs) == before and sample_dirs:
            libs.append(d)

    walk(root)
    return libs, plugins


def drop_variant_copies(lib: Path, files: list[Path], keep_tops: set[str] = frozenset()) -> tuple[list[Path], list[str]]:
    """
    Libraries sometimes ship the same sample set twice (a '__Samples NO NR' folder next to
    'Samples'). Files with the same path below their top-level folder are variants: keep the
    copy from the preferred top folder (no leading underscore, shortest name). Folders listed
    in keep_tops (mic positions) are never treated as variants.
    """
    by_tail: dict[tuple, list[Path]] = defaultdict(list)
    for f in files:
        rel = f.relative_to(lib)
        if len(rel.parts) < 2:
            by_tail[(rel.name,)].append(f)
        else:
            by_tail[tuple(rel.parts[1:])].append(f)
    dropped_tops: set[str] = set()
    keep: list[Path] = []
    for tail, group in by_tail.items():
        if len(group) == 1:
            keep.append(group[0])
            continue
        tops = {f.relative_to(lib).parts[0] for f in group}
        if tops <= set(keep_tops):
            keep.extend(group)
            continue
        group.sort(key=lambda f: (f.relative_to(lib).parts[0].startswith("_"), len(f.relative_to(lib).parts[0]), str(f)))
        keep.append(group[0])
        dropped_tops.update(f.relative_to(lib).parts[0] for f in group[1:])
    return sorted(keep), sorted(dropped_tops)


def fingerprint(lib: Path) -> tuple:
    return tuple((p.relative_to(lib).as_posix(), p.stat().st_size) for p in audio_files(lib))


# --------------------------------------------------------------------------- drum kits
def mic_folders(lib: Path, files: list[Path]) -> list[str]:
    """Top-level folders that are mic positions (Kick Mic / Overhead Mic / OH / Room ...)."""
    tops = sorted({f.relative_to(lib).parts[0] for f in files if len(f.relative_to(lib).parts) > 1})
    sample_root_tops = tops
    # libraries usually keep everything under Samples/: look one level deeper
    if len(tops) == 1 and (lib / tops[0]).is_dir():
        sub = lib / tops[0]
        tops2 = sorted({f.relative_to(sub).parts[0] for f in files if f.is_relative_to(sub) and len(f.relative_to(sub).parts) > 1})
        if tops2:
            sample_root_tops = tops2
    mics = [t for t in sample_root_tops if MIC_RX.search(t) and not DRUM_KEYWORDS.search(re.sub(r"\((.*?)\)", "", t))]
    # several top folders whose contents repeat (same piece names) are mic positions too
    if len(mics) < 2 and len(sample_root_tops) >= 2:
        names = []
        for t in sample_root_tops:
            base = lib / tops[0] / t if sample_root_tops is not tops else lib / t
            names.append({p.stem.lower() for p in audio_files(base)})
        common = set.intersection(*names) if names else set()
        if common and len(common) >= 0.5 * min(len(n) for n in names):
            mics = list(sample_root_tops)
    return mics


def norm(text: str) -> str:
    """Underscores / dashes / dots become spaces so word boundaries work ("CassetteDrums_Kick_L1")."""
    return re.sub(r"\s+", " ", re.sub(r"[_\-.()\[\]]+", " ", text)).strip()


def piece_of(context: str) -> tuple[str, str] | None:
    """(piece id, matched text) for a cleaned context string."""
    context = norm(context)
    for pid, rx, _ in PIECES:
        m = re.search(rx, context, re.IGNORECASE)
        if m:
            return pid, m.group(0)
    return None


def tom_index(context: str) -> int:
    m = re.search(r"\b(?:tom|toms|t)\s?(\d)\b", context, re.IGNORECASE)
    if m:
        return int(m.group(1))
    c = context.lower()
    if re.search(r"\b(hi|high|rack ?1)\b", c):
        return 1
    if re.search(r"\b(mid|rack ?2)\b", c):
        return 2
    if re.search(r"\bfloor ?2\b|\blow(est)?\b", c):
        return 4 if "2" in c else 3
    if re.search(r"\b(lo|floor)\b", c):
        return 3
    return 1


def crash_index(context: str) -> int:
    c = context.lower()
    if re.search(r"crash\s?(r|right|2|b)\b", c):
        return 2
    if re.search(r"crash\s?(3|c)\b", c):
        return 3
    return 1


def hat_open_level(context: str) -> int | None:
    m = HAT_OPEN_LEVEL_RX.search(context)
    return int(m.group(1)) if m else None


def build_drum_kit(lib: Path, files: list[Path], name: str, sfz_dir: Path) -> tuple[str, dict]:
    """SFZ text for a drum kit; returns (text, stats)."""
    mics = mic_folders(lib, files)
    hits: list[dict] = []
    for f in files:
        rel = f.relative_to(lib)
        folders = [p for p in rel.parts[:-1]]
        mic = next((m for m in mics if m in folders), "")
        ctx_folders = [re.sub(r"\((.*?)\)", " ", p) for p in folders if p != mic and not re.search(r"^samples?$", p, re.I)]
        stem_ctx = re.sub(r"\((.*?)\)", " ", f.stem)
        stem_ctx = re.sub(r"(?i)\b(rr|r)\s?\d+\b", " ", stem_ctx)
        piece = piece_of(stem_ctx) or piece_of(" ".join(reversed(ctx_folders)))
        if piece is None:
            hits.append({"file": rel, "piece": "perc", "ctx": stem_ctx, "mic": mic, "vel": vel_token(f.stem),
                         "rr": rr_of(f.stem, folders), "open": None})
            continue
        pid, _ = piece
        ctx = norm(stem_ctx + " " + " ".join(ctx_folders))
        if pid in ("hat", "hat_open"):
            lvl = hat_open_level(stem_ctx)
            if lvl is not None:
                pid = "hat_open"
            hits.append({"file": rel, "piece": pid, "ctx": ctx, "mic": mic, "vel": vel_token(f.stem),
                         "rr": rr_of(f.stem, folders), "open": lvl})
        else:
            hits.append({"file": rel, "piece": pid, "ctx": ctx, "mic": mic, "vel": vel_token(f.stem),
                         "rr": rr_of(f.stem, folders), "open": None})

    # piece keys: toms and crashes get an ordinal
    def key_of(h: dict) -> str:
        if h["piece"] == "tom":
            return f"tom{tom_index(h['ctx'])}"
        if h["piece"] == "crash":
            return f"crash{crash_index(h['ctx'])}"
        if h["piece"] == "ride" and re.search(r"edge", h["ctx"], re.I):
            return "ride_edge"
        if h["piece"] == "hat_open" and h["open"] is not None:
            return f"hat_open{h['open']}"
        return h["piece"]

    groups: dict[str, list[dict]] = defaultdict(list)
    for h in hits:
        groups[key_of(h)].append(h)

    # note assignment
    notes: dict[str, list[int]] = {}
    tom_keys = sorted(k for k in groups if k.startswith("tom"))
    if tom_keys:
        n = len(tom_keys)
        chunks = [GM_TOMS[round(i * 6 / n):round((i + 1) * 6 / n)] for i in range(n)]
        for k, ch in zip(tom_keys, chunks):
            notes[k] = ch or [GM_TOMS[min(5, tom_keys.index(k))]]
    crash_keys = sorted(k for k in groups if k.startswith("crash"))
    crash_notes = [49, 57, 52]
    for i, k in enumerate(crash_keys):
        notes[k] = [crash_notes[min(i, 2)]]
    if len(crash_keys) == 1:
        notes[crash_keys[0]] = [49, 57]
    fixed = {"kick": [35, 36], "snare": [38], "xstick": [37], "rimshot": [40], "flam": [40], "press": [39],
             "hat": [42], "hat_pedal": [44], "ride": [51], "ride_edge": [59], "ridebell": [53], "splash": [55],
             "china": [52], "clap": [39], "cowbell": [56], "tamb": [54], "shaker": [70], "conga": [63, 64]}
    for k, ns in fixed.items():
        if k in groups:
            notes[k] = list(ns)
    # aliases so every pad of a GM e-kit hits something
    if "hat" in groups and "hat_pedal" not in groups:
        notes["hat"].append(44)
    if "ride" in groups:
        if "ride_edge" not in groups:
            notes["ride"].append(59)
        if "ridebell" not in groups:
            notes["ride"].append(53)
    if "snare" in groups:
        for alias, owner in ((40, ("rimshot", "flam")), (37, ("xstick",)), (39, ("press", "clap"))):
            if not any(o in groups for o in owner):
                notes["snare"].append(alias)
    open_keys = sorted((k for k in groups if k.startswith("hat_open")), key=lambda k: (k != "hat_open", k))
    for k in open_keys:
        notes[k] = [46]
    perc_next = 60
    for k in groups:
        if k not in notes:
            notes[k] = [perc_next]
            perc_next += 1

    n_mics = max(1, len({h["mic"] for h in hits}))
    mic_gain = -min(12.0, 6.0 * math.log2(n_mics)) if n_mics > 1 else 0.0
    default_path = "" if sfz_dir.resolve() == lib.resolve() else lib.resolve().as_posix().rstrip("/") + "/"
    out = [f"// {name} - drum kit generated by SoundJam import-library.py from {len(files)} samples",
           f"// pieces: " + ", ".join(f"{k}->{'/'.join(map(str, notes[k]))}" for k in sorted(notes)),
           "<control>", f"default_path={default_path}", "", "<global>", "loop_mode=one_shot", "ampeg_release=0.4",
           "amp_veltrack=100", f"volume={mic_gain:.1f}" if mic_gain else "", ""]
    regions = 0
    # hi-hat openness levels share key 46 and are picked by the pedal CC4 (0 = open, 127 = closed)
    open_levels = sorted((k for k in open_keys if k != "hat_open"), key=lambda k: int(k[len("hat_open"):]))
    level_order = open_levels + (["hat_open"] if "hat_open" in groups else [])
    for gkey in sorted(groups, key=lambda k: notes[k][0]):
        hs = groups[gkey]
        gid = 2 if gkey.startswith("hat_open") else (1 if gkey in ("hat", "hat_pedal") else 0)
        head = ["<group>", f"// {gkey}"]
        if gid == 1:
            head.append("group=1")
        elif gid == 2:
            head.append("group=2 off_by=1")
        if gkey in level_order and len(level_order) > 1:
            i = level_order.index(gkey)
            n = len(level_order)
            lo_cc = round(127 * (n - 1 - i) / n)
            hi_cc = round(127 * (n - i) / n) - (1 if i > 0 else 0)
            if i == n - 1:
                lo_cc = 0
            head.append(f"locc4={lo_cc} hicc4={max(lo_cc, hi_cc)}")
        out.append(" ".join(head))
        # velocity layers from the dynamic tokens present in this piece
        ranks = sorted({h["vel"][0] for h in hs if h["vel"]})
        for note in notes[gkey]:
            for h in hs:
                r = ["<region>", f"sample={fmt_sfz_path(h['file'].as_posix())}", f"key={note}"]
                if len(ranks) > 1 and h["vel"]:
                    i = ranks.index(h["vel"][0])
                    n = len(ranks)
                    lovel = 1 if i == 0 else round(i * 127 / n) + 1
                    hivel = 127 if i == n - 1 else round((i + 1) * 127 / n)
                    r.append(f"lovel={lovel} hivel={hivel}")
                if note == 44 and gkey == "hat":
                    r.append("volume=-6")
                rr_set = sorted({x["rr"] for x in hs if x["mic"] == h["mic"] and x["vel"] == h["vel"]})
                if len(rr_set) > 1:
                    r.append(f"seq_length={len(rr_set)} seq_position={rr_set.index(h['rr']) + 1}")
                out.append(" ".join(r))
                regions += 1
        out.append("")
    stats = {"regions": regions, "mics": n_mics, "pieces": {k: notes[k] for k in notes}}
    return "\n".join(out) + "\n", stats


# --------------------------------------------------------------------------- pitched instruments
def build_pitched(lib: Path, files: list[Path], name: str, sfz_dir: Path, loop: bool, piano: bool) -> list[tuple[str, str, dict]]:
    """One or more (instrument name, sfz text, stats) from note-named files."""
    entries = []
    for f in files:
        stem = f.stem
        p = pitch_of(stem)
        if p is None:
            continue
        rel = f.relative_to(lib)
        folders = list(rel.parts[:-1])
        prefix = strip_tokens(stem)
        prefix = re.sub(r"^(?:[A-Z]{1,3}\b\s*)+", "", prefix).strip()          # "TB " style library tags
        entries.append({"file": rel, "pitch": p, "vel": vel_token(stem), "rr": rr_of(stem, folders),
                        "release": bool(RELEASE_RX.search(stem)), "prefix": prefix})
    if not entries:
        return []
    by_prefix: dict[str, list[dict]] = defaultdict(list)
    for e in entries:
        by_prefix[e["prefix"] if not e["release"] else e["prefix"]].append(e)
    main_prefixes = [p for p, es in by_prefix.items() if len({e["pitch"] for e in es if not e["release"]}) >= 3]
    if len(main_prefixes) <= 1:
        groups = {name: entries}
    else:
        common = os.path.commonprefix(main_prefixes).strip()
        groups = {}
        for p in main_prefixes:
            label = p[len(common):].strip() if common and len(common) >= 3 else p
            groups[f"{name}: {label}" if label else name] = by_prefix[p]
        leftovers = [e for p, es in by_prefix.items() if p not in main_prefixes for e in es]
        if leftovers:
            # release samples or odd names: attach to the instrument whose prefix they start with
            for e in leftovers:
                target = next((g for g, p in zip(groups, main_prefixes) if e["prefix"].startswith(p) or p.startswith(e["prefix"])), None)
                if target:
                    groups[target].append(e)
    default_path = "" if sfz_dir.resolve() == lib.resolve() else lib.resolve().as_posix().rstrip("/") + "/"
    results = []
    for inst_name, es in groups.items():
        sustain = [e for e in es if not e["release"]]
        releases = [e for e in es if e["release"]]
        if not sustain:
            continue
        out = [f"// {inst_name} - generated by SoundJam import-library.py from {len(es)} samples",
               "<control>", f"default_path={default_path}", "", "<global>",
               "ampeg_attack=0.001",
               f"ampeg_release={1.2 if loop else (0.6 if piano else 0.4):.3f}",
               "loop_mode=" + ("loop_continuous" if loop else "no_loop"),
               "amp_veltrack=100", ""]
        if loop:
            out.insert(-1, "loop_crossfade=0.25")
        regions = 0
        for trigger, pool in (("attack", sustain), ("release", releases)):
            if not pool:
                continue
            by_pitch: dict[int, dict[int | None, list[dict]]] = defaultdict(lambda: defaultdict(list))
            for e in pool:
                by_pitch[e["pitch"]][e["vel"][0] if e["vel"] else None].append(e)
            pitches = sorted(by_pitch)
            out.append("<group>" + (" trigger=release rt_decay=6 volume=-6" if trigger == "release" else ""))
            for i, pitch in enumerate(pitches):
                prev_p = pitches[i - 1] if i > 0 else None
                next_p = pitches[i + 1] if i + 1 < len(pitches) else None
                lokey = 0 if prev_p is None else (prev_p + pitch) // 2 + 1
                hikey = 127 if next_p is None else (pitch + next_p) // 2
                layers = sorted(by_pitch[pitch], key=lambda v: (v is None, v or 0))
                n = len(layers)
                for li, vl in enumerate(layers):
                    rrs = sorted(by_pitch[pitch][vl], key=lambda e: e["rr"])
                    for ri, e in enumerate(rrs):
                        r = ["<region>", f"sample={fmt_sfz_path(e['file'].as_posix())}", f"pitch_keycenter={pitch}",
                             f"lokey={lokey} hikey={hikey}"]
                        if n > 1:
                            lovel = 1 if li == 0 else round(li * 127 / n) + 1
                            hivel = 127 if li == n - 1 else round((li + 1) * 127 / n)
                            r.append(f"lovel={lovel} hivel={hivel}")
                        if len(rrs) > 1:
                            r.append(f"seq_length={len(rrs)} seq_position={ri + 1}")
                        out.append(" ".join(r))
                        regions += 1
            out.append("")
        results.append((inst_name, "\n".join(out) + "\n", {"regions": regions, "pitches": len({e['pitch'] for e in sustain}),
                                                            "release_samples": len(releases)}))
    return results


def build_chromatic(lib: Path, files: list[Path], name: str, sfz_dir: Path) -> tuple[str, dict]:
    default_path = "" if sfz_dir.resolve() == lib.resolve() else lib.resolve().as_posix().rstrip("/") + "/"
    out = [f"// {name} - one sample per key, generated by SoundJam import-library.py", "<control>",
           f"default_path={default_path}", "", "<global>", "loop_mode=one_shot", "ampeg_release=0.4", "amp_veltrack=80", ""]
    key = 36
    for f in files:
        if key > 127:
            break
        out.append(f"<region> sample={fmt_sfz_path(f.relative_to(lib).as_posix())} key={key}")
        key += 1
    return "\n".join(out) + "\n", {"regions": key - 36}


# --------------------------------------------------------------------------- classification + import
def classify(lib: Path, files: list[Path]) -> str:
    if any(p.suffix.lower() == ".dspreset" for p in lib.rglob("*") if not is_junk(p)):
        return "dspreset"
    if any(p.suffix.lower() == ".sfz" for p in lib.rglob("*") if not is_junk(p)):
        return "sfz"
    if not files:
        return "empty"
    pitched = sum(1 for f in files if pitch_of(f.stem) is not None)
    drummy = sum(1 for f in files if DRUM_KEYWORDS.search(re.sub(r"\((.*?)\)", " ", " ".join(f.relative_to(lib).parts))))
    if pitched >= 0.6 * len(files):
        return "pitched"
    if drummy >= 0.5 * len(files) or re.search(r"drum|kit|perc", lib.name, re.I):
        return "drums"
    return "chromatic"


def looks_like_drums(lib: Path, files: list[Path]) -> bool:
    """A kit by name ("...Drums", "Stick 3-GM"?) or by its sample folders (Kick / Snare / HiHat / Crashes / Toms)."""
    if re.search(r"drum|kit\b|perc|stick|beat", lib.name, re.I):
        return True
    if not files:
        return False
    drummy = sum(1 for f in files if DRUM_KEYWORDS.search(re.sub(r"\((.*?)\)", " ", " ".join(f.relative_to(lib).parts))))
    return drummy >= 0.5 * len(files)


def kit_entry(name: str, sfz: Path, kind: str, size_mb: float, source: Path, hint: str) -> dict:
    entry = {"name": name, "engine": "sfizz", "path": tidy_path(sfz), "extra_args": [],
             "source": str(source), "hint": hint}
    if size_mb > 300:
        entry["sfizz"] = {"preload_size": 16384, "num_voices": 96}
    if kind == "keys":
        entry["midi_map"] = {"force_channel": 1}
    return entry


def merge_kits(kits_file: Path, entries: list[tuple[str, dict]]) -> list[str]:
    """Add / update presets in kits.json (by name); returns the names changed."""
    try:
        doc = json.loads(kits_file.read_text(encoding="utf-8")) if kits_file.exists() else {}
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{kits_file}: not valid JSON ({exc})")
    if not isinstance(doc, dict):
        doc = {"kits": doc}
    changed = []
    for kind, entry in entries:
        key = {"drums": "kits", "keys": "keys", "guitar": "guitar"}[kind]
        lst = doc.setdefault(key, [])
        existing = next((k for k in lst if str(k.get("name", "")).lower() == entry["name"].lower()), None)
        if existing is None:
            # the same preset may sit in the other library: move it
            for other_key in ("kits", "keys", "guitar"):
                if other_key == key:
                    continue
                for k in list(doc.get(other_key, [])):
                    if str(k.get("name", "")).lower() == entry["name"].lower():
                        doc[other_key].remove(k)
            lst.append(entry)
        else:
            existing.update({k: v for k, v in entry.items() if k != "midi_map" or "midi_map" not in existing})
            existing.pop("missing_hint", None)
        changed.append(entry["name"])
    tmp = kits_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, kits_file)
    return changed


def copy_library(lib: Path, dest: Path) -> Path:
    if dest.exists():
        if len(audio_files(dest)) >= len(audio_files(lib)):
            return dest
        shutil.rmtree(dest)
    shutil.copytree(lib, dest, ignore=shutil.ignore_patterns("__MACOSX", "._*", ".DS_Store"))
    return dest


def unpack_dslibraries(root: Path, *, mode: str, out_dir: Path | None, dry_run: bool, log=print) -> list[Path]:
    """
    Decent Sampler ships libraries as .dslibrary: a zip holding the .dspreset and the samples. Unpack each one
    (next to it, or under out_dir when the samples must stay put) and return the folders.
    """
    import zipfile
    out: list[Path] = []
    for dsl in sorted(p for p in root.rglob("*.dslibrary") if p.is_file() and not is_junk(p)):
        if mode == "out":
            dest = (out_dir or Path(".")) / dsl.stem
        else:
            dest = dsl.with_suffix("")
        if dest.exists() and any(dest.rglob("*.dspreset")):
            out.append(dest)
            continue
        if dry_run:
            log(f"  {dsl.name}: Decent Sampler library (unpacked on import)")
            continue
        try:
            dest.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(dsl) as z:
                z.extractall(dest, [m for m in z.namelist() if "__MACOSX" not in m and not os.path.basename(m).startswith("._")])
            log(f"  unpacked {dsl.name} -> {dest.name}/")
            out.append(dest)
        except (zipfile.BadZipFile, OSError) as exc:
            log(f"  cannot unpack {dsl.name}: {exc}")
    return out


def program_sfzs(lib: Path) -> list[Path]:
    """
    The playable SFZ programs of a library: the .sfz files directly in the shallowest folder that has any
    (deeper ones are includes: keymaps/, mappings/). Mic / room / bleed programs are left out when a kit program
    exists, since a kick-mic-only program is not a kit.
    """
    level = [lib]
    found: list[Path] = []
    while level and not found:
        nxt: list[Path] = []
        for d in level:
            direct = sorted(p for p in d.glob("*.sfz") if p.is_file() and not is_junk(p))
            if direct:
                found.extend(direct)
            else:
                nxt.extend(sorted(k for k in d.iterdir() if k.is_dir() and k.name != "__MACOSX" and not k.name.startswith(".")))
        level = nxt
    if len(found) > 1 and any(re.search(r"\bkit\b", p.stem, re.I) for p in found):
        found = [p for p in found if not re.search(r"\b(mics?|close|overhead|oh|room|bleed|amb|ambient|vintage mic)\b", p.stem, re.I)]
    return found


def program_name(stem: str) -> str:
    """'02-full-kit' -> 'Full Kit'."""
    n = re.sub(r"^\d{1,3}[-_ .]+", "", stem)
    n = clean_text(n).replace("-", " ")
    return " ".join(w if w.isupper() else w.capitalize() for w in n.split()) or stem


def import_root(root: Path, *, mode: str, out_dir: Path | None, dest_drums: Path, dest_keys: Path,
                kits_file: Path | None, hint: str, dry_run: bool, log=print,
                force_kind: str | None = None) -> list[tuple[str, dict]]:
    unpacked = unpack_dslibraries(root, mode=mode, out_dir=out_dir, dry_run=dry_run, log=log)
    libs, plugins = find_libraries(root)
    for d in unpacked:                      # unpacked outside the root (mode out): add them by hand
        if d not in libs and not any(d == lb or d in lb.parents or lb in d.parents for lb in libs):
            libs.append(d)
    if not libs and not plugins:
        if audio_files(root):
            libs = [root]
        else:
            log(f"nothing importable under {root}")
            return []
    for p in plugins:
        log(f"  plugin bundle (install with: soundjam kits --vendor \"{p}\"): {p.name}")
    seen_prints: dict[tuple, Path] = {}
    entries: list[tuple[str, dict]] = []
    def gm_first(d: Path) -> int:   # the same kit in a GM and an EX mapping: keep the GM one (the Titan speaks GM)
        words = str(d) + " " + " ".join(q.stem for q in d.glob("*.sfz"))
        return 0 if re.search(r"\bgm\b", words, re.I) else 1
    libs.sort(key=lambda d: (gm_first(d), clean_name(d, root).lower(), len(str(d)), str(d)))   # duplicates: shortest path first
    all_names = {clean_name(d, root) for d in libs}
    for lib in libs:
        files = audio_files(lib)
        name = clean_name(lib, root)
        m = re.match(r"^(.*\S)[ _-]+EX$", name, re.I)
        if m and f"{m.group(1)} GM" in all_names:
            log(f"  skip {name}: EX mapping of a kit that also comes in GM")
            continue
        fp = fingerprint(lib)
        if fp in seen_prints:
            log(f"  skip {lib.name}: same samples as {seen_prints[fp].name}")
            continue
        seen_prints[fp] = lib
        kind_src = classify(lib, files)
        size_mb = sum(f.stat().st_size for f in files) / 1e6
        is_drums = kind_src == "drums" or (kind_src in ("dspreset", "sfz", "chromatic") and looks_like_drums(lib, files))
        kind = force_kind if force_kind in ("drums", "keys") else ("drums" if is_drums else "keys")
        slug = slugify(name)
        log(f"- {name}  [{kind_src}, {len(files)} samples, {size_mb:.0f} MB] -> {kind}")
        if dry_run:
            continue
        # where do the samples live afterwards?
        if mode == "copy":
            target = copy_library(lib, (dest_drums if kind == "drums" else dest_keys) / slug)
            lib_files = audio_files(target)
            lib_for_sfz, sfz_dir = target, target
        elif mode == "in-place":
            lib_files, lib_for_sfz, sfz_dir = files, lib, lib
        else:
            lib_files, lib_for_sfz = files, lib
            sfz_dir = (out_dir or Path(".")) / slug
            sfz_dir.mkdir(parents=True, exist_ok=True)
        made: list[tuple[str, Path, dict]] = []
        if kind_src == "dspreset":
            for preset in sorted(p for p in lib_for_sfz.rglob("*.dspreset") if not is_junk(p)):
                out = sfz_dir / (slugify(preset.stem) + ".sfz") if sfz_dir != lib_for_sfz else preset.with_suffix(".sfz")
                ds2sfz.convert(preset, out)
                pname = name if len(list(lib_for_sfz.rglob("*.dspreset"))) == 1 else f"{name}: {preset.stem}"
                made.append((pname, out, {"from": preset.name}))
        elif kind_src == "sfz":
            sfzs = program_sfzs(lib_for_sfz)
            for sfz in sfzs:
                stem = clean_text(sfz.stem)
                if len(sfzs) == 1:
                    # a single SFZ usually carries the better name ("Aircraft Mallet GM.sfz" inside "GM Versions/")
                    pname = stem if (GENERIC_DIR_RX.match(lib.name.strip()) or len(stem) > len(name)) else name
                else:
                    pname = f"{name}: {program_name(sfz.stem)}"
                made.append((pname, sfz, {"from": "existing sfz"}))
        elif kind_src == "drums":
            lib_files, dropped = drop_variant_copies(lib_for_sfz, lib_files, set(mic_folders(lib_for_sfz, lib_files)))
            if dropped:
                log(f"    ignoring duplicate sample folder(s): {', '.join(dropped)}")
            text, stats = build_drum_kit(lib_for_sfz, lib_files, name, sfz_dir)
            out = sfz_dir / f"{slug}.sfz"
            out.write_text(text, encoding="utf-8")
            made.append((name, out, stats))
        elif kind_src == "pitched":
            lib_files, dropped = drop_variant_copies(lib_for_sfz, lib_files)
            if dropped:
                log(f"    ignoring duplicate sample folder(s): {', '.join(dropped)}")
            loop = bool(LOOP_HINT_RX.search(name))
            piano = bool(PIANO_HINT_RX.search(name))
            for inst_name, text, stats in build_pitched(lib_for_sfz, lib_files, name, sfz_dir, loop, piano):
                out = sfz_dir / f"{slugify(inst_name)}.sfz"
                out.write_text(text, encoding="utf-8")
                made.append((inst_name, out, stats))
        elif kind_src == "chromatic":
            text, stats = build_chromatic(lib_for_sfz, lib_files, name, sfz_dir)
            out = sfz_dir / f"{slug}.sfz"
            out.write_text(text, encoding="utf-8")
            made.append((name, out, stats))
        for pname, out, stats in made:
            log(f"    {out.name}: " + ", ".join(f"{k}={v}" for k, v in stats.items() if k != "pieces"))
            if "pieces" in stats:
                log("    pieces: " + ", ".join(f"{k}->{'/'.join(map(str, v))}" for k, v in sorted(stats["pieces"].items())))
            entries.append((kind, kit_entry(pname, out, kind, size_mb, lib, hint)))
    if kits_file and entries and not dry_run:
        changed = merge_kits(kits_file, entries)
        log(f"kits.json: {len(changed)} preset(s) added/updated in {kits_file}")
    return entries


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", help="a library, or a folder full of libraries (e.g. your 'Audio Plugins' folder)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--in-place", action="store_true", help="write the .sfz files inside the library folders, do not copy")
    mode.add_argument("--out", help="write .sfz files under this folder (samples stay where they are)")
    ap.add_argument("--dest-drums", default="~/drumkits", help="where drum kits are copied to (default ~/drumkits)")
    ap.add_argument("--dest-keys", default="~/instruments", help="where instruments are copied to (default ~/instruments)")
    ap.add_argument("--kits", help="kits.json to add presets to (default: the SoundJam user config, if it exists)")
    ap.add_argument("--no-kits", action="store_true", help="do not touch kits.json")
    ap.add_argument("--list", action="store_true", help="only show what would be imported")
    ap.add_argument("--kind", choices=("drums", "keys"), help="file everything under this library whatever the samples look like")
    args = ap.parse_args()
    root = Path(os.path.expanduser(args.folder)).resolve()
    if not root.exists():
        print(f"{root}: not found", file=sys.stderr)
        return 2
    kits_file = None
    if not args.no_kits:
        if args.kits:
            kits_file = Path(os.path.expanduser(args.kits))
        else:
            cfg = Path(os.environ.get("SOUNDJAM_CONFIG_DIR") or (Path.home() / ".config" / "soundjam"))
            if (cfg / "kits.json").exists():
                kits_file = cfg / "kits.json"
    mode_name = "in-place" if args.in_place else ("out" if args.out else "copy")
    entries = import_root(root, mode=mode_name, out_dir=Path(os.path.expanduser(args.out)).resolve() if args.out else None,
                          dest_drums=Path(os.path.expanduser(args.dest_drums)), dest_keys=Path(os.path.expanduser(args.dest_keys)),
                          kits_file=kits_file, hint=f"soundjam import \"{root}\"", dry_run=args.list, force_kind=args.kind)
    if entries and kits_file is None and not args.list:
        print("\nkits.json entries (no kits.json merged; add these yourself or pass --kits):")
        for kind, e in entries:
            print(f"  [{kind}] " + json.dumps(e, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
