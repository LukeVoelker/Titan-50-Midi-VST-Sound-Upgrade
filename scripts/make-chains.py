#!/usr/bin/env python3
"""
Generate SoundJam effect / guitar-pedal chains as Carla rack projects (.carxp).

Carla's rack mode processes plugins serially (input -> plugin 1 -> ... -> output),
so a chain is just an ordered list of LV2 plugins. Plugin URIs differ between
distro versions, so every step is a list of regular expressions matched against
the LV2 plugins actually installed (`lv2ls`); the first match is used and a
missing optional step is skipped.

    scripts/make-chains.py                   # write ~/.config/soundjam/chains/*.carxp
    scripts/make-chains.py --list            # show what would be built
    scripts/make-chains.py --uris uris.txt   # use a URI list instead of lv2ls (tests)

Build your own chain instead: run `carla-rack` on any Linux desktop, add
plugins, File -> Save As -> my-rig.carxp, copy it to ~/chains/ on the NUC and
reference it from kits.json ("path" or "fx").
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

# step = (display name, [uri regex, ...], required, {uri piece: {LV2 symbol: value}}) - the settings are applied to
# whichever plugin the patterns find (matched by a piece of its URI, set by symbol in the project); the Guitarix
# amp carries its own cabinet model (c_model), so no cabinet follows it - a cabinet step only appears after an amp
# that has none (a fallback).
GX_AMP_CLEAN = {"PreGain": 0.0, "Distortion": 15.0, "Drive": 0.2, "model": 0.0, "t_model": 2.0, "c_model": 6.0, "Presence": 5.5,
                "Bass": 0.5, "Middle": 0.5, "Treble": 0.55, "MasterGain": 0.0, "HIGHGAIN": 0.0}
GX_AMP_CRUNCH = {"PreGain": 8.0, "Distortion": 55.0, "Drive": 0.55, "model": 6.0, "t_model": 4.0, "c_model": 8.0, "Presence": 6.0,
                 "Bass": 0.5, "Middle": 0.6, "Treble": 0.55, "MasterGain": 0.0, "HIGHGAIN": 0.0}
GX_AMP_LEAD = {"PreGain": 10.0, "Distortion": 80.0, "Drive": 0.75, "model": 14.0, "t_model": 4.0, "c_model": 0.0, "Presence": 6.5,
               "Bass": 0.5, "Middle": 0.6, "Treble": 0.5, "MasterGain": 0.0, "HIGHGAIN": 1.0}
AMP_PATTERNS = [r"gx_amp#", r"gx_amp_stereo#", r"gx_jcm800pre", r"gxmetal_head", r"calf.*Saturator"]
AMP = ("Amp", AMP_PATTERNS, True, {"gx_amp": GX_AMP_CLEAN})
AMP_CRUNCH = ("Amp", AMP_PATTERNS, True, {"gx_amp": GX_AMP_CRUNCH})
AMP_LEAD = ("Amp", AMP_PATTERNS, True, {"gx_amp": GX_AMP_LEAD})
CAB = ("Cabinet", [r"gx_cabinet#", r"gx_cabinet_stereo", r"gx_redeye#"], False, {"gx_cabinet": {"c_model": 6.0}})
CAB_MARSHALL = ("Cabinet", [r"gx_cabinet#", r"gx_cabinet_stereo", r"gx_redeye#"], False, {"gx_cabinet": {"c_model": 8.0}})
# Tube Screamer as a crunch box: drive at two o'clock, level near unity, tone a touch above noon (Level is in dB, Tone in Hz)
TS = ("Tube Screamer", [r"gxts9", r"tubescreamer", r"gx_bajatubedriver", r"gx_overdrive", r"gx_scream"], False,
      {"gxts9": {"fslider2_": 0.6, "fslider0_": 0.0, "fslider1_": 500.0}})
DIST = ("Distortion", [r"gx_distortion", r"gxmetal_amp", r"gx_scream", r"gx_voodoo"], False, {})
CHORUS = ("Chorus", [r"calf.*MultiChorus", r"gx_chorus_stereo", r"gx_flanger", r"calf.*Flanger"], False,
          {"calf": {"mod_depth": 2.5, "mod_rate": 0.5, "amount": 0.35, "dry": 1.0, "voices": 2.0, "stereo": 90.0}})
DELAY = ("Delay", [r"calf.*VintageDelay", r"gx_delay_stereo", r"gx_digital_delay", r"gx_tubedelay", r"gx_echo_stereo"], False,
         {"calf": {"timing": 1.0, "ms": 380.0, "feedback": 0.32, "amount": 0.28, "dry": 1.0, "medium": 1.0, "mix_mode": 0.0, "width": 0.0}})
REVERB_ROOM = ("Reverb", [r"urn:dragonfly:room", r"gx_zita_rev1", r"calf.*Reverb$", r"gx_reverb_stereo", r"urn:dragonfly:hall"], False, {})
REVERB_HALL = ("Hall Reverb", [r"urn:dragonfly:hall", r"calf.*Reverb$", r"gx_zita_rev1", r"gx_reverb_stereo"], True, {})
REVERB_PLATE = ("Plate Reverb", [r"urn:dragonfly:plate", r"urn:dragonfly:hall", r"calf.*Reverb$", r"gx_zita_rev1"], True, {})
COMP = ("Compressor", [r"gx_compressor", r"calf.*Compressor$", r"x42.*darc", r"lsp.*compressor_stereo", r"zam.*ZamComp"], False, {})
EQ = ("EQ", [r"calf.*Equalizer5Band", r"gx_barkgraphiceq", r"lsp.*para_equalizer_x8_stereo", r"zam.*ZamEQ2"], False, {})
# bass DI: a firm compressor, a little low shelf, the mud around 500 Hz eased, then the limiter
BASS_COMP = ("Compressor", [r"calf.*Compressor$", r"gx_compressor", r"x42.*darc", r"lsp.*compressor_stereo", r"zam.*ZamComp"], False,
             {"calf": {"threshold": 0.18, "ratio": 4.0, "attack": 12.0, "release": 140.0, "makeup": 1.8, "mix": 1.0}})
BASS_EQ = ("EQ", [r"calf.*Equalizer5Band", r"gx_barkgraphiceq", r"lsp.*para_equalizer_x8_stereo", r"zam.*ZamEQ2"], False,
           {"calf": {"ls_active": 1.0, "ls_level": 1.26, "ls_freq": 80.0, "p1_active": 1.0, "p1_level": 0.79, "p1_freq": 500.0, "p1_q": 1.0,
                     "hs_active": 1.0, "hs_level": 0.89, "hs_freq": 5000.0}})
TREM = ("Tremolo", [r"gx_tremolo", r"gx_tubetremelo", r"calf.*Pulsator"], False,
        {"gx_tremolo": {"depth": 0.6, "freq": 5.0, "mode": 1.0, "dry_wet": 60.0}})
LIMIT = ("Limiter", [r"x42.*dpl", r"calf.*Limiter$", r"lsp.*limiter_stereo", r"zam.*ZaMaximX2"], False, {})
TAPE = ("Tape Echo", [r"tapeDelay|tape_delay|tapedelay", r"gx_tubedelay", r"gx_echo_stereo", r"gx_mbecho",
                      r"calf.*VintageDelay", r"mda.*Delay$", r"zam.*ZamDelay"], True, {})
DDELAY = ("Digital Delay", [r"gx_digital_delay", r"calf.*VintageDelay", r"gx_delay_stereo", r"mda.*Delay$",
                            r"zam.*ZamDelay", r"lsp.*comp_delay_stereo"], True, {})
SPRING = ("Spring Reverb", [r"gx_reverb_stereo", r"gx_zita_rev1", r"urn:dragonfly:room", r"calf.*Reverb$"], True, {})
ROOM = ("Room Reverb", [r"urn:dragonfly:room", r"gx_zita_rev1", r"calf.*Reverb$", r"gx_reverb_stereo"], True, {})
AMBIENCE = ("Ambience", [r"urn:dragonfly:early", r"urn:dragonfly:room", r"calf.*Reverb$"], True, {})
SHIMMER = ("Shimmer", [r"gx_shimmizita", r"urn:dragonfly:hall", r"calf.*Reverb$"], True, {})

CHAINS: dict[str, tuple[str, list]] = {
    # effects for drums / keys (insert after the engine with "fx": "<name>")
    "hall-reverb":   ("Hall Reverb", [REVERB_HALL]),
    "plate-reverb":  ("Plate Reverb", [REVERB_PLATE]),
    "chorus-delay":  ("Chorus + Delay", [CHORUS, DELAY]),
    "compressor":    ("Compressor", [COMP]),
    "studio-glue":   ("Comp + EQ + Limiter", [COMP, EQ, LIMIT]),
    # guitar rigs (engine "carla-rack", "audio_in": "guitar"): amp and cabinet, lean - no reverb inside the chain
    # (the FX page adds one when wanted; on a small CPU the reverb pushed these chains past real time: clicks)
    "guitar-clean":         ("Clean Amp", [AMP, CAB]),
    "guitar-clean-chorus":  ("Clean + Chorus", [AMP, CAB, CHORUS]),
    "guitar-crunch":        ("Crunch", [TS, AMP_CRUNCH, CAB_MARSHALL]),
    "guitar-lead":          ("Lead + Delay", [DIST, AMP_LEAD, CAB_MARSHALL, DELAY]),
    "guitar-tremolo":       ("Tremolo", [AMP, CAB, TREM]),
    "bass-di":              ("Bass DI + Comp", [BASS_COMP, BASS_EQ, LIMIT]),
    # master FX menu (the FX button lists every fx-* chain that could be built)
    "fx-tape-echo":     ("Tape Echo", [TAPE]),
    "fx-digital-delay": ("Digital Delay", [DDELAY]),
    "fx-echo-hall":     ("Echo + Hall", [TAPE, REVERB_HALL]),
    "fx-spring":        ("Spring Reverb", [SPRING]),
    "fx-room":          ("Room", [ROOM]),
    "fx-plate":         ("Plate", [REVERB_PLATE]),
    "fx-hall":          ("Hall", [REVERB_HALL]),
    "fx-ambience":      ("Ambience", [AMBIENCE]),
    "fx-shimmer":       ("Shimmer", [SHIMMER]),
    "fx-chorus":        ("Chorus", [CHORUS]),
    "fx-chorus-hall":   ("Chorus + Hall", [CHORUS, REVERB_HALL]),
    "fx-tremolo":       ("Tremolo", [TREM]),
}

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
PLUGIN = """
 <!-- {comment} -->
 <Plugin>
  <Info>
   <Type>LV2</Type>
   <Name>{name}</Name>
   <URI>{uri}</URI>
  </Info>
  <Data>
   <Active>Yes</Active>
   <ControlChannel>1</ControlChannel>{params}
  </Data>
 </Plugin>
"""
PARAM = """
   <Parameter>
    <Index>{index}</Index>
    <Name>{symbol}</Name>
    <Symbol>{symbol}</Symbol>
    <Value>{value}</Value>
   </Parameter>"""


def params_xml(settings: dict, uri: str) -> str:
    """The knob settings for the plugin found (matched by a piece of its URI); Carla sets LV2 parameters by symbol."""
    for key, values in (settings or {}).items():
        if key in uri:
            return "".join(PARAM.format(index=i, symbol=escape(sym), value=val) for i, (sym, val) in enumerate(values.items()))
    return ""
FOOTER = "</CARLA-PROJECT>\n"


def installed_uris(uri_file: str | None) -> list[str]:
    if uri_file:
        return [ln.strip() for ln in Path(uri_file).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    try:
        res = subprocess.run(["lv2ls"], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        print("lv2ls not found (apt install lilv-utils) - cannot discover plugins", file=sys.stderr)
        return []
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]


def pick(patterns: list[str], uris: list[str]) -> str | None:
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for uri in uris:
            if rx.search(uri):
                return uri
    return None


def build_chain(key: str, uris: list[str]) -> tuple[str | None, list[str], list[str]]:
    """Return (xml or None, used plugin names, notes)."""
    title, steps = CHAINS[key]
    body = []
    used, notes = [], []
    amp_has_cabinet = False
    for step in steps:
        name, patterns, required = step[0], step[1], step[2]
        settings = step[3] if len(step) > 3 else {}
        if name == "Cabinet" and amp_has_cabinet:
            continue                                   # the Guitarix amp's own cabinet already speaks
        uri = pick(patterns, uris)
        if uri is None:
            notes.append(f"{name}: no plugin found")
            if required:
                return None, used, notes
            continue
        if name == "Amp" and "gx_amp" in uri:
            amp_has_cabinet = True
        used.append(f"{name} ({uri.rsplit('/', 1)[-1][:40]})")
        body.append(PLUGIN.format(comment=escape(name), name=escape(name), uri=escape(uri), params=params_xml(settings, uri)))
    if not body:
        return None, used, notes
    return HEADER + "".join(body) + FOOTER, used, notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.expanduser("~/.config/soundjam/chains"), help="output directory")
    ap.add_argument("--uris", help="file with one LV2 URI per line instead of running lv2ls")
    ap.add_argument("--list", action="store_true", help="only show what would be generated")
    ap.add_argument("--only", nargs="*", help="generate only these chain names")
    args = ap.parse_args()

    uris = installed_uris(args.uris)
    print(f"{len(uris)} LV2 plugins found")
    out = Path(args.out)
    if not args.list:
        out.mkdir(parents=True, exist_ok=True)
    built = 0
    index: dict[str, str] = {}
    for key in (args.only or list(CHAINS)):
        if key not in CHAINS:
            print(f"  unknown chain {key}")
            continue
        xml, used, notes = build_chain(key, uris)
        title = CHAINS[key][0]
        if xml is None:
            print(f"  SKIP  {key:22s} {title:22s} " + "; ".join(notes))
            continue
        print(f"  OK    {key:22s} {title:22s} " + " -> ".join(used) + ("   (" + "; ".join(notes) + ")" if notes else ""))
        if not args.list:
            (out / f"{key}.carxp").write_text(xml, encoding="utf-8")
        index[key] = title
        built += 1
    if not args.list:
        import json
        existing = {}
        try:
            existing = json.loads((out / "index.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        existing.update(index)
        (out / "index.json").write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        print(f"{built} chain(s) written to {out}")
    return 0 if built else 1


if __name__ == "__main__":
    sys.exit(main())
