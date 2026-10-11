#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash scripts/build-sidecar.sh
npm run build:frontend
cargo tauri build --bundles app,dmg
