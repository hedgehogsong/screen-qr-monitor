@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

cd /d "%~dp0"

set "PYTHONW="

for %%P in (
    "%USERPROFILE%\anaconda3\envs\qr_monitor\pythonw.exe"
    "%USERPROFILE%\miniconda3\envs\qr_monitor\pythonw.exe"
    "C:\ProgramData\anaconda3\envs\qr_monitor\pythonw.exe"
    "C:\ProgramData\miniconda3\envs\qr_monitor\pythonw.exe"
    "%LOCALAPPDATA%\anaconda3\envs\qr_monitor\pythonw.exe"
    "%LOCALAPPDATA%\miniconda3\envs\qr_monitor\pythonw.exe"
    "C:\anaconda3\envs\qr_monitor\pythonw.exe"
    "D:\anaconda3\envs\qr_monitor\pythonw.exe"
) do (
    if not defined PYTHONW if exist "%%~P" set "PYTHONW=%%~P"
)

if not defined PYTHONW (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        if not defined PYTHONW set "PYTHONW=%%I"
    )
)

if not defined PYTHONW (
    echo [Error] pythonw.exe for Conda environment "qr_monitor" was not found.
    echo Expected: %USERPROFILE%\anaconda3\envs\qr_monitor\pythonw.exe
    pause
    exit /b 1
)

start "" "%PYTHONW%" "%~dp0app.py"
exit /b 0
