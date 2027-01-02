"""
TONE3000 rig files, decoded from the factory .t3kpreset files (v0.0.14):

    "T3KH" + uint32 LE header length
    JUCE ValueTree  T3KPresetHeader { id, name }
    JUCE ValueTree  T3KPreset { schemaVersion, name, id;
                      ChainSnapshot { stereoEnabled, branched, branchSide;
                        HeadChainBlocks / ChainBlocks / RightChainBlocks: ChainBlock { id, type nam|ir|insert, enabled,
                          normalize, slimSize, inputGain, outputGain, mix, toneId, toneJson, activeModelId;
                          Eq { Band x6 }; ModelCache { CachedModel { modelId, data = the .nam JSON or the IR WAV } } } }
                      Params { Param { id, value } x28 } }

So a TONE3000 rig is a chain of blocks: pedal captures, an amp head, a cabinet impulse response, with an
EQ per block and an optional stereo split. This module reads (and writes) that binary ValueTree format,
pulls the chain out of a preset or out of the plugin state Carla saved (SoundJam_Sampler.carxs), and
names each block for the guitar panel. Nothing here needs the plugin.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import struct
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("soundjam.tone3000")

MAGIC = b"T3KH"                                     # a .t3kpreset: header tree + body tree
STATE_MAGIC = b"T3KB"                               # the plugin's own state blob (kStateMagic in the v0.0.14 binary)
STATE_ROOT = "TONE3000State"
# What the v0.0.14 binary writes in getStateInformation (read off its disassembly: every Identifier it builds):
#   "T3KB" + ValueTree TONE3000State { schemaVersion 1, inputMode "left"|"right"|"dual"|"stereo", editorScale 1.0,
#   editorStretch 1, editorExtraHeight 36, activePresetId, activePresetName } with children PARAMETERS (the
#   AudioProcessorValueTreeState: PARAM { id, value }), MidiMappings, ChainSnapshot (the rig). setStateInformation
#   refuses a schemaVersion above 1, replaces the parameters from PARAMETERS, restores the chain from ChainSnapshot.
STATE_SCHEMA = 1
TONE3000_URI = "https://www.tone3000.com/plugin"
STATE_TYPE_CHUNK = "http://lv2plug.in/ns/ext/atom#Chunk"
STATE_TYPE_STRING = "http://lv2plug.in/ns/ext/atom#String"
# This JUCE build keeps the plugin state under <plugin URI>:StateString as a base64 string (the binary carries
# "StateString" and builds "<uri>:<name>" keys the way its TTL's plug: prefix shows; no urn:juce:* keys exist in it).
STATE_KEY_DEFAULT = TONE3000_URI + ":StateString"
STATE_FORMAT = 3                                    # bumps regenerate every generated state (carla_state digest)
# a block's six-band EQ and the rig's 28 global parameters, as the factory rigs carry them
EQ_BANDS = (("lowshelf", 100.0, 0.7099999785423279), ("bell", 250.0, 1.0), ("bell", 650.0, 1.0), ("bell", 1600.0, 1.0),
            ("bell", 3500.0, 1.0), ("highshelf", 8000.0, 0.7099999785423279))
PARAM_DEFAULTS = (("inputLevel", 0.5), ("outputLevel", 0.5), ("outputBalance", 0.5), ("toneBass", 5.0), ("toneMid", 5.0),
                  ("toneTreble", 5.0), ("gateThreshold", -100.0), ("gateEnabled", 0.0), ("toneEqEnabled", 1.0),
                  ("spreadEnabled", 0.0), ("spreadOffset", 0.0), ("spreadWobble", 0.25), ("spreadWobbleEnabled", 1.0),
                  ("spreadCrossover", 0.5), ("spreadCrossoverEnabled", 1.0), ("spreadDiffuseEnabled", 1.0), ("alignEnabled", 1.0),
                  ("alignOffset", 0.5), ("alignWobble", 0.25), ("alignWobbleEnabled", 0.0), ("alignCrossover", 0.5),
                  ("alignCrossoverEnabled", 0.0), ("alignDiffuseEnabled", 0.0), ("chainPanLeft", 0.0), ("chainPanRight", 1.0),
                  ("chainPanLinked", 1.0), ("chainInvertLeft", 0.0), ("chainInvertRight", 0.0))


# --------------------------------------------------------------------------- #
# JUCE ValueTree binary format
# --------------------------------------------------------------------------- #

@dataclass
class Tree:
    name: str
    props: dict = field(default_factory=dict)
    children: list["Tree"] = field(default_factory=list)

    def child(self, name: str) -> "Tree | None":
        return next((c for c in self.children if c.name == name), None)

    def all(self, name: str) -> list["Tree"]:
        return [c for c in self.children if c.name == name]

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()


def read_compressed_int(b: bytes, i: int) -> tuple[int, int]:
    n = b[i]
    neg = bool(n & 0x80)
    n &= 0x7F
    v = int.from_bytes(b[i + 1:i + 1 + n], "little") if n else 0
    return (-v if neg else v), i + 1 + n


def write_compressed_int(v: int) -> bytes:
    neg = v < 0
    u = -v if neg else v
    body = b""
    while u > 0:
        body += bytes([u & 0xFF])
        u >>= 8
    return bytes([len(body) | (0x80 if neg else 0)]) + body


def read_string(b: bytes, i: int) -> tuple[str, int]:
    j = b.index(b"\x00", i)
    return b[i:j].decode("utf-8", "replace"), j + 1


def read_var(b: bytes, i: int):
    size, i = read_compressed_int(b, i)
    t = b[i]
    payload = b[i + 1:i + size]
    i += size
    if t == 1:
        return struct.unpack("<i", payload)[0], i
    if t == 2:
        return True, i
    if t == 3:
        return False, i
    if t == 4:
        return struct.unpack("<d", payload)[0], i
    if t == 5:
        return payload.decode("utf-8", "replace").rstrip("\x00"), i
    if t == 6:
        return struct.unpack("<q", payload)[0], i
    if t == 8:
        return bytes(payload), i
    if t == 9:
        return None, i
    return ("?", t, bytes(payload)), i          # arrays (7) are not used by TONE3000


def write_var(v) -> bytes:
    if v is None:
        payload = b"\x09"
    elif isinstance(v, bool):
        payload = b"\x02" if v else b"\x03"
    elif isinstance(v, int):
        payload = (b"\x01" + struct.pack("<i", v)) if -2**31 <= v < 2**31 else (b"\x06" + struct.pack("<q", v))
    elif isinstance(v, float):
        payload = b"\x04" + struct.pack("<d", v)
    elif isinstance(v, str):
        payload = b"\x05" + v.encode("utf-8") + b"\x00"
    elif isinstance(v, (bytes, bytearray)):
        payload = b"\x08" + bytes(v)
    else:
        raise TypeError(f"cannot store {type(v).__name__} in a ValueTree")
    return write_compressed_int(len(payload)) + payload


def read_tree(b: bytes, i: int = 0) -> tuple[Tree, int]:
    name, i = read_string(b, i)
    nprops, i = read_compressed_int(b, i)
    props = {}
    for _ in range(nprops):
        k, i = read_string(b, i)
        v, i = read_var(b, i)
        props[k] = v
    nkids, i = read_compressed_int(b, i)
    kids = []
    for _ in range(nkids):
        kid, i = read_tree(b, i)
        kids.append(kid)
    return Tree(name, props, kids), i


def write_tree(t: Tree) -> bytes:
    out = [t.name.encode("utf-8") + b"\x00", write_compressed_int(len(t.props))]
    for k, v in t.props.items():
        out.append(k.encode("utf-8") + b"\x00")
        out.append(write_var(v))
    out.append(write_compressed_int(len(t.children)))
    for c in t.children:
        out.append(write_tree(c))
    return b"".join(out)


# --------------------------------------------------------------------------- #
# preset files
# --------------------------------------------------------------------------- #

def read_preset(data: bytes) -> tuple[Tree, Tree]:
    """A .t3kpreset: (header tree, body tree)."""
    if data[:4] != MAGIC:
        raise ValueError("not a TONE3000 preset (no T3KH header)")
    hlen = struct.unpack("<I", data[4:8])[0]
    header, j = read_tree(data, 8)
    if j != 8 + hlen:
        raise ValueError(f"header length mismatch ({j - 8} vs {hlen})")
    body, _ = read_tree(data, j)
    return header, body


def write_preset(body: Tree, name: str | None = None, preset_id: str | None = None) -> bytes:
    name = name or str(body.props.get("name") or "SoundJam rig")
    preset_id = preset_id or str(body.props.get("id") or os.urandom(16).hex())
    body.props["name"], body.props["id"] = name, preset_id
    header = write_tree(Tree("T3KPresetHeader", {"id": preset_id, "name": name}))
    return MAGIC + struct.pack("<I", len(header)) + header + write_tree(body)


def find_tree_span(data: bytes, name: str) -> tuple[Tree, int, int] | None:
    """(tree, start, end) of a ValueTree called `name` anywhere in a blob (plugin states wrap the tree in unknown ways)."""
    needle = name.encode("utf-8") + b"\x00"
    start = 0
    while True:
        k = data.find(needle, start)
        if k < 0:
            return None
        try:
            t, end = read_tree(data, k)
            if t.name == name and end <= len(data) and (t.children or t.props):
                return t, k, end
        except (IndexError, ValueError, struct.error):
            pass
        start = k + 1


def find_tree(data: bytes, name: str) -> Tree | None:
    found = find_tree_span(data, name)
    return found[0] if found else None


# --------------------------------------------------------------------------- #
# building rigs: blocks from the Library's .nam / .wav files, inside the plugin's own state format
# --------------------------------------------------------------------------- #

def new_id() -> str:
    return os.urandom(16).hex()


def model_id_for(data: bytes) -> int:
    """A stable positive id for a model that came from a file (the factory rigs carry the server's ids)."""
    return int.from_bytes(hashlib.sha1(data).digest()[:4], "big") & 0x7FFFFFFF or 1


def insert_block(block_id: str | None = None) -> Tree:
    return Tree("ChainBlock", {"id": block_id or new_id(), "type": "insert", "enabled": True, "normalize": True, "slimSize": 0.0,
                               "inputGain": 0.5, "outputGain": 0.5, "mix": 1.0})


def eq_tree() -> Tree:
    return Tree("Eq", {"enabled": True, "pre": False},
                [Tree("Band", {"type": t, "freqHz": f, "gainDb": 0.0, "q": q}) for t, f, q in EQ_BANDS])


GEAR_WORDS = {"pedal": "pedal", "amp": "amp", "rig": "amp-cab", "cab": "cab", "space": "space", "ir": "cab"}


def tone_id_for(data: bytes) -> int:
    """A stable positive tone id for a file of our own, far above the server's range (model ids: model_id_for)."""
    return 1_500_000_000 + (int.from_bytes(hashlib.sha1(b"tone" + data).digest()[:4], "big") % 500_000_000)


def local_tone_json(title: str, kind: str, template: str | None = None, gear: str = "", data: bytes = b"",
                    tone_id: int | None = None, model_id: int | None = None, a2: bool = True) -> str:
    """The block's tone description for a file of our own, shaped like the server's tone JSON the factory rigs
    carry: on restore the plugin looks the block's active model up in this description's "models" list ("Active
    model ... not in stored tone JSON" -> "needs fetch" -> an empty block), so the model is listed here, pointing
    at the data kept in the block's ModelCache. A saved rig's own convention wins when one was seen."""
    mid = model_id if model_id is not None else model_id_for(data)
    tid = tone_id if tone_id is not None else tone_id_for(data)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    is_ir = kind == "ir"
    gear_word = GEAR_WORDS.get(gear, gear) or ("cab" if is_ir else "pedal")
    model = {"id": mid, "tone_id": tid, "user_id": "soundjam", "created_at": now, "updated_at": now, "name": title,
             "model_url": "", "size": None, "architecture_version": None if is_ir else ("2" if a2 else "1")}
    if isinstance(template, str) and template.strip():
        try:
            doc = json.loads(template)
            if isinstance(doc, dict):
                doc.update({"id": tid, "title": title, "models": [model], "gear": gear_word, "format": "ir" if is_ir else "nam"})
                return json.dumps(doc)
        except ValueError:
            pass
    doc = {"id": tid, "user_id": "soundjam", "title": title, "description": "from the SoundJam Library", "created_at": now,
           "updated_at": now, "published_at": now, "images": [], "is_public": False, "links": [], "models_count": 1,
           "favorites_count": 0, "downloads_count": 0, "license": "t3k", "sizes": None,
           "a1_models_count": 0 if (is_ir or a2) else 1, "a2_models_count": 0 if (is_ir or not a2) else 1,
           "irs_count": 1 if is_ir else 0, "custom_models_count": 0, "is_favorite": False,
           "user": {"id": "soundjam", "username": "soundjam", "avatar_url": "", "display_name": "SoundJam", "is_verified": False, "url": ""},
           "makes": [], "tags": [], "url": "", "format": "ir" if is_ir else "nam", "gear": gear_word, "models": [model]}
    return json.dumps(doc)


def make_block(kind: str, data: bytes, title: str, *, slim: bool = True, mix: float = 1.0, local_template: Tree | None = None,
               gear: str = "", input_gain: float = 0.5) -> Tree:
    """One rig block playing `data` (a .nam file's bytes, or an impulse response WAV for kind "ir")."""
    mid = model_id_for(data)
    tid = tone_id_for(data)
    a2 = b"SlimmableContainer" in data[:4096] or b'"architecture_version":"2"' in data[:4096]
    props: dict = {}
    if local_template is not None:
        props = {k: v for k, v in local_template.props.items()}
    props.update({"id": new_id(), "type": "ir" if kind == "ir" else "nam", "enabled": True, "normalize": True,
                  "slimSize": 1.0 if slim else 0.0, "irStereo": False, "inputGain": float(max(0.0, min(1.0, input_gain))),
                  "outputGain": 0.5, "mix": float(mix), "activeModelId": mid, "toneId": tid})
    props["toneJson"] = local_tone_json(title, kind, props.get("toneJson") if local_template is not None else None, gear,
                                        data, tid, mid, a2)
    return Tree("ChainBlock", props, [eq_tree(), Tree("ModelCache", {}, [Tree("CachedModel", {"modelId": mid, "data": bytes(data)})])])


def chain_snapshot(blocks: list[Tree]) -> Tree:
    """A mono ChainSnapshot: the blocks in the main lane (five slots, the rest empty inserts), an empty right lane."""
    main = list(blocks)[:5]
    while len(main) < 5:
        main.append(insert_block())
    right = [insert_block("select-insert-right")] + [insert_block() for _ in range(4)]
    return Tree("ChainSnapshot", {"stereoEnabled": False}, [Tree("ChainBlocks", {}, main), Tree("RightChainBlocks", {}, right)])


def _params_of(template: Tree | None) -> list[tuple[str, object]]:
    """(id, value) pairs: the template's (a T3KPreset's Params or a state's PARAMETERS), else the factory defaults."""
    if template is not None:
        for kind, child, idkey in (("Params", "Param", "id"), ("PARAMETERS", "PARAM", "id")):
            p = template.child(kind)
            if p is not None and p.children:
                out = [(str(c.props.get(idkey)), c.props.get("value")) for c in p.children if c.props.get(idkey) is not None]
                if out:
                    return out
    return list(PARAM_DEFAULTS)


def build_body(name: str, blocks: list[Tree], template: Tree | None = None) -> Tree:
    """A mono T3KPreset (the .t3kpreset file format): the chain and the global parameters."""
    plist = Tree("Params", {}, [Tree("Param", {"id": k, "value": v}) for k, v in _params_of(template)])
    return Tree("T3KPreset", {"schemaVersion": 1, "name": name, "id": new_id()}, [chain_snapshot(blocks), plist])


def build_state(name: str, blocks: list[Tree], template: Tree | None = None, input_mode: str = "left") -> Tree:
    """The plugin's own state tree (what setStateInformation reads): parameters, MIDI mappings, the chain. With a
    saved state as template its parameters and settings carry over; the chain and the name are ours. inputMode
    "left": the guitar on the left input only - one chain, half the work of stereo."""
    root_props = {"schemaVersion": STATE_SCHEMA, "inputMode": input_mode, "editorScale": 1.0, "editorStretch": 1, "editorExtraHeight": 36}
    midi = Tree("MidiMappings")
    if template is not None and template.name == STATE_ROOT:
        for k, v in template.props.items():
            if k not in ("activePresetId", "activePresetName", "schemaVersion"):
                root_props[k] = v
        root_props["inputMode"] = input_mode
        m = template.child("MidiMappings")
        if m is not None:
            midi = m
    root_props["activePresetId"] = new_id()
    root_props["activePresetName"] = name
    params = Tree("PARAMETERS", {}, [Tree("PARAM", {"id": k, "value": float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v})
                                     for k, v in _params_of(template)])
    return Tree(STATE_ROOT, root_props, [params, midi, chain_snapshot(blocks)])


@dataclass
class StateTemplate:
    """What a rig the user saved from the plugin window teaches: the LV2 property's type and key, its state tree
    (root TONE3000State: parameters, settings, MIDI mappings carry over; the chain is replaced) and a block that
    plays a local file when the saved rig has one (its conventions are copied). Without a saved rig: the format
    read off the v0.0.14 binary - key <uri>:StateString, an atom String holding base64 of "T3KB" + TONE3000State."""
    custom_type: str = STATE_TYPE_STRING
    custom_key: str = STATE_KEY_DEFAULT
    wrapper: bytes | None = None
    body: Tree | None = None
    local_block: Tree | None = None
    source: str = ""


def find_local_block(tree: Tree) -> Tree | None:
    for b in tree.walk():
        if b.name == "ChainBlock" and b.props.get("type") in ("nam", "ir"):
            tid = b.props.get("toneId")
            tj = b.props.get("toneJson")
            if tid in (0, -1, "", None) or (isinstance(tj, str) and tj and "user_id" not in tj):
                return b
    return None


def learn_from_carxs(path: str | os.PathLike) -> StateTemplate | None:
    """The state template from a Carla state file (or rack project) that holds a saved TONE3000 rig."""
    try:
        root = ET.parse(str(path)).getroot()
    except (ET.ParseError, OSError):
        return None
    for cd in root.iter("CustomData"):
        ctype, key, val = cd.findtext("Type") or "", cd.findtext("Key") or "", re.sub(r"\s+", "", cd.findtext("Value") or "")
        if len(val) < 64:
            continue
        try:
            blob = base64.b64decode(val, validate=True)
        except Exception:  # noqa: BLE001
            continue
        found = find_tree_span(blob, STATE_ROOT) or find_tree_span(blob, "T3KPreset")
        if found:
            return StateTemplate(ctype or STATE_TYPE_STRING, key or STATE_KEY_DEFAULT, blob, found[0], find_local_block(found[0]), str(path))
    for chunk in root.iter("Chunk"):
        text = re.sub(r"\s+", "", chunk.text or "")
        if not text:
            continue
        try:
            blob = base64.b64decode(text)
        except Exception:  # noqa: BLE001
            continue
        found = find_tree_span(blob, STATE_ROOT) or find_tree_span(blob, "T3KPreset")
        if found:
            return StateTemplate(STATE_TYPE_CHUNK, STATE_KEY_DEFAULT, blob, found[0], find_local_block(found[0]), str(path))
    return None


_TEMPLATE_CACHE: dict = {}


def learn_template(state_dir: str | os.PathLike | None = None) -> StateTemplate:
    """The newest rig the user saved from the plugin window (not one SoundJam generated), or the defaults."""
    import config
    root = Path(state_dir) if state_dir is not None else config.CARLA_STATE_DIR
    key = str(root)
    try:
        files = sorted((p for p in root.glob("*/*.carxs") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    stamp = tuple((str(p), p.stat().st_mtime_ns) for p in files[:12])
    cached = _TEMPLATE_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    tpl = StateTemplate()
    for p in files[:12]:
        try:
            head = p.read_text(encoding="utf-8", errors="replace")[:600]
        except OSError:
            continue
        if "SoundJam-generated" in head:
            continue
        learned = learn_from_carxs(p)
        if learned is not None:
            tpl = learned
            break
    _TEMPLATE_CACHE[key] = (stamp, tpl)
    return tpl


def _swap_in_tree(t: Tree, body: Tree) -> bool:
    for i, c in enumerate(t.children):
        if c.name == "T3KPreset":
            t.children[i] = body
            return True
        if _swap_in_tree(c, body):
            return True
    for k, v in list(t.props.items()):
        if isinstance(v, (bytes, bytearray)) and b"T3KPreset\x00" in v:
            t.props[k] = replace_body(bytes(v), body)
            return True
    return False


def replace_body(blob: bytes, body: Tree) -> bytes:
    """The wrapper blob with its T3KPreset replaced by `body`, whatever wraps it: the tree itself, a parent tree
    (as a child or inside a binary property - lengths are rewritten), or bytes around it."""
    try:
        t, end = read_tree(blob, 0)
        if end == len(blob):
            if t.name == "T3KPreset":
                return write_tree(body)
            if _swap_in_tree(t, body):
                return write_tree(t)
    except (IndexError, ValueError, struct.error):
        pass
    found = find_tree_span(blob, "T3KPreset")
    if found:
        _t, k, end = found
        return blob[:k] + write_tree(body) + blob[end:]
    return write_tree(body)


def state_blob(state: Tree, tpl: StateTemplate | None = None) -> bytes:
    """The bytes the plugin's setStateInformation reads: "T3KB" + the TONE3000State tree (a saved state's own
    wrapping is kept when it had one around the tree)."""
    tpl = tpl or StateTemplate()
    if tpl.wrapper and tpl.body is not None and tpl.body.name == STATE_ROOT:
        found = find_tree_span(tpl.wrapper, STATE_ROOT)
        if found:
            _t, k, end = found
            return tpl.wrapper[:k] + write_tree(state) + tpl.wrapper[end:]
    return STATE_MAGIC + write_tree(state)


def blocks_from_spec(spec: dict, tpl: StateTemplate | None = None) -> list[Tree]:
    """Blocks from a preset's spec: [{"kind": "nam"|"ir", "file": path, "slim": bool, "title": str, "mix": float}]."""
    tpl = tpl or StateTemplate()
    out: list[Tree] = []
    for b in spec.get("blocks") or []:
        path = Path(os.path.expanduser(str(b.get("file", ""))))
        data = path.read_bytes()
        if not data:
            raise ValueError(f"{path.name} is empty")
        title = str(b.get("title") or path.stem)
        out.append(make_block(str(b.get("kind", "nam")), data, title, slim=bool(b.get("slim", True)), mix=float(b.get("mix", 1.0)),
                              local_template=tpl.local_block, gear=str(b.get("gear", "")), input_gain=float(b.get("input", 0.5))))
    return out


def custom_data_for_spec(spec: dict, tpl: StateTemplate | None = None) -> list[tuple[str, str, str]]:
    """The LV2 state entries ([(type, key, base64 value)]) Carla restores before the plugin starts: a rig built from
    the spec's files, wrapped the way this plugin build keeps its state."""
    tpl = tpl or learn_template()
    state = build_state(str(spec.get("name") or "SoundJam rig"), blocks_from_spec(spec, tpl), tpl.body,
                        input_mode=str(spec.get("input_mode") or "left"))
    blob = state_blob(state, tpl)
    log.info("TONE3000 rig '%s': %d bytes of state (%s)", spec.get("name"), len(blob),
             f"settings from {Path(tpl.source).parent.name}" if tpl.source else "the binary's own format, no saved rig")
    return [(tpl.custom_type, tpl.custom_key, base64.b64encode(blob).decode("ascii"))]


# --------------------------------------------------------------------------- #
# the chain
# --------------------------------------------------------------------------- #

LANES = ("HeadChainBlocks", "ChainBlocks", "RightChainBlocks")
AMP_WORDS = re.compile(r"\b(amp|head|combo|jcm|plexi|marshall|fender|vox|ac30|mesa|boogie|orange|bogner|dumble|matchless|"
                       r"ampeg|hiwatt|soldano|friedman|peavey|5150|rectifier|twin|deluxe|bassman|tweed|princeton|"
                       r"supro|laney|engl|diezel|evh|revv|victory|blackstar|jca|tech ?21|svt)\b", re.I)


def _title_from_json(text: str) -> tuple[str, str]:
    """(title, gear_type) from a toneJson / .nam JSON string."""
    try:
        doc = json.loads(text)
    except (TypeError, ValueError):
        return "", ""
    meta = doc.get("metadata") if isinstance(doc, dict) else None
    if isinstance(meta, dict):
        title = str(meta.get("name") or meta.get("gear_model") or meta.get("gear_make") or "")
        return title, str(meta.get("gear_type") or "")
    if isinstance(doc, dict):
        return (str(doc.get("title") or doc.get("name") or ""),
                str(doc.get("gear_type") or doc.get("gear") or doc.get("category") or doc.get("type") or ""))
    return "", ""


def block_info(block: Tree) -> dict | None:
    """{"kind": pedal|amp|cab, "name": ..., "enabled": bool} for one ChainBlock, None for an empty insert slot."""
    btype = str(block.props.get("type") or "")
    if btype == "insert" or not btype:
        return None
    name, gear = "", ""
    tj = block.props.get("toneJson")
    if isinstance(tj, str) and tj.strip():
        name, gear = _title_from_json(tj)
    if not name:
        cache = block.child("ModelCache")
        for cm in (cache.all("CachedModel") if cache else []):
            data = cm.props.get("data")
            if isinstance(data, (bytes, bytearray)) and data[:1] == b"{":
                name, gear = _title_from_json(data[:200000].decode("utf-8", "replace").rsplit("}", 1)[0] + "}")
                if name:
                    break
    if not name:
        for v in block.props.values():
            if isinstance(v, str) and re.search(r"\.(nam|wav|aif+)$", v, re.I):
                name = Path(v).stem
                break
    if btype == "ir":
        kind = "cab"
    elif gear.lower().startswith("amp") or gear.lower() in ("combo", "head") or (not gear and AMP_WORDS.search(name or "")):
        kind = "amp"
    elif gear.lower() in ("pedal", "preamp", "outboard", "full rig", "fullrig"):
        kind = "amp" if gear.lower() in ("full rig", "fullrig") else "pedal"
    else:
        kind = "pedal"
    name = re.sub(r"\s+", " ", name).strip() or {"nam": "NAM capture", "ir": "Cabinet IR"}.get(btype, btype)
    return {"kind": kind, "name": name, "enabled": bool(block.props.get("enabled", True)), "type": btype}


def chain_blocks(tree: Tree) -> list[dict]:
    """The rig as an ordered list of blocks (head lane, main lane, then the right lane of a stereo split)."""
    snap = next((t for t in tree.walk() if t.name == "ChainSnapshot"), None)
    if snap is None:
        return []
    out: list[dict] = []
    for lane in LANES:
        lane_tree = snap.child(lane)
        if lane_tree is None:
            continue
        for block in lane_tree.all("ChainBlock"):
            info = block_info(block)
            if info:
                info["lane"] = {"HeadChainBlocks": "head", "ChainBlocks": "main", "RightChainBlocks": "right"}[lane]
                out.append(info)
    return out


def chain_from_bytes(data: bytes) -> list[dict]:
    if data[:4] == MAGIC:
        try:
            return chain_blocks(read_preset(data)[1])
        except (ValueError, IndexError, struct.error):
            pass
    for name in ("T3KPreset", "ChainSnapshot"):
        t = find_tree(data, name)
        if t is not None:
            blocks = chain_blocks(t)
            if blocks:
                return blocks
    # base64 inside text (an LV2 string state, a JUCE XML attribute)
    for m in re.finditer(rb"[A-Za-z0-9+/=\s]{200,}", data):
        try:
            inner = base64.b64decode(re.sub(rb"\s+", b"", m.group(0)), validate=True)
        except Exception:  # noqa: BLE001
            continue
        if inner[:4] == MAGIC or b"ChainSnapshot\x00" in inner:
            blocks = chain_from_bytes(inner)
            if blocks:
                return blocks
    return []


def chain_from_carxs(path: str | os.PathLike) -> list[dict]:
    """The rig inside a Carla state file (<Chunk> base64, or LV2 custom data)."""
    try:
        root = ET.parse(str(path)).getroot()
    except (ET.ParseError, OSError):
        return []
    for chunk in root.iter("Chunk"):
        text = re.sub(r"\s+", "", chunk.text or "")
        if not text:
            continue
        try:
            blocks = chain_from_bytes(base64.b64decode(text))
        except Exception:  # noqa: BLE001
            blocks = []
        if blocks:
            return blocks
    for cd in root.iter("CustomData"):
        val = cd.findtext("Value") or ""
        if len(val) < 64:
            continue
        for candidate in (val.encode("utf-8", "replace"),):
            blocks = chain_from_bytes(candidate)
            if blocks:
                return blocks
    return []


def describe(block: dict) -> str:
    label = {"pedal": "Pedal", "amp": "Head", "cab": "Cab"}.get(block.get("kind", ""), "Block")
    name = block.get("name", "")
    return f"{label}: {name}" if name and name.lower() != label.lower() else label


def rig_for_kit(kit: dict) -> tuple[list[tuple[str, str]], str]:
    """
    What the guitar panel shows for a TONE3000 preset: blocks from the state Carla saved for this kit, or a
    generic pedal -> head -> cab path with a hint while no rig has been saved yet.
    """
    import carla_state
    import config
    try:
        d = config.carla_state_dir(kit)
    except (OSError, KeyError):
        d = None
    if d is not None:
        for fname in carla_state.state_file_names(kit, config.ENGINE_CLIENT_NAME):
            f = d / fname
            if f.exists() and not carla_state.is_generated(f):
                blocks = chain_from_carxs(f)
                if blocks:
                    shown = [(b["kind"], describe(b) + ("" if b.get("enabled", True) else " (off)")) for b in blocks]
                    return shown, "rig from the saved plugin state"
    return [("pedal", "Pedal captures"), ("amp", "Amp head"), ("cab", "Cabinet IR")], \
        "open the TONE3000 window to pick pedals, head and cab, then Save state"


__all__ = ["Tree", "read_tree", "write_tree", "read_preset", "write_preset", "find_tree", "find_tree_span", "chain_blocks",
           "chain_from_bytes", "chain_from_carxs", "describe", "rig_for_kit", "block_info", "make_block", "build_body",
           "build_state", "chain_snapshot", "StateTemplate", "learn_from_carxs", "learn_template", "replace_body", "state_blob",
           "blocks_from_spec", "custom_data_for_spec", "TONE3000_URI", "STATE_KEY_DEFAULT", "STATE_TYPE_CHUNK", "STATE_ROOT"]
