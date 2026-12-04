@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem Force UTF-8 stdio. Without this, cmd.exe makes Python use the ANSI codepage
rem and Chinese paths (scripts\<book>\chapterNNN.txt) get mangled.
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if "%LLM_API_KEY%"=="" (
  echo [ERROR] LLM_API_KEY is not set.
  echo Run:  setx LLM_API_KEY "sk-xxxx"   then open a NEW window.
  echo.
  pause
  exit /b 2
)

set FROM=%~1
set TO=%~2
if "%FROM%"=="" set FROM=14
if "%TO%"=="" set TO=18

echo.
echo ============================================================
echo   Book2Audio batch: chapters %FROM% - %TO%
echo   Log: logs\run_%FROM%_%TO%.log
echo   Close this window to abort. Progress is saved automatically.
echo ============================================================
echo.

envs\qwen3tts\Scripts\python.exe tools\run_book.py --from %FROM% --to %TO% > logs\run_%FROM%_%TO%.log 2>&1

echo.
echo ============================================================
echo   Finished. Exit code = %ERRORLEVEL%
echo     0 = all done      4 = some chapter failed
echo     5 = LLM fatal (out of credit / bad key) - check log
echo   Log:   logs\run_%FROM%_%TO%.log
echo   State: outputs\_state\
echo ============================================================
pause
