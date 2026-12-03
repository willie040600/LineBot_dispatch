@echo off
rem Start the local 1-bit Bonsai 27B (llama.cpp llama-server, 127.0.0.1 only, offline).
rem This file is ASCII on purpose: cmd.exe mis-parses UTF-8 text on a Traditional Chinese Windows.
rem
rem Defaults are resolved relative to the folder of this .bat. Environment overrides:
rem   BONSAI_SERVER_EXE  full path of llama-server.exe
rem   BONSAI_MODEL       full path of Bonsai-27B-Q1_0.gguf
rem   BONSAI_MMPROJ      full path of Bonsai-27B-mmproj-Q8_0.gguf
rem   BONSAI_PORT        listen port (default 8088)
setlocal EnableExtensions

set "ROOT=%~dp0"
if not defined BONSAI_SERVER_EXE set "BONSAI_SERVER_EXE=%ROOT%engines\llama.cpp\llama-server.exe"
if not defined BONSAI_MODEL set "BONSAI_MODEL=%ROOT%models\bonsai-27b\Bonsai-27B-Q1_0.gguf"
if not defined BONSAI_MMPROJ set "BONSAI_MMPROJ=%ROOT%models\bonsai-27b\Bonsai-27B-mmproj-Q8_0.gguf"
if not defined BONSAI_PORT set "BONSAI_PORT=8088"

if not exist "%BONSAI_SERVER_EXE%" goto missing_exe
if not exist "%BONSAI_MODEL%" goto missing_model
if not exist "%BONSAI_MMPROJ%" goto missing_mmproj

echo ============================================================
echo  Starting local 1-bit Bonsai 27B (llama.cpp, offline)
echo  URL: http://127.0.0.1:%BONSAI_PORT%
echo  Press Ctrl+C to stop it and free the GPU memory.
echo ============================================================

"%BONSAI_SERVER_EXE%" ^
  --model "%BONSAI_MODEL%" ^
  --mmproj "%BONSAI_MMPROJ%" ^
  --host 127.0.0.1 ^
  --port %BONSAI_PORT% ^
  --alias bonsai-27b ^
  --ctx-size 4096 ^
  --parallel 1 ^
  --n-gpu-layers all ^
  --no-context-shift ^
  --flash-attn on ^
  --cache-type-k q8_0 ^
  --cache-type-v q8_0 ^
  --image-max-tokens 1024 ^
  --ubatch-size 512 ^
  --jinja ^
  --reasoning off ^
  --no-webui
exit /b %ERRORLEVEL%

:missing_exe
echo llama-server not found: %BONSAI_SERVER_EXE% 1>&2
exit /b 1

:missing_model
echo Model file not found: %BONSAI_MODEL% 1>&2
exit /b 1

:missing_mmproj
echo Vision projector file not found: %BONSAI_MMPROJ% 1>&2
exit /b 1
