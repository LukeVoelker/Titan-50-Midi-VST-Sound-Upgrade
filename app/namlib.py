"""
NAM captures in the Library's Guitar folder -> guitar presets, by themselves.

Drop .nam files (captured pedals, amp heads, whole rigs) and impulse-response .wav files into the Library's Guitar
folder (any sub-folder) and the library scan turns them into presets in the Guitar list: one per piece of gear (a
pedal captured at ten knob settings becomes one preset playing the middle setting; the panel's Capture button swaps
in any other file of that kind), plus the Tom Misch board. Every preset is built for the computer it runs on:

  small CPU (the first NUC's Celeron: two cores, no AVX2) - one neural capture per preset, nothing else neural:
      captured pedal   -> TONE3000 [pedal]  -> Guitarix clean amp (mono) -> Guitarix cabinet
      captured head    -> TONE3000 [amp]    -> Guitarix cabinet
      captured rig     -> TONE3000 [rig]    (amp and cabinet already in the capture)
      Misch board      -> compressor -> (TS / envelope filter) -> Fender capture or Guitarix amp -> cab -> chorus -> slap delay
  bigger CPU - captures chain inside one TONE3000 rig: pedal capture into the best clean rig capture, a head with
      a cabinet IR from the folder.

The captures play inside the TONE3000 plugin (tone3000.py builds its rig state). A preset that is only the rig runs as
a carla-single preset with a generated state; a preset with other pedals around it is a Carla rack project
(chains/nam/<slug>.carxp) with the TONE3000 state embedded. scan() / groups() / build() are pure; sync() writes.
"""
from __future__ import annotations

import json
import logging
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

import config
import tone3000

log = logging.getLogger("soundjam.namlib")

NAM_SUFFIXES = (".nam",)
IR_SUFFIXES = (".wav", ".aif", ".aiff", ".flac")
CAB_IR_MAX_S = 0.35                    # an impulse this short is a speaker cabinet; longer ones are rooms / reverbs
GENERATED = "nam"                      # kits.json marker on every preset this module writes
MAX_NAM_BLOCKS_BIG_CPU = 2

MIC_WORDS = re.compile(r"\b(sm57|sm-57|e906|e-906|md421|md-421|r121|r-121|m160|c414|u87|mic|cab|cabinet|\d+x1[02]|"
                       r"closed.?back|open.?back|greenback|v30|creamback)\b", re.I)
PEDAL_WORDS = re.compile(r"pedal|drive|fuzz|boost|comp|chorus|flang|phas|delay|echo|reverb|screamer|\bod\b|\bts[- ]?\d|dist|"
                         r"mistress|klon|centaur|king of tone|wah|filter|deco|sweep|tremolo|vibe|octav|gate|plasma|minifooger|"
                         r"moog|mf-?\d|rat\b|muff|sd-?1|ce-?\d|dm-?\d|dd-?\d|cali76|atlas", re.I)
LOFI_WORDS = r"lo-?fi|tape|cassette|reel|recorder|dictaphone|walkman|porta\b|portastudio|4-?track|vhs|boombox|radio|telephone|speaker|voice"
FAMILY_RULES = (
    ("lofi", LOFI_WORDS),
    ("fuzz", r"fuzz|muff|plasma"),
    ("comp", r"\bcomp|compressor|cali76|atlas|limiter"),
    ("chorus", r"chorus|\bce-?\s?[12]|ce1|ce2|vibe"),
    ("flanger", r"flang|mistress"),
    ("phaser", r"phas"),
    ("tape", r"deco|tape|sweep|warble"),
    ("reverb", r"reverb|spring|\bverb\b|slo\b|dreaming"),
    ("delay", r"delay|echo|dm-?2|dd-?\d|stage king|echolette|echosonic"),
    ("filter", r"filter|mf-?101|wah|envelope|moogerfooger"),
    ("boost", r"boost|clean boost"),
    ("drive", r"drive|\bod\b|ts-?8|ts-?9|screamer|klon|centaur|king of tone|sd-?1|bluesbreaker|\brat\b|dist|texas flood|"
              r"mode \d|minifooger|mf delay|overdrive|tube"),
)
GAIN_WORDS = re.compile(r"\b(pushed|thick|clean|crunch|lead|rhythm|high gain|hi gain|low gain|mid gain)\b", re.I)
VARIANT_TOKEN = re.compile(r"^(?:[ivx]+|\d+(?:[a-z]*)|[a-z]\d+|\d+oclk|noon|max|min|mid|hi|high|low|level|setting|input|gain|"
                           r"o'?clock|sm57|e906|hh|e-tone|all12oclock|v\d+|sus_\d+|body_\d+|sweet_\d+|g\d+|b\d+|t\d+|re-record|"
                           r"\(re-record\)|esr_p\d+|\(\d+v\))$", re.I)
CLEAN_AMP_WORDS = re.compile(r"twin|deluxe|princeton|vibrolux|bassman|fender|blackface|red.?face|clean", re.I)


@dataclass
class Capture:
    path: Path
    stem: str
    kind: str                   # pedal | amp | rig | cab | space
    family: str                 # drive fuzz boost comp chorus flanger phaser tape delay reverb filter amp rig cab space other
    make: str = ""
    model: str = ""             # the group: one preset per model
    variant: str = ""           # what sets this file apart inside its group
    loudness: float | None = None
    tone_type: str = ""
    seconds: float = 0.0        # impulse responses
    from_series: bool = False   # the model came from the file name, not from metadata

    @property
    def title(self) -> str:
        return f"{self.model} · {self.variant}" if self.variant and self.variant.lower() != self.model.lower() else (self.model or self.stem)

    @property
    def label(self) -> str:
        """The gear's name for a preset: the metadata model, widened by what the file name adds."""
        model = re.sub(r"\s+by\s+\w+$", "", self.model).strip()
        model = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", model)         # LadyBugSpringReverb -> LadyBug Spring Reverb
        series = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", series_key(self.stem))
        if series.lower() != model.lower():
            if model.lower() in series.lower():
                model = series                                           # "Compact Deluxe" -> "Cali76 Compact Deluxe"
            elif not self.from_series and len(series.split()) <= 3 and not _shares_a_word(series, model) \
                    and any(len(re.sub(r"[^a-z0-9]", "", t)) >= 5 for t in series.lower().split()):
                model = f"{model} ({series})"                            # "Echo square (Donner)", "Jahn Custom Audio (JCA Texas Flood)"
        if self.from_series and self.kind == "rig":
            model = f"Rig: {model}"
        return model


# --------------------------------------------------------------------------- #
# reading the files
# --------------------------------------------------------------------------- #

def _object_at(text: str, start: int) -> dict | None:
    """The JSON object whose opening brace is at text[start] (strings skipped), or None."""
    depth, i = 0, start
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    doc = json.loads(text[start:i + 1])
                except ValueError:
                    return None
                return doc if isinstance(doc, dict) else None
        elif ch == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        i += 1
    return None


def nam_metadata(path: Path) -> dict:
    """The file's own metadata object (gear_type, gear_make, gear_model, tone_type, loudness). In a TONE3000
    "SlimmableContainer" file the sub-models' metadata (date, loudness) come first and the file's own object last,
    so the tail is read: the last "metadata" that holds gear or a name wins; a plain NAM file has it at the head."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            head = fh.read(16384)
            if size > 32768:
                fh.seek(size - 16384)
            tail = fh.read(16384) if size > 16384 else b""
    except OSError:
        return {}
    for chunk in ((tail.decode("utf-8", "replace") if tail else ""), head.decode("utf-8", "replace")):
        found = [m.end() - 1 for m in re.finditer(r'"metadata"\s*:\s*\{', chunk)]
        for start in reversed(found):
            obj = _object_at(chunk, start)
            if obj is not None and (obj.get("gear_type") or obj.get("gear_make") or obj.get("gear_model") or obj.get("name")):
                return obj
        for start in reversed(found):                           # no gear anywhere: at least a loudness
            obj = _object_at(chunk, start)
            if obj is not None:
                return obj
    try:
        doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return doc.get("metadata") or {} if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def wav_seconds(path: Path) -> float:
    """Length of a WAV / AIFF / FLAC file from its header (0.0 when unknown)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64 * 1024)
    except OSError:
        return 0.0
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        i, rate, channels, bits = 12, 0, 1, 16
        while i + 8 <= len(head):
            cid, size = head[i:i + 4], struct.unpack("<I", head[i + 4:i + 8])[0]
            if cid == b"fmt " and i + 24 <= len(head):
                channels, rate = struct.unpack("<HI", head[i + 10:i + 16])
                bits = struct.unpack("<H", head[i + 22:i + 24])[0] if i + 24 <= len(head) else 16
            elif cid == b"data":
                frames = size / max(1, channels * max(1, bits // 8))
                return frames / rate if rate else 0.0
            i += 8 + size + (size & 1)
        return 0.0
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return 0.0
    if head[:4] == b"fLaC" and len(head) >= 26:
        b = head[8 + 10:8 + 10 + 8]
        rate = (b[0] << 12) | (b[1] << 4) | (b[2] >> 4)
        total = ((b[3] & 0x0F) << 32) | (b[4] << 24) | (b[5] << 16) | (b[6] << 8) | b[7]
        return total / rate if rate else 0.0
    return 0.0


def _family(stem: str, kind: str, tone_type: str, model: str) -> str:
    if kind in ("amp", "rig", "cab", "space"):
        return kind
    text = f"{stem} {tone_type} {model}".lower()
    for fam, rx in FAMILY_RULES:
        if re.search(rx, text):
            return fam
    return "other"


def _kind_from_metadata(meta: dict, stem: str) -> str:
    gt = str(meta.get("gear_type") or "").lower().replace("-", "_").replace(" ", "_")
    text_all = f"{stem} {meta.get('tone_type', '')} {meta.get('gear_model', '')}".lower()
    if re.search(r"speaker|boombox|radio|telephone|\bva-?\d", text_all) and gt not in ("pedal", "preamp", "outboard", "studio"):
        return "rig"                                          # a small speaker captured whole plays alone
    if gt in ("pedal", "preamp", "outboard", "studio", "console", "mic_pre", "eq"):
        return "pedal"
    if gt in ("amp", "head"):
        return "amp"
    if gt in ("amp_cab", "full_rig", "fullrig", "rig", "combo"):
        return "rig"
    if gt in ("cab", "cabinet", "ir"):
        return "cab"
    text = f"{stem} {meta.get('tone_type', '')}".lower()
    if MIC_WORDS.search(text):
        return "rig"
    if tone3000.AMP_WORDS.search(stem):
        return "amp"
    if "pedal" in str(meta.get("tone_type", "")).lower() or PEDAL_WORDS.search(text):
        return "pedal"
    return "pedal"


def _shares_a_word(a: str, b: str) -> bool:
    """True when a word of three or more letters of one name is inside the other ("Centaur OD" / "Behringer Centaur
    Overdrive", "APP-SD1-Boost-III" / "Boss SD-1 Super Overdrive")."""
    na, nb = re.sub(r"[^a-z0-9]", "", a.lower()), re.sub(r"[^a-z0-9]", "", b.lower())
    for x, y in ((a, nb), (b, na)):
        for w in re.split(r"[\s_/,()]+", x.lower()):            # "SD-1" stays one word: sd1
            w = re.sub(r"[^a-z0-9]", "", w)
            if len(w) >= 3 and w in y:
                return True
    return False


def series_key(stem: str) -> str:
    """The gear behind a file name that carries no metadata: "Bright Thick 2 HH - SM57" -> "Bright Thick",
    "Mode 3 Fuzz (9v) G5 B4 T6" -> "Mode", "Girth 1 E-Tone - e906" -> "Girth"."""
    s = re.sub(r"\[.*?\]", " ", stem)
    s = re.split(r"\s+-\s+", s)[0]                       # " - SM57" tails
    s = re.sub(r"\(.*?\)", " ", s)
    tokens = [t for t in re.split(r"[\s_]+", s) if t]
    kept: list[str] = []
    for t in tokens:
        if VARIANT_TOKEN.match(t):
            if kept:
                break
            continue
        kept.append(t)
        if len(kept) >= 4:
            break
    if kept and kept[0].lower() == "mode":
        return "Mode"
    return " ".join(kept) or stem


def _variant(stem: str, model: str) -> str:
    v = re.sub(r"\[.*?\]", " ", stem)
    for word in sorted(set(re.split(r"\s+", model)), key=len, reverse=True):
        if len(word) > 1:
            v = re.sub(re.escape(word), " ", v, flags=re.I)
    v = re.sub(r"^[\s\-_·,]+|[\s\-_·,]+$", "", re.sub(r"\s+", " ", v))
    return v


def scan(folder: Path) -> list[Capture]:
    """Every capture and impulse response under the folder, classified."""
    out: list[Capture] = []
    if not folder or not Path(folder).is_dir():
        return out
    for p in sorted(Path(folder).rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        low = p.suffix.lower()
        if low in NAM_SUFFIXES:
            meta = nam_metadata(p)
            kind = _kind_from_metadata(meta, p.stem)
            model = str(meta.get("gear_model") or meta.get("gear_make") or "").strip()
            from_series = False
            if (not model or model.lower() in ("custom", "unknown") or MIC_WORDS.search(model)
                    or re.search(r"audient|focusrite|scarlett|interface|id14|id4|ssl\b|apollo|motu", model, re.I)):
                model = series_key(p.stem)                    # the mic or the interface is not the gear
                from_series = True
            make = str(meta.get("gear_make") or "").strip()
            tone_type = str(meta.get("tone_type") or "").strip()
            try:
                loud = float(meta["loudness"]) if meta.get("loudness") is not None else None
            except (TypeError, ValueError):
                loud = None
            cap = Capture(p, p.stem, kind, _family(p.stem, kind, tone_type, model), make, model, _variant(p.stem, model), loud, tone_type,
                          from_series=from_series)
        elif low in IR_SUFFIXES:
            secs = wav_seconds(p)
            kind = "cab" if 0 < secs <= CAB_IR_MAX_S or (secs == 0 and p.stat().st_size < 60_000) else "space"
            cap = Capture(p, p.stem, kind, kind, "", series_key(p.stem), _variant(p.stem, series_key(p.stem)), None, "", secs)
        else:
            continue
        out.append(cap)
    return out


def groups(caps: list[Capture]) -> dict[str, list[Capture]]:
    """Captures by piece of gear, in the order they first appear. A file without metadata joins the group of a
    file with metadata whose name starts the same way ("Mode 3 Fuzz (9v)" belongs with the "Mode 1/2" captures
    whose maker is known)."""
    by_series: dict[str, str] = {}
    for c in caps:
        if not c.from_series:
            by_series.setdefault(f"{c.kind}:{series_key(c.stem)}", f"{c.kind}:{c.model}")
    out: dict[str, list[Capture]] = {}
    for c in caps:
        key = f"{c.kind}:{c.model}"
        if c.from_series:
            key = by_series.get(f"{c.kind}:{series_key(c.stem)}", key)
        out.setdefault(key, []).append(c)
    return out


def representative(members: list[Capture]) -> Capture:
    """The file to play for a group: a middle setting by name when there is one, else the median loudness."""
    for rx in (r"\b(mid gain|medium|noon|12 ?o'?clock|12oclk|all12oclock)\b", r"\b(iii|3)\b", r"\b(ii|2)\b"):
        hits = [c for c in members if re.search(rx, c.stem, re.I)]
        if hits:
            return hits[0]
    with_loud = sorted((c for c in members if c.loudness is not None), key=lambda c: c.loudness)
    if with_loud:
        return with_loud[len(with_loud) // 2]
    return members[len(members) // 2]


# --------------------------------------------------------------------------- #
# the plugins around a capture (Guitarix / Calf, whatever is installed)
# --------------------------------------------------------------------------- #

TONE3000_URI = tone3000.TONE3000_URI
STAGES = {
    # role: (title, plugin patterns in order of preference). Calf first where its knob names are known (they are
    # set by symbol below); the Guitarix amp carries its own cabinet model, so no cabinet follows it.
    "comp":   ("Compressor", [r"calf.*Compressor$", r"gx_compressor", r"x42.*darc", r"lsp.*compressor_stereo"]),
    "ts":     ("Tube Screamer", [r"gxts9", r"tubescreamer", r"gx_overdrive", r"gx_scream"]),
    "octave": ("Octaver", [r"gx_oc_2", r"octav", r"pitch"]),
    "filter": ("Envelope Filter", [r"calf.*EnvelopeFilter", r"gx_switchless_wah", r"gx_?autowah", r"autowah", r"envelope", r"gx_wah"]),
    "gate":   ("Noise Gate", [r"calf.*Gate$", r"gx_noisegate", r"lsp.*gate_mono"]),
    "amp":    ("Amp", [r"gx_amp#", r"gx_amp_stereo#", r"gx_jcm800pre", r"calf.*Saturator"]),
    "cab":    ("Cabinet", [r"gx_cabinet#", r"gx_cabinet_stereo", r"gx_redeye#"]),
    "chorus": ("Chorus", [r"calf.*MultiChorus", r"gx_chorus_stereo", r"gx_flanger", r"calf.*Flanger"]),
    "delay":  ("Delay", [r"calf.*VintageDelay", r"gx_digital_delay", r"gx_delay_stereo", r"gx_tubedelay"]),
    "verb":   ("Reverb", [r"calf.*Reverb$", r"urn:dragonfly:room", r"gx_zita_rev1", r"gx_reverb_stereo"]),
    "trem":   ("Tremolo", [r"gx_tremolo", r"calf.*Pulsator"]),
    "flange": ("Flanger", [r"calf.*Flanger$", r"gx_flanger"]),
    "phase":  ("Phaser", [r"calf.*Phaser$", r"gx_phaser"]),
}
TITLES = {("amp", "clean"): "Clean Amp", ("amp", "edge"): "Edge Amp", ("amp", "crunch"): "Crunch Amp", ("amp", "lead"): "Lead Amp",
          ("amp", "fuzz"): "Fuzz Amp", ("delay", "slap"): "Slap Delay", ("delay", "analog"): "Analog Delay", ("ts", "push"): "TS push",
          ("ts", "crunch"): "TS crunch", ("ts", "lead"): "TS lead", ("chorus", "warble"): "Warble", ("chorus", "wow"): "Wow",
          ("verb", "hall"): "Hall", ("verb", "spring"): "Spring", ("verb", "touch"): "Room"}
# How players set these (knob names are the plugins' LV2 symbols; values in the plugins' own units):
#   Tube Screamer into an amp at the edge of breakup: low drive, level up - the classic way to push an amp into crunch;
#   standalone crunch: drive two o'clock, level near unity. Edge-of-breakup amp: gain a third up, mids forward.
#   Clean funk: a compressor before the envelope filter (fast-ish attack, 3-4:1), a light drive before the filter
#   "pushes the filter harder"; the filter a resonant low-pass opening with the pick. Slap: ~110 ms single repeat,
#   one fifth wet. Depth: a short plate / room well under the dry signal, 15-25 ms pre-delay.
VOICES = {
    ("comp", "clean"):  {"calf": {"threshold": 0.1, "ratio": 3.0, "attack": 15.0, "release": 180.0, "makeup": 1.6, "mix": 1.0}},
    ("comp", "funk"):   {"calf": {"threshold": 0.09, "ratio": 4.0, "attack": 10.0, "release": 150.0, "makeup": 1.8, "mix": 1.0}},
    ("ts", "push"):     {"gxts9": {"fslider2_": 0.3, "fslider0_": -2.0, "fslider1_": 450.0}},
    ("ts", "crunch"):   {"gxts9": {"fslider2_": 0.6, "fslider0_": 0.0, "fslider1_": 500.0}},
    ("ts", "lead"):     {"gxts9": {"fslider2_": 0.5, "fslider0_": 1.0, "fslider1_": 520.0}},
    ("octave", "pog"):  {"gx_oc_2": {"DIRECT": 0.85, "OCTAVE1": 0.55, "OCTAVE2": 0.0}},
    ("filter", "funk"): {"calf": {"mode": 1.0, "res": 5.0, "lower": 180.0, "upper": 2600.0, "attack": 8.0, "release": 180.0, "mix": 1.0, "gain": 3.0, "response": 0.0}},
    ("filter", "solo"): {"calf": {"mode": 1.0, "res": 4.0, "lower": 200.0, "upper": 3000.0, "attack": 6.0, "release": 220.0, "mix": 1.0, "gain": 3.5, "response": 0.0}},
    ("amp", "clean"):   {"gx_amp": {"PreGain": 0.0, "Distortion": 15.0, "Drive": 0.2, "model": 0.0, "t_model": 2.0, "c_model": 6.0, "Presence": 5.5,
                                    "Bass": 0.5, "Middle": 0.5, "Treble": 0.55, "MasterGain": 0.0, "HIGHGAIN": 0.0}},
    ("amp", "edge"):    {"gx_amp": {"PreGain": 4.0, "Distortion": 35.0, "Drive": 0.4, "model": 6.0, "t_model": 23.0, "c_model": 6.0, "Presence": 6.0,
                                    "Bass": 0.5, "Middle": 0.55, "Treble": 0.5, "MasterGain": 0.0, "HIGHGAIN": 0.0}},
    ("amp", "crunch"):  {"gx_amp": {"PreGain": 8.0, "Distortion": 55.0, "Drive": 0.55, "model": 6.0, "t_model": 4.0, "c_model": 8.0, "Presence": 6.0,
                                    "Bass": 0.5, "Middle": 0.6, "Treble": 0.55, "MasterGain": 0.0, "HIGHGAIN": 0.0}},
    ("amp", "lead"):    {"gx_amp": {"PreGain": 10.0, "Distortion": 80.0, "Drive": 0.75, "model": 14.0, "t_model": 4.0, "c_model": 0.0, "Presence": 6.5,
                                    "Bass": 0.5, "Middle": 0.6, "Treble": 0.5, "MasterGain": 0.0, "HIGHGAIN": 1.0}},
    ("cab", "twin"):    {"gx_cabinet": {"c_model": 6.0, "CLevel": 1.0}},
    ("cab", "marshall"): {"gx_cabinet": {"c_model": 8.0, "CLevel": 1.0}},
    ("cab", "4x12"):    {"gx_cabinet": {"c_model": 0.0, "CLevel": 1.0}},
    ("chorus", "subtle"): {"calf": {"mod_depth": 2.5, "mod_rate": 0.5, "amount": 0.35, "dry": 1.0, "voices": 2.0, "stereo": 90.0}},
    ("chorus", "warble"): {"calf": {"mod_depth": 4.0, "mod_rate": 0.9, "amount": 0.5, "dry": 1.0, "voices": 3.0}},
    ("delay", "slap"):  {"calf": {"timing": 1.0, "ms": 110.0, "feedback": 0.12, "amount": 0.22, "dry": 1.0, "medium": 1.0, "mix_mode": 0.0, "width": 0.0}},
    ("delay", "long"):  {"calf": {"timing": 1.0, "ms": 380.0, "feedback": 0.32, "amount": 0.28, "dry": 1.0, "medium": 1.0, "mix_mode": 0.0, "width": 0.0}},
    ("delay", "lofi"):  {"calf": {"timing": 1.0, "ms": 300.0, "feedback": 0.25, "amount": 0.2, "dry": 1.0, "medium": 2.0, "mix_mode": 0.0, "width": 0.0}},
    ("verb", "room"):   {"calf": {"decay_time": 1.6, "room_size": 1.0, "amount": 0.18, "dry": 1.0, "predelay": 15.0, "hf_damp": 5000.0, "bass_cut": 300.0, "treble_cut": 6000.0}},
    ("verb", "hall"):   {"calf": {"decay_time": 2.4, "room_size": 2.0, "amount": 0.22, "dry": 1.0, "predelay": 25.0, "hf_damp": 4500.0, "bass_cut": 300.0, "treble_cut": 6000.0}},
    ("trem", "sine"):   {"gx_tremolo": {"depth": 0.6, "freq": 5.0, "mode": 1.0, "dry_wet": 60.0}},
    # a louder clean Fender: what a fuzz wants behind it
    ("amp", "fuzz"):    {"gx_amp": {"PreGain": 3.0, "Distortion": 20.0, "Drive": 0.3, "model": 0.0, "t_model": 23.0, "c_model": 6.0, "Presence": 5.5,
                                    "Bass": 0.5, "Middle": 0.5, "Treble": 0.5, "MasterGain": 1.0, "HIGHGAIN": 0.0}},
    # a captured chorus pedal is only its preamp colour (a capture holds no movement): the movement comes from here
    ("chorus", "ce"):   {"calf": {"mod_depth": 3.5, "mod_rate": 0.8, "amount": 0.5, "dry": 1.0, "voices": 2.0, "stereo": 120.0}},
    ("chorus", "wow"):  {"calf": {"mod_depth": 2.0, "mod_rate": 0.6, "amount": 0.3, "dry": 1.0, "voices": 2.0}},
    ("flange", "classic"): {"calf": {"min_delay": 0.5, "mod_depth": 5.0, "mod_rate": 0.3, "feedback": 0.55, "amount": 0.7, "dry": 1.0, "stereo": 90.0}},
    ("phase", "classic"): {"calf": {"base_freq": 800.0, "mod_depth": 5000.0, "mod_rate": 0.4, "feedback": 0.4, "stages": 6.0, "amount": 0.7, "dry": 1.0}},
    ("delay", "analog"): {"calf": {"timing": 1.0, "ms": 420.0, "feedback": 0.35, "amount": 0.3, "dry": 1.0, "medium": 2.0, "mix_mode": 0.0, "width": 0.0}},
    ("verb", "spring"): {"calf": {"decay_time": 1.3, "room_size": 0.0, "amount": 0.35, "dry": 1.0, "predelay": 0.0, "hf_damp": 3500.0, "bass_cut": 250.0,
                                  "treble_cut": 5000.0, "diffusion": 0.7}},
    ("verb", "touch"):  {"calf": {"decay_time": 1.3, "room_size": 1.0, "amount": 0.12, "dry": 1.0, "predelay": 12.0, "hf_damp": 5000.0, "bass_cut": 300.0,
                                  "treble_cut": 6000.0}},
}
# what each kind of captured pedal gets around it: (the amp behind it, stages after the amp, how hard the capture is
# hit: the block's input gain, 0.5 = as captured). Captures hold no movement and no echo, so a captured chorus,
# flanger, phaser or delay pedal is its preamp colour plus the real effect after it.
FAMILY_TREATMENT = {
    "drive":   ("edge",   [], 0.62),
    "boost":   ("crunch", [], 0.58),
    "fuzz":    ("fuzz",   [], 0.66),
    "comp":    ("clean",  ["delay:slap", "verb:touch"], 0.5),
    "chorus":  ("clean",  ["chorus:ce", "verb:touch"], 0.52),
    "flanger": ("clean",  ["flange:classic"], 0.52),
    "phaser":  ("clean",  ["phase:classic"], 0.52),
    "tape":    ("clean",  ["chorus:subtle", "verb:touch"], 0.55),
    "delay":   ("clean",  ["delay:analog"], 0.55),
    "reverb":  ("clean",  ["verb:spring"], 0.52),
    "filter":  ("clean",  [], 0.55),                # the envelope filter goes between the capture and the amp
    "lofi":    ("clean",  ["chorus:wow"], 0.55),    # the amp first, the machine after it, a little wow
    "other":   ("clean",  [], 0.5),
}
AMP_FOR_FAMILY = {k: v[0] for k, v in FAMILY_TREATMENT.items()}
INPUT_FOR_FAMILY = {k: v[2] for k, v in FAMILY_TREATMENT.items()}
INPUT_FOR_FAMILY.update({"amp": 0.55, "rig": 0.52})

# short names for the list: the gear's own name in one or two words (his library first, then a general rule)
SHORT_NAMES = [
    (r"king of tone", "King of Tone"), (r"\bsd-?1\b", "SD-1"), (r"\bce[- ]?2w?\b|ce-2", "CE-2w"), (r"\bce[- ]?1\b|\bce1\b", "CE-1"),
    (r"cali76", "Cali76"), (r"centaur|klon", "Centaur"), (r"\bdeco\b", "Deco"), (r"shoe gazer", "Shoe Gazer"), (r"dm-?2w", "DM-2w"),
    (r"donner|echo square", "Donner"), (r"stage king", "Stage King"), (r"echolette", "Echolette"), (r"echosonic", "Echosonic"),
    (r"mistress", "Mistress"), (r"tube screamer clone|ts-?9\b", "TS clone"), (r"ts-?808|tubescreamer 808|808", "TS808"),
    (r"texas flood|jahn custom", "Texas Flood"), (r"lady ?bug", "LadyBug"), (r"mf delay|minifooger", "MF Delay"), (r"mf-?101", "MF-101"),
    (r"orange burst|orange explosion|awkward mods", "Orange Burst"), (r"panasonic|rr-qr", "Panasonic"), (r"5150", "5150"), (r"plasma", "Plasma"),
    (r"atlas", "Atlas"), (r"sr-?300", "SR-300"), (r"\bporta\b", "Porta"), (r"tascam 414|\b414\b", "Tascam 414"), (r"\bva-?2\b", "VA-2"),
    (r"twin reverb|\btwin\b|red.?face", "Twin"), (r"bright thick", "Bright Thick"), (r"bright pushed", "Bright Pushed"),
    (r"girth thick", "Girth Thick"), (r"\bbright\b", "Bright"), (r"\bgirth\b", "Girth"),
]
BRAND_WORDS = re.compile(r"^(boss|ibanez|electro-?harmonix|ehx|analogman|behringer|gamechanger|audio|strymon|moog|jahn|custom|devi|ever|fx|"
                         r"awkward|mods|modded|caline|souce|source|tascam|panasonic|standard|peavey|yamaha|fender|ray|butts|digitech|mxr|"
                         r"dunlop|keeley|wampler|jhs|walrus|earthquaker|zvex|fulltone|xotic|marshall|vox|mesa|laney|clone|style|pedal|"
                         r"digital|voice|recorder|mini|studio|preamp|super|deluxe|compact|late|60s|70s|1970s|1990|reel-to-reel|mkii|mk2|"
                         r"block|letter|the|a|of|and|on|in)$", re.I)


def short_name(cap: "Capture") -> str:
    """One or two words that name the gear: "SD-1", "Texas Flood", "Bright Thick"."""
    text = f"{cap.model} {cap.stem} {cap.make}".lower()
    for rx, name in SHORT_NAMES:
        if re.search(rx, text):
            return name
    words = [w for w in re.split(r"[\s/,()]+", re.sub(r"\(.*?\)|\[.*?\]", " ", cap.label)) if w and not BRAND_WORDS.match(w)]
    if not words:
        words = cap.label.split()
    return " ".join(words[:2]) or cap.stem[:14]


def split_stage(spec: str) -> tuple[str, str]:
    role, _, variant = spec.partition(":")
    return role, variant


def pick_uri(patterns: list[str], uris: list[str]) -> str | None:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for u in uris:
            if rx.search(u):
                return u
    return None


def stage_params(role: str, uri: str, variant: str = "") -> dict:
    """The knob settings of a stage for the plugin that was found (matched by a piece of its URI)."""
    for key, params in VOICES.get((role, variant), {}).items():
        if key in uri:
            return dict(params)
    return {}


def stage_title(role: str, variant: str) -> str:
    return TITLES.get((role, variant), STAGES[role][0])


def default_uris() -> list[str]:
    """When lv2ls is not available (tests, the PC): the plugins setup.sh installs."""
    return ["http://guitarix.sourceforge.net/plugins/gx_amp#GUITARIX", "http://guitarix.sourceforge.net/plugins/gx_cabinet#CABINET",
            "http://guitarix.sourceforge.net/plugins/gxts9#ts9sim", "http://guitarix.sourceforge.net/plugins/gx_chorus_stereo#_chorus_stereo",
            "http://guitarix.sourceforge.net/plugins/gx_tremolo#_tremolo", "http://guitarix.sourceforge.net/plugins/gx_oc_2_#_oc_2_",
            "http://calf.sourceforge.net/plugins/Compressor", "http://calf.sourceforge.net/plugins/VintageDelay",
            "http://calf.sourceforge.net/plugins/MultiChorus", "http://calf.sourceforge.net/plugins/Reverb",
            "http://calf.sourceforge.net/plugins/EnvelopeFilter", TONE3000_URI]


def installed_uris() -> list[str]:
    try:
        import fxchain
        uris = fxchain.installed_uris()
    except Exception:  # noqa: BLE001
        uris = []
    return uris or default_uris()


# --------------------------------------------------------------------------- #
# recipes -> presets
# --------------------------------------------------------------------------- #

def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "nam"


@dataclass
class Recipe:
    name: str
    slug: str
    family: str
    group: str
    blocks: list[dict] = field(default_factory=list)     # TONE3000 blocks: {"kind", "file", "slim", "title", "mix"}
    before: list[str] = field(default_factory=list)      # stage roles in front of the TONE3000 plugin
    after: list[str] = field(default_factory=list)       # stage roles after it
    slot: str = "pedal"                                  # which kind of capture the Capture button offers to swap
    note: str = ""

    @property
    def is_rack(self) -> bool:
        return bool(self.before or self.after)


def _clean_rig(caps: list[Capture]) -> Capture | None:
    rigs = [c for c in caps if c.kind == "rig"]
    if not rigs:
        return None
    clean = [c for c in rigs if CLEAN_AMP_WORDS.search(c.stem) or re.search(r"clean|bright", c.stem, re.I)]
    pool = clean or rigs
    return sorted(pool, key=lambda c: (c.loudness if c.loudness is not None else 0.0), reverse=True)[0]


def _cab_ir(caps: list[Capture]) -> Capture | None:
    cabs = [c for c in caps if c.kind == "cab"]
    return cabs[0] if cabs else None


FENDER_WORDS = re.compile(r"twin|deluxe reverb|princeton|vibrolux|bassman|fender|blackface|red.?face|super reverb", re.I)


def _fender(caps: list[Capture]) -> Capture | None:
    """The amp for the Misch board: a Fender capture (head or whole rig), else the cleanest rig there is."""
    for rx in (FENDER_WORDS, re.compile(r"\bclean\b", re.I)):
        hits = [c for c in caps if c.kind in ("amp", "rig") and rx.search(f"{c.stem} {c.model} {c.make}")]
        if hits:
            return sorted(hits, key=lambda c: (c.kind != "amp", c.stem))[0]
    return None


def recipes(caps: list[Capture], small: bool = True) -> list[Recipe]:
    """One preset per piece of gear, plus the Misch board. Pure: nothing is read or written."""
    out: list[Recipe] = []
    slim = True
    rig_for_pedals = None if small else _clean_rig(caps)
    cab_ir = None if small else _cab_ir(caps)
    seen_slugs: set[str] = set()

    seen_names: set[str] = set()

    def add(r: Recipe) -> None:
        base, n = r.slug, 2
        while r.slug in seen_slugs:
            r.slug = f"{base}-{n}"
            n += 1
        seen_slugs.add(r.slug)
        base_name, n = r.name, 2
        while r.name in seen_names:
            r.name = f"{base_name} {n}"
            n += 1
        seen_names.add(r.name)
        out.append(r)

    def block(c: Capture, mix: float = 1.0, push: float = 0.0) -> dict:
        gain = INPUT_FOR_FAMILY.get(c.family, INPUT_FOR_FAMILY.get(c.kind, 0.5))
        if c.kind == "rig" and re.search(r"pushed|thick|crunch|lead|hot|dirty", c.stem, re.I):
            gain += 0.04
        return {"kind": "ir" if c.kind in ("cab", "space") else "nam", "file": str(c.path), "slim": slim, "title": c.title, "mix": mix,
                "gear": c.kind, "input": round(min(0.8, gain + push), 3)}

    for key, members in groups(caps).items():
        rep = representative(members)
        kind = rep.kind
        label = rep.label or rep.stem
        name = short_name(rep)
        if kind == "rig":
            add(Recipe(name, slugify(f"nam-{name}"), rep.family, key, [block(rep)], slot="rig",
                       note=f"{label}: amp and cabinet in one capture"))
        elif kind == "amp":
            cab = "cab:marshall" if re.search(r"5150|marshall|jcm|plexi|mesa|rectifier|engl|high.?gain", f"{rep.stem} {rep.model}", re.I) else "cab:twin"
            if cab_ir is not None:
                add(Recipe(name, slugify(f"nam-{name}-cab"), "amp", key, [block(rep), block(cab_ir)], slot="amp", note=f"{label} head into the folder's cabinet IR"))
            else:
                add(Recipe(name, slugify(f"nam-{name}-cab"), "amp", key, [block(rep)], after=[cab], slot="amp", note=f"{label} head into a Guitarix cabinet"))
        elif kind == "pedal" and rep.family == "lofi":
            # tape machines, voice recorders, cassette decks: the amp goes in first, the capture colours the result
            voice, extras, _gain = FAMILY_TREATMENT["lofi"]
            if rig_for_pedals is not None:
                add(Recipe(name, slugify(f"nam-lofi-{name}"), "lofi", key, [block(rig_for_pedals), block(rep)], after=list(extras),
                           slot="pedal", note=f"{rig_for_pedals.model} into the captured {label}"))
            else:
                add(Recipe(name, slugify(f"nam-lofi-{name}"), "lofi", key, [block(rep)], before=[f"amp:{voice}"], after=list(extras),
                           slot="pedal", note=f"a clean amp into the captured {label}, a little wow after"))
        elif kind == "pedal":
            voice, extras, _gain = FAMILY_TREATMENT.get(rep.family, FAMILY_TREATMENT["other"])
            after_t3k = (["filter:funk"] if rep.family == "filter" else [])
            if rig_for_pedals is not None:
                add(Recipe(name, slugify(f"nam-{name}"), rep.family, key, [block(rep), block(rig_for_pedals)], after=after_t3k + list(extras),
                           slot="pedal", note=f"{label} into the {rig_for_pedals.model} capture"))
            else:
                amp_words = {"edge": "an amp at the edge of breakup - the pedal pushes it", "crunch": "a crunch amp, the boost on top",
                             "fuzz": "a loud clean Fender, the fuzz's favourite", "clean": "a clean amp"}[voice]
                tail = {"chorus": ", the chorus movement after it", "flanger": ", the flange after it", "phaser": ", the phase after it",
                        "delay": ", an analog-style echo after it", "reverb": ", a spring after it", "comp": ", slap and a little room",
                        "tape": ", a touch of double-tracking", "filter": " after the envelope filter"}.get(rep.family, "")
                add(Recipe(name, slugify(f"nam-{name}"), rep.family, key, [block(rep)], after=after_t3k + [f"amp:{voice}"] + list(extras),
                           slot="pedal", note=f"{label} into {amp_words}{tail}"))
        # cabinet and room impulses are not presets of their own

    # ---- the Tom Misch boards: compressor -> (drive / octave / filter) -> Fender -> cab -> modulation -> delay -> reverb
    fender = _fender(caps)
    drive = next((c for c in caps if c.kind == "pedal" and re.search(r"centaur|klon|king of tone|tube screamer|ts-?8|odr", f"{c.stem} {c.model}", re.I)), None)

    def fender_blocks(push: float = 0.0) -> list[dict]:
        out_blocks = [block(fender, push=push)] if fender is not None else []
        if fender is not None and fender.kind == "amp" and cab_ir is not None:
            out_blocks.append(block(cab_ir))
        return out_blocks

    cab_after = ["cab:twin"] if (fender is not None and fender.kind == "amp" and cab_ir is None) else []
    amp_stage = [] if fender is not None else ["amp:clean"]
    fender_note = "" if fender else " (no Fender capture in the library: Guitarix amp)"
    add(Recipe("Misch Clean", "misch-clean", "misch", "misch", fender_blocks(), before=["comp:clean"] + amp_stage,
               after=cab_after + ["chorus:subtle", "delay:slap", "verb:room"], slot="amp",
               note="Strat → light compressor → Fender clean → subtle chorus → slap → a little room" + fender_note))
    if not small and drive is not None and fender is not None:
        add(Recipe("Misch Drive", "misch-drive", "misch", "misch", [block(drive)] + fender_blocks(0.04), before=["comp:clean"],
                   after=cab_after + ["chorus:subtle", "delay:slap", "verb:room"], slot="pedal", note=f"{drive.model} capture into the Fender"))
    else:
        add(Recipe("Misch Drive", "misch-drive", "misch", "misch", fender_blocks(0.06), before=["comp:clean", "ts:push"] + amp_stage,
                   after=cab_after + ["chorus:subtle", "delay:slap", "verb:room"], slot="amp",
                   note="Tube Screamer low drive, level up: it pushes the Fender into a warm crunch" + fender_note))
    add(Recipe("Misch Funk", "misch-funk", "misch", "misch", fender_blocks(0.08), before=["comp:funk", "ts:push", "filter:funk"] + amp_stage,
               after=cab_after + ["delay:slap", "verb:room"], slot="amp",
               note="compressor, a touch of drive to push the envelope filter, the filter opening with the pick" + fender_note))
    add(Recipe("Misch Solo", "misch-solo", "misch", "misch", fender_blocks(0.12), before=["comp:funk", "octave:pog", "ts:lead", "filter:solo"] + amp_stage,
               after=cab_after + ["delay:long", "verb:hall"], slot="amp",
               note="octave and drive pushing the filter, the Fender driven, a longer delay and a hall" + fender_note))
    lofi = next((c for c in caps if c.kind == "pedal" and c.family == "lofi" and re.search(r"tape|cassette|reel|porta|414", f"{c.stem} {c.model}", re.I)), None) \
        or next((c for c in caps if c.kind == "pedal" and c.family == "lofi"), None)
    if lofi is not None:
        if small or fender is None:
            add(Recipe("Misch Lo-Fi", "misch-lofi", "misch", "misch", [block(lofi)], before=["comp:clean", "amp:clean"],
                       after=["chorus:warble", "delay:lofi", "verb:room"], slot="pedal",
                       note=f"the amp into a captured {lofi.model}, warble and old-tape delay after: Lo-Fi Junky territory"))
        else:
            add(Recipe("Misch Lo-Fi", "misch-lofi", "misch", "misch", fender_blocks() + [block(lofi)], before=["comp:clean"],
                       after=["chorus:warble", "delay:lofi", "verb:room"], slot="pedal", note=f"the Fender into a captured {lofi.model}"))
    order = {"misch": 0, "rig": 1, "amp": 2, "lofi": 4}
    out.sort(key=lambda r: (order.get(r.family if r.family in ("misch", "lofi") else r.slot if r.slot in ("rig", "amp") else "pedal", 3), r.name.lower()))
    return out


# --------------------------------------------------------------------------- #
# writing: rack projects and kits.json entries
# --------------------------------------------------------------------------- #

HEADER = """<?xml version='1.0' encoding='UTF-8'?>
<!DOCTYPE CARLA-PROJECT>
<CARLA-PROJECT VERSION='2.5'>
 <EngineSettings>
  <ForceStereo>true</ForceStereo>
  <PreferPluginBridges>false</PreferPluginBridges>
  <PreferUiBridges>false</PreferUiBridges>
  <UIsAlwaysOnTop>false</UIsAlwaysOnTop>
  <MaxParameters>200</MaxParameters>
  <UIBridgesTimeout>4000</UIBridgesTimeout>
 </EngineSettings>
"""
FOOTER = "</CARLA-PROJECT>\n"


def plugin_xml(uri: str, name: str, params: dict | None = None, custom_data: list[tuple[str, str, str]] | None = None) -> str:
    out = [f"\n <!-- {escape(name)} -->", " <Plugin>", "  <Info>", "   <Type>LV2</Type>", f"   <Name>{escape(name)}</Name>",
           f"   <URI>{escape(uri)}</URI>", "  </Info>", "  <Data>", "   <Active>Yes</Active>", "   <ControlChannel>1</ControlChannel>"]
    for i, (sym, val) in enumerate((params or {}).items()):
        out += ["   <Parameter>", f"    <Index>{i}</Index>", f"    <Name>{escape(sym)}</Name>", f"    <Symbol>{escape(sym)}</Symbol>",
                f"    <Value>{val}</Value>", "   </Parameter>"]
    for ctype, key, value in custom_data or []:
        out += ["   <CustomData>", f"    <Type>{escape(ctype)}</Type>", f"    <Key>{escape(key)}</Key>", f"    <Value>{escape(value)}</Value>", "   </CustomData>"]
    out += ["  </Data>", " </Plugin>"]
    return "\n".join(out) + "\n"


def rack_xml(recipe: Recipe, uris: list[str], custom_data: list[tuple[str, str, str]]) -> tuple[str, list[str]]:
    """The Carla rack project for a recipe. Returns (xml, names of the stages that were skipped: plugin missing)."""
    parts = [HEADER]
    missing: list[str] = []

    def stage(spec: str) -> None:
        role, variant = split_stage(spec)
        title, patterns = STAGES[role]
        uri = pick_uri(patterns, uris)
        if uri is None:
            missing.append(title)
            return
        parts.append(plugin_xml(uri, stage_title(role, variant), stage_params(role, uri, variant)))
        if role == "amp" and "gx_amp" not in uri:               # the Guitarix amp has its cabinet built in; others need one
            stage("cab:" + ("marshall" if variant in ("crunch", "lead") else "twin"))

    for role in recipe.before:
        stage(role)
    if recipe.blocks:
        parts.append(plugin_xml(TONE3000_URI, "TONE3000: " + " → ".join(b["title"] for b in recipe.blocks), None, custom_data))
    for role in recipe.after:
        stage(role)
    parts.append(FOOTER)
    return "".join(parts), missing


def chains_dir() -> Path:
    return config.CHAINS_DIR / "nam"


def preset_for(recipe: Recipe, rack_path: Path | None) -> dict:
    """The kits.json entry for a recipe (the state of a single-plugin preset is written before its first start by
    carla_state.ensure_state_files from the "carla_state" spec)."""
    nam = {"slot": recipe.slot, "family": recipe.family, "group": recipe.group, "blocks": recipe.blocks, "before": recipe.before,
           "after": recipe.after, "note": recipe.note}
    if rack_path is not None:
        return {"name": recipe.name, "id": recipe.slug, "engine": "carla-rack", "path": str(rack_path), "audio_in": "guitar",
                "type": "guitar", "generated": GENERATED, "nam": nam, "extra_args": []}
    return {"name": recipe.name, "id": recipe.slug, "engine": "carla", "plugin_format": "lv2", "path": TONE3000_URI,
            "requires": "~/.lv2/TONE3000.lv2", "audio_in": "guitar", "type": "guitar", "generated": GENERATED, "nam": nam,
            "extra_args": [], "carla_state": {"name": "TONE3000", "tone3000": {"name": recipe.name, "blocks": recipe.blocks}}}


def build(caps: list[Capture], *, small: bool | None = None, uris: list[str] | None = None, out_dir: Path | None = None,
          template: "tone3000.StateTemplate | None" = None, write: bool = True) -> tuple[list[dict], list[str]]:
    """Presets for these captures: rack files written under out_dir (chains/nam). Returns (presets, notes)."""
    small = config.small_cpu() if small is None else small
    uris = uris or installed_uris()
    out_dir = out_dir or chains_dir()
    template = template or tone3000.learn_template()
    presets: list[dict] = []
    notes: list[str] = []
    keep: set[str] = set()
    for r in recipes(caps, small):
        if not r.is_rack:
            presets.append(preset_for(r, None))
            continue
        try:
            custom = tone3000.custom_data_for_spec({"name": r.name, "blocks": r.blocks}, template) if r.blocks else []
        except (OSError, ValueError) as exc:
            notes.append(f"{r.name}: {exc}")
            continue
        xml, missing = rack_xml(r, uris, custom)
        if missing:
            notes.append(f"{r.name}: without {', '.join(missing)} (plugin not installed)")
        path = out_dir / f"{r.slug}.carxp"
        if write:
            out_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(xml, encoding="utf-8")
        keep.add(path.name)
        presets.append(preset_for(r, path))
    if write and out_dir.is_dir():
        for stale in out_dir.glob("*.carxp"):
            if stale.name not in keep:
                try:
                    stale.unlink()
                except OSError:
                    pass
    return presets, notes


def remove_generated(kits_file: Path) -> int:
    """Take every generated preset out of kits.json (the Guitar folder is gone). Returns how many."""
    try:
        doc = json.loads(Path(kits_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(doc, dict):
        return 0
    before = doc.get("guitar") or []
    after = [k for k in before if not (isinstance(k, dict) and k.get("generated") == GENERATED)]
    if len(after) != len(before):
        doc["guitar"] = after
        config._atomic_write_json(Path(kits_file), doc)
    return len(before) - len(after)


def sync(kits_file: Path, guitar_dir: Path, *, small: bool | None = None, uris: list[str] | None = None,
         out_dir: Path | None = None, log_fn=log.info) -> dict:
    """Scan the Guitar folder and (re)write the generated presets in kits.json. Returns a summary for the library log."""
    caps = scan(Path(guitar_dir))
    if not caps:
        n = remove_generated(Path(kits_file))
        for stale in (out_dir or chains_dir()).glob("*.carxp") if (out_dir or chains_dir()).is_dir() else []:
            try:
                stale.unlink()
            except OSError:
                pass
        return {"result": "empty", "summary": "Guitar: no captures" + (f" ({n} presets removed)" if n else ""), "captures": 0, "nam": 0,
                "irs": 0, "presets": []}
    presets, notes = build(caps, small=small, uris=uris, out_dir=out_dir)
    try:
        doc = json.loads(Path(kits_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"kits": []}
    if not isinstance(doc, dict):
        doc = {"kits": list(doc or [])}
    own = [k for k in (doc.get("guitar") or []) if not (isinstance(k, dict) and k.get("generated") == GENERATED)]
    doc["guitar"] = own + presets
    config._atomic_write_json(Path(kits_file), doc)
    for n in notes:
        log_fn("  " + n)
    names = [p["name"] for p in presets]
    nam = sum(1 for c in caps if c.kind in ("pedal", "amp", "rig"))
    irs = sum(1 for c in caps if c.kind in ("cab", "space"))
    return {"result": "ok", "summary": f"Guitar: {nam} captures, {irs} IRs → {len(presets)} presets", "captures": nam, "nam": nam,
            "irs": irs, "presets": names, "notes": notes}


def swap_capture(kits_file: Path, kit_id: str, capture: Capture, *, uris: list[str] | None = None, out_dir: Path | None = None) -> dict | None:
    """Put another capture into the preset's swappable slot (the Capture button). Rewrites the rack file or the state
    spec; the state files of a single-plugin preset are regenerated on its next start. Returns the new entry."""
    try:
        doc = json.loads(Path(kits_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    entries = doc.get("guitar") or []
    for k in entries:
        if not isinstance(k, dict) or k.get("id") != kit_id or k.get("generated") != GENERATED:
            continue
        nam = k.get("nam") or {}
        blocks = [dict(b) for b in nam.get("blocks") or []]
        slot_kind = "ir" if capture.kind in ("cab", "space") else "nam"
        idx = next((i for i, b in enumerate(blocks) if b.get("kind") == slot_kind), None)
        old = blocks[idx] if idx is not None else {}
        new_block = {"kind": slot_kind, "file": str(capture.path), "slim": True, "title": capture.title, "mix": 1.0, "gear": capture.kind,
                     "input": old.get("input", INPUT_FOR_FAMILY.get(capture.family, INPUT_FOR_FAMILY.get(capture.kind, 0.5)))}
        if idx is None:
            blocks.insert(0, new_block)
        else:
            blocks[idx] = new_block
        nam["blocks"] = blocks
        k["nam"] = nam
        if k.get("engine") == "carla":
            k["carla_state"] = {"name": "TONE3000", "tone3000": {"name": k["name"], "blocks": blocks}}
        else:
            r = Recipe(k["name"], k["id"], nam.get("family", ""), nam.get("group", ""), blocks, list(nam.get("before") or []),
                       list(nam.get("after") or []), nam.get("slot", "pedal"), nam.get("note", ""))
            custom = tone3000.custom_data_for_spec({"name": r.name, "blocks": blocks}, tone3000.learn_template())
            xml, _missing = rack_xml(r, uris or installed_uris(), custom)
            path = Path(k["path"]) if k.get("path") else (out_dir or chains_dir()) / f"{r.slug}.carxp"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(xml, encoding="utf-8")
        config._atomic_write_json(Path(kits_file), doc)
        return k
    return None


def choices_for(kit: dict, caps: list[Capture]) -> list[Capture]:
    """What the Capture button offers for a preset: files of the slot's kind, the preset's own gear first."""
    nam = kit.get("nam") or {}
    slot = nam.get("slot", "pedal")
    want = {"pedal": ("pedal",), "amp": ("amp", "rig"), "rig": ("rig", "amp")}.get(slot, ("pedal",))
    pool = [c for c in caps if c.kind in want]
    group = nam.get("group", "")
    pool.sort(key=lambda c: (0 if f"{c.kind}:{c.model}" == group else 1, c.model.lower(), c.stem.lower()))
    return pool


def current_title(kit: dict) -> str:
    nam = kit.get("nam") or {}
    for b in nam.get("blocks") or []:
        if b.get("kind") == "nam":
            return str(b.get("title") or Path(str(b.get("file", ""))).stem)
    return ""


__all__ = ["Capture", "Recipe", "scan", "groups", "representative", "recipes", "build", "sync", "swap_capture", "choices_for",
           "current_title", "series_key", "nam_metadata", "wav_seconds", "rack_xml", "plugin_xml", "remove_generated", "GENERATED"]
