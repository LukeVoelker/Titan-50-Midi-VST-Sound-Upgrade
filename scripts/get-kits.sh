#!/usr/bin/env bash
# Download free sample libraries that the sample kits.json points at, and install vendor plugins.
# Run as the SoundJam user:
#   scripts/get-kits.sh [--drums] [--drumgizmo] [--crocell] [--piano] [--rhodes] [--mellotron] [--all]
#   scripts/get-kits.sh --omni84 [FOLDER|ZIP]   install the Omni-84 Omnichord plugin (Dehli Musikk, Linux build)
#   scripts/get-kits.sh --vendor FOLDER|ZIP     run any vendor's per-user install.sh (see vendor/README.md)
# Everything lands in ~/drumkits and ~/instruments (paths in kits.json use wildcards, so
# archive folder names do not have to match exactly).
set -euo pipefail
KITS="$HOME/drumkits"; INST="$HOME/instruments"
mkdir -p "$KITS" "$INST"
want_drums=0; want_dg=0; want_crocell=0; want_piano=0; want_rhodes=0; want_tron=0; want_omni=0
OMNI_SRC=""; VENDOR_SRCS=()
[ $# -eq 0 ] && { want_drums=1; want_dg=1; }
while [ $# -gt 0 ]; do
    case "$1" in
        --drums) want_drums=1 ;;           # Salamander Drumkit, SFZ, ~350 MB  (CC-BY-SA)
        --drumgizmo) want_dg=1 ;;          # DRSKit 2.1, ~2.5 GB               (CC-BY 4.0)
        --crocell) want_crocell=1 ;;       # CrocellKit 1.1, ~5.5 GB            (CC-BY 4.0)
        --piano) want_piano=1 ;;           # Salamander Grand Piano, SFZ, ~1.3 GB (CC-BY)
        --rhodes) want_rhodes=1 ;;         # jRhodes3c electric piano, SFZ, ~200 MB (CC-BY)
        --mellotron) want_tron=1 ;;        # Plogue sforzatron: Taijiguy M400 Mellotron tapes, SFZ+FLAC, 140 MB (free)
        --omni84) want_omni=1              # Omni-84 (sampled Omnichord): vendor folder or zip, optional path argument
                  if [ $# -gt 1 ] && [ "${2#-}" = "$2" ]; then OMNI_SRC="$2"; shift; fi ;;
        --vendor) [ $# -gt 1 ] || { echo "--vendor needs a folder or archive"; exit 2; }
                  VENDOR_SRCS+=("$2"); shift ;;
        --omnichord) echo "Omnichord: install the real thing with  soundjam kits --omni84  (Omni-84 plugin, free),"
                     echo "  or convert a sample pack: put it in ~/instruments/omnichord and run  soundjam sfz ~/instruments/omnichord"
                     echo "  (Decent Sampler packs: soundjam ds2sfz <folder>). The bundled '(synth)' presets need nothing."; exit 0 ;;
        --all) want_drums=1; want_dg=1; want_piano=1; want_rhodes=1; want_tron=1; want_omni=1 ;;
        -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
        *) echo "unknown option $1"; exit 2 ;;
    esac
    shift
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

# ----------------------------------------------------------------------------- vendor plugins
# A vendor folder (or its zip / tar.gz) carries the vendor's own per-user install.sh, which
# puts the plugin into ~/.vst3, ~/.local/bin and ~/.local/share. No root needed.
find_vendor() {  # <name glob>: print the first matching folder or archive in the usual places
    local pat="$1" base m
    for base in "${SRC_DIR:-}/vendor" "${APP_DIR:-/opt/soundjam}/vendor" "$HOME/vendor" "$HOME/Downloads" "$HOME" \
                /media/*/* /media/* /mnt/* /run/media/*/*; do
        [ -n "$base" ] && [ -d "$base" ] || continue
        for m in "$base"/$pat; do [ -f "$m/install.sh" ] && { echo "$m"; return 0; }; done
        for m in "$base"/$pat.zip "$base"/$pat.tar.gz "$base"/$pat.tgz; do [ -f "$m" ] && { echo "$m"; return 0; }; done
    done
    return 1
}
install_vendor() {  # <folder or archive>
    local src="$1" dir
    case "$src" in
        *.zip)          dir="$INST/vendor/$(basename "${src%.zip}")"; mkdir -p "$dir"; unzip -q -o "$src" -d "$dir" ;;
        *.tar.gz|*.tgz) dir="$INST/vendor/$(basename "${src%.t*}")";  mkdir -p "$dir"; tar -xzf "$src" -C "$dir" ;;
        *)              dir="$src" ;;
    esac
    if [ ! -f "$dir/install.sh" ]; then
        dir="$(find "$dir" -maxdepth 2 -name install.sh -printf '%h\n' 2>/dev/null | head -n1)"
    fi
    [ -n "$dir" ] && [ -f "$dir/install.sh" ] || { echo "   no install.sh found in $src"; return 1; }
    echo "==> $(basename "$dir"): running its install.sh (per-user, no root)"
    (cd "$dir" && bash ./install.sh)
}

for v in ${VENDOR_SRCS[@]+"${VENDOR_SRCS[@]}"}; do
    install_vendor "$v" || echo "   vendor install failed: $v"
done

if [ $want_omni -eq 1 ]; then
    src="$OMNI_SRC"
    [ -n "$src" ] || src="$(find_vendor 'Omni-84*' || true)"
    if [ -z "$src" ]; then
        echo "Omni-84: no Omni-84 folder found."
        echo "  Download the Linux build from https://store.dehlimusikk.no/l/omni-84 (free / pay what you want), copy the"
        echo "  Omni-84-x.y.z folder (or zip) into vendor/ of the SoundJam source tree, ~/Downloads or a USB stick, then run:"
        echo "      soundjam kits --omni84 [/path/to/Omni-84-x.y.z]"
        [ -n "$OMNI_SRC" ] && exit 1
    elif install_vendor "$src"; then
        data="${XDG_DATA_HOME:-$HOME/.local/share}/DehliMusikk/Omni-84"
        echo "   VST3:    $([ -d "$HOME/.vst3/Omni-84.vst3" ] && echo "$HOME/.vst3/Omni-84.vst3" || echo MISSING)"
        echo "   samples: $([ -f "$data/samples.pak" ] && echo "$data/samples.pak" || echo MISSING)"
        echo "   Keys presets 'Omni-84 ...' and the drum kit 'Omni-84 Rhythm Box' are now available (Settings -> Reload kits.json)."
    else
        echo "   Omni-84 install failed"; exit 1
    fi
fi
