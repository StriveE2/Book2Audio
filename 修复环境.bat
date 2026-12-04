@echo off
rem ---------------------------------------------------------------------------
rem  Keep this file pure ASCII. cmd.exe decodes .bat with the console codepage
rem  (936 on zh-CN); UTF-8 Chinese bytes break line splitting and produce
rem  "'xxx' is not recognized" garbage. All Chinese text is printed by Python.
rem ---------------------------------------------------------------------------
chcp 65001 >nul
setlocal EnableExtensions
title Book2Audio Env Repair

cd /d "%~dp0"

rem Doctor only needs the stdlib, and the venv interpreter may be exactly what
rem is broken -- so run it with the bundled base python, not the venv one.
set "BASE="
for /d %%D in ("%~dp0python\cpython-*-windows-x86_64-none") do (
  if exist "%%D\python.exe" set "BASE=%%D\python.exe"
)

if not defined BASE goto :no_base
if not exist "%~dp0tools\doctor.py" goto :no_doctor

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

"%BASE%" -u "%~dp0tools\doctor.py" %*
echo.
pause
exit /b 0

:no_base
echo [ERROR] Bundled Python not found. Expected:
echo         %~dp0python\cpython-3.10.x-windows-x86_64-none\python.exe
echo.
echo Re-download the project, or install Python 3.10 and rerun.
pause
exit /b 1

:no_doctor
echo [ERROR] tools\doctor.py not found. Directory structure is incomplete.
echo.
pause
exit /b 1
