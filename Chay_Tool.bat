@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" goto DO_SETUP
if not exist ".venv\Lib\site-packages\webview" goto DO_INSTALL_WEBVIEW
goto LAUNCH

:DO_INSTALL_WEBVIEW
echo [INFO] Dang cai dat thu vien giao dien moi - pywebview...
".venv\Scripts\python.exe" -m pip install --timeout 60 -r requirements.txt
if errorlevel 1 (
    pause
    exit /b 1
)
goto LAUNCH

:DO_SETUP
call :ENSURE_VENV
if errorlevel 1 (
    echo.
    echo [LOI] Khong the khoi tao moi truong Python. Vui long kiem tra lai thong bao o tren.
    pause
    exit /b 1
)

:LAUNCH
if /i "%~1"=="--setup-only" exit /b 0
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0gui_app.py"
exit /b 0

:ENSURE_VENV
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

echo [INFO] Dang cai dat cac thu vien can thiet - co the mat 1-3 phut...
".venv\Scripts\python.exe" -m pip install --timeout 60 -r requirements.txt
if errorlevel 1 exit /b 1

echo.
echo [THANH CONG] Da cai dat xong moi truong!
exit /b 0
