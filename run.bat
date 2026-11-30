@echo off
REM ---------------------------------------------------------------
REM  Start the voting script in the BACKGROUND (no console window).
REM  Use run_gui.bat instead if you want to watch live vote counts.
REM  Keep this file ASCII-only to avoid cmd.exe ANSI code page issues.
REM ---------------------------------------------------------------
cd /d "%~dp0"

set "PY="
for %%P in (
    "C:\Users\13682\AppData\Local\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "python.exe"
) do (
    if not defined PY if exist %%P set "PY=%%~P"
)

if not defined PY (
    echo [ERROR] No Python interpreter found.
    pause
    exit /b 1
)

"%PY%" launcher.py start %*
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to start, see the message above.
    pause
)
