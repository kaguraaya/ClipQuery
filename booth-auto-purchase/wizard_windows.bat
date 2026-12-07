@echo off
REM Setup wizard: paste item links, choose variations, sale time, payment. Writes config.yaml.
REM Keep this file ASCII-only (see run.bat).
call "%~dp0run.bat" setup_wizard %*
pause
