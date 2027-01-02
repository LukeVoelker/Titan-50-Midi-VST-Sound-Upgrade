#!/usr/bin/env bash
# Run the SoundJam test suites on the device (unit + performance + end-to-end simulation
# against a fake PipeWire). Needs python3-pyside6 + python3-psutil (setup.sh installs them).
#   soundjam test            unit + performance (seconds)
#   soundjam test --sim      + full simulation (about a minute)
set -u
cd "$(dirname "$0")/.." || exit 1
PY=python3; [ -x venv/bin/python3 ] && PY=venv/bin/python3
export SOUNDJAM_CONFIG_DIR="${TMPDIR:-/tmp}/soundjam-test-config"
export QT_QPA_PLATFORM=offscreen
rm -rf "$SOUNDJAM_CONFIG_DIR"
"$PY" -m unittest tests.test_midi_router tests.test_engine_and_pipewire tests.test_performance tests.test_make_chains tests.test_make_sfz tests.test_theory_and_fxchain tests.test_calibration tests.test_carla_state tests.test_import_library tests.test_library tests.test_tone3000 tests.test_updates tests.test_looper tests.test_router_hooks tests.test_tuner tests.test_tracks tests.test_tracks_engine tests.test_tracks_client tests.test_tracks_session tests.test_ui_window tests.test_ui_fit tests.test_jobs tests.test_health tests.test_ui_actions tests.test_reports tests.test_recovery tests.test_wifi tests.test_fx_inserts tests.test_namlib || exit 1
if [ "${1:-}" = "--sim" ]; then
    "$PY" -m unittest -v tests.test_simulation
fi
