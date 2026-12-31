#!/usr/bin/env bash
# SoundJam hardware check: what did Linux detect? Run over SSH:  soundjam hw
# Class-compliant USB audio/MIDI (Titan 50, most guitar interfaces) uses the kernel's
# built-in snd-usb-audio driver - nothing to download. USB HID touch panels use hid-multitouch.
set -u
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
    exec sudo -u "$SUDO_USER" -H env XDG_RUNTIME_DIR="/run/user/$(id -u "$SUDO_USER")" "$0" "$@"
fi
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
hr() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
ok() { printf '  \033[1;32m[ok]\033[0m %s\n' "$*"; }
bad() { printf '  \033[1;31m[--]\033[0m %s\n' "$*"; }

hr "System"
echo "  $(uname -srm)   RAM: $(free -m | awk '/Mem:/ {print $2 " MB total, " $7 " MB available"}')"
echo "  governor: $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo n/a)   rt limit: $(ulimit -r)   memlock: $(ulimit -l)"
grep -q threadirqs /proc/cmdline && ok "threadirqs on" || bad "threadirqs not in kernel cmdline"

hr "USB devices"
lsusb 2>/dev/null | sed 's/^/  /' || echo "  (lsusb missing: apt install usbutils)"

hr "ALSA sound cards (kernel drivers)"
aplay -l 2>/dev/null | grep -E '^card' | sed 's/^/  out: /' || echo "  no playback devices"
arecord -l 2>/dev/null | grep -E '^card' | sed 's/^/  in:  /' || echo "  no capture devices"
grep -qi -E 'simmons|titan' /proc/asound/cards 2>/dev/null && ok "Titan 50 USB audio detected" || bad "Titan 50 USB audio not detected (powered on? cable?)"

hr "MIDI (ALSA sequencer)"
aconnect -l 2>/dev/null | grep -E '^client' | grep -v -E 'System|Midi Through|SoundJam' | sed 's/^/  /' || echo "  no MIDI devices"
aconnect -l 2>/dev/null | grep -q -i -E 'titan|simmons' && ok "Titan 50 MIDI detected" || bad "Titan 50 MIDI not detected"
aconnect -l 2>/dev/null | grep -q 'SoundJam_MIDI_Out' && ok "SoundJam virtual port exists (app is running)" || echo "  (SoundJam app not running - no virtual port yet)"

hr "PipeWire"
if wpctl status >/dev/null 2>&1; then
    wpctl status 2>/dev/null | sed -n '/Audio/,/Video/p' | grep -E 'Sinks:|Sources:|^ *[│ ]*\*?[ ]*[0-9]+\.' | sed 's/^/  /'
    pw-metadata -n settings 0 2>/dev/null | grep -E 'clock\.(rate|quantum|force-quantum)' | sed 's/^/  /'
    pw-dump 2>/dev/null | grep -c '"PipeWire:Interface:Node"' | sed 's/^/  nodes: /'
    ok "PipeWire answering"
else
    bad "PipeWire not reachable for this user (systemctl --user status pipewire)"
fi
ls -l /usr/lib/x86_64-linux-gnu/libjack.so.0 2>/dev/null | grep -q pipewire && ok "JACK shim = PipeWire" \
    || { ldconfig -p | grep -q 'pipewire.*libjack' && ok "JACK shim = PipeWire (ldconfig)" || bad "libjack is not PipeWire's (sfizz/drumgizmo will not connect)"; }

hr "Touch screen / input"
if command -v libinput >/dev/null 2>&1 && [ -r /dev/input/event0 ]; then
    libinput list-devices 2>/dev/null | awk '/^Device:/{d=$0} /Capabilities:.*touch/{print "  " d " -> touch"}'
fi
grep -i -B1 -A4 -E 'touch|xiita|waveshare|ilitek|goodix|egalax' /proc/bus/input/devices 2>/dev/null | grep -E '^N: Name' | sed 's/^N: Name=/  /' | sort -u
grep -qi -E 'touch|ilitek|goodix|egalax|waveshare|xiita' /proc/bus/input/devices 2>/dev/null && ok "touchscreen present" || bad "no touchscreen found (USB cable of the panel plugged in?)"
for s in /sys/class/drm/card*-*/status; do printf '  display %s: %s\n' "$(basename "$(dirname "$s")")" "$(cat "$s")"; done 2>/dev/null

hr "Engines"
for b in sfizz_jack drumgizmo fluidsynth carla-single carla-rack lv2ls; do
    command -v "$b" >/dev/null && ok "$b" || bad "$b missing"
done
[ -f /usr/share/sounds/sf2/FluidR3_GM.sf2 ] && ok "FluidR3_GM.sf2 (GM Studio Kit + Keys presets work out of the box)" || bad "fluid-soundfont-gm missing"
ls "$HOME/.config/soundjam/chains/"*.carxp >/dev/null 2>&1 && ok "$(ls "$HOME"/.config/soundjam/chains/*.carxp | wc -l) effect/guitar chains generated" || bad "no chains yet (soundjam chains)"
echo
