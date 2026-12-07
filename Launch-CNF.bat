@echo off
title CNF Launcher
cd /d "C:\Dev\Projects\cnf-launcher"
python -I serve.py
if errorlevel 1 (
    echo.
    echo CNF Launcher exited with an error.
    pause
)
