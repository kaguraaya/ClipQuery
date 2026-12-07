@echo off
chcp 65001 >nul
setlocal
REM 用共用虚拟环境运行本目录下的脚本。用法：run.bat <脚本名，不带 .py> [参数...]
REM   例：run.bat bot --drill 20
REM       run.bat list_variations 8285350
set VENV=%LOCALAPPDATA%\booth-bot\venv
if "%~1"=="" (
  echo 用法：run.bat ^<脚本名^> [参数...]   例：run.bat bot --drill 20
  exit /b 1
)
if not exist "%VENV%\Scripts\python.exe" (
  echo 还没有安装环境，先运行 setup_windows.bat ...
  call "%~dp0setup_windows.bat" || exit /b 1
)
set SCRIPT=%~1
if /i not "%SCRIPT:~-3%"==".py" set SCRIPT=%SCRIPT%.py
REM 原样转发脚本名后面的全部参数（逐个 shift 会把逗号、等号、分号当成分隔符吃掉，
REM 例如 --variants a,b 会变成 --variants a b）
set "ARGS=%*"
call set "ARGS=%%ARGS:*%1=%%"
set PYTHONIOENCODING=utf-8
"%VENV%\Scripts\python.exe" "%~dp0%SCRIPT%" %ARGS%
