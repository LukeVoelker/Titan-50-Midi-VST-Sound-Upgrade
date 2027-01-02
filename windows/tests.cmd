@echo off
rem The SoundJam test suites on this PC (offscreen Qt, demo mode).
set "ROOT=%~dp0.."
set "PY=%ROOT%\venv-win\Scripts\python.exe"
if not exist "%PY%" ( echo venv-win is missing - see SoundJam.cmd & pause & exit /b 1 )
set SOUNDJAM_DEMO=1
set QT_QPA_PLATFORM=offscreen
set PYTHONIOENCODING=utf-8
cd /d "%ROOT%"
"%PY%" -m unittest tests.test_midi_router tests.test_engine_and_pipewire tests.test_theory_and_fxchain tests.test_looper tests.test_tracks tests.test_tracks_session tests.test_health tests.test_reports tests.test_recovery tests.test_wifi tests.test_jobs tests.test_ui_window tests.test_ui_actions tests.test_ui_fit %*
