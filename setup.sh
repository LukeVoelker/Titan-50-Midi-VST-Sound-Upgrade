#!/usr/bin/env bash
# =============================================================================
#  SoundJam installer - Ubuntu Server 24.04 or newer (26.04 tested; Carla 2.5.x + PipeWire) / Debian 12, x86_64
#
#  Turns a minimal install into a boot-to-UI drum / keys / guitar brain:
#    * PipeWire (+ JACK shim, WirePlumber) tuned for 48 kHz / 128 samples
#    * engines: sfizz, DrumGizmo, FluidSynth (+GM soundfont), Carla, LV2 plugins
#    * PySide6 touch UI running inside Cage (Wayland) on tty1 via systemd
#    * real-time limits, CPU governor, earlyoom, quiet fast boot
#
#  Usage:  sudo ./setup.sh [options]
#    --user NAME        account that runs SoundJam (default: the sudo user, else "soundjam")
#    --x11              use Openbox/X11 instead of Cage/Wayland
#    --no-carla         skip Carla + LV2 plugin packages (no VST/LV2/chains)
#    --download-kits    fetch free sample kits afterwards (several GB, see scripts/get-kits.sh)
#    --video-mode M     add video=HDMI-A-1:M to the kernel cmdline, e.g. 800x480@60
#    --no-kernel-tune   leave GRUB alone (no threadirqs / USB autosuspend off / quiet boot)
#    --no-splash        skip the Plymouth boot splash (SoundJam logo + loading bar)
#    --x11 | --cage     the kiosk's screen system: X11 with openbox (plugin windows and their bar work, default
#                       since 2027-01-01) or Wayland with Cage (Cage 0.2.1 crashes when a plugin window closes)
#    --skip-apt         do not run apt (re-run config steps only)
#    --force-apt        run apt even when the package list has not changed since the last run
#    --rebuild-sfizz    build sfizz again even though the last attempt with this compiler failed
#    --keep-passwords   keep Ubuntu's defaults: console login asks for user + password, sudo asks for a password
#                       (default: the text consoles log the SoundJam user in by themselves and sudo needs no password;
#                        SSH still asks - the box is a single-user instrument, the keyboard plugged into it is yours)
#    --smb-password PW  password of the network share \\<host>\SoundJam (default "soundjam"; env SOUNDJAM_SMB_PASSWORD)
#    --no-share         do not install Samba (no \\<host>\SoundJam folder on the network)
#    --library DIR      where the SoundJam Library lives (default ~/soundjam-library of the SoundJam user)
#  Re-running is safe: every step is idempotent.
# =============================================================================
set -euo pipefail

SOUNDJAM_USER="${SOUNDJAM_USER:-${SUDO_USER:-soundjam}}"
INSTALL_DIR="${INSTALL_DIR:-/opt/soundjam}"
BACKEND="${BACKEND:-cage}"
EXPLICIT_BACKEND=0
# what the last run recorded about the kiosk backend (kiosk.conf: BACKEND_CHOSEN=user | auto-x11-1 | auto-x11-failed)
BACKEND_CHOSEN="${BACKEND_CHOSEN:-}"
if [ -z "$BACKEND_CHOSEN" ] && [ -r /etc/soundjam/kiosk.conf ]; then
    BACKEND_CHOSEN="$(sed -n 's/^BACKEND_CHOSEN=//p' /etc/soundjam/kiosk.conf | tr -d "'\"" | tail -n1)"
fi
WITH_CARLA=1
DOWNLOAD_KITS=0
VIDEO_MODE=""
KERNEL_TUNE=1
SKIP_APT=0
FORCE_APT=0
REBUILD_SFIZZ=0
KEEP_PASSWORDS=0
SPLASH=1
SMB_PASSWORD="${SOUNDJAM_SMB_PASSWORD:-soundjam}"
WITH_SHARE=1
LIBRARY_DIR_OPT="${LIBRARY_DIR:-}"
SFIZZ_VERSION="${SFIZZ_VERSION:-1.2.3}"

while [ $# -gt 0 ]; do
    case "$1" in
        --user) SOUNDJAM_USER="$2"; shift 2 ;;
        --x11|--openbox) BACKEND=openbox; EXPLICIT_BACKEND=1; shift ;;
        --cage|--wayland) BACKEND=cage; EXPLICIT_BACKEND=1; shift ;;
        --no-carla) WITH_CARLA=0; shift ;;
        --download-kits) DOWNLOAD_KITS=1; shift ;;
        --video-mode) VIDEO_MODE="$2"; shift 2 ;;
        --no-kernel-tune) KERNEL_TUNE=0; shift ;;
        --no-splash) SPLASH=0; shift ;;
        --skip-apt) SKIP_APT=1; shift ;;
        --force-apt) FORCE_APT=1; shift ;;
        --rebuild-sfizz) REBUILD_SFIZZ=1; shift ;;
        --keep-passwords) KEEP_PASSWORDS=1; shift ;;
        --smb-password) SMB_PASSWORD="$2"; shift 2 ;;
        --no-share) WITH_SHARE=0; shift ;;
        --library) LIBRARY_DIR_OPT="$2"; shift 2 ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
log()  { printf '\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m  ! %s\033[0m\n' "$*" >&2; }   # stderr: warnings must never land in a $(...) package list
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0"
# The kiosk's screen system. X11 (openbox) is the default: plugin windows and the bar above them work there,
# while Cage 0.2.1 (Wayland) dies with an assertion when such a window goes away. An install that never chose
# is moved to X11 once; if X11 then fails to start, soundjam-kiosk-failed moves it back to Cage by itself and
# records that, so it is not tried again. --x11 / --cage on the command line is a choice and is kept.
if [ "$EXPLICIT_BACKEND" -eq 1 ]; then
    BACKEND_CHOSEN=user
elif [ "$BACKEND" = cage ] && [ -z "$BACKEND_CHOSEN" ]; then
    BACKEND=openbox
    BACKEND_CHOSEN=auto-x11-1
    echo "==> kiosk: switching the screen system from Cage to X11 (openbox) for plugin windows; it switches back by itself if X11 fails"
fi
command -v apt-get >/dev/null || die "this installer is for Debian/Ubuntu (apt)"
[ "$(uname -m)" = "x86_64" ] || warn "untested architecture $(uname -m)"
[ -f "$SRC_DIR/app/main.py" ] || die "run from the SoundJam source tree"
export DEBIAN_FRONTEND=noninteractive

# ----------------------------------------------------------------------------- user
log "SoundJam user: $SOUNDJAM_USER"
if ! id "$SOUNDJAM_USER" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "$SOUNDJAM_USER"
    log "created user $SOUNDJAM_USER (no password; the kiosk logs in automatically)"
fi
HOME_DIR="$(getent passwd "$SOUNDJAM_USER" | cut -d: -f6)"
USER_UID="$(id -u "$SOUNDJAM_USER")"
for grp in audio video input render plugdev dialout tty systemd-journal adm; do      # journal: the System check reads crashes
    getent group "$grp" >/dev/null && usermod -aG "$grp" "$SOUNDJAM_USER"
done

# ----------------------------------------------------------------------------- packages
pkg_available() {     # installable here? apt-cache show says yes to virtual names (libasound2 on 24.04); policy does not.
    # No pipe into grep -q here: with pipefail, grep closing the pipe early turns every answer into "no".
    local out
    out="$(apt-cache policy -- "$1" 2>/dev/null)" || return 1
    [[ "$out" =~ Candidate:[[:space:]]*[^[:space:]\(] ]]
}
filter_pkgs() {       # drop names this distro does not have; warn only when no twin of the name exists either
    # The lists name both spellings of a library (libasound2 / libasound2t64, p7zip-full / 7zip) so one of them
    # resolves on 22.04, 24.04 and 26.04; the missing twin is expected and not worth a yellow line.
    local out=() p twin
    for p in "$@"; do
        if pkg_available "$p"; then out+=("$p"); continue; fi
        case "$p" in
            *t64) twin="${p%t64}" ;;
            p7zip-full) twin="7zip" ;;
            *) twin="${p}t64" ;;
        esac
        pkg_available "$twin" || warn "package not available here, skipping: $p"
    done
    echo "${out[@]:-}"
}

# apt: wait for the unattended-upgrades lock a fresh Ubuntu holds for minutes after boot, make sure the
# "universe" component (Carla, the plugins, jalv) is enabled, and never hide apt's own error text
# --force-confdef/confold: never stop at a "keep or replace this config file?" question (nobody is at the keyboard
# when `soundjam update` runs setup.sh from the touch screen)
APT="apt-get -o DPkg::Lock::Timeout=900 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
# the Python side of the UI: Qt bindings, MIDI, process stats, and numpy/scipy for the looper's audio layers and
# the demo recorder (apt names; pip names are in requirements.txt)
PYQT_PKGS="python3-pyside6.qtcore python3-pyside6.qtgui python3-pyside6.qtwidgets python3-rtmidi python3-psutil python3-numpy python3-scipy"

if [ "$SKIP_APT" -eq 0 ]; then
    if command -v add-apt-repository >/dev/null 2>&1 && ! apt-cache policy 2>/dev/null | grep -q '/universe'; then
        log "enabling the universe repository"
        add-apt-repository -y universe >/dev/null 2>&1 || warn "could not enable universe (add-apt-repository failed)"
    fi
    if fuser /var/lib/dpkg/lock-frontend >/dev/null 2>&1; then
        log "another package manager is running (first-boot updates?) - waiting for it"
    fi

    BASE="sudo curl ca-certificates unzip p7zip-full 7zip git rsync python3 python3-venv python3-pip
          dbus-user-session libpam-systemd rtkit alsa-utils fonts-dejavu-core earlyoom lilv-utils
          usbutils libinput-tools openssh-server avahi-daemon aria2 gh iw wpasupplicant systemd-coredump rtirq-init zram-tools"
    # sfizz (the SFZ sampler) is not packaged by Debian or Ubuntu: it is built from source below
    BUILD="build-essential cmake pkg-config libjack-jackd2-dev"
    SHARE_PKGS="samba wsdd"
    PIPEWIRE="pipewire pipewire-bin pipewire-audio pipewire-alsa pipewire-pulse pipewire-jack wireplumber"
    ENGINES="drumgizmo fluidsynth fluid-soundfont-gm"
    PYQT="$PYQT_PKGS"
    # JUCE plugins (Omni-84, TONE3000, Decent Sampler) dlopen these even headless; both the Debian 12 and the
    # Ubuntu 24.04 (t64) names are listed, filter_pkgs keeps the ones this release has
    # ... MT Power Drum Kit (VST3) needs the xcb/cairo/pango set on top
    CARLA="carla liblo7 libfreetype6 libxcursor1 libxinerama1 libxrandr2 libcurl4 libcurl4t64 libasound2 libasound2t64
           libx11-6 libxcb1 libxcb-util1 libxcb-cursor0 libxcb-keysyms1 libxcb-xkb1 libxkbcommon0 libxkbcommon-x11-0
           libglib2.0-0 libglib2.0-0t64 libcairo2 libpango-1.0-0 libpangoft2-1.0-0 libfontconfig1 libpng16-16 libpng16-16t64 zlib1g"
    PLUGINS="avldrums.lv2 guitarix-lv2 calf-plugins dragonfly-reverb x42-plugins zam-plugins lsp-plugins-lv2 jalv
             setbfree zynaddsubfx-lv2 amsynth synthv1-lv2 samplv1-lv2 mda-lv2 swh-lv2"
    if [ "$BACKEND" = "cage" ]; then
        KIOSK="cage qt6-wayland libgl1-mesa-dri libegl1 libgles2 libxkbcommon0"
    else
        # modesetting (in -core) drives the NUC's Intel graphics; the legacy wrapper lets the session user start
        # Xorg from the kiosk service (Xwrapper.config below)
        KIOSK="xserver-xorg-core xserver-xorg-legacy xserver-xorg-input-libinput xinit openbox
               x11-xserver-utils x11-utils xinput libgl1-mesa-dri libegl1 libgles2 libxkbcommon0 libxkbcommon-x11-0
               libxcb-cursor0 libxcb-xinput0 libxcb-xinerama0 libxcb-randr0 libxcb-shape0 libxcb-icccm4 libxcb-keysyms1 libxcb-image0 libxcb-render-util0"
    fi
    POLKIT="polkitd"; pkg_available polkitd || POLKIT="policykit-1"
    [ "$SPLASH" -eq 1 ] && BASE="$BASE plymouth plymouth-themes"
    BASE="$BASE ffmpeg"     # converts a startup song in m4a/aac to flac for pw-play

    # The same list as last time, and everything it installed still installed: apt has nothing to do. That
    # turns an update that only changed scripts from minutes into seconds (--force-apt runs apt anyway).
    APT_STATE=/var/lib/soundjam/apt-pkgs
    WANT_SIG="$(printf '%s' "$BASE|$PIPEWIRE|$ENGINES|$PYQT|$KIOSK|$POLKIT|$BUILD|$SHARE_PKGS:$WITH_SHARE|$CARLA|$PLUGINS:$WITH_CARLA" | sha256sum | cut -c1-16)"
    apt_unchanged() {
        [ "$FORCE_APT" -eq 0 ] || return 1
        [ -f "$APT_STATE" ] || return 1
        [ "$(head -n1 "$APT_STATE")" = "$1" ] || return 1
        local p
        for p in $(tail -n +2 "$APT_STATE"); do
            dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || return 1
        done
        return 0
    }
    if apt_unchanged "$WANT_SIG"; then
        log "packages unchanged since the last run - apt skipped"
    else
    log "apt update"
    $APT update -qq || { warn "apt update failed - no network, or a mirror problem"; $APT update; }
    # shellcheck disable=SC2086
    PKGS="$(filter_pkgs $BASE $PIPEWIRE $ENGINES $PYQT $KIOSK $POLKIT $BUILD)"
    # shellcheck disable=SC2086
    [ "$WITH_SHARE" -eq 1 ] && PKGS="$PKGS $(filter_pkgs $SHARE_PKGS)"
    if [ "$WITH_CARLA" -eq 1 ]; then
        # shellcheck disable=SC2086
        PKGS="$PKGS $(filter_pkgs $CARLA $PLUGINS)"
    fi
    log "installing packages"
    # shellcheck disable=SC2086
    if ! $APT install -y --no-install-recommends $PKGS; then
        warn "the install run failed (apt's message is above); trying the packages one by one"
        failed=()
        for p in $PKGS; do
            if ! out="$($APT install -y --no-install-recommends "$p" 2>&1)"; then
                failed+=("$p")
                line="$(printf '%s\n' "$out" | grep -E '^E:|Unable to locate|no installation candidate|Could not get lock|not found' | head -n1)"
                warn "could not install $p: ${line:-see apt output}"
                case "$out" in *"Could not get lock"*|*"Temporary failure resolving"*|*"Failed to fetch"*)
                    die "apt cannot work right now (${line:-lock / network}). Wait a minute (first-boot updates) or check the network, then run setup.sh again." ;;
                esac
            fi
        done
        [ ${#failed[@]} -eq 0 ] || warn "skipped packages: ${failed[*]}"
    fi
    # pipewire-jack's recommends include the libjack shim config; make sure the shim exists
    $APT install -y pipewire-jack >/dev/null 2>&1 || true
    mkdir -p /var/lib/soundjam
    {
        echo "$WANT_SIG"
        for p in $PKGS; do
            dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' && echo "$p"
        done
    } > "$APT_STATE" 2>/dev/null || true
    fi
fi
# gh (GitHub's tool) carries the crash reports to the developer (app/reports.py): from Ubuntu's archive, or from
# GitHub's own package source when this release has none. Outside the "package list unchanged" shortcut above: it
# runs whenever gh is missing (the shortcut only knows the packages that did install), unless apt was skipped.
if [ "$SKIP_APT" -eq 0 ] && ! command -v gh >/dev/null 2>&1; then
    log "installing gh (GitHub's tool: crash reports to the developer)"
    { pkg_available gh && $APT install -y --no-install-recommends gh >/dev/null 2>&1; } || true
    if ! command -v gh >/dev/null 2>&1; then
        if curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg 2>/dev/null; then
            chmod 644 /usr/share/keyrings/githubcli-archive-keyring.gpg
            echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
                > /etc/apt/sources.list.d/github-cli.list
            $APT update >/dev/null 2>&1 || true
            $APT install -y --no-install-recommends gh >/dev/null 2>&1 || warn "gh could not be installed from GitHub's package source - Share reports works by link until it is"
        else
            warn "gh could not be fetched (no network?) - Share reports works by link until it is installed"
        fi
    fi
    command -v gh >/dev/null 2>&1 && log "gh installed: $(gh --version 2>/dev/null | head -n1)"
fi

# ----------------------------------------------------------------------------- sfizz (built from source)
install_sfizz() {
    local stamp=/usr/local/share/soundjam/sfizz.version cache=/var/cache/soundjam src build jobs mem_kb attempt
    if command -v sfizz_jack >/dev/null 2>&1 && [ "$(cat "$stamp" 2>/dev/null)" = "$SFIZZ_VERSION" ]; then
        log "sfizz_jack $SFIZZ_VERSION already installed"; return 0
    fi
    # an sfizz_jack that is already there and runs (a hand install, a package) is good enough: never rebuild over it
    local have
    have="$(command -v sfizz_jack 2>/dev/null || true)"
    [ -n "$have" ] || for d in /usr/local/bin "$HOME_DIR/.local/bin" "$HOME_DIR/bin" /snap/bin; do
        [ -x "$d/sfizz_jack" ] && { have="$d/sfizz_jack"; break; }
    done
    local have_rc=0
    [ -n "$have" ] && { "$have" --help >/dev/null 2>&1 || have_rc=$?; }
    if [ -n "$have" ] && [ "$have_rc" -ne 126 ] && [ "$have_rc" -ne 127 ]; then
        log "sfizz_jack found at $have and working - keeping it (no build)"
        mkdir -p /usr/local/share/soundjam && echo "$SFIZZ_VERSION" > "$stamp"
        case "$have" in /usr/local/bin/*|/usr/bin/*) ;; *) ln -sf "$have" /usr/local/bin/sfizz_jack ;; esac
        return 0
    fi
    mkdir -p "$cache"
    # a build that failed with this very compiler will fail again: do not spend 10 minutes on it at every update
    # "flags2": the compiler flags below changed (GCC 15 work-arounds); a stamp from older flags is retried once
    attempt="$SFIZZ_VERSION-gcc$(gcc -dumpfullversion 2>/dev/null || echo none)-flags2"
    if [ "$REBUILD_SFIZZ" -eq 0 ] && [ "$(cat "$cache/sfizz-failed" 2>/dev/null)" = "$attempt" ]; then
        warn "sfizz $SFIZZ_VERSION failed to build with this compiler last time - skipped (SFZ presets stay 'not installed')."
        warn "log: $cache/sfizz-build.log   retry: sudo ./setup.sh --skip-apt --rebuild-sfizz   first errors:"
        grep -m 3 -E 'error' "$cache/sfizz-build.log" 2>/dev/null | cut -c1-160 | sed 's/^/    /' >&2
        return 1
    fi
    log "building sfizz $SFIZZ_VERSION (SFZ sampler; not in the Debian/Ubuntu archives; 3-10 minutes)"
    local tgz="$cache/sfizz-$SFIZZ_VERSION.tar.gz"
    [ -s "$tgz" ] || curl -L --fail --retry 3 -o "$tgz" \
        "https://github.com/sfztools/sfizz/releases/download/$SFIZZ_VERSION/sfizz-$SFIZZ_VERSION.tar.gz" \
        || { rm -f "$tgz"; warn "sfizz download failed (offline?) - SFZ presets will show as not installed; re-run setup.sh later"; return 1; }
    src="$cache/sfizz-src"; rm -rf "$src"; mkdir -p "$src"
    tar -xzf "$tgz" -C "$src" --strip-components=1 || { warn "sfizz archive unreadable"; rm -f "$tgz"; return 1; }
    build="$src/build"; mkdir -p "$build"
    jobs="$(nproc)"; mem_kb="$(awk '/MemTotal/{print $2}' /proc/meminfo)"
    [ "${mem_kb:-0}" -lt 6000000 ] && [ "$jobs" -gt 2 ] && jobs=2      # 4 GB box: two compilers at a time
    # sfizz 1.2.3 (2023) and its bundled abseil predate GCC 13-15: -include cstdint (headers no longer pull it in),
    # -fpermissive (GCC 15 turned template-body mistakes in old code into errors), C in gnu17 (GCC 15 defaults to
    # C23, which breaks the bundled C audio-file readers). Release without -Werror.
    if (cd "$build" && cmake .. -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_FLAGS="-include cstdint -fpermissive -Wno-error" \
            -DCMAKE_C_FLAGS="-std=gnu17 -Wno-error" -DSFIZZ_JACK=ON -DSFIZZ_RENDER=OFF -DSFIZZ_SHARED=OFF \
            -DSFIZZ_TESTS=OFF -DSFIZZ_BENCHMARKS=OFF -DSFIZZ_DEMOS=OFF -DSFIZZ_DEVTOOLS=OFF -DSFIZZ_USE_SNDFILE=OFF \
            >"$cache/sfizz-cmake.log" 2>&1 \
        && cmake --build . --target sfizz_jack -j "$jobs" >"$cache/sfizz-build.log" 2>&1); then
        # the binary's place inside the build tree depends on the sfizz release: look for it instead of guessing,
        # and mark the build done only once the installed copy runs (a missed copy used to be marked "installed"
        # and the source deleted, which made every later update compile sfizz again)
        local bin rc=0
        bin="$(find "$build" -type f -name sfizz_jack -perm -u+x 2>/dev/null | head -n1)"
        if [ -z "$bin" ]; then
            echo "$attempt" > "$cache/sfizz-failed"
            warn "sfizz compiled but produced no sfizz_jack under $build - build kept there for a look"
            return 1
        fi
        install -m 755 "$bin" /usr/local/bin/sfizz_jack || { warn "could not copy $bin to /usr/local/bin"; return 1; }
        /usr/local/bin/sfizz_jack --help >/dev/null 2>&1 || rc=$?
        if [ "$rc" -eq 126 ] || [ "$rc" -eq 127 ]; then
            warn "the built sfizz_jack does not run (exit $rc) - build kept in $build"; return 1
        fi
        mkdir -p /usr/local/share/soundjam && echo "$SFIZZ_VERSION" > "$stamp"
        rm -rf "$src" "$cache/sfizz-failed"
        log "sfizz_jack $SFIZZ_VERSION installed to /usr/local/bin (built at ${bin#"$src"/})"
    else
        echo "$attempt" > "$cache/sfizz-failed"
        warn "sfizz build failed - see $cache/sfizz-build.log and $cache/sfizz-cmake.log (first errors:)"
        { grep -m 4 -E 'error' "$cache/sfizz-build.log" 2>/dev/null; tail -n 3 "$cache/sfizz-cmake.log" 2>/dev/null; } \
            | cut -c1-160 | sed 's/^/    /' >&2
        return 1
    fi
}
install_sfizz || true

# ----------------------------------------------------------------------------- app files
log "installing SoundJam to $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
if [ "$(readlink -f "$SRC_DIR")" != "$(readlink -f "$INSTALL_DIR")" ]; then
    rsync -a --delete --exclude .git --exclude venv --exclude '__pycache__' --exclude 'docs/' --exclude vendor \
          "$SRC_DIR/" "$INSTALL_DIR/"
fi
chmod +x "$INSTALL_DIR"/kiosk/soundjam-kiosk "$INSTALL_DIR"/kiosk/run-app.sh "$INSTALL_DIR"/kiosk/xinitrc \
         "$INSTALL_DIR"/kiosk/openbox-autostart "$INSTALL_DIR"/scripts/* "$INSTALL_DIR"/setup.sh \
         "$INSTALL_DIR"/app/main.py 2>/dev/null || true
# version shown in Settings (build number = commits in the checkout) and used by the update check
if [ -d "$SRC_DIR/.git" ] && command -v git >/dev/null 2>&1; then
    SRC_OWNER="$(stat -c %U "$SRC_DIR")"
    VER="build $(sudo -u "$SRC_OWNER" -H git -C "$SRC_DIR" rev-list --count HEAD 2>/dev/null || echo 0) · $(sudo -u "$SRC_OWNER" -H git -C "$SRC_DIR" log -1 --format='%h · %cs' 2>/dev/null || echo unknown)"
else
    VER="unknown build · $(date +%F)"
fi
echo "$VER" > "$INSTALL_DIR/VERSION"
chown -R "$SOUNDJAM_USER:$SOUNDJAM_USER" "$INSTALL_DIR"
ln -sf "$INSTALL_DIR/kiosk/soundjam-kiosk" /usr/local/bin/soundjam-kiosk
ln -sf "$INSTALL_DIR/scripts/soundjam" /usr/local/bin/soundjam
# root helpers the touch UI calls through sudo without a password: touch calibration (udev matrix),
# Settings -> Update (git pull + this script + restart), Settings -> Import USB stick
install -m 755 "$SRC_DIR/kiosk/soundjam-touchcal" /usr/local/bin/soundjam-touchcal
install -m 755 "$SRC_DIR/kiosk/soundjam-update" /usr/local/bin/soundjam-update
install -m 755 "$SRC_DIR/kiosk/soundjam-usb" /usr/local/bin/soundjam-usb
install -m 755 "$SRC_DIR/kiosk/soundjam-touchreset" /usr/local/bin/soundjam-touchreset
install -m 755 "$SRC_DIR/kiosk/soundjam-wifi" /usr/local/bin/soundjam-wifi
install -m 755 "$SRC_DIR/kiosk/soundjam-crashinfo" /usr/local/bin/soundjam-crashinfo
install -m 755 "$SRC_DIR/kiosk/soundjam-usbreset" /usr/local/bin/soundjam-usbreset
printf '%s ALL=(root) NOPASSWD: /usr/local/bin/soundjam-touchcal, /usr/local/bin/soundjam-update, /usr/local/bin/soundjam-usb, /usr/local/bin/soundjam-touchreset, /usr/local/bin/soundjam-wifi, /usr/local/bin/soundjam-crashinfo, /usr/local/bin/soundjam-usbreset, /usr/bin/plymouth quit --retain-splash, /usr/bin/rm -f /var/lib/soundjam/last-crash.txt, /usr/bin/chvt 1\n' \
    "$SOUNDJAM_USER" > /etc/sudoers.d/soundjam
chmod 440 /etc/sudoers.d/soundjam
rm -f /etc/sudoers.d/soundjam-touchcal
PYBIN="python3"; [ -x "$INSTALL_DIR/venv/bin/python3" ] && PYBIN="$INSTALL_DIR/venv/bin/python3"

# PySide6 + rtmidi + psutil: apt first, pip venv as fallback. Without them the UI exits before it draws anything
# (the kiosk then loops), so this step verifies the import and stops the install with a clear message if it fails.
py_ok() { sudo -u "$SOUNDJAM_USER" "$1" -c "import PySide6.QtWidgets, rtmidi, psutil" >/dev/null 2>&1; }
if ! py_ok python3 && [ "$SKIP_APT" -eq 0 ]; then
    # the big install above may have dropped them (its one-by-one fallback): try them on their own, apt's answer visible
    log "Qt for Python from apt: $PYQT_PKGS"
    # shellcheck disable=SC2086
    $APT install -y --no-install-recommends $(filter_pkgs $PYQT_PKGS) || warn "apt could not install them (message above)"
fi
if py_ok python3; then
    # a leftover venv from a failed pip attempt must not shadow the working system Python (run-app.sh prefers the venv)
    if [ -d "$INSTALL_DIR/venv" ] && ! py_ok "$INSTALL_DIR/venv/bin/python3"; then
        warn "removing the broken venv at $INSTALL_DIR/venv (the system Python has PySide6)"
        rm -rf "$INSTALL_DIR/venv"
    fi
else
    warn "python3-pyside6 / python3-rtmidi / python3-psutil not usable from apt - creating a pip venv (needs internet, ~150 MB)"
    if [ "$SKIP_APT" -eq 0 ]; then
        # shellcheck disable=SC2046
        $APT install -y --no-install-recommends $(filter_pkgs python3-venv python3-pip python3-dev build-essential \
            libasound2-dev libjack-jackd2-dev libxkbcommon0 libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 \
            libxcb-xkb1 libxcb-render-util0 libwayland-egl1 libfontconfig1 libdbus-1-3 libglib2.0-0 libglib2.0-0t64) \
            || warn "could not install the build packages for the venv (message above)"
    fi
    rm -rf "$INSTALL_DIR/venv"
    sudo -u "$SOUNDJAM_USER" python3 -m venv --system-site-packages "$INSTALL_DIR/venv" \
        || die "python3 -m venv failed: install python3-venv (sudo apt install python3-venv) and run setup.sh again"
    sudo -u "$SOUNDJAM_USER" "$INSTALL_DIR/venv/bin/pip" install --quiet --upgrade pip || warn "pip self-update failed (no internet?)"
    sudo -u "$SOUNDJAM_USER" "$INSTALL_DIR/venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt" \
        || die "pip could not install PySide6 / python-rtmidi / psutil (message above). On Ubuntu the apt way is:
       sudo apt install $PYQT_PKGS      then run setup.sh again"
    py_ok "$INSTALL_DIR/venv/bin/python3" || die "the venv Python still cannot import PySide6 - see pip's output above"
fi
PYBIN="python3"; [ -x "$INSTALL_DIR/venv/bin/python3" ] && PYBIN="$INSTALL_DIR/venv/bin/python3"
log "UI Python: $PYBIN ($(sudo -u "$SOUNDJAM_USER" "$PYBIN" -c 'import PySide6.QtCore as c, sys; print("Python %d.%d, Qt %s" % (sys.version_info[:2] + (c.qVersion(),)))' 2>/dev/null || echo '?'))"
sudo -u "$SOUNDJAM_USER" "$PYBIN" -c "import numpy, scipy" >/dev/null 2>&1 \
    || warn "numpy/scipy missing for $PYBIN: the looper records MIDI only, no audio layers or demo recorder (sudo apt install python3-numpy python3-scipy)"

# ----------------------------------------------------------------------------- PipeWire JACK shim
log "enabling the PipeWire JACK library system-wide"
JACK_CONF_SRC="$(ls /usr/share/doc/pipewire/examples/ld.so.conf.d/pipewire-jack-*.conf 2>/dev/null | head -n1 || true)"
if [ -n "$JACK_CONF_SRC" ]; then
    cp "$JACK_CONF_SRC" /etc/ld.so.conf.d/
else
    JACK_LIB="$(dpkg -L pipewire-jack 2>/dev/null | grep '/jack/libjack.so.0$' | head -n1 || true)"
    [ -n "$JACK_LIB" ] && dirname "$JACK_LIB" > /etc/ld.so.conf.d/pipewire-jack.conf    # (dirname "" would be ".")
fi
ldconfig

# ----------------------------------------------------------------------------- real-time + kernel
log "real-time limits, sysctl, CPU governor, earlyoom"
# ---- no dropouts: the sound card never powers down, sound/USB interrupts first, Wi-Fi never dozes ----
install -m 644 "$SRC_DIR/config/modprobe-soundjam-audio.conf" /etc/modprobe.d/soundjam-audio.conf
[ -w /sys/module/snd_hda_intel/parameters/power_save ] && echo 0 > /sys/module/snd_hda_intel/parameters/power_save 2>/dev/null || true
if [ -d /etc/default ] && command -v rtirq >/dev/null 2>&1 || [ -f /usr/sbin/rtirq ] || [ -f /etc/init.d/rtirq ]; then
    install -m 644 "$SRC_DIR/config/rtirq" /etc/default/rtirq
    systemctl enable rtirq.service >/dev/null 2>&1 || true
    systemctl restart rtirq.service >/dev/null 2>&1 || true
fi
systemctl disable --now irqbalance.service >/dev/null 2>&1 || true        # moves interrupts around: rtirq's priorities stay put
if [ -f /etc/default/zramswap ] || command -v zramctl >/dev/null 2>&1; then   # zram-tools: compressed swap in RAM first
    install -m 644 "$SRC_DIR/config/zramswap" /etc/default/zramswap
    systemctl enable zramswap.service >/dev/null 2>&1 || true
    systemctl restart zramswap.service >/dev/null 2>&1 || true
fi
install -m 644 "$SRC_DIR/config/udev/99-soundjam-wifi.rules" /etc/udev/rules.d/99-soundjam-wifi.rules
# ---- a spinning disk: bfq + read-ahead now (the udev rule covers the next boot), and nothing that scans the disk
# at night (the file index, man pages, the Pro client) or writes every log line twice (rsyslog: the journal keeps it)
install -m 644 "$SRC_DIR/config/udev/60-soundjam-disk.rules" /etc/udev/rules.d/60-soundjam-disk.rules
for q in /sys/block/sd*/queue /sys/block/hd*/queue; do
    [ -f "$q/rotational" ] || continue
    if [ "$(cat "$q/rotational")" = "1" ]; then
        grep -q bfq "$q/scheduler" 2>/dev/null && echo bfq > "$q/scheduler" 2>/dev/null || true
        echo 4096 > "$(dirname "$q")/bdi/read_ahead_kb" 2>/dev/null || true
    fi
done
for u in plocate-updatedb.timer mlocate.timer man-db.timer ua-timer.timer rsyslog.service; do
    systemctl disable --now "$u" >/dev/null 2>&1 || true
done
for d in /sys/class/net/wl*; do [ -d "$d" ] && iw dev "$(basename "$d")" set power_save off 2>/dev/null; done || true
# ---- an appliance boots into the instrument, not into servers: the units below only cost boot time (up to 30 s
# on this NUC), RAM (kdump reserves 320 MB of 4 GB) and random disk/CPU bursts that end as dropouts. Updates
# come from `soundjam update`; unattended upgrades would otherwise run apt in the middle of playing.
if [ "$KERNEL_TUNE" -eq 1 ]; then
    for u in snapd.service snapd.socket snapd.seeded.service snapd.apparmor.service snapd.autoimport.service lxd-installer.socket \
             secureboot-db.service e2scrub_all.timer e2scrub_reap.service sysstat.service sysstat-collect.timer sysstat-rotate.timer \
             sysstat-summary.timer multipathd.service multipathd.socket ModemManager.service unattended-upgrades.service \
             apt-daily.timer apt-daily-upgrade.timer motd-news.timer fwupd-refresh.timer fwupd.service apport.service \
             kdump-tools.service; do
        systemctl disable --now "$u" >/dev/null 2>&1 || true
    done
    systemctl mask apport.service >/dev/null 2>&1 || true        # it would take the core dumps away from systemd-coredump
    # kdump keeps 320 MB of RAM for a crash kernel nobody reads here; removing the package also drops the
    # crashkernel= boot parameter (only kdump's own packages may go - never anything else)
    if dpkg-query -W -f='${Status}' kdump-tools 2>/dev/null | grep -q 'install ok installed' && [ "$SKIP_APT" -eq 0 ]; then
        plan="$($APT remove --simulate -y kdump-tools 2>/dev/null | sed -n 's/^Remv \([^ ]*\).*/\1/p' | sort -u | tr '\n' ' ')"
        extra="$(echo "$plan" | tr ' ' '\n' | grep -v -E '^(kdump-tools|kexec-tools|makedumpfile|linux-crashdump)$' | grep -v '^$' || true)"
        if [ -z "$extra" ]; then
            log "removing kdump-tools (320 MB of RAM back, no crash kernel)"
            $APT remove -y kdump-tools >/dev/null 2>&1 || warn "kdump-tools could not be removed"
        else
            warn "kdump-tools stays: removing it would also remove: $extra"
        fi
    fi
fi
install -m 644 "$SRC_DIR/config/audio-limits.conf" /etc/security/limits.d/audio.conf
install -m 644 "$SRC_DIR/config/99-soundjam-sysctl.conf" /etc/sysctl.d/99-soundjam.conf
sysctl -q --system >/dev/null 2>&1 || true
install -m 644 "$SRC_DIR/systemd/soundjam-cpu-performance.service" /etc/systemd/system/
install -m 644 "$SRC_DIR/config/earlyoom" /etc/default/earlyoom
install -m 644 "$SRC_DIR/config/udev/99-soundjam-touch.rules" /etc/udev/rules.d/99-soundjam-touch.rules
systemctl daemon-reload
systemctl enable --now soundjam-cpu-performance.service >/dev/null 2>&1 || true
systemctl enable earlyoom.service >/dev/null 2>&1 || true
systemctl restart earlyoom.service >/dev/null 2>&1 || true

# polkit: allow the kiosk user to power off from the touch UI
if [ -d /etc/polkit-1/rules.d ]; then
    sed "s/@SOUNDJAM_USER@/$SOUNDJAM_USER/g" "$SRC_DIR/config/polkit/50-soundjam-power.rules" > /etc/polkit-1/rules.d/50-soundjam-power.rules
fi
if [ -d /etc/polkit-1/localauthority/50-local.d ]; then
    sed "s/@SOUNDJAM_USER@/$SOUNDJAM_USER/g" "$SRC_DIR/config/polkit/50-soundjam-power.pkla" > /etc/polkit-1/localauthority/50-local.d/50-soundjam-power.pkla
fi

if [ "$KERNEL_TUNE" -eq 1 ] && [ -f /etc/default/grub ]; then
    log "kernel command line (threadirqs, USB autosuspend off, quiet boot)"
    # max_cstate=1: the cores never fall into deep sleep, so the first sample after silence is not late (the
    # classic real-time audio tweak; a few watts and degrees more on a plugged-in appliance)
    # loglevel=1: no kernel line ever reaches the screen (the touch panel's driver complains after every replug and
    # that text showed in the splash handover); systemd.show_status=false: no "[ OK ]" lines either. Everything is
    # still in the journal.
    PARAMS="threadirqs usbcore.autosuspend=-1 quiet loglevel=1 systemd.show_status=false vt.global_cursor_default=0 mitigations=off intel_idle.max_cstate=1 processor.max_cstate=1"
    [ "$SPLASH" -eq 1 ] && PARAMS="$PARAMS splash"
    [ -n "$VIDEO_MODE" ] && PARAMS="$PARAMS video=HDMI-A-1:$VIDEO_MODE"
    CUR="$(grep -E '^GRUB_CMDLINE_LINUX_DEFAULT=' /etc/default/grub | sed -E 's/^[^=]*="?//; s/"$//' || true)"
    CUR="$(echo "$CUR" | sed -E 's/(^| )loglevel=[0-9]+( |$)/ /g; s/  +/ /g')"      # the old loglevel=3 goes
    NEW="$CUR"
    for p in $PARAMS; do
        case " $NEW " in *" $p "*) ;; *) NEW="$NEW $p" ;; esac
    done
    NEW="$(echo "$NEW" | sed -E 's/^ +//')"
    if grep -q '^GRUB_CMDLINE_LINUX_DEFAULT=' /etc/default/grub; then
        sed -i -E "s|^GRUB_CMDLINE_LINUX_DEFAULT=.*|GRUB_CMDLINE_LINUX_DEFAULT=\"$NEW\"|" /etc/default/grub
    else
        echo "GRUB_CMDLINE_LINUX_DEFAULT=\"$NEW\"" >> /etc/default/grub
    fi
    set_grub() {   # KEY VALUE: set or replace one line of /etc/default/grub
        if grep -q "^$1=" /etc/default/grub; then sed -i -E "s|^$1=.*|$1=$2|" /etc/default/grub
        else echo "$1=$2" >> /etc/default/grub; fi
    }
    set_grub GRUB_TIMEOUT 1
    # After a power cut or a held power button Ubuntu's GRUB would otherwise sit on its menu for 30 seconds.
    set_grub GRUB_RECORDFAIL_TIMEOUT 1
    if [ "$SPLASH" -eq 1 ]; then
        # The boot menu is replaced by the SoundJam picture: a GRUB theme with a background and no menu
        # components shows only the image for the one second GRUB waits (Esc or Shift still reach the menu
        # blind: the keys work, the list is just not drawn). gfxpayload=keep hands the same screen mode
        # to the kernel, so the picture stays up until Plymouth draws the same one.
        mkdir -p /boot/grub/themes/soundjam
        cp "$SRC_DIR/app/assets/splash.png" /boot/grub/themes/soundjam/splash.png
        printf '%s\n' 'desktop-image: "splash.png"' 'desktop-image-scale-method: "stretch"' 'desktop-color: "#0a0a0a"' \
                       'title-text: ""' 'terminal-font: "Unifont Regular 16"' > /boot/grub/themes/soundjam/theme.txt
        set_grub GRUB_THEME /boot/grub/themes/soundjam/theme.txt
        set_grub GRUB_TIMEOUT_STYLE menu
        set_grub GRUB_GFXMODE auto
        set_grub GRUB_GFXPAYLOAD_LINUX keep
        sed -i -E 's|^(GRUB_TERMINAL=.*)$|#\1|' /etc/default/grub      # a console-only GRUB cannot draw the picture
    fi
    update-grub >/dev/null 2>&1 || warn "update-grub failed (not a GRUB system?)"
fi

# ----------------------------------------------------------------------------- boot splash
if [ "$SPLASH" -eq 1 ] && { command -v plymouthd >/dev/null 2>&1 || [ -x /usr/sbin/plymouthd ] || [ -x /usr/bin/plymouthd ]; }; then
    log "Plymouth boot splash (SoundJam logo + loading bar)"
    mkdir -p /usr/share/plymouth/themes/soundjam
    cp "$SRC_DIR/config/plymouth/soundjam/"* /usr/share/plymouth/themes/soundjam/
    cp "$SRC_DIR/app/assets/splash.png" /usr/share/plymouth/themes/soundjam/splash.png
    # Ubuntu has no plymouth-set-default-theme (an earlier version of this step waited for it and so never ran):
    # the theme is chosen through the alternatives system - bgrt, the firmware's "Intel NUC" picture with the
    # Ubuntu word mark, sits there by default - plus plymouthd.conf, and it has to be inside the initramfs,
    # which is where the early splash is read from.
    update-alternatives --install /usr/share/plymouth/themes/default.plymouth default.plymouth \
        /usr/share/plymouth/themes/soundjam/soundjam.plymouth 500 >/dev/null 2>&1 || warn "update-alternatives --install failed"
    update-alternatives --set default.plymouth /usr/share/plymouth/themes/soundjam/soundjam.plymouth >/dev/null 2>&1 \
        || warn "update-alternatives --set failed"
    mkdir -p /etc/plymouth
    printf '[Daemon]\nTheme=soundjam\nShowDelay=0\n' > /etc/plymouth/plymouthd.conf
    command -v plymouth-set-default-theme >/dev/null 2>&1 && plymouth-set-default-theme soundjam >/dev/null 2>&1 || true
    if update-initramfs -u >/dev/null 2>&1; then
        INITRD="/boot/initrd.img-$(uname -r)"
        if command -v lsinitramfs >/dev/null 2>&1 && [ -f "$INITRD" ] \
           && lsinitramfs "$INITRD" 2>/dev/null | grep -q 'plymouth/themes/soundjam/soundjam.script'; then
            log "boot splash: SoundJam theme inside $INITRD"
        else
            warn "boot splash: the SoundJam theme is not inside the initramfs - Ubuntu's splash will show (sudo update-initramfs -u -k all, then check lsinitramfs)"
        fi
    else
        warn "update-initramfs failed: the old splash stays until it succeeds (sudo update-initramfs -u)"
    fi
fi

# ----------------------------------------------------------------------------- invisible pointer
# The compositor draws an arrow in the middle of the screen from the moment it starts, before the UI can hide it
# (and again whenever a plugin window is up). A cursor theme whose every cursor is a transparent pixel, put first
# on XCURSOR_PATH by the kiosk launcher when "hide the mouse pointer" is on, hides it everywhere.
log "invisible pointer theme"
mkdir -p /opt/soundjam/cursors/default/cursors
python3 - <<'PY' || warn "could not write the blank cursor theme"
import os, struct
d = "/opt/soundjam/cursors/default/cursors"
size = 24
blob = (struct.pack("<4sIII", b"Xcur", 16, 1, 1) + struct.pack("<III", 0xfffd0002, size, 28)
        + struct.pack("<IIIIIIIII", 36, 0xfffd0002, size, 1, size, size, 0, 0, 0) + b"\x00" * (size * size * 4))
names = ["default", "left_ptr", "arrow", "pointer", "hand1", "hand2", "text", "xterm", "ibeam", "watch", "wait",
         "progress", "left_ptr_watch", "crosshair", "cross", "grab", "grabbing", "move", "fleur", "not-allowed",
         "help", "question_arrow", "size_ver", "size_hor", "size_fdiag", "size_bdiag", "col-resize", "row-resize",
         "n-resize", "s-resize", "e-resize", "w-resize", "ne-resize", "nw-resize", "se-resize", "sw-resize",
         "top_side", "bottom_side", "left_side", "right_side", "top_left_corner", "top_right_corner",
         "bottom_left_corner", "bottom_right_corner", "sb_h_double_arrow", "sb_v_double_arrow", "dnd-move", "copy",
         "alias", "context-menu", "cell", "vertical-text", "zoom-in", "zoom-out", "all-scroll", "link", "no-drop"]
for n in names:
    with open(os.path.join(d, n), "wb") as f:
        f.write(blob)
with open("/opt/soundjam/cursors/default/index.theme", "w") as f:
    f.write("[Icon Theme]\nName=SoundJam blank pointer\nComment=every cursor is a transparent pixel\n")
PY

# ----------------------------------------------------------------------------- per-user audio config
log "PipeWire / WirePlumber tuning for $SOUNDJAM_USER"
as_user() { sudo -u "$SOUNDJAM_USER" -H "$@"; }
as_user mkdir -p "$HOME_DIR/.config/pipewire/pipewire.conf.d" "$HOME_DIR/.config/soundjam/chains" \
                 "$HOME_DIR/drumkits" "$HOME_DIR/instruments" "$HOME_DIR/chains"
install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 "$SRC_DIR/config/pipewire/99-soundjam.conf" \
        "$HOME_DIR/.config/pipewire/pipewire.conf.d/99-soundjam.conf"
install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 "$SRC_DIR/config/pipewire/30-soundjam-both.conf" \
        "$HOME_DIR/.config/pipewire/pipewire.conf.d/30-soundjam-both.conf"     # jack + screen speakers together
WP_VER="$(wireplumber --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' | head -n1 || echo 0.4)"
if [ "${WP_VER%%.*}" -ge 1 ] || [ "${WP_VER#*.}" -ge 5 ] 2>/dev/null; then
    as_user mkdir -p "$HOME_DIR/.config/wireplumber/wireplumber.conf.d"
    install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 "$SRC_DIR/config/wireplumber/51-soundjam.conf" \
            "$HOME_DIR/.config/wireplumber/wireplumber.conf.d/51-soundjam.conf"
else
    as_user mkdir -p "$HOME_DIR/.config/wireplumber/main.lua.d"
    install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 "$SRC_DIR/config/wireplumber/51-soundjam.lua" \
            "$HOME_DIR/.config/wireplumber/main.lua.d/51-soundjam.lua"
fi
# first-run kit list (the app also does this, but having it in place helps editing over SSH)
[ -f "$HOME_DIR/.config/soundjam/kits.json" ] || install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 \
        "$SRC_DIR/app/kits.json" "$HOME_DIR/.config/soundjam/kits.json"

# ----------------------------------------------------------------------------- the SoundJam Library
# One folder with Drums / Keys / Guitar / Plugins. The app watches it (app/library.py): a folder dropped in
# becomes a preset, a plugin folder gets installed. Seeded from vendor/ of the source tree and from a USB stick.
LIBRARY_DIR="${LIBRARY_DIR_OPT:-$HOME_DIR/soundjam-library}"
log "SoundJam Library: $LIBRARY_DIR  (Drums / Keys / Guitar / Plugins)"
as_user mkdir -p "$LIBRARY_DIR/Drums" "$LIBRARY_DIR/Keys" "$LIBRARY_DIR/Guitar" "$LIBRARY_DIR/Plugins"
SEED="rsync -rlt --no-perms --chown=$SOUNDJAM_USER:$SOUNDJAM_USER --exclude=.* --exclude=__MACOSX --exclude=Thumbs.db"
for k in Drums Keys Guitar Plugins; do
    [ -d "$SRC_DIR/vendor/$k" ] && $SEED "$SRC_DIR/vendor/$k/" "$LIBRARY_DIR/$k/"
done
for v in "$SRC_DIR"/vendor/*/; do          # older layout: vendor/<Plugin>/ and vendor/libraries/<Library>/
    [ -d "$v" ] || continue
    case "$(basename "$v")" in Drums|Keys|Guitar|Plugins|libraries|README*) continue ;; esac
    $SEED "$v" "$LIBRARY_DIR/Plugins/$(basename "$v")/"
done
[ -d "$SRC_DIR/vendor/libraries" ] && $SEED "$SRC_DIR/vendor/libraries/" "$LIBRARY_DIR/Keys/"
# a USB stick with Drums/Keys/Guitar/Plugins folders plugged in right now is copied in as well
env SOUNDJAM_LIBRARY_DIR="$LIBRARY_DIR" SUDO_USER="$SOUNDJAM_USER" bash "$SRC_DIR/kiosk/soundjam-usb" --quiet || true
# install the plugins, build presets for the sample libraries (the running app keeps doing this)
as_user env SRC_DIR="$SRC_DIR" APP_DIR="$INSTALL_DIR" SOUNDJAM_LIBRARY_DIR="$LIBRARY_DIR" \
    "$PYBIN" "$INSTALL_DIR/app/library.py" --wait 1 || warn "library import had errors (re-run: soundjam library)"
# user services start at boot even before the kiosk session is up
loginctl enable-linger "$SOUNDJAM_USER" >/dev/null 2>&1 || true
if [ -d "/run/user/$USER_UID" ]; then
    as_user env XDG_RUNTIME_DIR="/run/user/$USER_UID" systemctl --user enable --now pipewire.socket pipewire-pulse.socket wireplumber.service >/dev/null 2>&1 || true
    if ! systemctl is-active --quiet soundjam-kiosk.service; then
        # (not while the instrument is playing: the kiosk restart at the end of an update is enough)
        as_user env XDG_RUNTIME_DIR="/run/user/$USER_UID" systemctl --user restart pipewire pipewire-pulse wireplumber >/dev/null 2>&1 || true
    fi
fi

# keep the update log from growing forever
if [ -d /etc/logrotate.d ]; then
    printf '/var/log/soundjam-update.log {\n    weekly\n    rotate 4\n    size 2M\n    compress\n    missingok\n    notifempty\n}\n' \
        > /etc/logrotate.d/soundjam
fi

# ----------------------------------------------------------------------------- startup song
for clip in "$INSTALL_DIR"/app/assets/startup.m4a "$INSTALL_DIR"/app/assets/startup.aac "$INSTALL_DIR"/app/assets/startup.mp4 \
            "$HOME_DIR"/.config/soundjam/startup.m4a "$HOME_DIR"/.config/soundjam/startup.aac; do
    if [ -f "$clip" ] && command -v ffmpeg >/dev/null 2>&1; then
        log "converting startup song $(basename "$clip") to flac"
        as_user ffmpeg -y -loglevel error -i "$clip" -ar 48000 -ac 2 "$HOME_DIR/.config/soundjam/startup.flac" \
            && break || warn "ffmpeg conversion failed"
    fi
done

# ----------------------------------------------------------------------------- effect / pedal chains
if [ "$WITH_CARLA" -eq 1 ] && command -v lv2ls >/dev/null 2>&1; then
    log "generating effect and guitar pedal chains from the installed LV2 plugins"
    PYBIN="python3"; [ -x "$INSTALL_DIR/venv/bin/python3" ] && PYBIN="$INSTALL_DIR/venv/bin/python3"
    as_user "$PYBIN" "$INSTALL_DIR/scripts/make-chains.py" --out "$HOME_DIR/.config/soundjam/chains" || warn "chain generation failed"
fi

# ----------------------------------------------------------------------------- kiosk service
log "kiosk service ($BACKEND) on tty1"
mkdir -p /etc/soundjam
if [ ! -f /etc/soundjam/kiosk.conf ]; then
    install -m 644 "$SRC_DIR/config/kiosk.conf" /etc/soundjam/kiosk.conf
fi
set_conf() {  # KEY VALUE [comment]: KEY=VALUE (shell-quoted, so paths with spaces survive being sourced)
    local key="$1" val; val="$(printf '%q' "$2")"
    if grep -q "^$key=" /etc/soundjam/kiosk.conf; then
        sed -i -E "s|^$key=.*|$key=$val|" /etc/soundjam/kiosk.conf
    else
        printf '\n%s%s=%s\n' "${3:+# $3
}" "$key" "$val" >> /etc/soundjam/kiosk.conf
    fi
}
set_conf BACKEND "$BACKEND"
set_conf BACKEND_CHOSEN "${BACKEND_CHOSEN:-}"
set_conf APP_DIR "$INSTALL_DIR"
set_conf SRC_DIR "$SRC_DIR" 'source checkout used by `soundjam update`'
set_conf LIBRARY_DIR "$LIBRARY_DIR" 'the SoundJam Library (Drums/Keys/Guitar/Plugins), shared as \\<host>\SoundJam'
SETUP_OPTS=""
[ "$KEEP_PASSWORDS" -eq 1 ] && SETUP_OPTS="$SETUP_OPTS --keep-passwords"
[ "$WITH_SHARE" -eq 0 ] && SETUP_OPTS="$SETUP_OPTS --no-share"
set_conf SETUP_OPTS "${SETUP_OPTS# }" 'flags `soundjam update` passes to setup.sh again'
SESSION_TYPE=wayland; [ "$BACKEND" = "openbox" ] && SESSION_TYPE=x11
sed "s/@SOUNDJAM_USER@/$SOUNDJAM_USER/g; s/@SESSION_TYPE@/$SESSION_TYPE/g" \
    "$SRC_DIR/systemd/soundjam-kiosk.service" > /etc/systemd/system/soundjam-kiosk.service
if [ "$BACKEND" = "openbox" ] && [ -d /etc/X11 ]; then
    printf 'allowed_users=anybody\nneeds_root_rights=yes\n' > /etc/X11/Xwrapper.config
fi
# crash handling: after 6 crashes in a row the kiosk gives up and soundjam-kiosk-failed puts the log plus a
# login prompt on tty1 (getty@tty1 prints /run/soundjam/issue instead of /etc/issue)
install -m 644 "$SRC_DIR/systemd/soundjam-kiosk-failed.service" /etc/systemd/system/
install -m 755 "$SRC_DIR/kiosk/soundjam-kiosk-failed" /usr/local/bin/soundjam-kiosk-failed
# ----------------------------------------------------------------------------- cage with the XWayland fix
# Cage 0.2.1 (Ubuntu's build, wlroots 0.19) aborts when an X window goes away: its destroy handler forgets two
# listeners (fixed in cage 0.3.0, which needs a wlroots Ubuntu does not ship). Carla opens an X window on ':0' by
# itself (TONE3000 and the other plugin presets), so on the stock cage the only safe kiosk is one without Xwayland.
# Here cage 0.2.1 is built from source with the two missing lines; with it in place Xwayland comes back and plugin
# windows (the TONE3000 rig, the − / + / Back bar) work under Wayland. Without it Xwayland is put aside (dpkg-divert;
# never `apt remove`: cage depends on xwayland and apt would take the compositor with it).
CAGE_VERSION="0.2.1"
CAGE_PATCH="soundjam1"
CAGE_STAMP=/usr/local/share/soundjam/cage.version
build_cage() {
    local cache=/var/cache/soundjam/cage src="" blog=/var/cache/soundjam/cage-build.log
    if [ -x /usr/local/bin/cage ] && [ "$(cat "$CAGE_STAMP" 2>/dev/null)" = "$CAGE_VERSION-$CAGE_PATCH" ]; then
        log "cage $CAGE_VERSION-$CAGE_PATCH (XWayland fix) already built"; return 0
    fi
    if [ "$SKIP_APT" -eq 0 ]; then
        # shellcheck disable=SC2046
        $APT install -y --no-install-recommends $(filter_pkgs meson ninja-build pkg-config libwlroots-0.19-dev libwayland-dev wayland-protocols \
            libxkbcommon-dev libpixman-1-dev libxcb1-dev libxcb-composite0-dev libxcb-icccm4-dev libxcb-render0-dev libxcb-res0-dev \
            libxcb-xfixes0-dev libxcb-ewmh-dev libxcb-errors-dev libxcb-util-dev libxcb-xinput-dev libinput-dev libdrm-dev libegl1-mesa-dev \
            libgles-dev libseat-dev libdisplay-info-dev) >"$cache-apt.log" 2>&1 || warn "some cage build packages did not install (see $cache-apt.log)"
    fi
    # (a run that skipped apt still builds when the tools are already there: a build that failed once is retried every update)
    command -v meson >/dev/null 2>&1 && command -v ninja >/dev/null 2>&1 \
        || { warn "cage with the XWayland fix not built: meson / ninja are not installed yet (the next update with apt installs them)"; return 1; }
    pkg-config --exists wlroots-0.19 || { warn "no wlroots 0.19 headers (libwlroots-0.19-dev): the distro cage stays, plugin windows off under Cage"; return 1; }
    mkdir -p "$cache"
    src="$cache/cage-$CAGE_VERSION"
    if [ ! -f "$src/meson.build" ]; then
        log "fetching cage $CAGE_VERSION source"
        curl -fsSL --max-time 120 -o "$cache/cage.tar.gz" "https://github.com/cage-kiosk/cage/archive/refs/tags/v$CAGE_VERSION.tar.gz" \
            || { warn "cage source download failed (network?)"; return 1; }
        tar -xzf "$cache/cage.tar.gz" -C "$cache" || return 1
    fi
    python3 - "$src/xwayland.c" <<'PY' || { warn "the cage patch did not apply"; return 1; }
import sys, pathlib
p = pathlib.Path(sys.argv[1]); s = p.read_text()
tail = "\twl_list_remove(&xwayland_view->destroy.link);\n\twl_list_remove(&xwayland_view->request_fullscreen.link);\n\txwayland_view->xwayland_surface = NULL;\n"
fix = "\twl_list_remove(&xwayland_view->associate.link);\n\twl_list_remove(&xwayland_view->dissociate.link);\n"
if fix in s: sys.exit(0)
if s.count(tail) != 1: print("anchor not found"); sys.exit(1)
p.write_text(s.replace(tail, fix + tail)); print("patched")
PY
    log "building cage $CAGE_VERSION with the XWayland fix (log: $blog)"
    if ! ( cd "$src" && rm -rf build && { meson setup build --prefix=/usr/local -Dxwayland=enabled -Dman-pages=disabled \
           || meson setup build --prefix=/usr/local; } && ninja -C build && ninja -C build install ) > "$blog" 2>&1; then
        warn "cage build failed (see $blog): the distro cage stays, plugin windows off under Cage"
        grep -i -m 3 "error" "$blog" | sed 's/^/    /' >&2
        return 1
    fi
    /usr/local/bin/cage -h >/dev/null 2>&1; rc=$?
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then                    # 0/1 = it ran and printed its usage; 126/127/139 = it did not
        warn "the built cage does not run (exit $rc); removed"; rm -f /usr/local/bin/cage; return 1
    fi
    mkdir -p "$(dirname "$CAGE_STAMP")"; echo "$CAGE_VERSION-$CAGE_PATCH" > "$CAGE_STAMP"
    log "cage $CAGE_VERSION-$CAGE_PATCH built: plugin windows work under Wayland again"
}
xwayland_aside() { dpkg-divert --list /usr/bin/Xwayland 2>/dev/null | grep -q soundjam; }
if [ "${BACKEND:-cage}" = "cage" ]; then
    build_cage || true
    if [ -x /usr/local/bin/cage ] && [ "$(cat "$CAGE_STAMP" 2>/dev/null)" = "$CAGE_VERSION-$CAGE_PATCH" ]; then
        if xwayland_aside; then
            log "Xwayland back: the fixed cage survives X windows"
            dpkg-divert --package soundjam --rename --remove /usr/bin/Xwayland >/dev/null 2>&1 || true
        fi
    elif [ -x /usr/bin/Xwayland ] && ! xwayland_aside; then
        log "putting Xwayland aside: no X windows on the stock Cage (they crash it)"
        dpkg-divert --package soundjam --divert /usr/bin/Xwayland.soundjam-off --rename --add /usr/bin/Xwayland >/dev/null 2>&1 \
            || warn "could not put Xwayland aside - plugin presets may still crash the screen"
    fi
elif xwayland_aside; then
    dpkg-divert --package soundjam --rename --remove /usr/bin/Xwayland >/dev/null 2>&1 || true
fi
# the compositor itself must be there (an earlier update removed xwayland with apt, which can take cage along)
if [ "${BACKEND:-cage}" = "cage" ] && ! command -v cage >/dev/null 2>&1 && [ "$SKIP_APT" -eq 0 ]; then
    warn "cage (the Wayland kiosk compositor) is missing - installing it again"
    $APT install -y --no-install-recommends cage || warn "cage could not be installed: the screen cannot start (network? then: sudo apt install cage)"
    if [ -x /usr/bin/Xwayland ] && ! dpkg-divert --list /usr/bin/Xwayland 2>/dev/null | grep -q soundjam; then
        dpkg-divert --package soundjam --divert /usr/bin/Xwayland.soundjam-off --rename --add /usr/bin/Xwayland >/dev/null 2>&1 || true
    fi
fi
# self-healing state (app/recovery.py): the crash handler (root) and the app (kiosk user) both write here
install -d -m 775 -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" /var/lib/soundjam/recovery
chown -R "$SOUNDJAM_USER" /var/lib/soundjam/recovery 2>/dev/null || true
# the journal stays across reboots (the crash report and the shared reports read the previous boot) and is capped
mkdir -p /etc/systemd/journald.conf.d
if ! cmp -s <(printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\nRuntimeMaxUse=64M\n') /etc/systemd/journald.conf.d/soundjam.conf 2>/dev/null; then
    printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\nRuntimeMaxUse=64M\n' > /etc/systemd/journald.conf.d/soundjam.conf
    mkdir -p /var/log/journal
    systemctl restart systemd-journald >/dev/null 2>&1 || true
fi
# console logins: by default the text consoles (Ctrl+Alt+F2.., and the crash screen on tty1) log the SoundJam
# user in by themselves and sudo asks no password - a single-user instrument; --keep-passwords keeps Ubuntu's defaults
AUTOLOGIN=""; [ "$KEEP_PASSWORDS" -eq 0 ] && AUTOLOGIN="--autologin $SOUNDJAM_USER -o '-p -f -- \\\\u'" || AUTOLOGIN="-o '-p -- \\\\u'"
mkdir -p /etc/systemd/system/getty@.service.d /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@.service.d/soundjam.conf <<EOT
# SoundJam: console login (setup.sh --keep-passwords restores Ubuntu's prompt)
[Service]
ExecStart=
ExecStart=-/sbin/agetty $AUTOLOGIN --noclear - \$TERM
EOT
cat > /etc/systemd/system/getty@tty1.service.d/soundjam.conf <<EOT
# SoundJam: getty@tty1 is disabled at boot (the kiosk owns tty1) and only started by soundjam-kiosk-failed;
# it then shows the crash report written to /run/soundjam/issue above the prompt.
[Service]
ExecStart=
ExecStart=-/sbin/agetty $AUTOLOGIN --issue-file /run/soundjam/issue - \$TERM
EOT
if [ "$KEEP_PASSWORDS" -eq 0 ]; then
    printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$SOUNDJAM_USER" > /etc/sudoers.d/soundjam-nopasswd
    chmod 440 /etc/sudoers.d/soundjam-nopasswd
    visudo -cf /etc/sudoers.d/soundjam-nopasswd >/dev/null 2>&1 || { rm -f /etc/sudoers.d/soundjam-nopasswd; warn "sudoers entry rejected by visudo - sudo keeps asking for a password"; }
else
    rm -f /etc/sudoers.d/soundjam-nopasswd
fi
systemctl daemon-reload
systemctl set-default graphical.target >/dev/null 2>&1 || true
systemctl enable soundjam-kiosk.service >/dev/null
# plymouth/getty must not fight for tty1
systemctl disable getty@tty1.service >/dev/null 2>&1 || true

# ----------------------------------------------------------------------------- network: ssh, name, share, git push deploy
log "ssh + $(hostname).local"
systemctl enable --now ssh >/dev/null 2>&1 || systemctl enable --now sshd >/dev/null 2>&1 || true
# Ubuntu Server holds the boot (and the splash) up to 2 minutes until *every* configured network port is up,
# so an unplugged Ethernet socket makes the instrument boot slowly. One port up, or 15 s, is enough here.
if [ -x /usr/lib/systemd/systemd-networkd-wait-online ]; then
    mkdir -p /etc/systemd/system/systemd-networkd-wait-online.service.d
    printf '# SoundJam: do not wait 2 minutes for an unplugged network cable\n[Service]\nExecStart=\nExecStart=/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=15\n' \
        > /etc/systemd/system/systemd-networkd-wait-online.service.d/soundjam.conf
    systemctl daemon-reload
fi
systemctl enable --now avahi-daemon >/dev/null 2>&1 || true
if [ "$WITH_SHARE" -eq 1 ] && command -v smbd >/dev/null 2>&1; then
    log "network share \\\\$(hostname)\\SoundJam -> $LIBRARY_DIR  (user $SOUNDJAM_USER)"
    [ -f /etc/samba/smb.conf.soundjam-orig ] || cp /etc/samba/smb.conf /etc/samba/smb.conf.soundjam-orig 2>/dev/null || true
    sed "s|@LIBRARY_DIR@|$LIBRARY_DIR|g; s/@SOUNDJAM_USER@/$SOUNDJAM_USER/g; s/@HOSTNAME@/$(hostname)/g" \
        "$SRC_DIR/config/smb.conf" > /etc/samba/smb.conf
    printf '%s\n%s\n' "$SMB_PASSWORD" "$SMB_PASSWORD" | smbpasswd -s -a "$SOUNDJAM_USER" >/dev/null 2>&1 || warn "smbpasswd failed"
    systemctl enable --now smbd nmbd >/dev/null 2>&1 || systemctl enable --now smb nmb >/dev/null 2>&1 || true
    systemctl enable --now wsdd >/dev/null 2>&1 || true
fi
if [ -d "$SRC_DIR/.git" ]; then
    # `git push nuc main` from the PC lands here and redeploys (post-receive -> soundjam-update --no-pull)
    OWNER="$(stat -c %U "$SRC_DIR")"
    sudo -u "$OWNER" -H git -C "$SRC_DIR" config receive.denyCurrentBranch updateInstead 2>/dev/null || true
    cat > "$SRC_DIR/.git/hooks/post-receive" <<'HOOKEOF'
#!/usr/bin/env bash
# Written by SoundJam setup.sh: after `git push nuc main` from your PC, reinstall and restart the screen.
echo "SoundJam: deploying the pushed version in the background (log: /var/log/soundjam-update.log)"
nohup sudo -n /usr/local/bin/soundjam-update --no-pull >/dev/null 2>&1 &
HOOKEOF
    chmod 755 "$SRC_DIR/.git/hooks/post-receive"; chown "$OWNER:$OWNER" "$SRC_DIR/.git/hooks/post-receive"
fi

# ----------------------------------------------------------------------------- optional kits
if [ "$DOWNLOAD_KITS" -eq 1 ]; then
    log "downloading free kits (this takes a while)"
    as_user bash "$INSTALL_DIR/scripts/get-kits.sh" --all || warn "kit download had errors (re-run scripts/get-kits.sh later)"
fi

# ----------------------------------------------------------------------------- done
cat <<EOF

$(printf '\033[1;32m')SoundJam installed.$(printf '\033[0m')

  App:        $INSTALL_DIR          (user: $SOUNDJAM_USER)   $VER
  Library:    $LIBRARY_DIR   Drums / Keys / Guitar / Plugins - drop folders in, presets appear
  Share:      \\\\$(hostname)\\SoundJam  (Windows Explorer; user $SOUNDJAM_USER, password: $([ "$WITH_SHARE" -eq 1 ] && echo "$SMB_PASSWORD" || echo "share disabled"))
  SSH:        ssh $SOUNDJAM_USER@$(hostname).local   $(hostname -I 2>/dev/null | awk '{print "("$1")"}')
  Presets:    $HOME_DIR/.config/soundjam/kits.json
  Chains:     $HOME_DIR/.config/soundjam/chains/   (effects + guitar rigs, generated)
  Kiosk:      systemctl status soundjam-kiosk      | journalctl -u soundjam-kiosk -f
  Helper:     soundjam status | logs | restart | hw | test | library | usb | update
  Update:     Settings -> Update on the screen, or  soundjam update  (git pull + reinstall + restart)
              or from your PC:  git push nuc main   (nuc = ssh://$SOUNDJAM_USER@$(hostname).local$SRC_DIR)

Next:
  1. Plug in the Titan 50 (USB) and the touch panel, then:   sudo reboot
  2. The UI appears on the panel; tap a kit. "GM Studio Kit" works with nothing downloaded.
  3. Run  soundjam hw  over SSH to see what audio/MIDI/touch devices Linux detected.
EOF
