#!/usr/bin/env bash
# Download free sample libraries that the sample kits.json points at.
# Run as the SoundJam user:   scripts/get-kits.sh [--drums] [--drumgizmo] [--crocell] [--piano] [--rhodes] [--all]
# Everything lands in ~/drumkits and ~/instruments (paths in kits.json use wildcards, so
# archive folder names do not have to match exactly).
set -euo pipefail
KITS="$HOME/drumkits"; INST="$HOME/instruments"
mkdir -p "$KITS" "$INST"
want_drums=0; want_dg=0; want_crocell=0; want_piano=0; want_rhodes=0; want_tron=0
[ $# -eq 0 ] && { want_drums=1; want_dg=1; }
for a in "$@"; do
    case "$a" in
        --drums) want_drums=1 ;;           # Salamander Drumkit, SFZ, ~350 MB  (CC-BY-SA)
        --drumgizmo) want_dg=1 ;;          # DRSKit 2.1, ~2.5 GB               (CC-BY 4.0)
        --crocell) want_crocell=1 ;;       # CrocellKit 1.1, ~5.5 GB            (CC-BY 4.0)
        --piano) want_piano=1 ;;           # Salamander Grand Piano, SFZ, ~1.3 GB (CC-BY)
        --rhodes) want_rhodes=1 ;;         # jRhodes3c electric piano, SFZ, ~200 MB (CC-BY)
        --mellotron) want_tron=1 ;;        # Plogue sforzatron: Taijiguy M400 Mellotron tapes, SFZ+FLAC, 140 MB (free)
        --omnichord) echo "Omnichord: the bundled presets are synthesised. For real samples download a pack"
                     echo "  (e.g. freesound.org 'Omnichord' packs, Pianobook libraries) into ~/instruments/omnichord"
                     echo "  and run:  soundjam sfz ~/instruments/omnichord   (Decent Sampler packs: soundjam ds2sfz <folder>)"; exit 0 ;;
        --all) want_drums=1; want_dg=1; want_piano=1; want_rhodes=1; want_tron=1 ;;
        *) echo "unknown option $a"; exit 2 ;;
    esac
done
fetch() { # url dest
    echo "==> $1"
    curl -L --fail --retry 3 -C - -o "$2" "$1"
}

if [ $want_drums -eq 1 ]; then
    f="$KITS/salamander_drumkit_v1.tar.7z"
    [ -f "$f" ] || fetch "https://download.linuxaudio.org/musical-instrument-libraries/sfz/salamander_drumkit_v1.tar.7z" "$f"
    if [ ! -d "$KITS/salamander_drumkit_v1" ]; then
        (cd "$KITS" && 7z x -y "$f" >/dev/null && tar -xf salamander_drumkit_v1.tar 2>/dev/null && rm -f salamander_drumkit_v1.tar) || true
        d="$(find "$KITS" -maxdepth 2 -iname 'salamander*' -type d | head -n1)"
        [ -n "$d" ] && [ "$d" != "$KITS/salamander_drumkit_v1" ] && mv "$d" "$KITS/salamander_drumkit_v1" || true
    fi
    echo "   SFZ files:"; find "$KITS" -maxdepth 3 -iname '*.sfz' -path '*alamander*' | sed 's/^/     /'
fi

if [ $want_dg -eq 1 ]; then
    f="$KITS/DRSKit2_1.zip"
    [ -f "$f" ] || fetch "https://drumgizmo.org/kits/DRSKit/DRSKit2_1.zip" "$f"
    [ -d "$KITS/DRSKit" ] || (cd "$KITS" && unzip -q -o "$f")
    echo "   kit xml:"; find "$KITS" -maxdepth 3 -iname 'DRSKit*.xml' | sed 's/^/     /'
fi

if [ $want_crocell -eq 1 ]; then
    f="$KITS/CrocellKit1_1.zip"
    [ -f "$f" ] || fetch "https://drumgizmo.org/kits/CrocellKit/CrocellKit1_1.zip" "$f"
    [ -d "$KITS/CrocellKit" ] || (cd "$KITS" && unzip -q -o "$f")
    echo "   kit xml:"; find "$KITS" -maxdepth 3 -iname 'CrocellKit*.xml' | sed 's/^/     /'
fi

if [ $want_piano -eq 1 ]; then
    [ -d "$INST/SalamanderGrandPiano" ] || git clone --depth 1 https://github.com/sfzinstruments/SalamanderGrandPiano "$INST/SalamanderGrandPiano"
    echo "   SFZ files:"; find "$INST/SalamanderGrandPiano" -maxdepth 2 -iname '*.sfz' | sed 's/^/     /'
fi

if [ $want_rhodes -eq 1 ]; then
    [ -d "$INST/jRhodes3c" ] || git clone --depth 1 https://github.com/sfzinstruments/jlearman.jRhodes3c "$INST/jRhodes3c"
    echo "   SFZ files:"; find "$INST/jRhodes3c" -maxdepth 2 -iname '*.sfz' | sed 's/^/     /'
    echo "   add to kits.json keys: {\"name\": \"Rhodes\", \"engine\": \"sfizz\", \"path\": \"~/instruments/jRhodes3c/*.sfz\", \"midi_map\": {\"force_channel\": 1}}"
fi
if [ $want_tron -eq 1 ]; then
    f="$INST/sforzatron.zip"
    [ -f "$f" ] || fetch "https://s3.amazonaws.com/sforzando/FreeSounds/Plogue_sforzatron_v11.zip" "$f"
    if [ ! -d "$INST/sforzatron/Samples" ]; then
        mkdir -p "$INST/sforzatron" && (cd "$INST/sforzatron" && unzip -q -o "$f")
    fi
    # The tape mappings use a $sample_dir variable defined by Plogue's main program file;
    # write tiny wrapper SFZs that define it and include each mapping.
    mkdir -p "$INST/sforzatron/SoundJam"
    for m in "$INST/sforzatron/Programs/mappings/"*.sfz; do
        name="$(basename "$m")"
        printf '// SoundJam wrapper for the Plogue sforzatron Mellotron tape "%s" (samples: Taijiguy, M400S #500)\n#define $sample_dir ../Samples\n#include "../Programs/mappings/%s"\n' "${name%.sfz}" "$name" \
            > "$INST/sforzatron/SoundJam/$name"
    done
    echo "   Mellotron tapes:"; ls "$INST/sforzatron/SoundJam/" | sed 's/^/     /'
fi
echo "done - tap Settings -> Reload kits.json in SoundJam (or restart) and the presets will find the files."
