#!/usr/bin/env bash
set -euo pipefail
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"
python_bin="${PYTHON_BIN:-.venv/bin/python}"
"$python_bin" -m pytest -q
"$python_bin" -m ruff check core src/abs_lab tests eval --select F --ignore F401,F403
"$python_bin" eval/run_all.py
"$python_bin" scripts/scan_secrets.py
(cd web && npm test && npm run build && node scripts/a11y-smoke.mjs)
(cd desktop && npm run build:frontend && node scripts/verify.mjs)
echo "release preflight passed; run gitleaks against the full git history before publishing"
