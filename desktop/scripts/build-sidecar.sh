#!/usr/bin/env bash
# Build the Python Core as the Tauri sidecar used by packaged macOS/Linux apps.
# Tauri selects the file whose suffix matches the target triple.
set -euo pipefail

desktop_root="$(cd "$(dirname "$0")/.." && pwd)"
repo_root="$(cd "$desktop_root/.." && pwd)"
python_bin="${PYTHON_BIN:-$repo_root/.venv/bin/python}"

if [[ ! -x "$python_bin" ]]; then
  python_bin="$(command -v "$python_bin" 2>/dev/null || true)"
fi
if [[ -z "$python_bin" ]]; then
  python_bin="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)"
fi
[[ -n "$python_bin" && -x "$python_bin" ]] || {
  echo "找不到 Python；请设置 PYTHON_BIN，或先运行 scripts/test-package.sh bootstrap" >&2
  exit 2
}
"$python_bin" -c 'import sys; sys.exit("Python 3.10+ required") if sys.version_info < (3, 10) else None'

target="${TAURI_ENV_TARGET_TRIPLE:-${TARGET:-}}"
if [[ -z "$target" ]] && command -v rustc >/dev/null 2>&1; then
  target="$(rustc -vV | awk '/^host: / {print $2}')"
fi
[[ -n "$target" ]] || {
  echo "找不到 Rust target triple；请设置 TAURI_ENV_TARGET_TRIPLE" >&2
  exit 2
}

binary_name="abs-core-$target"
output_dir="$desktop_root/src-tauri/binaries"
build_dir="$repo_root/.build/pyinstaller/$target"
mkdir -p "$output_dir" "$build_dir/work" "$build_dir/spec"

"$python_bin" -m PyInstaller --version >/dev/null 2>&1 || {
  echo "当前 Python 环境没有 PyInstaller；请安装 PyInstaller 6.x 后重试" >&2
  exit 2
}

rm -f "$output_dir/$binary_name" "$output_dir/$binary_name.exe"
"$python_bin" -m PyInstaller \
  --noconfirm --clean --onefile \
  --name "$binary_name" \
  --paths "$repo_root/src" \
  --add-data "$repo_root/src/abs_lab/web:abs_lab/web" \
  --add-data "$repo_root/src/abs_lab/personas:abs_lab/personas" \
  --workpath "$build_dir/work" \
  --distpath "$output_dir" \
  --specpath "$build_dir/spec" \
  "$repo_root/run.py"

chmod +x "$output_dir/$binary_name"
echo "built Tauri Core sidecar: $output_dir/$binary_name"
