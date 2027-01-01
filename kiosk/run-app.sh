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
# PRESPLASH=1 in /etc/soundjam/kiosk.conf: the splash picture first (a tiny program, up within a second), then
# the app, which ends it once its own window shows. Off by default: a second window that comes and goes before
# the app is one more thing for the compositor to get wrong (touch went missing once after it was introduced).
[ -r /etc/soundjam/kiosk.conf ] && . /etc/soundjam/kiosk.conf
case " $* " in
    *" --windowed "*|*" --screenshot "*) ;;
    *)
        if [ "${PRESPLASH:-0}" = "1" ] && [ -f presplash.py ]; then
            "$PY" presplash.py >/dev/null 2>&1 &
            export SOUNDJAM_PRESPLASH_PID=$!
        fi ;;
esac
exec "$PY" main.py "$@"
