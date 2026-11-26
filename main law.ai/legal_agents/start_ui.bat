@echo off
cd /d "%~dp0"
echo Starting Legal Agents UI...
python server.py
if errorlevel 1 python3 server.py
pause
