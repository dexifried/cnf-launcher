@echo off
title CNF Launcher
cd /d "%~dp0"
python -I serve.py
if errorlevel 1 (
    echo.
    echo CNF Launcher exited with an error.
    pause
)
