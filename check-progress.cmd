@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if /i "%~1"=="watch" goto loop

envs\qwen3tts\Scripts\python.exe tools\progress.py
echo.
pause
exit /b 0

:loop
:again
cls
envs\qwen3tts\Scripts\python.exe tools\progress.py
echo.
echo   [watch] refreshing every 60s - press Ctrl+C to stop
timeout /t 60 /nobreak >nul
goto again
