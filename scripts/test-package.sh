#!/usr/bin/env bash
# One local entry point for preparing, checking, and trying abs-lab.
#
# The project intentionally keeps this as a shell script so a tester does not
# need another package manager just to get started.  It works on macOS, Linux,
# and Git Bash/WSL (for a native Windows desktop build, use the existing
# desktop/scripts/build-windows.ps1 after this smoke check).
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-}"

usage() {
  cat <<'USAGE'
Usage: scripts/test-package.sh <command> [options]

Commands:
  check       Check Python/Node versions and installed project dependencies.
  bootstrap   Create .venv, install Python dev dependencies, and run npm ci.
  smoke       Run Python tests, offline holdout checks, Web checks, and desktop verification.
  demo        Run the safe offline demo with temporary data.
  serve       Start the local Web UI (default http://127.0.0.1:8765).
  bundle      Build Web assets and create a source tarball in dist/.
  help        Show this help.

Options:
  --python-only   Skip Node/npm work (valid for check, bootstrap, and smoke).
  --full          Run scripts/release-check.sh after the smoke checks.
  --host HOST     Host for serve (default 127.0.0.1).
  --port PORT     Port for serve (default 8765).
  --data-dir DIR  Data directory for serve.
  --output FILE   Output tarball path for bundle.

Examples:
  scripts/test-package.sh bootstrap
  scripts/test-package.sh smoke
  scripts/test-package.sh demo
  scripts/test-package.sh serve --port 8765
USAGE
}

die() {
  echo "错误：$*" >&2
  exit 2
}

warn() {
  echo "警告：$*" >&2
}

find_python() {
  if [[ -n "$PYTHON_BIN" ]]; then
    if [[ -x "$PYTHON_BIN" || "$PYTHON_BIN" == */* ]]; then
      [[ -x "$PYTHON_BIN" ]] || die "PYTHON_BIN 不可执行：$PYTHON_BIN"
      return 0
    fi
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "找不到 PYTHON_BIN=$PYTHON_BIN"
    return 0
  fi
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python)"
  else
    die "需要 Python 3.10+；请先安装 Python，或设置 PYTHON_BIN"
  fi
}

python_version_ok() {
  "$PYTHON_BIN" - <<'PY'
import sys
if sys.version_info < (3, 10):
    print(f"Python {sys.version.split()[0]} 太旧，需要 3.10+", file=sys.stderr)
    raise SystemExit(1)
print(f"Python {sys.version.split()[0]}")
PY
}

python_import_check() {
  "$PYTHON_BIN" - <<'PY'
import importlib
import sys

modules = ("pydantic", "fastapi", "uvicorn", "pytest", "httpx", "ruff")
missing = []
for name in modules:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append(f"{name} ({exc.__class__.__name__})")
if missing:
    print("缺少 Python 依赖：" + ", ".join(missing), file=sys.stderr)
    raise SystemExit(1)
print("Python 依赖：已安装（pydantic/fastapi/uvicorn/pytest/httpx/ruff）")
PY
}

node_check() {
  command -v node >/dev/null 2>&1 || die "需要 Node.js 20+；请安装 Node.js，或使用 --python-only"
  command -v npm >/dev/null 2>&1 || die "需要 npm；请安装 Node.js，或使用 --python-only"
  local major
  major="$(node -p 'Number(process.versions.node.split(".")[0])')"
  [[ "$major" -ge 20 ]] || die "Node.js 版本过旧（当前 $(node --version)，需要 20+）"
  echo "Node.js $(node --version)，npm $(npm --version)"
}

web_deps_ready() {
  [[ -d "$ROOT_DIR/web/node_modules" ]] && return 0
  # The current Web shell intentionally has zero npm dependencies.  npm ci
  # therefore leaves no node_modules directory; the lockfile itself is the
  # reproducible install proof in that case.
  [[ -f "$ROOT_DIR/web/package-lock.json" ]] || return 1
  node -e 'const p=require("./web/package-lock.json"); process.exit(Object.keys(p.packages || {}).length === 1 ? 0 : 1)' >/dev/null 2>&1
}

check_cmd() {
  local python_only="${1:-0}"
  find_python
  echo "仓库：$ROOT_DIR"
  echo "Python：$PYTHON_BIN"
  python_version_ok
  python_import_check
  if [[ "$python_only" == "1" ]]; then
    echo "Node/npm：已跳过（--python-only）"
  else
    node_check
    if web_deps_ready; then
      echo "Web 依赖：已安装"
    else
      warn "Web 依赖尚未安装；先运行 scripts/test-package.sh bootstrap"
      return 1
    fi
  fi
}

bootstrap_cmd() {
  local python_only="${1:-0}"
  if [[ ! -x "$ROOT_DIR/.venv/bin/python" ]]; then
    local creator
    if command -v python3 >/dev/null 2>&1; then
      creator="$(command -v python3)"
    elif command -v python >/dev/null 2>&1; then
      creator="$(command -v python)"
    else
      die "找不到 Python 3.10+，无法创建 .venv"
    fi
    echo "创建虚拟环境：$ROOT_DIR/.venv"
    "$creator" -m venv "$ROOT_DIR/.venv"
  fi
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  python_version_ok
  if ! "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
    echo "虚拟环境缺少 pip，使用 ensurepip 补齐"
    "$PYTHON_BIN" -m ensurepip --upgrade
  fi
  echo "安装 Python 开发依赖"
  "$PYTHON_BIN" -m pip install -r requirements-dev.txt
  if [[ "$python_only" == "1" ]]; then
    echo "Node/npm：已跳过（--python-only）"
    return 0
  fi
  node_check
  echo "安装 Web 依赖（npm ci）"
  (cd web && npm ci)
}

smoke_cmd() {
  local python_only="${1:-0}"
  local full="${2:-0}"
  find_python
  python_version_ok
  python_import_check
  echo "运行 Python 测试"
  "$PYTHON_BIN" -m pytest -q
  echo "运行独立保留集 smoke（抽取/检索/回答）"
  "$PYTHON_BIN" eval/run_eval.py holdout_v2 --only=extraction,retrieval,answers
  if [[ "$python_only" == "1" ]]; then
    echo "Web/桌面 smoke：已跳过（--python-only）"
  else
    node_check
    web_deps_ready || die "Web 依赖尚未安装；先运行 scripts/test-package.sh bootstrap"
    echo "运行 Web smoke/build/a11y"
    (cd web && npm test && npm run build && node scripts/a11y-smoke.mjs)
    echo "校验桌面壳"
    (cd desktop && node scripts/verify.mjs --allow-missing)
  fi
  if [[ "$full" == "1" ]]; then
    echo "运行完整发布门禁"
    bash scripts/release-check.sh
  fi
  echo "本地 smoke 通过"
}

demo_cmd() {
  find_python
  python_version_ok
  "$PYTHON_BIN" run.py demo
}

serve_cmd() {
  local host="127.0.0.1" port="8765" data_dir=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --host) [[ $# -ge 2 ]] || die "--host 需要参数"; host="$2"; shift 2 ;;
      --port) [[ $# -ge 2 ]] || die "--port 需要参数"; port="$2"; shift 2 ;;
      --data-dir) [[ $# -ge 2 ]] || die "--data-dir 需要参数"; data_dir="$2"; shift 2 ;;
      *) die "serve 不认识参数：$1" ;;
    esac
  done
  find_python
  python_version_ok
  # argparse treats --data-dir as a global option, so it must appear before
  # the ``serve`` subcommand.
  local args=(run.py)
  [[ -n "$data_dir" ]] && args+=(--data-dir "$data_dir")
  args+=(serve --host "$host" --port "$port")
  echo "启动本地服务：http://${host}:${port}（Ctrl-C 退出）"
  exec "$PYTHON_BIN" "${args[@]}"
}

bundle_cmd() {
  local output=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --output) [[ $# -ge 2 ]] || die "--output 需要参数"; output="$2"; shift 2 ;;
      *) die "bundle 不认识参数：$1" ;;
    esac
  done
  find_python
  python_version_ok
  node_check
  web_deps_ready || die "Web 依赖尚未安装；先运行 scripts/test-package.sh bootstrap"
  (cd web && npm run build)
  mkdir -p "$ROOT_DIR/dist"
  if [[ -z "$output" ]]; then
    output="$ROOT_DIR/dist/abs-lab-test-$(date +%Y%m%d-%H%M%S).tar.gz"
  elif [[ "$output" != /* ]]; then
    output="$ROOT_DIR/$output"
  fi
  mkdir -p "$(dirname "$output")"
  echo "打包已提交源码和 Web 构建检查入口：$output"
  # Use Git's tracked-file view instead of tar ., so local SQLite/config/env
  # files and ignored evaluation artifacts can never enter a test bundle.
  git diff --quiet || warn "当前有未提交改动；bundle 使用 HEAD 中已提交的文件"
  git archive --format=tar --prefix=ai-background-secretary/ HEAD | gzip > "$output"
  echo "已生成：$output"
}

main() {
  local command="${1:-help}"
  [[ $# -gt 0 ]] && shift || true
  case "$command" in
    help|-h|--help) usage ;;
    check)
      local python_only=0
      [[ "${1:-}" == "--python-only" ]] && python_only=1 && shift
      [[ $# -eq 0 ]] || die "check 不认识参数：$1"
      check_cmd "$python_only"
      ;;
    bootstrap)
      local python_only=0
      [[ "${1:-}" == "--python-only" ]] && python_only=1 && shift
      [[ $# -eq 0 ]] || die "bootstrap 不认识参数：$1"
      bootstrap_cmd "$python_only"
      ;;
    smoke)
      local python_only=0 full=0
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --python-only) python_only=1; shift ;;
          --full) full=1; shift ;;
          *) die "smoke 不认识参数：$1" ;;
        esac
      done
      smoke_cmd "$python_only" "$full"
      ;;
    demo) [[ $# -eq 0 ]] || die "demo 不接受参数"; demo_cmd ;;
    serve) serve_cmd "$@" ;;
    bundle) bundle_cmd "$@" ;;
    *) die "未知命令：$command（运行 scripts/test-package.sh help 查看用法）" ;;
  esac
}

main "$@"
