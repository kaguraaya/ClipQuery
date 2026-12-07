@echo off
REM One-click start: shows the saved settings, then waits for the sale and buys.
REM Run wizard_windows.bat first to fill in links / sale time / payment.
REM Keep this file ASCII-only (see run.bat).
call "%~dp0run.bat" start %*
pause
