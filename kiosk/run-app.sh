#!/usr/bin/env bash
# Runs the SoundJam UI with the right interpreter (apt PySide6 or the pip venv).
set -u
APP_DIR="${APP_DIR:-/opt/soundjam}"
# Prefer the venv, but only if it can actually import Qt; a half-made venv must not hide a working system Python.
PY=""
for cand in "$APP_DIR/venv/bin/python3" "${PYTHON:-python3}"; do
    if [ -x "$cand" ] || command -v "$cand" >/dev/null 2>&1; then
        if "$cand" -c "import PySide6.QtWidgets" >/dev/null 2>&1; then PY="$cand"; break; fi
    fi
done
if [ -z "$PY" ]; then
    # nothing works: run the system Python anyway so the traceback lands in the log (soundjam errors / doctor)
    PY="${PYTHON:-python3}"
    echo "run-app.sh: no Python with PySide6 found (venv: $APP_DIR/venv, system: $(command -v "$PY" || echo none))" >&2
    echo "run-app.sh: fix: sudo apt install python3-pyside6.qtcore python3-pyside6.qtgui python3-pyside6.qtwidgets python3-rtmidi python3-psutil" >&2
fi
cd "$APP_DIR/app" || exit 1
# On the Wayland kiosk (Cage) nothing of ours may speak X11: Cage 0.2.1 dies with an assertion as soon as an X
# window goes away (seen twice on the NUC). Without DISPLAY no program the app starts can reach XWayland, so it
# never even starts. Plugin windows therefore need the X11 kiosk (openbox); the app says so.
# ...unless the cage in use is the one setup.sh built with the XWayland fix: then X windows (plugin UIs, the plugin
# bar) are fine and DISPLAY stays.
if [ "${XDG_SESSION_TYPE:-}" = "wayland" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    if ! { [ -f /usr/local/share/soundjam/cage.version ] && [ "$(command -v cage 2>/dev/null)" = "/usr/local/bin/cage" ]; }; then
        unset DISPLAY XAUTHORITY
    fi
fi
export NO_AT_BRIDGE=1 QT_ACCESSIBILITY=0          # no accessibility bus: nothing to gain, one X-capable helper less
# The splash picture first (a tiny program, up within a second of the compositor), then the app, which ends it
# once its own window shows. PRESPLASH=0 in /etc/soundjam/kiosk.conf turns it off.
[ -r /etc/soundjam/kiosk.conf ] && . /etc/soundjam/kiosk.conf
case " $* " in
    *" --windowed "*|*" --screenshot "*) ;;
    *)
        if [ "${PRESPLASH:-1}" = "1" ] && [ -f presplash.py ]; then
            "$PY" presplash.py >/dev/null 2>&1 &
            export SOUNDJAM_PRESPLASH_PID=$!
        fi ;;
esac
exec "$PY" main.py "$@"
