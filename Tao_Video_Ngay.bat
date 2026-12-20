@echo off
chcp 65001 >nul
title Tao Video Tin Tuc Ngay
cd /d "%~dp0"

call "%~dp0Chay_Tool.bat" --setup-only
if errorlevel 1 exit /b 1

echo ====================================================================
echo   DANG TAO NGAY 1 VIDEO TIN TUC 9:16 (CHI LUU VAO THU MUC OUTPUT)
echo ====================================================================
echo.
".venv\Scripts\python.exe" main.py --now --no-upload

if not errorlevel 1 (
    echo.
    echo [THANH CONG] Da xong! Dang mo thu muc output...
    if exist "%~dp0output" start "" explorer "%~dp0output"
) else (
    echo.
    echo [LOI] Co loi xay ra trong qua trinh tao video. Hay xem log o tren.
)

echo.
pause
