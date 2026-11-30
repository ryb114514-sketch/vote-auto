@echo off
REM ---------------------------------------------------------------
REM  Launch the visual monitoring panel (Tkinter) with NO console
REM  window left behind: the panel is started detached with pythonw,
REM  so this cmd window closes immediately.
REM  Keep this file ASCII-only: cmd.exe on Chinese Windows parses
REM  .bat files using the ANSI code page (GBK), so non-ASCII text
REM  can be mangled and break the command line.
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

"%PY%" -c "import tkinter" 2>nul
if errorlevel 1 (
    echo [ERROR] This Python has no tkinter module. The panel needs it.
    echo         Install it or run "python -m tkinter" to check.
    pause
    exit /b 1
)

REM Prefer pythonw so no console box is created for the panel itself.
set "PYW=%PY:python.exe=pythonw.exe%"
if not exist "%PYW%" set "PYW=%PY%"

REM Start detached and return immediately so this console closes.
REM Errors and crashes are logged by gui.py into gui_error.log.
start "" "%PYW%" gui.py %*
exit /b 0
