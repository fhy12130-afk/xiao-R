#!/usr/bin/env bash
# One command on a Mac: check tools, prepare the Python env, build the Core sidecar,
# bundle the UI and produce AI 后台秘书.app + .dmg.
#
#   bash desktop/scripts/build-macos.sh            # build
#   bash desktop/scripts/build-macos.sh --install  # build, then copy the .app to /Applications
set -euo pipefail
desktop="$(cd "$(dirname "$0")/.." && pwd)"
repo="$(cd "$desktop/.." && pwd)"
install_app=0
[[ "${1:-}" == "--install" ]] && install_app=1

need() { command -v "$1" >/dev/null 2>&1 || { echo "缺少 $1。$2" >&2; exit 2; }; }
[[ "$(uname -s)" == "Darwin" ]] || { echo "这个脚本只能在 macOS 上运行。Windows 用 build-windows.ps1。" >&2; exit 2; }
xcode-select -p >/dev/null 2>&1 || { echo "缺少 Xcode 命令行工具：先运行 xcode-select --install" >&2; exit 2; }
need python3 "安装 Python 3.11：https://www.python.org/downloads/ 或 brew install python@3.11"
need node "安装 Node 20+：https://nodejs.org/ 或 brew install node"
need cargo "安装 Rust：curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh ，装完重开终端"
if ! cargo tauri --version >/dev/null 2>&1; then
  echo "安装 Tauri CLI（第一次需要几分钟）……"
  cargo install tauri-cli --version "^2" --locked
fi

# Python env for the sidecar (reuses the repo's .venv if it exists).
if [[ ! -x "$repo/.venv/bin/python" ]]; then
  python3 -m venv "$repo/.venv"
fi
"$repo/.venv/bin/python" -m pip install -q -r "$repo/requirements.txt" -r "$repo/requirements-desktop.txt"
export PYTHON_BIN="$repo/.venv/bin/python"

cd "$desktop"
bash scripts/build-sidecar.sh
npm run build:frontend
node scripts/verify.mjs --require-sidecar
cargo tauri build --bundles app,dmg

bundle="$desktop/src-tauri/target/release/bundle"
app="$(ls -d "$bundle"/macos/*.app | head -1)"
echo
echo "完成："
echo "  App：$app"
ls "$bundle"/dmg/*.dmg 2>/dev/null | sed 's/^/  安装包：/'
if [[ "$install_app" == 1 ]]; then
  rm -rf "/Applications/$(basename "$app")"
  cp -R "$app" /Applications/
  echo "  已复制到 /Applications，可以从启动台打开。"
else
  echo "  把 App 拖进「应用程序」文件夹就能用；或者重新运行时加 --install。"
fi
