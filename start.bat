@echo off
rem github-projects launcher: start the local dashboard
cd /d "%~dp0"
py -3 server.py
if errorlevel 1 python server.py
exit /b 0
