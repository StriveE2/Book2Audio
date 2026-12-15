@echo off
rem ---------------------------------------------------------------------------
rem  IMPORTANT: keep this file pure ASCII.
rem  cmd.exe decodes .bat by the *current* console codepage (936 on zh-CN).
rem  A UTF-8 Chinese character is 3 bytes; GBK eats it as 1.5 chars and swallows
rem  the following CRLF, so lines get merged into garbage commands like
rem  "'PYno_py' is not recognized". Chinese UI text is printed by Python instead.
rem ---------------------------------------------------------------------------
chcp 65001 >nul
setlocal EnableExtensions
title Book2Audio Web Console

cd /d "%~dp0"

set "PY=%~dp0envs\qwen3tts\Scripts\python.exe"
set "PORT=8788"

if not exist "%PY%" goto :no_py
if not exist "%~dp0web\server.py" goto :no_server

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem If an instance already listens on the port, just open the browser.
"%PY%" -c "import socket,sys;s=socket.socket();s.settimeout(0.3);sys.exit(0 if s.connect_ex(('127.0.0.1',8788))==0 else 1)" >nul 2>&1
if not errorlevel 1 goto :already

if "%LLM_API_KEY%"=="" goto :no_key
goto :run

:no_py
echo [ERROR] Interpreter not found:
echo         %PY%
echo.
echo This usually means the Python environment is NOT set up yet.
echo First-time setup: run the first-install batch in the project root,
echo   or see README "Quick Start" step 2.
echo If you already had a working install and only renamed/moved the folder,
echo   run the repair-env batch instead.
echo.
pause
exit /b 1

:no_server
echo [ERROR] web\server.py not found. Directory structure is incomplete.
echo.
pause
exit /b 1

:no_key
echo [WARN] LLM_API_KEY is not set.
echo        Browsing works, but annotation will fail when starting a job.
echo        Fix: setx LLM_API_KEY "sk-xxxx"  then reopen this window.
echo.

:run
"%PY%" -u "%~dp0web\server.py" --port %PORT% %*

echo.
echo Server stopped.
pause
exit /b 0

:already
echo An instance is already running, opening browser...
start "" "http://127.0.0.1:%PORT%/"
timeout /t 2 >nul
exit /b 0
