@echo off
setlocal
REM Start a SECOND Chrome for the seller account (your own test shop), debug port 9223,
REM separate profile at %LOCALAPPDATA%\booth-bot\chrome-profile-seller.
REM Log in there with the pixiv account that owns the shop (not the buyer account).
REM Then run:  run.bat probe_release
REM Keep this file ASCII-only.
set PROFILE=%LOCALAPPDATA%\booth-bot\chrome-profile-seller
set CHROME=
for %%P in ("%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" "%LocalAppData%\Google\Chrome\Application\chrome.exe") do (
  if exist %%P if not defined CHROME set CHROME=%%P
)
if not defined CHROME (
  echo chrome.exe not found. Edit this file and set CHROME to the full path of chrome.exe.
  pause
  exit /b 1
)
echo Chrome:  %CHROME%
echo Profile: %PROFILE%
start "" %CHROME% --remote-debugging-port=9223 --user-data-dir="%PROFILE%" https://manage.booth.pm/
timeout /t 3 >nul
curl -s http://127.0.0.1:9223/json/version >nul 2>&1 && (echo Debug port 9223 is ready. Next: run.bat probe_release) || (echo Debug port 9223 did not open. Close this seller Chrome window and run this file again.)
pause
