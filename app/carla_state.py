"""
Pre-made Carla state files (*.carxs) for single-plugin presets.

carla-single loads "<client name>.carxs" from its working directory when it starts
and writes it back on SIGUSR1 (Settings -> Save plugin state). Some plugins stay
silent until a state has been restored - Omni-84 shows a "choose a preset" screen
in a fresh instance - and a headless kiosk cannot click it. A preset can therefore
describe its initial state in kits.json:

    "carla_state": {
        "name": "Omni-84",                    plugin's own name (used as a second file name)
        "juce_params": {"mode": 2},           JUCE AudioProcessorValueTreeState parameters by id
        "juce_root": "PARAMS",                APVTS root tag (default PARAMS)
        "chunk_xml": "<PARAMS>...</PARAMS>",  or the raw plugin state XML
        "chunk_b64": "....",                  or a raw state chunk, base64 (as Carla saves it)
        "params": {"0": 2.0},                 Carla parameter index -> value (VST3: index only)
        "options": "0x3f8"                    Carla plugin options (default keeps chunks + MIDI CC)
        "tone3000": {"name": ..., "blocks": [{"kind": "nam"|"ir", "file": ..., "slim": true, "title": ...}]}
                                              a TONE3000 rig built from the Library's files (tone3000.py), kept as
                                              LV2 state entries (CustomData) the way the plugin saves itself
    }

The files are written when none exist yet, or when the existing one was generated
by SoundJam from a different description. A state saved from the plugin's own
window (no SoundJam marker) always wins. Two names are written: SoundJam's client
name (what the bridge uses when CARLA_CLIENT_NAME is honoured) and the plugin's
name (its fallback); the bridge reads whichever matches and saves to that one.

JUCE state format (AudioProcessor::copyXmlToBinary): int32 magic 0x21324356,
int32 text length, UTF-8 XML, NUL.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import struct
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

log = logging.getLogger("soundjam.carla_state")

JUCE_MAGIC = 0x21324356
# Carla PLUGIN_OPTION_* bits: USE_CHUNKS 0x8, SEND_CONTROL_CHANGES 0x10, SEND_CHANNEL_PRESSURE 0x20,
# SEND_NOTE_AFTERTOUCH 0x40, SEND_PITCHBEND 0x80, SEND_ALL_SOUND_OFF 0x100, SEND_PROGRAM_CHANGES 0x200.
DEFAULT_OPTIONS = 0x3F8
PLUGIN_TYPES = {"lv2": "LV2", "vst2": "VST2", "vst": "VST2", "vst3": "VST3", "clap": "CLAP",
                "ladspa": "LADSPA", "dssi": "DSSI", "sf2": "SF2", "sfz": "SFZ", "internal": "Internal"}
MARKER = "SoundJam-generated"


def _num(v) -> str:
    """JUCE writes parameter values as decimals ("2.0"); accept ints, floats, bools, strings."""
    if isinstance(v, bool):
        v = 1.0 if v else 0.0
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{f:.1f}" if f == int(f) else repr(f)


def juce_apvts_xml(values: dict, root: str = "PARAMS") -> str:
    """<PARAMS><PARAM id="mode" value="2.0"/>...</PARAMS> - what APVTS.copyState().createXml() produces."""
    parts = [f"<{root}>"]
    for pid, val in values.items():
        parts.append(f"<PARAM id={quoteattr(str(pid))} value={quoteattr(_num(val))}/>")
    parts.append(f"</{root}>")
    return "".join(parts)


def juce_binary_from_xml(xml_text: str) -> bytes:
    text = xml_text.encode("utf-8")
    return struct.pack("<II", JUCE_MAGIC, len(text)) + text + b"\0"


def juce_xml_from_binary(data: bytes) -> str | None:
    """Inverse of juce_binary_from_xml (for tests and for inspecting saved states)."""
    if len(data) < 9:
        return None
    magic, length = struct.unpack("<II", data[:8])
    if magic != JUCE_MAGIC or length <= 0:
        return None
    return data[8:8 + min(length, len(data) - 8)].decode("utf-8", "replace")


def chunk_bytes(spec: dict) -> bytes | None:
    if spec.get("chunk_b64"):
        return base64.b64decode("".join(str(spec["chunk_b64"]).split()))
    xml = spec.get("chunk_xml")
    if not xml and spec.get("juce_params"):
        xml = juce_apvts_xml(spec["juce_params"], spec.get("juce_root") or "PARAMS")
    if not xml:
        return None
    return juce_binary_from_xml(str(xml))


def _options(spec: dict) -> int:
    raw = spec.get("options")
    if raw is None:
        return DEFAULT_OPTIONS
    if isinstance(raw, int):
        return raw
    return int(str(raw), 0)


def carxs_text(plugin_type: str, binary: str, name: str, label: str = "", chunk: bytes | None = None,
               params: dict | None = None, options: int = DEFAULT_OPTIONS, marker: str = "",
               custom_data: list[tuple[str, str, str]] | None = None) -> str:
    """A CARLA-PRESET document as Carla's own 'Save plugin state' writes it (Carla 2.x)."""
    ptype = PLUGIN_TYPES.get(str(plugin_type).lower(), str(plugin_type).upper())
    out = ["<?xml version='1.0' encoding='UTF-8'?>", "<!DOCTYPE CARLA-PRESET>"]
    if marker:
        out.append(f"<!-- {escape(marker)} -->")
    out += ["<CARLA-PRESET VERSION='2.0'>", " <Info>", f"  <Type>{escape(ptype)}</Type>", f"  <Name>{escape(name)}</Name>"]
    if "://" in binary or binary.startswith("urn:"):
        out.append(f"  <URI>{escape(binary)}</URI>")
    else:
        out.append(f"  <Binary>{escape(binary)}</Binary>")
    if label:
        out.append(f"  <Label>{escape(label)}</Label>")
    out += [" </Info>", "", " <Data>", "  <Active>Yes</Active>", "  <ControlChannel>1</ControlChannel>",
            f"  <Options>0x{options:x}</Options>"]
    for key, val in (params or {}).items():
        pname, pval = "", val
        if isinstance(val, dict):
            pname, pval = str(val.get("name", "")), val.get("value", 0)
        out += ["", "  <Parameter>", f"   <Index>{int(key)}</Index>"]
        if pname:
            out.append(f"   <Name>{escape(pname)}</Name>")
        out += [f"   <Value>{_num(pval)}</Value>", "  </Parameter>"]
    for ctype, key, value in custom_data or []:
        out += ["", "  <CustomData>", f"   <Type>{escape(ctype)}</Type>", f"   <Key>{escape(key)}</Key>",
                f"   <Value>{escape(value)}</Value>", "  </CustomData>"]
    if chunk:
        b64 = base64.b64encode(chunk).decode("ascii")
        lines = [b64[i:i + 120] for i in range(0, len(b64), 120)]
        out += ["", "  <Chunk>"] + ["   " + ln for ln in lines] + ["  </Chunk>"]
    out += [" </Data>", "</CARLA-PRESET>", ""]
    return "\n".join(out)


def spec_digest(spec: dict) -> str:
    """The spec, plus the size and time of every file a TONE3000 rig plays (a replaced capture regenerates)."""
    extra = []
    if spec.get("tone3000"):
        import tone3000
        extra.append(("format", tone3000.STATE_FORMAT))      # a new state format regenerates every generated rig
    for b in ((spec.get("tone3000") or {}).get("blocks") or []):
        try:
            st = Path(str(b.get("file", ""))).expanduser().stat()
            extra.append((st.st_size, st.st_mtime_ns))
        except OSError:
            extra.append((0, 0))
    return hashlib.sha1(json.dumps([spec, extra], sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def state_file_names(kit: dict, client_name: str) -> list[str]:
    spec = kit.get("carla_state") or {}
    names = [client_name]
    pname = str(spec.get("name") or "").strip()
    if pname and pname not in names:
        names.append(pname)
    return [f"{n}.carxs" for n in names]


def is_generated(path: Path, digest: str | None = None) -> bool:
    """True when the file carries SoundJam's marker (optionally with this exact digest)."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:600]
    except OSError:
        return False
    if MARKER not in head:
        return False
    return digest is None or f"{MARKER} {digest}" in head


def ensure_state_files(kit: dict, state_dir: Path, client_name: str, binary: str, plugin_type: str) -> list[Path]:
    """
    Write the preset's initial *.carxs files into state_dir unless a state is already
    there. Returns the paths written (empty when nothing had to be done).
    """
    spec = kit.get("carla_state")
    if not spec or not isinstance(spec, dict):
        return []
    digest = spec_digest(spec)
    targets = [state_dir / n for n in state_file_names(kit, client_name)]
    existing = [p for p in targets if p.exists()]
    if existing:
        if any(not is_generated(p) for p in existing):
            return []                                   # saved from the plugin window: keep it
        if all(is_generated(p, digest) for p in existing):
            return []                                   # already up to date
    chunk = chunk_bytes(spec)
    params = spec.get("params") or {}
    custom: list[tuple[str, str, str]] = []
    if spec.get("tone3000"):
        import tone3000
        try:
            custom = tone3000.custom_data_for_spec(spec["tone3000"])
        except (OSError, ValueError) as exc:
            log.error("TONE3000 rig for %s could not be built: %s", kit.get("name"), exc)
            return []
    if chunk is None and not params and not custom:
        log.warning("carla_state for %s has neither params nor a chunk", kit.get("name"))
        return []
    text = carxs_text(plugin_type, binary, str(spec.get("name") or kit.get("name") or "plugin"),
                      label=str(spec.get("label") or ""), chunk=chunk, params=params,
                      options=_options(spec), marker=f"{MARKER} {digest}", custom_data=custom)
    written = []
    state_dir.mkdir(parents=True, exist_ok=True)
    for p in targets:
        try:
            p.write_text(text, encoding="utf-8")
            written.append(p)
        except OSError as exc:
            log.error("could not write %s: %s", p, exc)
    if written:
        log.info("wrote initial plugin state for %s: %s", kit.get("name"), ", ".join(p.name for p in written))
    return written


def reset_state_files(kit: dict, state_dir: Path, client_name: str) -> int:
    """Delete every *.carxs in the preset's state dir (generated or saved). Returns the count."""
    n = 0
    if not state_dir.exists():
        return 0
    for p in state_dir.glob("*.carxs"):
        try:
            p.unlink()
            n += 1
        except OSError as exc:
            log.error("could not delete %s: %s", p, exc)
    return n
