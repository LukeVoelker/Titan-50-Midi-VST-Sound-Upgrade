#!/usr/bin/env python3
"""
Convert Decent Sampler presets (.dspreset) to SFZ so sfizz can play them.

Hundreds of free instruments on pianobook.co.uk (Omnichords, Mellotrons, pianos,
tape keys...) ship as Decent Sampler libraries: a folder with Samples/*.wav and one or
more .dspreset XML files. This maps the basics that matter for playing live:
key ranges, root note, velocity layers, loops, envelope, round robins, tuning,
volume/pan and key tracking. UI/effects are ignored.

    scripts/ds2sfz.py ~/instruments/Omni-84            # converts every .dspreset found
    scripts/ds2sfz.py some/preset.dspreset -o out.sfz
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NOTE_NAMES = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}


def note_value(v: str | None, default: int) -> int:
    """Decent Sampler accepts MIDI numbers or names like C4 / F#3."""
    if v is None or v == "":
        return default
    v = str(v).strip()
    try:
        return int(float(v))
    except ValueError:
        pass
    s = v.lower().replace("♯", "#").replace("♭", "b")
    n = NOTE_NAMES.get(s[0])
    if n is None:
        return default
    i = 1
    while i < len(s) and s[i] in "#b":
        n += 1 if s[i] == "#" else -1
        i += 1
    try:
        octave = int(s[i:])
    except ValueError:
        return default
    return max(0, min(127, (octave + 1) * 12 + n))


def fnum(v: str | None, default: float) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


def db_from_gain(v: str | None) -> float | None:
    """DS volume may be linear ('0.8') or dB ('-3dB')."""
    if v in (None, ""):
        return None
    s = str(v).strip().lower()
    if s.endswith("db"):
        return fnum(s[:-2], 0.0)
    g = fnum(s, 1.0)
    return -96.0 if g <= 0 else 20 * math.log10(g)


def convert(preset: Path, out: Path | None = None) -> Path:
    tree = ET.parse(preset)
    root = tree.getroot()
    groups_el = root.find("groups")
    if groups_el is None:
        raise SystemExit(f"{preset}: no <groups> element")
    out = out or preset.with_suffix(".sfz")
    base = preset.parent
    lines = [f"// converted from {preset.name} by SoundJam ds2sfz.py", "<control>",
             f"default_path={os.path.relpath(base, out.parent).replace(os.sep, '/')}/" if base != out.parent else "default_path=",
             ""]

    def env(el, prefix="") -> list[str]:
        o = []
        for ds, sfz in (("attack", "ampeg_attack"), ("decay", "ampeg_decay"), ("release", "ampeg_release")):
            if el.get(ds) not in (None, ""):
                o.append(f"{sfz}={fnum(el.get(ds), 0):.3f}")
        if el.get("sustain") not in (None, ""):
            o.append(f"ampeg_sustain={fnum(el.get('sustain'), 1.0) * 100:.1f}")
        if el.get("ampVelTrack") not in (None, ""):
            o.append(f"amp_veltrack={fnum(el.get('ampVelTrack'), 1.0) * 100:.0f}")
        if el.get("tuning") not in (None, ""):
            o.append(f"tune={fnum(el.get('tuning'), 0) * 100:.0f}")
        if el.get("pan") not in (None, ""):
            o.append(f"pan={fnum(el.get('pan'), 0):.0f}")
        g = db_from_gain(el.get("volume"))
        if g is not None:
            o.append(f"volume={g:.1f}")
        if el.get("pitchKeyTrack") not in (None, ""):
            o.append(f"pitch_keytrack={fnum(el.get('pitchKeyTrack'), 1.0) * 100:.0f}")
        if el.get("glideTime") not in (None, ""):
            o.append(f"off_mode=normal")
        return o

    lines.append("<global>")
    lines += env(groups_el)
    lines.append("")
    rr_total = 0
    for g_el in groups_el.findall("group"):
        lines.append("<group>")
        lines += env(g_el)
        tags = (g_el.get("tags") or "")
        if "monophonic" in tags:
            lines.append("polyphony=1")
        seq_pos = g_el.get("seqPosition")
        if seq_pos:
            lines.append(f"seq_position={int(fnum(seq_pos, 1))}")
        lines.append("")
        samples = g_el.findall("sample")
        # round robins: DS uses seqMode/seqLength on the group or seqPosition per sample
        seq_len = g_el.get("seqLength")
        for s_el in samples:
            path = (s_el.get("path") or "").replace("\\", "/")
            if not path:
                continue
            r = ["<region>", f"sample={path}"]
            root_note = note_value(s_el.get("rootNote"), 60)
            lo = note_value(s_el.get("loNote"), root_note)
            hi = note_value(s_el.get("hiNote"), root_note)
            r.append(f"pitch_keycenter={root_note} lokey={lo} hikey={hi}")
            lovel, hivel = int(fnum(s_el.get("loVel"), 1)), int(fnum(s_el.get("hiVel"), 127))
            if (lovel, hivel) != (1, 127):
                r.append(f"lovel={max(0, lovel)} hivel={min(127, hivel)}")
            if s_el.get("start") not in (None, ""):
                r.append(f"offset={int(fnum(s_el.get('start'), 0))}")
            if s_el.get("end") not in (None, ""):
                r.append(f"end={int(fnum(s_el.get('end'), 0))}")
            if s_el.get("loopEnabled") in ("1", "true", "True"):
                r.append("loop_mode=loop_continuous")
                if s_el.get("loopStart") not in (None, ""):
                    r.append(f"loop_start={int(fnum(s_el.get('loopStart'), 0))}")
                if s_el.get("loopEnd") not in (None, ""):
                    r.append(f"loop_end={int(fnum(s_el.get('loopEnd'), 0))}")
                if s_el.get("loopCrossfade") not in (None, ""):
                    r.append(f"loop_crossfade={fnum(s_el.get('loopCrossfade'), 0) / 1000:.3f}")
            sp = s_el.get("seqPosition")
            if sp:
                r.append(f"seq_position={int(fnum(sp, 1))}")
                rr_total = max(rr_total, int(fnum(sp, 1)))
            if seq_len:
                r.append(f"seq_length={int(fnum(seq_len, 1))}")
            r += env(s_el)
            lines.append(" ".join(r[:1]) + "\n" + "\n".join(r[1:]) + "\n")
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", help=".dspreset file or a folder to scan")
    ap.add_argument("-o", "--out", help="output .sfz (single file mode)")
    args = ap.parse_args()
    target = Path(os.path.expanduser(args.target))
    files = [target] if target.is_file() else sorted(target.rglob("*.dspreset"))
    if not files:
        print("no .dspreset files found", file=sys.stderr)
        return 1
    for f in files:
        out = convert(f, Path(args.out) if (args.out and target.is_file()) else None)
        print(f"{f.name} -> {out}")
    print("Add to kits.json keys: {\"name\": \"...\", \"engine\": \"sfizz\", \"path\": \"<the .sfz above>\", \"midi_map\": {\"force_channel\": 1}}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
