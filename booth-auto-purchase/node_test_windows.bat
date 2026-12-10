@echo off
REM Node speed test: type the node name, press Enter on the confirm page, wait ~2 min.
REM Switch node in V2RayN, type the next name. Results: logs\node-results.jsonl
REM Keep this file ASCII-only (see run.bat).
call "%~dp0run.bat" node_test %*
pause
