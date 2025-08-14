#!/usr/bin/env bash
set -euo pipefail
python3 -m pip install --upgrade pip
pip install -r requirements.txt
echo "Done. Put your token in .env or .enc, then run:  python3 linkedin_agent.py"
