@echo off
setlocal EnableExtensions
title IndexTTS 2.5 - WebUI + Local API

set "ROOT=%~dp0"
set "SRC=%ROOT%indextts25-desktop-t8"
set "MODELS=%ROOT%models\IndexTTS-2.5"
set "OUTPUTS=%ROOT%outputs"
set "DATA=%ROOT%data"

if not exist "%SRC%\.venv\Scripts\python.exe" (
  echo [ERROR] Python environment missing. Run uv sync first.
  pause
  exit /b 1
)
if not exist "%MODELS%\config.yaml" (
  echo [ERROR] Model directory incomplete, config.yaml not found:
  echo         %MODELS%
  pause
  exit /b 1
)

if not exist "%OUTPUTS%" mkdir "%OUTPUTS%"
if not exist "%DATA%" mkdir "%DATA%"

set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
set "PYTHONPATH=%SRC%;%SRC%\.venv\Lib\site-packages"
set "T8STAR_INDEXTTS_API_KEY=local-dev-key-t8star-indextts-2-5"
set "T8STAR_INDEXTTS_DESKTOP_VERSION=source-dev"
set "HF_HOME=%MODELS%\hf_cache"
set "HF_HUB_CACHE=%MODELS%\hf_cache"
set "MODELSCOPE_CACHE=%MODELS%\modelscope_cache"

cd /d "%SRC%"
echo ============================================================
echo   WebUI     : http://127.0.0.1:7860
echo   API docs  : http://127.0.0.1:7860/docs
echo   API Key   : %T8STAR_INDEXTTS_API_KEY%
echo   Output    : %OUTPUTS%
echo ============================================================
echo   Loading 7.7 GB weights into 8 GB VRAM, please wait.
echo   Press Ctrl+C to stop.
echo.

"%SRC%\.venv\Scripts\python.exe" -u desktop_webui.py ^
  --model_dir "%MODELS%" ^
  --output_dir "%OUTPUTS%" ^
  --data_dir "%DATA%" ^
  --host 127.0.0.1 ^
  --port 7860 ^
  --acceleration off ^
  --precision auto ^
  --reference-device auto ^
  --verbose

set "CODE=%ERRORLEVEL%"
echo.
echo Service exited with code %CODE%.
pause
