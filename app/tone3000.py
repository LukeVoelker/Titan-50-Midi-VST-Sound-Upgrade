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
import json
import os
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

MAGIC = b"T3KH"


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


def find_tree(data: bytes, name: str) -> Tree | None:
    """Find a ValueTree called `name` anywhere in a blob (plugin states wrap the tree in unknown ways)."""
    needle = name.encode("utf-8") + b"\x00"
    start = 0
    while True:
        k = data.find(needle, start)
        if k < 0:
            return None
        try:
            t, end = read_tree(data, k)
            if t.name == name and end <= len(data) and (t.children or t.props):
                return t
        except (IndexError, ValueError, struct.error):
            pass
        start = k + 1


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
        return str(doc.get("title") or doc.get("name") or ""), str(doc.get("gear_type") or doc.get("category") or doc.get("type") or "")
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
    elif gear.lower().startswith("amp") or (not gear and AMP_WORDS.search(name or "")):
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


__all__ = ["Tree", "read_tree", "write_tree", "read_preset", "write_preset", "find_tree", "chain_blocks",
           "chain_from_bytes", "chain_from_carxs", "describe", "rig_for_kit", "block_info"]
