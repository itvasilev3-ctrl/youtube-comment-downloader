@echo off
REM Starts the YouTube Comment Downloader and opens it in the browser.
cd /d "%~dp0"
set PY=python
where python >nul 2>nul || set PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
%PY% -m pip install -q -r requirements.txt
start "" http://127.0.0.1:5000
%PY% app.py
pause
