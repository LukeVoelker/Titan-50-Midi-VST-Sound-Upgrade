#!/usr/bin/env bash
# Download free sample libraries that the sample kits.json points at, and install vendor plugins.
# Run as the SoundJam user:
#   scripts/get-kits.sh [--drums] [--drumgizmo] [--crocell] [--piano] [--rhodes] [--mellotron] [--all]
#   scripts/get-kits.sh --omni84 [FOLDER|ZIP]   install the Omni-84 Omnichord plugin (Dehli Musikk, Linux build)
#   scripts/get-kits.sh --tone3000 [FOLDER]      install the TONE3000 NAM amp player (LV2/VST3/CLAP + factory rigs)
#   scripts/get-kits.sh --decentsampler [FOLDER] install Decent Sampler (VST3/CLAP/VST2 + standalone)
#   scripts/get-kits.sh --vendor FOLDER|ZIP     install any vendor plugin folder: runs its install.sh, or copies
#   Plugin folders are looked for in the SoundJam Library (~/soundjam-library/Plugins), vendor/Plugins of the
#   source tree, ~/Downloads and USB sticks. Dropping a plugin into the Library installs it automatically.
#                                               *.vst3 / *.clap / *.lv2 / *.so / binaries to ~/.vst3 ~/.clap ~/.lv2 ~/.vst ~/.local/bin
# Everything lands in ~/drumkits and ~/instruments (paths in kits.json use wildcards, so
# archive folder names do not have to match exactly).
set -euo pipefail
KITS="$HOME/drumkits"; INST="$HOME/instruments"
mkdir -p "$KITS" "$INST"
want_drums=0; want_dg=0; want_crocell=0; want_piano=0; want_rhodes=0; want_tron=0; want_omni=0; want_t3k=0; want_ds=0
OMNI_SRC=""; T3K_SRC=""; DS_SRC=""; VENDOR_SRCS=()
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
        --tone3000) want_t3k=1             # TONE3000 NAM player (guitar amps), optional path argument
                  if [ $# -gt 1 ] && [ "${2#-}" = "$2" ]; then T3K_SRC="$2"; shift; fi ;;
        --decentsampler) want_ds=1         # Decent Sampler plugin, optional path argument
                  if [ $# -gt 1 ] && [ "${2#-}" = "$2" ]; then DS_SRC="$2"; shift; fi ;;
        --vendor) [ $# -gt 1 ] || { echo "--vendor needs a folder or archive"; exit 2; }
                  VENDOR_SRCS+=("$2"); shift ;;
        --omnichord) echo "Omnichord: install the real thing with  soundjam kits --omni84  (Omni-84 plugin, free),"
                     echo "  or convert a sample pack: put it in ~/instruments/omnichord and run  soundjam sfz ~/instruments/omnichord"
                     echo "  (Decent Sampler packs: soundjam ds2sfz <folder>). The bundled '(synth)' presets need nothing."; exit 0 ;;
        --all) want_drums=1; want_dg=1; want_piano=1; want_rhodes=1; want_tron=1; want_omni=1; want_t3k=1; want_ds=1 ;;
        -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
        *) echo "unknown option $1"; exit 2 ;;
    esac
    shift
done
# Downloads go to NAME.part and are renamed when complete, so a dropped connection or a reboot never leaves a
# truncated archive that would be mistaken for the real thing. A kit that fails is reported and the next one is
# still tried; the exit code says whether everything arrived.
FAILED=""
LABEL=""
# Progress for the touch UI: lines "PROGRESS <percent|-1> <text>" feed the bar in SoundJam's dialog and the
# Settings row; everything else is the log. Downloads use aria2c with several connections when it is installed
# (setup.sh installs it; a single connection to these mirrors is often throttled), curl otherwise; both resume
# a NAME.part. SoundJam runs this script in its own session so Stop ends every child (bash, aria2c, 7z).
human() {  # bytes -> "350 MB" | "2.5 GB"
    local b=${1:-0}
    if [ "$b" -ge 1073741824 ]; then printf '%d.%d GB' $((b / 1073741824)) $(((b % 1073741824) * 10 / 1073741824))
    else printf '%d MB' $(((b + 524288) / 1048576)); fi
}
left_text() {  # seconds -> "about 4 min left"
    local s=${1:-0}
    if [ "$s" -ge 3600 ]; then printf 'about %d h %d min left' $((s / 3600)) $((s % 3600 / 60))
    elif [ "$s" -ge 90 ]; then printf 'about %d min left' $(((s + 30) / 60))
    else printf '%d s left' "$s"; fi
}
progress_loop() {  # file total label: a PROGRESS line every 3 s while the download runs (background job)
    local f=$1 total=${2:-0} label=$3 t0 size0 size now el speed pct txt mb10
    t0=$(date +%s); size0=$(stat -c %s "$f" 2>/dev/null || echo 0)
    while sleep 3; do
        size=$(stat -c %s "$f" 2>/dev/null || echo 0); now=$(date +%s); el=$((now - t0)); [ "$el" -gt 0 ] || el=1
        speed=$(((size - size0) / el)); mb10=$((speed * 10 / 1048576))
        txt="$label: $(human "$size")"
        [ "$total" -gt 0 ] && txt="$txt of $(human "$total")"
        [ "$speed" -gt 0 ] && txt="$txt · $((mb10 / 10)).$((mb10 % 10)) MB/s"
        pct=-1
        if [ "$total" -gt 0 ]; then
            pct=$((size * 100 / total)); [ "$pct" -le 99 ] || pct=99
            [ "$speed" -gt 0 ] && txt="$txt · $(left_text $(((total - size) / speed)))"
        fi
        echo "PROGRESS $pct $txt"
    done
}
fetch() { # url dest [label]
    local url=$1 dest=$2 label=${3:-${LABEL:-$(basename "$2")}} total pp rc=0
    echo "==> $url"
    total=$(curl -sIL --max-time 20 -o /dev/null -w '%{content_length}' "$url" 2>/dev/null || echo 0)
    case "$total" in ''|*[!0-9]*) total=0 ;; esac
    if [ "$total" -gt 0 ]; then echo "PROGRESS -1 $label: starting the download ($(human "$total"))"
    else echo "PROGRESS -1 $label: starting the download"; fi
    progress_loop "$dest.part" "$total" "$label" &
    pp=$!
    if command -v aria2c >/dev/null 2>&1 && { [ ! -f "$dest.part" ] || [ -f "$dest.part.aria2" ]; }; then
        aria2c -q -x 6 -s 6 -k 1M -c --file-allocation=none --auto-file-renaming=false --allow-overwrite=true \
               --max-tries=3 --retry-wait=3 -d "$(dirname "$dest")" -o "$(basename "$dest").part" "$url" || rc=$?
    else
        curl -sSL --fail --retry 3 -C - -o "$dest.part" "$url" || rc=$?
    fi
    kill "$pp" 2>/dev/null || true; wait "$pp" 2>/dev/null || true
    if [ $rc -eq 0 ]; then
        mv -f "$dest.part" "$dest"
        echo "PROGRESS 100 $label: downloaded $(human "$(stat -c %s "$dest" 2>/dev/null || echo 0)")"
    else
        echo "   download failed ($url, code $rc)"; return 1
    fi
}
need_unzip() { command -v unzip >/dev/null 2>&1 || { echo "   unzip missing: sudo apt install unzip"; return 1; }; }

kit_drums() {
    local f="$KITS/salamander_drumkit_v1.tar.7z" SEVENZ d
    [ -f "$f" ] || fetch "https://download.linuxaudio.org/musical-instrument-libraries/sfz/salamander_drumkit_v1.tar.7z" "$f" || return 1
    if [ ! -d "$KITS/salamander_drumkit_v1" ]; then
        SEVENZ="$(command -v 7z || command -v 7zz || true)"
        [ -n "$SEVENZ" ] || { echo "   7-Zip missing: sudo apt install 7zip"; return 1; }
        echo "PROGRESS -1 ${LABEL:-Salamander}: unpacking (a few minutes)"
        (cd "$KITS" && "$SEVENZ" x -y "$f" >/dev/null && tar -xf salamander_drumkit_v1.tar && rm -f salamander_drumkit_v1.tar) \
            || { echo "   could not unpack $f (delete it and run again)"; return 1; }
        d="$(find "$KITS" -maxdepth 2 -iname 'salamander*' -type d | head -n1)"
        [ -n "$d" ] && [ "$d" != "$KITS/salamander_drumkit_v1" ] && mv "$d" "$KITS/salamander_drumkit_v1"
    fi
    echo "   SFZ files:"; find "$KITS" -maxdepth 3 -iname '*.sfz' -path '*alamander*' | sed 's/^/     /'
}

kit_zip() {  # name url folder xml-pattern
    local f="$KITS/$1"
    [ -f "$f" ] || fetch "$2" "$f" || return 1
    if [ ! -d "$KITS/$3" ]; then
        need_unzip || return 1
        echo "PROGRESS -1 ${LABEL:-$3}: unpacking (the big kits take several minutes)"
        (cd "$KITS" && unzip -q -o "$f") || { echo "   could not unpack $f (delete it and run again)"; rm -f "$f"; return 1; }
    fi
    echo "   kit xml:"; find "$KITS" -maxdepth 3 -iname "$4" | sed 's/^/     /'
}

kit_git() {  # folder url
    [ -d "$INST/$1" ] || { echo "PROGRESS -1 ${LABEL:-$1}: fetching from GitHub (git, no size known)"; git clone --depth 1 "$2" "$INST/$1"; } || return 1
    echo "   SFZ files:"; find "$INST/$1" -maxdepth 2 -iname '*.sfz' | sed 's/^/     /'
}

kit_tron() {
    local f="$INST/sforzatron.zip" mapdir m name
    [ -f "$f" ] || fetch "https://s3.amazonaws.com/sforzando/FreeSounds/Plogue_sforzatron_v11.zip" "$f" || return 1
    if [ ! -d "$INST/sforzatron/Samples" ] && [ -z "$(find "$INST/sforzatron" -maxdepth 3 -type d -name Samples 2>/dev/null)" ]; then
        need_unzip || return 1
        echo "PROGRESS -1 ${LABEL:-Mellotron}: unpacking"
        mkdir -p "$INST/sforzatron" && (cd "$INST/sforzatron" && unzip -q -o "$f") \
            || { echo "   could not unpack $f (delete it and run again)"; rm -f "$f"; return 1; }
    fi
    # The tape mappings use a $sample_dir variable defined by Plogue's main program file;
    # write tiny wrapper SFZs that define it and include each mapping (wherever the zip put them).
    mapdir="$(find "$INST/sforzatron" -type d -path '*Programs/mappings' | head -n1)"
    [ -n "$mapdir" ] || { echo "   no Programs/mappings folder inside $INST/sforzatron"; return 1; }
    mkdir -p "$INST/sforzatron/SoundJam"
    local rel_map rel_samples
    rel_map="$(realpath --relative-to="$INST/sforzatron/SoundJam" "$mapdir")"
    rel_samples="$(realpath --relative-to="$INST/sforzatron/SoundJam" "$(dirname "$(dirname "$mapdir")")/Samples")"
    shopt -s nullglob
    for m in "$mapdir"/*.sfz; do
        name="$(basename "$m")"
        printf '// SoundJam wrapper for the Plogue sforzatron Mellotron tape "%s" (samples: Taijiguy, M400S #500)\n#define $sample_dir %s\n#include "%s/%s"\n' \
            "${name%.sfz}" "$rel_samples" "$rel_map" "$name" > "$INST/sforzatron/SoundJam/$name"
    done
    shopt -u nullglob
    echo "   Mellotron tapes:"; ls "$INST/sforzatron/SoundJam/" | sed 's/^/     /'
}

run_kit() {  # label function args...
    local label="$1"; shift
    LABEL="$label"
    echo "-- $label"
    if ! "$@"; then FAILED="$FAILED $label"; fi
    LABEL=""
}
[ $want_drums -eq 1 ] && run_kit "Salamander drums" kit_drums
[ $want_dg -eq 1 ] && run_kit "DRSKit" kit_zip DRSKit2_1.zip "https://drumgizmo.org/kits/DRSKit/DRSKit2_1.zip" DRSKit 'DRSKit*.xml'
[ $want_crocell -eq 1 ] && run_kit "Crocell kit" kit_zip CrocellKit1_1.zip "https://drumgizmo.org/kits/CrocellKit/CrocellKit1_1.zip" CrocellKit 'CrocellKit*.xml'
[ $want_piano -eq 1 ] && run_kit "Salamander piano" kit_git SalamanderGrandPiano https://github.com/sfzinstruments/SalamanderGrandPiano
[ $want_rhodes -eq 1 ] && run_kit "jRhodes" kit_git jRhodes3c https://github.com/sfzinstruments/jlearman.jRhodes3c
[ $want_tron -eq 1 ] && run_kit "Mellotron" kit_tron
if [ -n "$FAILED" ]; then
    echo "NOT complete:$FAILED  - check the network (soundjam net) and run again; partial downloads resume."
    KITS_RC=1
else
    KITS_RC=0
fi
echo "done - tap Settings -> Reload in SoundJam (or wait a minute) and the presets find the files."

# ----------------------------------------------------------------------------- vendor plugins
# A vendor folder (or its zip / tar.gz) carries the vendor's own per-user install.sh, which
# puts the plugin into ~/.vst3, ~/.local/bin and ~/.local/share. No root needed.
is_plugin_dir() {  # <folder>: has a vendor install.sh, or is a bare plugin folder (Decent Sampler style)
    [ -d "$1" ] || return 1
    [ -f "$1/install.sh" ] && return 0
    local f
    for f in "$1"/*.vst3 "$1"/*.clap "$1"/*.lv2 "$1"/*.so "$1"/*/*.vst3 "$1"/*/*.lv2; do [ -e "$f" ] && return 0; done
    return 1
}
find_vendor() {  # <name glob>: print the first matching folder or archive in the usual places
    local pat="$1" base m lib
    lib="${SOUNDJAM_LIBRARY_DIR:-$( ( . /etc/soundjam/kiosk.conf 2>/dev/null; echo "${LIBRARY_DIR:-}" ) )}"
    for base in "${lib:-$HOME/soundjam-library}/Plugins" "${SRC_DIR:-}/vendor/Plugins" "${SRC_DIR:-}/vendor" \
                "${APP_DIR:-/opt/soundjam}/vendor" "$HOME/vendor" "$HOME/Downloads" "$HOME" \
                /media/*/* /media/* /mnt/* /run/media/*/*; do
        [ -n "$base" ] && [ -d "$base" ] || continue
        for m in "$base"/$pat; do is_plugin_dir "$m" && { echo "$m"; return 0; }; done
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
        found="$(find "$dir" -maxdepth 2 -name install.sh -printf '%h\n' 2>/dev/null | head -n1)"
        [ -n "$found" ] && dir="$found"
    fi
    [ -n "$dir" ] && [ -d "$dir" ] || { echo "   $src: not a folder"; return 1; }
    if [ -f "$dir/install.sh" ]; then
        echo "==> $(basename "$dir"): running its install.sh (per-user, no root)"
        # AUTO_INSTALL_DEPS: TONE3000's installer offers apt packages; setup.sh installs them itself, stdin is closed so prompts say no
        (cd "$dir" && AUTO_INSTALL_DEPS="${AUTO_INSTALL_DEPS:-0}" bash ./install.sh </dev/null) || return 1
        return 0
    fi
    # bare plugin folder (Decent Sampler style): copy each format where Carla looks
    local n=0 f
    mkdir -p "$HOME/.vst3" "$HOME/.clap" "$HOME/.lv2" "$HOME/.vst" "$HOME/.local/bin"
    for f in "$dir"/*.vst3 "$dir"/*/*.vst3; do [ -e "$f" ] && { rm -rf "$HOME/.vst3/$(basename "$f")"; cp -r "$f" "$HOME/.vst3/"; echo "   VST3 -> ~/.vst3/$(basename "$f")"; n=$((n+1)); }; done
    for f in "$dir"/*.clap "$dir"/*/*.clap; do [ -e "$f" ] && { cp -r "$f" "$HOME/.clap/"; echo "   CLAP -> ~/.clap/$(basename "$f")"; n=$((n+1)); }; done
    for f in "$dir"/*.lv2 "$dir"/*/*.lv2;   do [ -e "$f" ] && { rm -rf "$HOME/.lv2/$(basename "$f")"; cp -r "$f" "$HOME/.lv2/"; echo "   LV2  -> ~/.lv2/$(basename "$f")"; n=$((n+1)); }; done
    for f in "$dir"/*.so; do [ -e "$f" ] && { cp "$f" "$HOME/.vst/"; echo "   VST2 -> ~/.vst/$(basename "$f")"; n=$((n+1)); }; done
    for f in "$dir"/*; do
        if [ -f "$f" ] && [ "${f##*/}" = "${f##*/.}" ] && [ "${f%.*}" = "$f" ] && head -c 4 "$f" 2>/dev/null | grep -q "ELF"; then
            cp "$f" "$HOME/.local/bin/" && chmod +x "$HOME/.local/bin/$(basename "$f")" && echo "   app  -> ~/.local/bin/$(basename "$f")"; n=$((n+1))
        fi
    done
    [ $n -gt 0 ] || { echo "   nothing installable in $dir (no install.sh, *.vst3, *.clap, *.lv2, *.so)"; return 1; }
    echo "==> $(basename "$dir"): $n item(s) installed"
}

vendor_plugin() {  # <label> <name glob> <explicit path> <required> <check path> <download url> <presets note>
    local label="$1" pat="$2" src="$3" required="$4" check="$5" url="$6" note="$7"
    [ -n "$src" ] || src="$(find_vendor "$pat" || true)"
    if [ -z "$src" ]; then
        echo "$label: no $pat folder found."
        echo "  Download the Linux build ($url), copy the folder (or zip) into vendor/ of the SoundJam source tree,"
        echo "  ~/Downloads or a USB stick, then run:  soundjam kits --$required [/path/to/folder]"
        return 0
    fi
    if install_vendor "$src"; then
        echo "   check:   $([ -e "$check" ] && echo "$check OK" || echo "$check MISSING")"
        echo "   $note"
    else
        echo "   $label install failed"; return 1
    fi
}

for v in ${VENDOR_SRCS[@]+"${VENDOR_SRCS[@]}"}; do
    install_vendor "$v" || echo "   vendor install failed: $v"
done

if [ $want_omni -eq 1 ]; then
    vendor_plugin "Omni-84" 'Omni-84*' "$OMNI_SRC" omni84 "$HOME/.vst3/Omni-84.vst3" "https://store.dehlimusikk.no/l/omni-84, free / pay what you want" \
        "Keys presets 'Omni-84 ...' and the drum kit 'Omni-84 Rhythm Box' are now available (Settings -> Reload the presets)." || exit 1
    data="${XDG_DATA_HOME:-$HOME/.local/share}/DehliMusikk/Omni-84"
    [ -z "$OMNI_SRC" ] && [ ! -d "$HOME/.vst3/Omni-84.vst3" ] || echo "   samples: $([ -f "$data/samples.pak" ] && echo "$data/samples.pak" || echo MISSING)"
fi
if [ $want_t3k -eq 1 ]; then
    vendor_plugin "TONE3000" 'TONE3000*' "$T3K_SRC" tone3000 "$HOME/.lv2/TONE3000.lv2" "https://www.tone3000.com, free" \
        "Guitar preset 'TONE3000 NAM Rig': Settings -> Show plugin UI to pick a factory rig once, then Save plugin state." || exit 1
fi
if [ $want_ds -eq 1 ]; then
    vendor_plugin "Decent Sampler" 'Decent_Sampler*' "$DS_SRC" decentsampler "$HOME/.vst3/DecentSampler.vst3" "https://www.decentsamples.com/product/decent-sampler-plugin/, free (email form), Linux static x86-64" \
        "Keys preset 'Decent Sampler': Settings -> Show plugin UI to open a library once, then Save plugin state." || exit 1
fi
exit "${KITS_RC:-0}"
