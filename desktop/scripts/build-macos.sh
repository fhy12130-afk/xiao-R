#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cd ../web && npm ci && npm run build
cd ../desktop
cargo tauri build --bundles app,dmg
