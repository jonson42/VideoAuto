@echo off
chcp 65001 >nul
title Mo Auto News Video Studio
cd /d "%~dp0"

call "%~dp0Chay_Tool.bat" --setup-only
if errorlevel 1 (
    echo.
    echo [LOI] Khong the khoi tao moi truong Python.
    pause
    exit /b 1
)

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" gui_app.py
) else (
    start "" ".venv\Scripts\python.exe" gui_app.py
)
