@echo off
chcp 65001 >nul
title Auto News Video - Chay Tu Dong Theo Lich
cd /d "%~dp0"

call "%~dp0Chay_Tool.bat" --setup-only
if errorlevel 1 exit /b 1

echo ====================================================================
echo   CHE DO CHAY TU DONG THEO LICH HANG NGAY (APScheduler)
echo   - Giu cua so nay mo de tool tu dong chay dung gio.
echo   - Nhan Ctrl+C de dung chuong trinh.
echo ====================================================================
echo.
".venv\Scripts\python.exe" main.py

echo.
pause
