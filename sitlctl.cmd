@echo off
rem Windows launcher for sitlctl.py (the macOS branch uses ./sitlctl directly).
setlocal
where python >nul 2>nul
if errorlevel 1 (
    echo sitlctl: Python 3.10+ was not found on PATH.
    echo Install Python from https://www.python.org/downloads/windows/ and retry.
    exit /b 1
)
python "%~dp0sitlctl.py" %*
exit /b %errorlevel%
