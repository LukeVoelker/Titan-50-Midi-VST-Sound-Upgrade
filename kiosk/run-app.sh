#!/usr/bin/env bash
# Runs the SoundJam UI with the right interpreter (apt PySide6 or the pip venv).
set -u
APP_DIR="${APP_DIR:-/opt/soundjam}"
if [ -x "$APP_DIR/venv/bin/python3" ]; then
    PYTHON="$APP_DIR/venv/bin/python3"
else
    PYTHON="${PYTHON:-python3}"
fi
cd "$APP_DIR/app" || exit 1
exec "$PYTHON" main.py "$@"
