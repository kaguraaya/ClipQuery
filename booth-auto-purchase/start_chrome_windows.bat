@echo off
chcp 65001 >nul
REM 用独立的用户目录启动 Chrome 并开启调试端口（Chrome 不允许在默认用户目录上开启调试端口）。
REM 用户目录固定放在 %LOCALAPPDATA%\booth-bot\chrome-profile：以后换新的压缩包也不用重新登录。
REM 第一次启动后：在这个窗口里登录 BOOTH / pixiv，走一次结算登录。
set PROFILE=%LOCALAPPDATA%\booth-bot\chrome-profile
if not exist "%PROFILE%" if exist "%~dp0chrome-profile" (
  echo 首次使用固定用户目录：正在从 %~dp0chrome-profile 复制登录状态（请先关闭用旧目录启动的 Chrome）...
  robocopy "%~dp0chrome-profile" "%PROFILE%" /E /NFL /NDL /NJH /NJS /R:1 /W:1 >nul
)
set CHROME=
for %%P in ("%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" "%LocalAppData%\Google\Chrome\Application\chrome.exe") do (
  if exist %%P if not defined CHROME set CHROME=%%P
)
if not defined CHROME (
  echo 找不到 chrome.exe，请编辑本文件，手动填写 Chrome 的路径。
  pause
  exit /b 1
)
echo 使用 %CHROME%
echo 用户目录 %PROFILE%
start "" %CHROME% --remote-debugging-port=9222 --user-data-dir="%PROFILE%" https://booth.pm/ja
timeout /t 3 >nul
curl -s http://127.0.0.1:9222/json/version >nul 2>&1 && (echo 调试端口 9222 已就绪，可以运行 python 脚本了) || (echo 调试端口没有打开：请关闭所有 Chrome 窗口和后台进程后重新运行本脚本)
pause
