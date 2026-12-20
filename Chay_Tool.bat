@echo off
chcp 65001 >nul
title Auto News Video Tool - Menu Chinh
cd /d "%~dp0"

call :ENSURE_VENV
if errorlevel 1 (
    echo.
    echo [LOI] Khong the khoi tao moi truong Python. Vui long kiem tra lai thong bao o tren.
    pause
    exit /b 1
)

if /i "%~1"=="--setup-only" exit /b 0

:MENU
cls
echo ====================================================================
echo         CONG CU TU DONG TONG HOP TIN TUC ^& DUNG VIDEO 9:16
echo ====================================================================
echo.
echo   [1] Mo GIAO DIEN APP (Dan Link / Tu quet RSS / Quan ly Video)
echo   [2] Tao ngay 1 video (CHI xuat ra thu muc output, KHONG dang)
echo   [3] Tao ngay 1 video (theo cau hinh auto_upload trong config.json)
echo   [4] Chay TU DONG theo lich hang ngay (APScheduler)
echo   [5] Mo file cau hinh config.json (dien API Key / Token / Lich)
echo   [6] Mo thu muc output (xem video da tao)
echo   [7] Cai dat / Cap nhat lai thu vien Python
echo   [8] Cai trinh duyet Playwright (chi can neu dang TikTok bang cookie)
echo   [0] Thoat
echo.
echo ====================================================================
set "CHOICE="
set /p "CHOICE=Nhap so (0-8) roi nhan Enter: "

if "%CHOICE%"=="1" goto RUN_GUI
if "%CHOICE%"=="2" goto RUN_NOW_NO_UPLOAD
if "%CHOICE%"=="3" goto RUN_NOW_CONFIG
if "%CHOICE%"=="4" goto RUN_SCHEDULER
if "%CHOICE%"=="5" goto OPEN_CONFIG
if "%CHOICE%"=="6" goto OPEN_OUTPUT
if "%CHOICE%"=="7" goto INSTALL_DEPS
if "%CHOICE%"=="8" goto INSTALL_PLAYWRIGHT
if "%CHOICE%"=="0" exit /b 0

echo.
echo Lua chon khong hop le! Vui long nhap tu 0 den 8.
ping -n 3 127.0.0.1 >nul
goto MENU

:RUN_GUI
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" gui_app.py
) else (
    start "" ".venv\Scripts\python.exe" gui_app.py
)
goto MENU

:RUN_NOW_NO_UPLOAD
echo.
echo [INFO] Dang chay tao 1 video (chi xuat ra thu muc output)...
echo.
".venv\Scripts\python.exe" main.py --now --no-upload
echo.
pause
goto MENU

:RUN_NOW_CONFIG
echo.
echo [INFO] Dang chay tao 1 video (theo cau hinh auto_upload trong config.json)...
echo.
".venv\Scripts\python.exe" main.py --now
echo.
pause
goto MENU

:RUN_SCHEDULER
echo.
echo [INFO] Dang khoi chay che do HEN GIO TU DONG hang ngay...
echo [INFO] Giu cua so nay mo. Nhan Ctrl+C de dung.
echo.
".venv\Scripts\python.exe" main.py
echo.
pause
goto MENU

:OPEN_CONFIG
start "" notepad "%~dp0config.json"
goto MENU

:OPEN_OUTPUT
if not exist "%~dp0output" mkdir "%~dp0output"
start "" explorer "%~dp0output"
goto MENU

:INSTALL_DEPS
echo.
echo [INFO] Dang cai dat / cap nhat thu vien tu requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
echo.
echo [XONG] Da cai dat xong thu vien!
pause
goto MENU

:INSTALL_PLAYWRIGHT
echo.
echo [INFO] Dang cai dat trinh duyet Chromium cho Playwright...
".venv\Scripts\python.exe" -m playwright install chromium
echo.
echo [XONG] Da cai dat xong Playwright Chromium!
pause
goto MENU

:ENSURE_VENV
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import apscheduler, feedparser, bs4, edge_tts, moviepy, PIL, dotenv" >nul 2>&1
    if not errorlevel 1 exit /b 0
    echo ====================================================================
    echo   PHAT HIEN THIEU THU VIEN: Dang tu dong cai dat bo sung...
    echo ====================================================================
    echo.
    ".venv\Scripts\python.exe" -m pip install --timeout 60 -r requirements.txt
    if errorlevel 1 exit /b 1
    echo.
    echo [THANH CONG] Da cai dat xong thu vien!
    ping -n 3 127.0.0.1 >nul
    exit /b 0
)

echo ====================================================================
echo   LAN CHAY DAU TIEN: Dang tu dong cai dat moi truong Python...
echo ====================================================================
echo.

set "PY_CMD="
py -3.13 --version >nul 2>&1 && set "PY_CMD=py -3.13"
if not defined PY_CMD (py -3.12 --version >nul 2>&1 && set "PY_CMD=py -3.12")
if not defined PY_CMD (py -3.11 --version >nul 2>&1 && set "PY_CMD=py -3.11")
if not defined PY_CMD (py -3.10 --version >nul 2>&1 && set "PY_CMD=py -3.10")
if not defined PY_CMD (python --version >nul 2>&1 && set "PY_CMD=python")

if not defined PY_CMD (
    echo [LOI] Khong tim thay Python tren may!
    echo Vui long tai va cai dat Python 3.10 - 3.13 tai https://www.python.org/downloads/
    exit /b 1
)

echo [INFO] Su dung Python: %PY_CMD%
%PY_CMD% -m venv .venv
if errorlevel 1 exit /b 1

echo [INFO] Dang cai dat cac thu vien can thiet (co the mat 1-3 phut)...
".venv\Scripts\python.exe" -m pip install --timeout 60 -r requirements.txt
if errorlevel 1 exit /b 1

echo.
echo [THANH CONG] Da cai dat xong moi truong!
ping -n 3 127.0.0.1 >nul
exit /b 0
