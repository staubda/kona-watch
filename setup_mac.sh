#!/bin/bash
# One-time setup on the Mac, followed by a short test run.
set -e
cd "$(dirname "$0")"
echo "Setting up (a few minutes)..."
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -m playwright install chromium
mkdir -p logs
echo "Test run (about 5-10 minutes)..."
NO_ISSUE=1 MAX_CHECKS=15 .venv/bin/python watch.py > logs/test_run.log 2>&1 || true
sed -n '/=== SUMMARY/,$p' logs/test_run.log
tail -5 logs/test_run.log | grep -i -E "error|traceback" || true
