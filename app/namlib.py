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
    "comp":   ("Compressor", [r"calf.*Compressor$", r"gx_compressor", r"x42.*darc", r"lsp.*compressor_stereo"],
               {"calf": {"threshold": 0.25, "ratio": 2.5, "attack": 20.0, "release": 250.0, "makeup": 1.6}}),
    "ts":     ("Tube Screamer", [r"gxts9", r"tubescreamer", r"gx_overdrive", r"gx_scream"], {"gxts9": {"drive": 0.35, "level": 0.55, "tone": 0.5}}),
    "octave": ("Octaver", [r"gx_oc_2", r"octav", r"pitch"], {}),
    "filter": ("Envelope Filter", [r"gx_switchless_wah", r"gx_?autowah", r"calf.*EnvelopeFilter", r"autowah", r"envelope", r"gx_wah"], {}),
    "gate":   ("Noise Gate", [r"calf.*Gate$", r"gx_noisegate", r"lsp.*gate_mono"], {}),
    "amp":    ("Clean Amp", [r"gx_amp#", r"gx_amp_stereo#", r"gx_jcm800pre", r"calf.*Saturator"], {"gx_amp": {"pregain": -6.0, "drive": 0.25, "clevel": 0.0}}),
    "cab":    ("Cabinet", [r"gx_cabinet#", r"gx_cabinet_stereo", r"gx_redeye#"], {}),
    "chorus": ("Chorus", [r"gx_chorus_stereo", r"calf.*MultiChorus", r"gx_flanger", r"calf.*Flanger"], {"gx_chorus": {"level": 0.35, "depth": 0.015, "freq": 0.6}}),
    "delay":  ("Slap Delay", [r"calf.*VintageDelay", r"gx_digital_delay", r"gx_delay_stereo", r"gx_tubedelay"],
               {"calf": {"amount": 0.16, "feedback": 0.18, "bpm": 120.0, "divide": 8.0, "time_l": 3.0, "time_r": 3.0}}),
}


def pick_uri(patterns: list[str], uris: list[str]) -> str | None:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for u in uris:
            if rx.search(u):
                return u
    return None


def stage_params(role: str, uri: str) -> dict:
    for key, params in STAGES[role][2].items():
        if key in uri:
            return dict(params)
    return {}


def default_uris() -> list[str]:
    """When lv2ls is not available (tests, the PC): the plugins setup.sh installs."""
    return ["http://guitarix.sourceforge.net/plugins/gx_amp#GUITARIX", "http://guitarix.sourceforge.net/plugins/gx_cabinet#CABINET",
            "http://guitarix.sourceforge.net/plugins/gxts9#ts9sim", "http://guitarix.sourceforge.net/plugins/gx_chorus_stereo#_chorus_stereo",
            "http://calf.sourceforge.net/plugins/Compressor", "http://calf.sourceforge.net/plugins/VintageDelay", TONE3000_URI]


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

    def add(r: Recipe) -> None:
        base, n = r.slug, 2
        while r.slug in seen_slugs:
            r.slug = f"{base}-{n}"
            n += 1
        seen_slugs.add(r.slug)
        out.append(r)

    def block(c: Capture, mix: float = 1.0) -> dict:
        return {"kind": "ir" if c.kind in ("cab", "space") else "nam", "file": str(c.path), "slim": slim, "title": c.title, "mix": mix,
                "gear": c.kind}

    for key, members in groups(caps).items():
        rep = representative(members)
        kind = rep.kind
        label = rep.label or rep.stem
        if kind == "rig":
            add(Recipe(f"{label}", slugify(f"nam-{label}"), rep.family, key, [block(rep)], slot="rig",
                       note="amp and cabinet in one capture"))
        elif kind == "amp":
            if cab_ir is not None:
                add(Recipe(f"{label} + cab", slugify(f"nam-{label}-cab"), "amp", key, [block(rep), block(cab_ir)], slot="amp"))
            else:
                add(Recipe(f"{label} + cab", slugify(f"nam-{label}-cab"), "amp", key, [block(rep)], after=["cab"], slot="amp"))
        elif kind == "pedal" and rep.family == "lofi":
            # tape machines, voice recorders, cassette decks: the amp goes in first, the capture colours the result
            if rig_for_pedals is not None:
                add(Recipe(f"{rig_for_pedals.model} → {label} (lo-fi)", slugify(f"nam-lofi-{label}"), "lofi", key,
                           [block(rig_for_pedals), block(rep)], slot="pedal"))
            else:
                add(Recipe(f"Clean Amp → {label} (lo-fi)", slugify(f"nam-lofi-{label}"), "lofi", key, [block(rep)],
                           before=["amp", "cab"], slot="pedal"))
        elif kind == "pedal":
            if rig_for_pedals is not None:
                add(Recipe(f"{label} → {rig_for_pedals.model}", slugify(f"nam-{label}"), rep.family, key,
                           [block(rep), block(rig_for_pedals)], slot="pedal"))
            else:
                add(Recipe(f"{label} → Clean Amp", slugify(f"nam-{label}"), rep.family, key, [block(rep)],
                           after=["amp", "cab"], slot="pedal"))
        # cabinet and room impulses are not presets of their own

    # ---- the Tom Misch board: compressor -> (drive / filter) -> Fender -> cab -> subtle chorus -> slap delay ----
    fender = _fender(caps)
    drive = next((c for c in caps if c.kind == "pedal" and re.search(r"centaur|klon|king of tone|tube screamer|ts-?8|odr", f"{c.stem} {c.model}", re.I)), None)
    amp_blocks = [block(fender)] if fender is not None else []
    after_amp = ["cab"] if (fender is None or fender.kind == "amp") else []
    if fender is not None and fender.kind == "amp" and cab_ir is not None:
        amp_blocks.append(block(cab_ir))
        after_amp = []
    amp_stage = [] if fender is not None else ["amp"]
    note = "Strat → light compressor → Fender clean → subtle chorus → slap delay" + ("" if fender else " (no Fender capture in the library: Guitarix amp)")
    add(Recipe("Misch Clean", "misch-clean", "misch", "misch", list(amp_blocks), before=["comp"] + amp_stage,
               after=after_amp + ["chorus", "delay"], slot="amp", note=note))
    if not small and drive is not None and amp_blocks:
        add(Recipe("Misch Drive", "misch-drive", "misch", "misch", [block(drive)] + amp_blocks, before=["comp"] + amp_stage,
                   after=after_amp + ["chorus", "delay"], slot="pedal", note=f"{drive.model} capture into the Fender"))
    else:
        add(Recipe("Misch Drive", "misch-drive", "misch", "misch", list(amp_blocks), before=["comp", "ts"] + amp_stage,
                   after=after_amp + ["chorus", "delay"], slot="amp", note="gentle Tube Screamer in front"))
    add(Recipe("Misch Funk", "misch-funk", "misch", "misch", list(amp_blocks), before=["comp", "filter"] + amp_stage,
               after=after_amp + ["delay"], slot="amp", note="envelope filter reacting to the picking"))
    # the solo board: compressor -> octave -> drive -> envelope filter -> Fender -> cab -> delay (reverb: the FX page)
    add(Recipe("Misch Solo", "misch-solo", "misch", "misch", list(amp_blocks), before=["comp", "octave", "ts", "filter"] + amp_stage,
               after=after_amp + ["delay"], slot="amp", note="octave and drive pushing the filter, as on the solo board"))
    # warm, warbly rhythm textures: the Fender into a captured tape machine, then chorus and delay
    lofi = next((c for c in caps if c.kind == "pedal" and c.family == "lofi" and re.search(r"tape|cassette|reel|porta|414", f"{c.stem} {c.model}", re.I)), None) \
        or next((c for c in caps if c.kind == "pedal" and c.family == "lofi"), None)
    if lofi is not None:
        if small or fender is None:
            add(Recipe("Misch Lo-Fi", "misch-lofi", "misch", "misch", [block(lofi)], before=["comp", "amp", "cab"],
                       after=["chorus", "delay"], slot="pedal", note=f"the amp into a captured {lofi.model}: Lo-Fi Junky territory"))
        else:
            add(Recipe("Misch Lo-Fi", "misch-lofi", "misch", "misch", list(amp_blocks) + [block(lofi)], before=["comp"],
                       after=["chorus", "delay"], slot="pedal", note=f"the Fender into a captured {lofi.model}"))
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

    def stage(role: str) -> None:
        title, patterns, _ = STAGES[role]
        uri = pick_uri(patterns, uris)
        if uri is None:
            missing.append(title)
            return
        parts.append(plugin_xml(uri, title, stage_params(role, uri)))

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
        new_block = {"kind": slot_kind, "file": str(capture.path), "slim": True, "title": capture.title, "mix": 1.0, "gear": capture.kind}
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
