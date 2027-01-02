"""
SoundJam - master effects chain builder.

The master FX is two slots in series, echo -> reverb, each chosen from a type
list and tuned with a few settings. From that we write a Carla rack project
(~/.config/soundjam/chains/master.carxp) using whichever LV2 plugins are
installed, and the engine manager runs it headless after the sound engine.

Parameters are written by LV2 *symbol*, which Carla matches by name on load,
so a symbol a plugin does not have is simply ignored.

settings["master"] = {
    "echo": "off" | "tape" | "digital" | "slapback" | "pingpong",
    "echo_time_ms": 380, "echo_feedback": 35, "echo_mix": 25,
    "reverb": "off" | "spring" | "room" | "plate" | "hall" | "cathedral" | "ambience",
    "reverb_decay": 2.0, "reverb_size": 50, "reverb_mix": 25,
}
"""
from __future__ import annotations

import logging
import json
import os
import re
import struct
import subprocess
import time
from pathlib import Path
from xml.sax.saxutils import escape

from config import CHAINS_DIR

log = logging.getLogger("soundjam.fx")

ECHO_TYPES = [("off", "Off"), ("tape", "Tape Echo"), ("digital", "Digital Delay"),
              ("slapback", "Slapback"), ("pingpong", "Ping-Pong")]
REVERB_TYPES = [("off", "Off"), ("spring", "Spring"), ("room", "Room"), ("plate", "Plate"),
                ("hall", "Hall"), ("cathedral", "Cathedral"), ("ambience", "Ambience")]

DEFAULT_MASTER = {
    "echo": "off", "echo_time_ms": 380, "echo_feedback": 35, "echo_mix": 25, "echo_mute": False,
    "reverb": "off", "reverb_decay": 2.0, "reverb_size": 50, "reverb_mix": 25, "reverb_mute": False,
}

CALF_DELAY = r"calf\.sourceforge\.net/plugins/VintageDelay$"
CALF_REVERB = r"calf\.sourceforge\.net/plugins/Reverb$"
DF_HALL, DF_ROOM, DF_PLATE, DF_EARLY = r"urn:dragonfly:hall", r"urn:dragonfly:room", r"urn:dragonfly:plate", r"urn:dragonfly:early"
GX_DELAY = r"gx_digital_delay|gx_delay_stereo|gx_tubedelay|gx_echo_stereo"
GX_REVERB = r"gx_zita_rev1|gx_reverb_stereo"


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# --------------------------------------------------------------------------- #
# installed plugins (lv2ls, cached)
# --------------------------------------------------------------------------- #

def installed_uris(refresh: bool = False) -> list[str]:
    """LV2 URIs on this machine; SOUNDJAM_LV2_URIS=<file> overrides (tests / other hosts)."""
    override = os.environ.get("SOUNDJAM_LV2_URIS")
    if override and os.path.exists(override):
        return [ln.strip() for ln in Path(override).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    cache = CHAINS_DIR / "lv2-uris.txt"
    try:
        if not refresh and cache.exists() and time.time() - cache.stat().st_mtime < 86400:
            return [ln.strip() for ln in cache.read_text().splitlines() if ln.strip()]
    except OSError:
        pass
    try:
        res = subprocess.run(["lv2ls"], capture_output=True, text=True, timeout=60)
        uris = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        uris = []
    if uris:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text("\n".join(uris) + "\n")
        except OSError:
            pass
    return uris


def pick(patterns: list[str], uris: list[str]) -> str | None:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for u in uris:
            if rx.search(u):
                return u
    return None


# --------------------------------------------------------------------------- #
# slot -> (uri, name, {symbol: value})
# --------------------------------------------------------------------------- #

def echo_plugin(m: dict, uris: list[str]) -> tuple[str, str, dict] | None:
    kind = str(m.get("echo", "off"))
    if kind == "off":
        return None
    ms = float(m.get("echo_time_ms", 380))
    # Feedback up to 100 % repeats forever (the delay plugins' loop gain tops out at unity); the "wash" range
    # above it keeps the loop at unity and pushes the echo level up instead, so the tail swamps the dry signal.
    fb_pct = clamp(float(m.get("echo_feedback", 35)), 0, 120)
    fb = min(fb_pct, 100.0) / 100.0
    wash = max(0.0, fb_pct - 100.0) / 20.0        # 0..1 over 100..120 %
    mix = clamp(float(m.get("echo_mix", 25)), 0, 100) / 100.0
    if kind == "slapback":
        ms, fb = clamp(ms, 60, 160) if ms <= 160 else 110.0, min(fb, 0.15)
    ms = clamp(ms, 40, 1500)
    uri = pick([CALF_DELAY], uris)
    if uri:
        # Calf Vintage Delay is tempo based: delay = time_l * (60/bpm) * (4/subdiv) seconds.
        # Pick the smallest note count whose bpm lands inside 30..300.
        params: dict = {}
        for time_l in (1, 2, 4, 8):
            bpm = time_l * 15000.0 / ms          # subdiv = 16 -> one sixteenth per time_l
            if 30 <= bpm <= 300:
                params = {"bpm": round(bpm, 2), "subdiv": 16, "time_l": time_l, "time_r": time_l}
                break
        if not params:
            params = {"bpm": 30, "subdiv": 16, "time_l": 8, "time_r": 8}
        params.update({"feedback": round(fb, 3), "amount": round(min(4.0, mix * 1.5 * (1.0 + 1.5 * wash)), 3), "dry": 1.0,
                       "medium": 2 if kind == "tape" else 0,
                       "mix_mode": 1 if kind == "pingpong" else 0, "width": 1.0})
        return uri, ECHO_LABEL[kind], params
    uri = pick([GX_DELAY, r"mda.*Delay$", r"zam.*ZamDelay"], uris)
    if uri:
        return uri, ECHO_LABEL[kind], {}          # no known symbols: plugin defaults
    return None


def reverb_plugin(m: dict, uris: list[str]) -> tuple[str, str, dict] | None:
    kind = str(m.get("reverb", "off"))
    if kind == "off":
        return None
    decay = clamp(float(m.get("reverb_decay", 2.0)), 0.2, 10.0)
    size = clamp(float(m.get("reverb_size", 50)), 0, 100)
    mix = clamp(float(m.get("reverb_mix", 25)), 0, 100)
    label = REVERB_LABEL[kind]
    # Dragonfly family first: consistent symbols
    if kind in ("hall", "cathedral"):
        uri = pick([DF_HALL], uris)
        if uri:
            base = {"hall": (24, 40), "cathedral": (40, 60)}[kind]
            sz = base[0] + (base[1] - base[0]) * size / 100.0
            if kind == "cathedral":
                decay = max(decay, 4.0)
            return uri, label, {"dry_level": 100, "early_level": round(mix * 0.5, 1), "late_level": round(mix, 1),
                                "size": round(sz, 1), "decay": round(decay, 2), "width": 100, "predelay": 10}
    if kind in ("room", "spring"):
        uri = pick([DF_ROOM], uris)
        if uri:
            sz = 8 + 24 * size / 100.0
            params = {"dry_level": 100, "early_level": round(mix * 0.6, 1), "late_level": round(mix * 0.9, 1),
                      "size": round(sz, 1), "decay": round(min(decay, 4.0), 2), "width": 100, "predelay": 5}
            if kind == "spring":            # bright, boingy, short tail
                params.update({"decay": round(min(decay, 2.0), 2), "early_level": round(mix, 1),
                               "late_level": round(mix * 0.6, 1), "spin": 6, "wander": 25, "high_cut": 9000})
            return uri, label, params
    if kind == "plate":
        uri = pick([DF_PLATE], uris)
        if uri:
            return uri, label, {"dry_level": 100, "wet_level": round(mix, 1), "algorithm": 1, "width": 100,
                                "decay": round(decay, 2), "predelay": 5, "dampen": 10000}
    if kind == "ambience":
        uri = pick([DF_EARLY], uris)
        if uri:
            return uri, label, {"dry_level": 100, "wet_level": round(mix, 1), "width": 100}
    # fallbacks: Calf Reverb (has decay/size/amount), then Guitarix (defaults)
    uri = pick([CALF_REVERB], uris)
    if uri:
        rs = {"ambience": 0, "spring": 1, "room": 1, "plate": 2, "hall": 3, "cathedral": 5}[kind]
        return uri, label, {"decay_time": round(decay, 2), "room_size": rs, "amount": round(mix / 100.0 * 1.5, 3),
                            "dry": 1.0, "hf_damp": 5000 if kind != "spring" else 3000}
    uri = pick([GX_REVERB, DF_HALL, DF_ROOM, DF_PLATE], uris)
    if uri:
        return uri, label, {}
    return None


ECHO_LABEL = dict(ECHO_TYPES)
REVERB_LABEL = dict(REVERB_TYPES)


# --------------------------------------------------------------------------- #
# project file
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


def plugin_xml(uri: str, name: str, params: dict, active: bool = True) -> str:
    # A muted effect is bypassed with Carla's dry/wet at 0: the dry signal passes, the effect is silent. (Carla's
    # "Active = No" is not a bypass: an inactive plugin outputs silence, and the rack's output went silent with it.)
    out = [f"\n <!-- {escape(name)} -->", " <Plugin>", "  <Info>", "   <Type>LV2</Type>",
           f"   <Name>{escape(name)}</Name>", f"   <URI>{escape(uri)}</URI>", "  </Info>", "  <Data>",
           "   <Active>Yes</Active>", f"   <DryWet>{1.0 if active else 0.0}</DryWet>", "   <ControlChannel>1</ControlChannel>"]
    for i, (sym, val) in enumerate(params.items()):
        out += ["   <Parameter>", f"    <Index>{i}</Index>", f"    <Name>{escape(sym)}</Name>",
                f"    <Symbol>{escape(sym)}</Symbol>", f"    <Value>{val}</Value>", "   </Parameter>"]
    out += ["  </Data>", " </Plugin>"]
    return "\n".join(out) + "\n"


def master_settings(settings: dict) -> dict:
    m = dict(DEFAULT_MASTER)
    m.update(settings.get("master") or {})
    return m


def master_is_on(settings: dict) -> bool:
    m = master_settings(settings)
    return m.get("echo", "off") != "off" or m.get("reverb", "off") != "off"


# --------------------------------------------------------------------------- #
# live control of the running chain: Carla's parameter indices and OSC
# --------------------------------------------------------------------------- #
_PORT_CACHE: dict[str, dict[str, int]] = {}


def parse_lv2info(text: str) -> dict[str, int]:
    """symbol -> Carla parameter index from `lv2info <uri>` output. Carla numbers the control ports (inputs and
    outputs alike) in port order and skips audio / event ports, so the k-th control port is parameter k."""
    out: dict[str, int] = {}
    k = 0
    block_is_control = False
    symbol = None
    for line in text.splitlines() + ["Port end:"]:
        st = line.strip()
        if st.startswith("Port ") and st.endswith(":"):
            if symbol is not None and block_is_control:
                out[symbol] = k
                k += 1
            block_is_control, symbol = False, None
            continue
        if st.startswith("Type:") or (st.startswith("http://") and "lv2core#" in st):
            if "lv2core#ControlPort" in st:
                block_is_control = True
        elif st.startswith("Symbol:"):
            symbol = st.split(":", 1)[1].strip()
    return out


def param_indices_cached(uri: str) -> dict[str, int] | None:
    """The cached table only (never runs lv2info): None until param_indices() has been called for the uri."""
    return _PORT_CACHE.get(uri)


def warm_param_indices(uris: list[str]) -> None:
    for u in uris:
        param_indices(u)


def all_chain_uris(m: dict, uris: list[str] | None = None) -> list[str]:
    """Every plugin any echo or reverb type of the master chain would use here: warmed once, so a type chosen
    later has its parameter table ready and its knobs go live at once instead of reloading the chain."""
    installed = installed_uris() if uris is None else uris
    found: list[str] = []
    for slot, types in (("echo", ECHO_TYPES), ("reverb", REVERB_TYPES)):
        for key, _label in types:
            if key == "off":
                continue
            chain, _notes = stages({**m, slot: key}, installed)
            for uri, *_rest in chain:
                if uri not in found:
                    found.append(uri)
    return found


def param_indices(uri: str) -> dict[str, int]:
    """Carla parameter index per control-port symbol of an LV2 plugin (lv2info, cached on disk and in memory)."""
    if uri in _PORT_CACHE:
        return _PORT_CACHE[uri]
    cache = CHAINS_DIR / "lv2-params.json"
    table: dict = {}
    try:
        table = json.loads(cache.read_text())
    except (OSError, ValueError):
        table = {}
    if uri not in table:
        try:
            res = subprocess.run(["lv2info", uri], capture_output=True, text=True, timeout=30)
            table[uri] = parse_lv2info(res.stdout) if res.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError):
            table[uri] = {}
        try:
            CHAINS_DIR.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(table, indent=1))
        except OSError:
            pass
    _PORT_CACHE[uri] = {k: int(v) for k, v in (table.get(uri) or {}).items()}
    return _PORT_CACHE[uri]


def osc_message(path: str, args: list) -> bytes:
    """A binary OSC 1.0 message; ints, floats and strings."""
    def pad(b: bytes) -> bytes:
        return b + b"\x00" * (4 - len(b) % 4)
    tags = ","
    body = b""
    for a in args:
        if isinstance(a, bool) or isinstance(a, int):
            tags += "i"
            body += struct.pack(">i", int(a))
        elif isinstance(a, float):
            tags += "f"
            body += struct.pack(">f", a)
        else:
            tags += "s"
            body += pad(str(a).encode("utf-8"))
    return pad(path.encode("utf-8")) + pad(tags.encode("ascii")) + body


def describe_master(settings: dict) -> str:
    """Short label for the FX button: 'Tape + Hall', 'Hall', 'off'."""
    m = master_settings(settings)
    parts = []
    if m.get("echo", "off") != "off":
        parts.append(ECHO_LABEL.get(m["echo"], m["echo"]).replace(" Echo", "").replace(" Delay", "")
                     + (" (muted)" if m.get("echo_mute") else ""))
    if m.get("reverb", "off") != "off":
        parts.append(REVERB_LABEL.get(m["reverb"], m["reverb"]) + (" (muted)" if m.get("reverb_mute") else ""))
    return " + ".join(parts) if parts else "off"


def stages(m: dict, uris: list[str] | None = None) -> tuple[list[tuple[str, str, dict, bool]], list[str]]:
    """The chain for master settings `m`: [(uri, name, params, active)], notes. A muted slot stays in the chain
    but inactive (bypassed), so muting never changes the chain's shape and can be done live."""
    uris = installed_uris() if uris is None else uris
    out = []
    notes = []
    for slot, key in ((echo_plugin, "echo"), (reverb_plugin, "reverb")):
        res = slot(m, uris)
        if res is None:
            kind = m.get(key, "off")
            if kind != "off":
                notes.append(f"no plugin for {kind}")
            continue
        uri, name, params = res
        out.append((uri, name, params, not bool(m.get(key + "_mute", False))))
    return out, notes


def build_master_chain(settings: dict, out_dir: Path | None = None, uris: list[str] | None = None) -> tuple[Path | None, str]:
    """
    Write master.carxp for the current echo/reverb settings.
    Returns (path or None, note) - None when both slots are off or no plugin is installed.
    """
    m = master_settings(settings)
    if not master_is_on(settings):
        return None, "off"
    chain, notes = stages(m, uris)
    if not chain:
        return None, "; ".join(notes) or "no plugins installed"
    xml = HEADER + "".join(plugin_xml(u, n, p, active) for u, n, p, active in chain) + FOOTER
    folder = out_dir or CHAINS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "master.carxp"
    path.write_text(xml, encoding="utf-8")
    return path, "; ".join(notes)
