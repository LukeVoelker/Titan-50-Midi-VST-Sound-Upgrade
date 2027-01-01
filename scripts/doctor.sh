#!/usr/bin/env bash
# soundjam doctor - why does the screen not come up? One short report, made to be photographed.
# Safe to run while the kiosk is stopped (it runs the app off-screen for a few seconds).
#   bash /opt/soundjam/scripts/doctor.sh      or      soundjam doctor
set -u
APP_DIR="${APP_DIR:-/opt/soundjam}"
[ -r /etc/soundjam/kiosk.conf ] && . /etc/soundjam/kiosk.conf
# the same choice run-app.sh makes: the venv if it has Qt, else the system Python
PY="python3"
for cand in "$APP_DIR/venv/bin/python3" python3; do
    { [ -x "$cand" ] || command -v "$cand" >/dev/null 2>&1; } && "$cand" -c "import PySide6.QtWidgets" >/dev/null 2>&1 && { PY="$cand"; break; }
done
have() { command -v "$1" >/dev/null 2>&1; }
line() { printf '%s\n' "-----------------------------------------------------------------------------------------"; }

echo "== SoundJam doctor  $(date '+%F %T')   $(cat "$APP_DIR/VERSION" 2>/dev/null || echo 'no VERSION file')"
echo "   user $(id -un)  host $(hostname)  kernel $(uname -r)  $(grep -oE 'PRETTY_NAME="[^"]*"' /etc/os-release 2>/dev/null | cut -d'"' -f2)"
echo "   python: $PY ($("$PY" --version 2>&1))   venv: $([ -x "$APP_DIR/venv/bin/python3" ] && echo present || echo none)   backend: ${BACKEND:-cage}   cage: $(have cage && echo ok || echo MISSING)"
echo "   apt:    $(dpkg-query -W -f='${binary:Package} ${db:Status-Abbrev}\n' python3-pyside6.qtwidgets python3-rtmidi python3-psutil python3-numpy python3-scipy qt6-wayland pipewire-bin 2>&1 | awk '{printf "%s=%s  ", $1, ($2=="ii" ? "installed" : "MISSING")}')"
"$PY" - <<'PYEOF' 2>&1 | sed 's/^/   /'
import importlib, os, sys
for m in ("PySide6.QtCore", "PySide6.QtWidgets", "rtmidi", "psutil", "numpy", "scipy"):
    try:
        mod = importlib.import_module(m)
        extra = ""
        if m == "PySide6.QtCore":
            from PySide6.QtCore import QLibraryInfo, qVersion
            plat = os.path.join(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath), "platforms")
            have = sorted(f[4:-3] for f in os.listdir(plat)) if os.path.isdir(plat) else ["(no platforms dir: %s)" % plat]
            extra = "  Qt %s  platforms: %s" % (qVersion(), " ".join(have))
        print("import %-18s ok%s" % (m, extra))
    except Exception as e:  # noqa: BLE001
        print("import %-18s FAILED: %s: %s" % (m, type(e).__name__, str(e)[:120]))
PYEOF
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if have pw-dump && timeout 5 pw-dump >/dev/null 2>&1; then echo "   pipewire: answering"; else echo "   pipewire: NOT answering (XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR)"; fi
echo "   display: $(ls /sys/class/drm/ 2>/dev/null | grep -E '^card[0-9]+-' | while read -r c; do printf '%s=%s ' "${c#card?-}" "$(cat /sys/class/drm/$c/status 2>/dev/null)"; done)"

line; echo "== the app, run off-screen for 12 s (124 = it ran fine, so the problem is the compositor/Wayland side)"
LOG=/tmp/soundjam-doctor-app.log
if systemctl is-active --quiet soundjam-kiosk.service 2>/dev/null; then
    # a second copy would load the last kit again next to the live one (twice the RAM, doubled MIDI):
    # run it without a config dir, so nothing auto-loads and nothing is written
    ( cd "$APP_DIR/app" && QT_QPA_PLATFORM=offscreen SOUNDJAM_KIOSK=1 SOUNDJAM_CONFIG_DIR="$(mktemp -d)" \
      timeout 12 "$APP_DIR/kiosk/run-app.sh" --windowed --no-splash >"$LOG" 2>&1 )
else
    ( cd "$APP_DIR/app" && QT_QPA_PLATFORM=offscreen SOUNDJAM_KIOSK=1 timeout 12 "$APP_DIR/kiosk/run-app.sh" --windowed --no-splash >"$LOG" 2>&1 )
fi
rc=$?
case $rc in 124) why="ran fine until the timeout" ;; 139) why="SEGFAULT" ;; 134) why="ABORT" ;; 0) why="exited by itself" ;; *) why="exit code $rc" ;; esac
echo "   result: $rc ($why)   full log: $LOG"
grep -v -E ' (INFO|DEBUG) ' "$LOG" | grep -v '^$' | tail -n 12 | cut -c1-110 | sed 's/^/   /'

if have journalctl; then
    line; echo "== kernel: crashes (segfault/trap lines) this boot"
    journalctl -k -b --no-pager -o cat 2>/dev/null | grep -i -E 'segfault|general protection|trap |oom-kill|Out of memory' | tail -n 5 | cut -c1-110 | sed 's/^/   /'
    line; echo "== kiosk: what the compositor/app printed this boot (journalctl -t soundjam-kiosk; the unit itself only has systemd lines)"
    journalctl -b --no-pager -o cat -t soundjam-kiosk 2>/dev/null \
        | grep -v -E 'seatd.sock|Backend .seatd. failed|^$' | tail -n 14 | cut -c1-110 | sed 's/^/   /'
    echo "   service: $(systemctl is-active soundjam-kiosk.service 2>/dev/null), $(journalctl -u soundjam-kiosk.service -b --no-pager -o cat 2>/dev/null | grep -c 'Main process exited') exits this boot"
    line; echo "== other errors this boot (cage, wayland, drm, pipewire, python)"
    journalctl -b -p warning --no-pager -o short 2>/dev/null | grep -i -E 'cage|wayland|wlr|drm|i915|pipewire|wireplumber|python|Qt' \
        | grep -v -E 'soundjam-kiosk.service: (Main process|Failed|Scheduled)' | tail -n 8 | cut -c1-110 | sed 's/^/   /'
fi
line
echo "photograph everything above; then:  soundjam start   (or  sudo systemctl start soundjam-kiosk)"
