#!/usr/bin/env bash
# Starts the live paper-trading scalper on http://127.0.0.1:8000
set -e
cd "$(dirname "$0")"
[ -f .env ] || { echo "Create live/.env from live/.env.example first."; exit 1; }
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/python server.py
