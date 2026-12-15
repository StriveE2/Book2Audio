@echo off
rem ---------------------------------------------------------------------------
rem  Keep this file pure ASCII. cmd.exe decodes .bat with the console codepage
rem  (936 on zh-CN); UTF-8 Chinese bytes break line splitting and produce
rem  "'xxx' is not recognized" garbage. All Chinese text is printed by Python.
rem
rem  First-time setup:
rem    1) make sure a venv exists (with Python 3.10; uv can fetch it)
rem    2) hand off to tools\install_env.py for deps + import self-check + hints
rem  This never downloads model weights; do that on the Web Settings page.
rem ---------------------------------------------------------------------------
chcp 65001 >nul
setlocal EnableExtensions
title Book2Audio First Install

cd /d "%~dp0"

set "UV=%~dp0tools\uv.exe"
set "VENV=%~dp0envs\qwen3tts"
set "VENVPY=%VENV%\Scripts\python.exe"

if not exist "%UV%" goto :no_uv
if not exist "%~dp0requirements.txt" goto :no_req
if not exist "%~dp0tools\install_env.py" goto :no_script

rem ---------- 1) ensure venv + Python 3.10 ----------
if exist "%VENVPY%" (
  echo [INFO] venv already exists, skipping creation.
  goto :install
)

set "BASEPY="
for /d %%D in ("%~dp0python\cpython-*-windows-x86_64-none") do (
  if exist "%%D\python.exe" set "BASEPY=%%D\python.exe"
)

if defined BASEPY (
  echo [INFO] using bundled Python: %BASEPY%
  "%UV%" venv --python "%BASEPY%" "%VENV%"
) else (
  echo [INFO] no bundled Python found, letting uv fetch CPython 3.10 ...
  "%UV%" venv --python 3.10 "%VENV%"
)
if errorlevel 1 goto :venv_fail
if not exist "%VENVPY%" goto :venv_fail

rem ---------- 2) install deps + verify (Chinese output from Python) ----------
:install
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%VENVPY%" -u "%~dp0tools\install_env.py"
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" goto :done
echo [ERROR] Setup finished with errors. Read the messages above.
echo         If dependency install failed, see README troubleshooting.
pause
exit /b %RC%

:done
echo [DONE] Environment ready.
echo        Next: double-click the Web console launcher, download the 3 models
echo        on the Settings page, then fill in your LLM API key.
echo.
pause
exit /b 0

:no_uv
echo [ERROR] tools\uv.exe not found. The project package is incomplete.
pause
exit /b 1

:no_req
echo [ERROR] requirements.txt not found. The project package is incomplete.
pause
exit /b 1

:no_script
echo [ERROR] tools\install_env.py not found. The project package is incomplete.
pause
exit /b 1

:venv_fail
echo [ERROR] Failed to create the Python environment under envs\qwen3tts.
echo         Check your network / proxy, or see README Quick Start step 2.
pause
exit /b 1
