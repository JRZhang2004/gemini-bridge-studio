@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_EXE=%GEMINI_BRIDGE_PYTHON%"
if "%PY_EXE%"=="" if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if "%PY_EXE%"=="" (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        set "PY_EXE=%%I"
        goto :found_py
    )
)

:found_py
if "%PY_EXE%"=="" (
    echo [ERROR] Python 3.10+ not found on PATH.
    echo Set GEMINI_BRIDGE_PYTHON or create .venv and run: pip install -r requirements.txt
    pause
    exit /b 1
)

echo Starting Gemini Bridge Studio...
"%PY_EXE%" -u run_studio.py --open-browser %*
pause
