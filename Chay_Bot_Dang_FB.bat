@echo off
chcp 65001 >nul
title Bot Telegram -> Dang / Hen Gio Facebook Reels
cd /d "%~dp0"

call "%~dp0Chay_Tool.bat" --setup-only
if errorlevel 1 exit /b 1

echo ====================================================================
echo   BOT TELEGRAM -^> FACEBOOK REELS (CHON VIDEO ^& HEN GIO DANG)
echo   - Mo Telegram, bam nut duoi video ban muon dang len Facebook.
echo   - Giu cua so nay mo khi ban dang duyet video. Nhan Ctrl+C de tat.
echo ====================================================================
echo.
".venv\Scripts\python.exe" telegram_fb_bot.py
echo.
pause
