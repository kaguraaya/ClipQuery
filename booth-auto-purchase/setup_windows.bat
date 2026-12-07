@echo off
chcp 65001 >nul
setlocal
REM 一次性环境安装（参考 biliTickerBuy 的做法：装一次，以后换新压缩包直接用）。
REM   - Python 虚拟环境放在 %LOCALAPPDATA%\booth-bot\venv（所有版本共用）
REM   - 配置文件放在 %LOCALAPPDATA%\booth-bot\config.yaml（所有版本共用；当前目录有 config.yaml 时优先用当前目录的）
REM   - Chrome 用户目录在 %LOCALAPPDATA%\booth-bot\chrome-profile（见 start_chrome_windows.bat）
REM 可以重复运行：已装好的会跳过，requirements.txt 有变化时会补装。
set HOME_DIR=%LOCALAPPDATA%\booth-bot
set VENV=%HOME_DIR%\venv
if not exist "%HOME_DIR%" mkdir "%HOME_DIR%"

set PY=
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set PY=python
if not defined PY (
  echo 没有找到 Python 3.10 或更高版本。
  echo 请从 https://www.python.org/downloads/ 安装，安装时勾选 "Add python.exe to PATH"，然后重新运行本脚本。
  pause
  exit /b 1
)

if not exist "%VENV%\Scripts\python.exe" (
  echo [1/3] 创建虚拟环境 %VENV%
  %PY% -m venv "%VENV%" || (echo 创建虚拟环境失败 & pause & exit /b 1)
) else (
  echo [1/3] 虚拟环境已存在 %VENV%
)

echo [2/3] 安装依赖（先用官方源，失败自动换清华镜像）
"%VENV%\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r "%~dp0requirements.txt" --timeout 20
if errorlevel 1 (
  echo 官方源失败，改用清华镜像...
  "%VENV%\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r "%~dp0requirements.txt" --timeout 20 -i https://pypi.tuna.tsinghua.edu.cn/simple
  if errorlevel 1 (echo 依赖安装失败，请检查网络后重试 & pause & exit /b 1)
)
REM 不需要 playwright install：程序连接你自己用 start_chrome_windows.bat 启动的 Chrome

if exist "%HOME_DIR%\config.yaml" (
  echo [3/3] 共用配置已存在 %HOME_DIR%\config.yaml
) else if exist "%~dp0config.yaml" (
  copy /Y "%~dp0config.yaml" "%HOME_DIR%\config.yaml" >nul
  echo [3/3] 已把当前目录的 config.yaml 复制为共用配置 %HOME_DIR%\config.yaml
) else (
  copy /Y "%~dp0config.example.yaml" "%HOME_DIR%\config.yaml" >nul
  echo [3/3] 已生成共用配置 %HOME_DIR%\config.yaml ，请用记事本打开修改
)

echo.
echo 安装完成。以后这样运行（在本目录的命令行里）：
echo   run.bat bot --drill 20
echo   run.bat probe_checkout --item 商品ID --payment ucc
echo 换新压缩包后不需要重新安装、不需要重新配置。
pause
