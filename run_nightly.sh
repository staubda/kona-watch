#!/bin/bash
# Run by launchd every evening: update code, search, push the report to GitHub.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
mkdir -p logs
git pull -q --rebase --autostash || true
NO_ISSUE=1 .venv/bin/python watch.py > logs/last_run.log 2>&1
git add data/state.json report.md debug/last_run.json
git commit -qm "Run $(date +%F)" || true
git push -q || true
