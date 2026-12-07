@echo off
REM Starts the live paper-trading scalper on http://127.0.0.1:8000
cd /d %~dp0
if not exist .env (echo Create live\.env from live\.env.example first. & exit /b 1)
if not exist .venv py -3 -m venv .venv
.venv\Scripts\pip install -q -r requirements.txt
.venv\Scripts\python server.py
