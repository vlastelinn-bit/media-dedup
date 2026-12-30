@echo off
setlocal
cd /d "%~dp0"

set "PORT=8765"
if not "%~1"=="" set "PORT=%~1"

if not exist ".venv\Scripts\python.exe" (
    echo [Media-Dedup Web Edition] Creating local Python virtual environment...
    where uv >nul 2>nul
    if %ERRORLEVEL%==0 (
        uv venv .venv --python 3.12
        uv pip install -e .
    ) else (
        python -m venv .venv
        ".venv\Scripts\python.exe" -m pip install -e .
    )
)

echo [Media-Dedup Web Edition] Opening http://127.0.0.1:%PORT% in your default browser...
start "" "http://127.0.0.1:%PORT%/"
".venv\Scripts\python.exe" -m media_dedup.desktop_main --data-dir "%~dp0data" --port %PORT%
