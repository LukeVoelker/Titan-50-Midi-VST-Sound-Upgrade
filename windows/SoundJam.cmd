@echo off
rem SoundJam on this PC, in demo mode (fake audio and MIDI): the whole touch UI in a window.
rem The taskbar shortcut (windows/make-shortcut.ps1) starts the same without a console window.
set "ROOT=%~dp0.."
set "PY=%ROOT%\venv-win\Scripts\python.exe"
if not exist "%PY%" (
    echo The demo's Python environment is missing: run  python -m venv venv-win  and  venv-win\Scripts\pip install PySide6-Essentials psutil numpy scipy  in %ROOT%
    pause
    exit /b 1
)
set PYTHONIOENCODING=utf-8
cd /d "%ROOT%\app"
"%PY%" main.py --demo --windowed --no-splash %*
