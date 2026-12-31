#!/usr/bin/env bash
# =============================================================================
#  SoundJam installer - Debian 12 (bookworm) / Ubuntu Server 22.04-24.04, x86_64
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
#    --skip-apt         do not run apt (re-run config steps only)
#  Re-running is safe: every step is idempotent.
# =============================================================================
set -euo pipefail

SOUNDJAM_USER="${SOUNDJAM_USER:-${SUDO_USER:-soundjam}}"
INSTALL_DIR="${INSTALL_DIR:-/opt/soundjam}"
BACKEND="${BACKEND:-cage}"
WITH_CARLA=1
DOWNLOAD_KITS=0
VIDEO_MODE=""
KERNEL_TUNE=1
SKIP_APT=0
SPLASH=1

while [ $# -gt 0 ]; do
    case "$1" in
        --user) SOUNDJAM_USER="$2"; shift 2 ;;
        --x11|--openbox) BACKEND=openbox; shift ;;
        --no-carla) WITH_CARLA=0; shift ;;
        --download-kits) DOWNLOAD_KITS=1; shift ;;
        --video-mode) VIDEO_MODE="$2"; shift 2 ;;
        --no-kernel-tune) KERNEL_TUNE=0; shift ;;
        --no-splash) SPLASH=0; shift ;;
        --skip-apt) SKIP_APT=1; shift ;;
        -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
log()  { printf '\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m  ! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo $0"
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
for grp in audio video input render plugdev dialout tty; do
    getent group "$grp" >/dev/null && usermod -aG "$grp" "$SOUNDJAM_USER"
done

# ----------------------------------------------------------------------------- packages
pkg_available() { apt-cache show "$1" >/dev/null 2>&1; }
filter_pkgs() {       # drop names this distro does not have, warn about them
    local out=()
    for p in "$@"; do
        if pkg_available "$p"; then out+=("$p"); else warn "package not available here, skipping: $p"; fi
    done
    echo "${out[@]:-}"
}

if [ "$SKIP_APT" -eq 0 ]; then
    log "apt update"
    apt-get update -qq

    BASE="sudo curl ca-certificates unzip p7zip-full git rsync python3 python3-venv python3-pip
          dbus-user-session libpam-systemd rtkit alsa-utils fonts-dejavu-core earlyoom lilv-utils
          usbutils libinput-tools"
    PIPEWIRE="pipewire pipewire-bin pipewire-audio pipewire-alsa pipewire-pulse pipewire-jack wireplumber"
    ENGINES="sfizz drumgizmo fluidsynth fluid-soundfont-gm"
    PYQT="python3-pyside6.qtcore python3-pyside6.qtgui python3-pyside6.qtwidgets python3-rtmidi python3-psutil"
    # JUCE plugins (Omni-84, TONE3000, Decent Sampler) dlopen these even headless; both the Debian 12 and the
    # Ubuntu 24.04 (t64) names are listed, filter_pkgs keeps the ones this release has
    CARLA="carla liblo7 libfreetype6 libxcursor1 libxinerama1 libxrandr2 libcurl4 libcurl4t64 libasound2 libasound2t64"
    PLUGINS="avldrums.lv2 guitarix-lv2 calf-plugins dragonfly-reverb x42-plugins zam-plugins lsp-plugins-lv2
             setbfree zynaddsubfx-lv2 amsynth helm synthv1-lv2 samplv1-lv2 mda-lv2 swh-lv2"
    if [ "$BACKEND" = "cage" ]; then
        KIOSK="cage qt6-wayland libgl1-mesa-dri libegl1 libgles2 libxkbcommon0 xwayland"
    else
        KIOSK="xserver-xorg-core xserver-xorg-input-libinput xserver-xorg-video-intel xinit openbox unclutter
               x11-xserver-utils libgl1-mesa-dri"
    fi
    POLKIT="polkitd"; pkg_available polkitd || POLKIT="policykit-1"
    [ "$SPLASH" -eq 1 ] && BASE="$BASE plymouth plymouth-themes"
    BASE="$BASE ffmpeg"     # converts a startup song in m4a/aac to flac for pw-play

    # shellcheck disable=SC2086
    PKGS="$(filter_pkgs $BASE $PIPEWIRE $ENGINES $PYQT $KIOSK $POLKIT)"
    if [ "$WITH_CARLA" -eq 1 ]; then
        # shellcheck disable=SC2086
        PKGS="$PKGS $(filter_pkgs $CARLA $PLUGINS)"
    fi
    log "installing packages"
    # shellcheck disable=SC2086
    apt-get install -y --no-install-recommends $PKGS
    # pipewire-jack's recommends include the libjack shim config; make sure the shim exists
    apt-get install -y pipewire-jack >/dev/null 2>&1 || true
fi

# ----------------------------------------------------------------------------- app files
log "installing SoundJam to $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
if [ "$(readlink -f "$SRC_DIR")" != "$(readlink -f "$INSTALL_DIR")" ]; then
    rsync -a --delete --exclude .git --exclude venv --exclude '__pycache__' --exclude '*.png' --exclude vendor \
          "$SRC_DIR/" "$INSTALL_DIR/"
fi
chmod +x "$INSTALL_DIR"/kiosk/soundjam-kiosk "$INSTALL_DIR"/kiosk/run-app.sh "$INSTALL_DIR"/kiosk/xinitrc \
         "$INSTALL_DIR"/kiosk/openbox-autostart "$INSTALL_DIR"/scripts/* "$INSTALL_DIR"/setup.sh \
         "$INSTALL_DIR"/app/main.py 2>/dev/null || true
chown -R "$SOUNDJAM_USER:$SOUNDJAM_USER" "$INSTALL_DIR"
ln -sf "$INSTALL_DIR/kiosk/soundjam-kiosk" /usr/local/bin/soundjam-kiosk
ln -sf "$INSTALL_DIR/scripts/soundjam" /usr/local/bin/soundjam
# touch calibration: the UI calls this root helper through sudo (no password) to write the udev matrix
install -m 755 "$SRC_DIR/kiosk/soundjam-touchcal" /usr/local/bin/soundjam-touchcal
printf '%s ALL=(root) NOPASSWD: /usr/local/bin/soundjam-touchcal\n' "$SOUNDJAM_USER" > /etc/sudoers.d/soundjam-touchcal
chmod 440 /etc/sudoers.d/soundjam-touchcal

# PySide6: apt first, pip venv as fallback
if ! sudo -u "$SOUNDJAM_USER" python3 -c "import PySide6.QtWidgets, rtmidi, psutil" >/dev/null 2>&1; then
    warn "python3-pyside6 / python3-rtmidi not usable from apt - creating a pip venv (needs internet, ~150 MB)"
    apt-get install -y --no-install-recommends python3-dev build-essential libasound2-dev libjack-jackd2-dev \
        libxkbcommon0 libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libxcb-xkb1 libxcb-render-util0 \
        libwayland-egl1 libfontconfig1 libdbus-1-3 libglib2.0-0 2>/dev/null || true
    sudo -u "$SOUNDJAM_USER" python3 -m venv --system-site-packages "$INSTALL_DIR/venv"
    sudo -u "$SOUNDJAM_USER" "$INSTALL_DIR/venv/bin/pip" install --quiet --upgrade pip
    sudo -u "$SOUNDJAM_USER" "$INSTALL_DIR/venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"
fi

# ----------------------------------------------------------------------------- PipeWire JACK shim
log "enabling the PipeWire JACK library system-wide"
JACK_CONF_SRC="$(ls /usr/share/doc/pipewire/examples/ld.so.conf.d/pipewire-jack-*.conf 2>/dev/null | head -n1 || true)"
if [ -n "$JACK_CONF_SRC" ]; then
    cp "$JACK_CONF_SRC" /etc/ld.so.conf.d/
else
    JACK_DIR="$(dirname "$(dpkg -L pipewire-jack 2>/dev/null | grep '/jack/libjack.so.0$' | head -n1)" 2>/dev/null || true)"
    [ -n "$JACK_DIR" ] && echo "$JACK_DIR" > /etc/ld.so.conf.d/pipewire-jack.conf
fi
ldconfig

# ----------------------------------------------------------------------------- real-time + kernel
log "real-time limits, sysctl, CPU governor, earlyoom"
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
    PARAMS="threadirqs usbcore.autosuspend=-1 quiet loglevel=3 vt.global_cursor_default=0 mitigations=off"
    [ "$SPLASH" -eq 1 ] && PARAMS="$PARAMS splash"
    [ -n "$VIDEO_MODE" ] && PARAMS="$PARAMS video=HDMI-A-1:$VIDEO_MODE"
    CUR="$(grep -E '^GRUB_CMDLINE_LINUX_DEFAULT=' /etc/default/grub | sed -E 's/^[^=]*="?//; s/"$//' || true)"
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
    grep -q '^GRUB_TIMEOUT=' /etc/default/grub && sed -i -E 's/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=1/' /etc/default/grub \
        || echo 'GRUB_TIMEOUT=1' >> /etc/default/grub
    update-grub >/dev/null 2>&1 || warn "update-grub failed (not a GRUB system?)"
fi

# ----------------------------------------------------------------------------- boot splash
if [ "$SPLASH" -eq 1 ] && command -v plymouth-set-default-theme >/dev/null 2>&1; then
    log "Plymouth boot splash (SoundJam logo + loading bar)"
    mkdir -p /usr/share/plymouth/themes/soundjam
    cp "$SRC_DIR/config/plymouth/soundjam/"* /usr/share/plymouth/themes/soundjam/
    cp "$SRC_DIR/app/assets/splash.png" /usr/share/plymouth/themes/soundjam/splash.png
    plymouth-set-default-theme -R soundjam >/dev/null 2>&1 || warn "plymouth-set-default-theme failed (initramfs?)"
fi

# ----------------------------------------------------------------------------- per-user audio config
log "PipeWire / WirePlumber tuning for $SOUNDJAM_USER"
as_user() { sudo -u "$SOUNDJAM_USER" -H "$@"; }
as_user mkdir -p "$HOME_DIR/.config/pipewire/pipewire.conf.d" "$HOME_DIR/.config/soundjam/chains" \
                 "$HOME_DIR/drumkits" "$HOME_DIR/instruments" "$HOME_DIR/chains"
install -o "$SOUNDJAM_USER" -g "$SOUNDJAM_USER" -m 644 "$SRC_DIR/config/pipewire/99-soundjam.conf" \
        "$HOME_DIR/.config/pipewire/pipewire.conf.d/99-soundjam.conf"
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

# ----------------------------------------------------------------------------- vendor plugins
# Anything dropped into vendor/<Name>/ with the vendor's own per-user install.sh (e.g. the
# Omni-84 Omnichord plugin, see vendor/README.md) is installed for the SoundJam user.
for v in "$SRC_DIR"/vendor/*/; do
    [ -d "$v" ] || continue
    case "$(basename "$v")" in libraries|README*) continue ;; esac
    log "installing vendor plugin $(basename "$v")"
    as_user env SRC_DIR="$SRC_DIR" APP_DIR="$INSTALL_DIR" bash "$INSTALL_DIR/scripts/get-kits.sh" --vendor "${v%/}" \
        || warn "vendor install failed for $v (re-run: soundjam kits --vendor <folder>)"
done
# Sample libraries (Pianobook / Kontakt / Logic folders) in vendor/libraries/ become SFZ presets
if [ -d "$SRC_DIR/vendor/libraries" ] && [ -n "$(ls -A "$SRC_DIR/vendor/libraries" 2>/dev/null)" ]; then
    log "importing sample libraries from vendor/libraries"
    as_user "$PYBIN" "$INSTALL_DIR/scripts/import-library.py" "$SRC_DIR/vendor/libraries" \
        --kits "$HOME_DIR/.config/soundjam/kits.json" || warn "library import had errors (re-run: soundjam import <folder>)"
fi
# user services start at boot even before the kiosk session is up
loginctl enable-linger "$SOUNDJAM_USER" >/dev/null 2>&1 || true
if [ -d "/run/user/$USER_UID" ]; then
    as_user env XDG_RUNTIME_DIR="/run/user/$USER_UID" systemctl --user enable --now pipewire.socket pipewire-pulse.socket wireplumber.service >/dev/null 2>&1 || true
    as_user env XDG_RUNTIME_DIR="/run/user/$USER_UID" systemctl --user restart pipewire pipewire-pulse wireplumber >/dev/null 2>&1 || true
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
sed -i -E "s/^BACKEND=.*/BACKEND=$BACKEND/; s|^APP_DIR=.*|APP_DIR=$INSTALL_DIR|" /etc/soundjam/kiosk.conf
grep -q '^SRC_DIR=' /etc/soundjam/kiosk.conf && sed -i -E "s|^SRC_DIR=.*|SRC_DIR=$SRC_DIR|" /etc/soundjam/kiosk.conf \
    || printf '\n# source checkout used by `soundjam update`\nSRC_DIR=%s\n' "$SRC_DIR" >> /etc/soundjam/kiosk.conf
SESSION_TYPE=wayland; [ "$BACKEND" = "openbox" ] && SESSION_TYPE=x11
sed "s/@SOUNDJAM_USER@/$SOUNDJAM_USER/g; s/@SESSION_TYPE@/$SESSION_TYPE/g" \
    "$SRC_DIR/systemd/soundjam-kiosk.service" > /etc/systemd/system/soundjam-kiosk.service
if [ "$BACKEND" = "openbox" ] && [ -d /etc/X11 ]; then
    printf 'allowed_users=anybody\nneeds_root_rights=yes\n' > /etc/X11/Xwrapper.config
fi
systemctl daemon-reload
systemctl set-default graphical.target >/dev/null 2>&1 || true
systemctl enable soundjam-kiosk.service >/dev/null
# plymouth/getty must not fight for tty1
systemctl disable getty@tty1.service >/dev/null 2>&1 || true

# ----------------------------------------------------------------------------- optional kits
if [ "$DOWNLOAD_KITS" -eq 1 ]; then
    log "downloading free kits (this takes a while)"
    as_user bash "$INSTALL_DIR/scripts/get-kits.sh" --all || warn "kit download had errors (re-run scripts/get-kits.sh later)"
fi

# ----------------------------------------------------------------------------- done
cat <<EOF

$(printf '\033[1;32m')SoundJam installed.$(printf '\033[0m')

  App:        $INSTALL_DIR          (user: $SOUNDJAM_USER)
  Presets:    $HOME_DIR/.config/soundjam/kits.json
  Chains:     $HOME_DIR/.config/soundjam/chains/   (effects + guitar rigs, generated)
  Kits:       $HOME_DIR/drumkits/                (scripts/get-kits.sh downloads free ones)
  Plugins:    vendor/<Name>/install.sh            (Omni-84 etc.: soundjam kits --omni84)
  Kiosk:      systemctl status soundjam-kiosk      | journalctl -u soundjam-kiosk -f
  Helper:     soundjam status | soundjam logs | soundjam restart | soundjam hw | soundjam test

Next:
  1. Plug in the Titan 50 (USB) and the touch panel, then:   sudo reboot
  2. The UI appears on the panel; tap a kit. "GM Studio Kit" works with nothing downloaded.
  3. Run  soundjam hw  over SSH to see what audio/MIDI/touch devices Linux detected.
EOF
