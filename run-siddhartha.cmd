@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if "%LLM_API_KEY%"=="" (
  echo [ERROR] LLM_API_KEY is not set. Run: setx LLM_API_KEY "sk-xxxx" and open a NEW window.
  pause
  exit /b 2
)

set FROM=%~1
set TO=%~2
if "%FROM%"=="" set FROM=1
if "%TO%"=="" set TO=12

echo.
echo ============================================================
echo   Siddhartha: chapters %FROM% - %TO%
echo   Log: logs\siddhartha_%FROM%_%TO%.log
echo   Close this window to abort. Progress is saved automatically.
echo ============================================================
echo.

envs\qwen3tts\Scripts\python.exe tools\run_book.py --chapters "data\books\Ï¤´ï¶à\chapters.json" --from %FROM% --to %TO% --tempo 0.9 > logs\siddhartha_%FROM%_%TO%.log 2>&1

echo.
echo   Finished. Exit code = %ERRORLEVEL%
echo     0 = all done   4 = some chapter failed   5 = LLM fatal
pause
