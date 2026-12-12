@echo off
chcp 65001 >nul
setlocal
REM Run a script in this folder with the shared virtualenv.
REM Usage: run.bat <script name without .py> [args...]
REM   e.g. run.bat bot --drill 20
REM        run.bat probe_drill --item 123 --variants manual-warm,follow-warm
REM Keep this file ASCII-only: with code page 65001, cmd can resume at a wrong byte offset
REM after "call" when the file contains multi-byte characters, and run a fragment of a line.
set VENV=%LOCALAPPDATA%\booth-bot\venv
if "%~1"=="" (
  echo Usage: run.bat ^<script^> [args...]   e.g. run.bat bot --drill 20
  exit /b 1
)
if not exist "%VENV%\Scripts\python.exe" (
  echo Virtualenv not found, running setup_windows.bat first ...
  call "%~dp0setup_windows.bat" || exit /b 1
)
set SCRIPT=%~1
if /i not "%SCRIPT:~-3%"==".py" set SCRIPT=%SCRIPT%.py
REM Forward everything after the script name verbatim (shift-based loops split on , ; =).
set "ARGS=%*"
call set "ARGS=%%ARGS:*%1=%%"
set PYTHONIOENCODING=utf-8
"%VENV%\Scripts\python.exe" "%~dp0%SCRIPT%" %ARGS%
set RC=%ERRORLEVEL%
REM Done sound (round 18): three rising tones when the script ends; two low tones if it failed.
REM Set BOOTH_NO_BEEP=1 to turn it off.
if not defined BOOTH_NO_BEEP "%VENV%\Scripts\python.exe" -c "import winsound,sys;[winsound.Beep(f,180) for f in ((880,1175,1568) if sys.argv[1]=='0' else (440,330))]" %RC% 2>nul
exit /b %RC%
