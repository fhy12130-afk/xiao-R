#!/usr/bin/env bash
set -euo pipefail

# Xiaor WSL2 / Ubuntu Dual-Mode Installer
# Modes:
#   --mode client      Connect WSL2 to an existing 24/7 hub (mem-sync, skills-sync, router CLI, MCP merge)
#   --mode standalone  Initialize a self-contained local Xiaor + 6-tab Web Workbench in $XIAOR_HOME
#
# Sandbox testing (zero pollution of host $HOME):
#   ./install-wsl.sh --mode standalone --dry-run
#   ./install-wsl.sh --mode client --dry-run
#   ./install-wsl.sh --mode standalone --prefix /tmp/xiaor-wsl-test --no-pip

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CLUSTER_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
TEMPLATES_DIR="${SCRIPT_DIR}/templates"

# ---- Defaults (all overrideable via flags or env vars; zero personal hardcoding) ----
MODE=""
DRY_RUN=0
RESET_CONFIG=0
PREFIX=""
XIAOR_HOME_ARG=""
NODE_NAME=""
OWNER_NAME="${XIAOR_OWNER_NAME:-Owner}"

HUB_SSH="${XIAOR_HUB_SSH:-}"
HUB_URL="${XIAOR_HUB_URL:-}"
HUB_MEM_REMOTE="${XIAOR_HUB_MEM_REMOTE:-}"
HUB_SKILLS_REMOTE="${XIAOR_HUB_SKILLS_REMOTE:-}"
HUB_MAIL_MCP_URL="${XIAOR_HUB_MAIL_MCP_URL:-}"
MAIL_TOKEN_ENV="${XIAOR_MAIL_TOKEN_ENV:-}"
SKIP_REMOTE_SYNC=0

WORKBENCH_HOST="${WORKBENCH_HOST:-127.0.0.1}"
WORKBENCH_PORT="${WORKBENCH_PORT:-8788}"
WITH_MAIL=0
MAIL_PORT="${XIAOR_MAIL_PORT:-8765}"
ENABLE_PATROL=0
SKIP_VENV=0
NO_PIP=0
SKIP_SYSTEMD=0
NON_INTERACTIVE=0
PYTHON_OVERRIDE="${XIAOR_PYTHON:-}"

# Detected runtime state
IS_WSL2=0
SYSTEMD_AVAILABLE=0
PYTHON_BIN=""
PYTHON_VER=""

# ---- Logging helpers ----
log_info()  { printf '[INFO] %s\n' "$*"; }
log_ok()    { printf '[ OK ] %s\n' "$*"; }
log_warn()  { printf '[WARN] %s\n' "$*" >&2; }
log_err()   { printf '[ERR ] %s\n' "$*" >&2; }
log_dry()   { printf '[DRY ] %s\n' "$*"; }

usage() {
  cat <<'EOF'
Xiaor WSL2 / Ubuntu 双模式一键安装器 (install-wsl.sh)

用法:
  install-wsl.sh --mode <client|standalone> [选项]

必选参数:
  --mode client            接入已有 24/7 中枢（同步记忆/技能、轻量 router CLI、自动合并 MCP 配置）
  --mode standalone        在本地 WSL2/Ubuntu 独立部署单机版（本地仓库 + 统一 6 页签 Web 工作台）

通用选项:
  --prefix <dir>           沙盒根目录（所有写入均隔离在 <dir> 下，不污染真实 $HOME，自动跳过 systemctl）
  --xiaor-home <dir>       指定 XIAOR_HOME（默认 ~/.xiaor，或 --prefix 模式下的 <dir>/xiaor）
  --node <name>            节点名（默认自动由主机名生成，如 wsl-myhost）
  --owner <name>           standalone 模式写入 xiaor.yaml 的主人称呼（默认 Owner）
  --python <bin>           指定 Python 3.10+ 解释器路径（默认自动探测 python3.13..3.10 / python3）
  --dry-run                仅演练并打印将要执行的动作，不写磁盘、不改服务
  --skip-systemd           仅渲染 systemd unit 文件，不调用 systemctl --user
  --non-interactive, -y    非交互模式（缺少必填参数时直接报错而不阻塞等待输入）
  -h, --help               显示本帮助

client 模式选项:
  --hub-ssh <target>       中枢 SSH 目标（如 my-hub 或 user@100.64.x.y，也可通过 XIAOR_HUB_SSH 指定）
  --hub-url <url>          中枢 Web 工作台 URL（默认 http://<hub-host>:8788）
  --hub-mem-remote <url>   记忆中心裸库地址（默认 ssh://<hub-ssh>/data/ai-memory.git）
  --hub-skills-remote <u>  技能中心裸库地址（默认 ssh://<hub-ssh>/data/skills-hub.git）
  --hub-mail-mcp-url <u>   中枢 mcp_agent_mail MCP 端点（默认 <hub-url>/mcp/）
  --mail-token-env <var>   可选：MCP Bearer Token 环境变量名（不把明文写进配置文件）
  --skip-remote-sync       跳过安装阶段的远程 SSH 首次 clone/sync（离线预配置时有用）

standalone 模式选项:
  --reset-config           备份已有 xiaor.yaml 并按模板重新生成
  --host <ip>              工作台监听地址（默认 127.0.0.1，Windows 浏览器直开 http://localhost:<port>）
  --port <port>            工作台端口（默认 8788）
  --with-mail              同时初始化并启用本地 mcp_agent_mail（默认关闭，仅监听 127.0.0.1）
  --mail-port <port>       本地 mcp_agent_mail 端口（默认 8765）
  --enable-patrol          在单机模式显式启用 patrol 巡检模块（默认关闭）
  --no-pip                 创建 Python venv 但跳过联网 pip install（适合离线/沙盒演练）
  --skip-venv              跳过 Python venv 创建（仅初始化目录、仓库、配置与模板）

示例:
  # 1. WSL2 客户端模式接入已有中枢
  ./install-wsl.sh --mode client --hub-ssh my-hub --hub-url http://my-hub:8788

  # 2. 任意 WSL2 一键单机版（Windows 浏览器直开 http://localhost:8788）
  ./install-wsl.sh --mode standalone

  # 3. 无副作用演练与沙盒自测
  ./install-wsl.sh --mode standalone --dry-run
  ./install-wsl.sh --mode client --dry-run
  ./install-wsl.sh --mode standalone --prefix /tmp/xiaor-wsl-test --no-pip
EOF
}

# ---- Parse CLI arguments ----
parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --mode)
        MODE="${2:?--mode requires client or standalone}"
        shift 2
        ;;
      --mode=*)
        MODE="${1#*=}"
        shift
        ;;
      --reset-config)
        RESET_CONFIG=1
        shift
        ;;
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      --prefix)
        PREFIX="${2:?--prefix requires a directory path}"
        shift 2
        ;;
      --prefix=*)
        PREFIX="${1#*=}"
        shift
        ;;
      --xiaor-home)
        XIAOR_HOME_ARG="${2:?--xiaor-home requires a path}"
        shift 2
        ;;
      --node)
        NODE_NAME="${2:?--node requires a value}"
        shift 2
        ;;
      --owner)
        OWNER_NAME="${2:?--owner requires a value}"
        shift 2
        ;;
      --python)
        PYTHON_OVERRIDE="${2:?--python requires an executable path}"
        shift 2
        ;;
      --hub-ssh)
        HUB_SSH="${2:?--hub-ssh requires a value}"
        shift 2
        ;;
      --hub-url)
        HUB_URL="${2:?--hub-url requires a value}"
        shift 2
        ;;
      --hub-mem-remote)
        HUB_MEM_REMOTE="${2:?--hub-mem-remote requires a value}"
        shift 2
        ;;
      --hub-skills-remote)
        HUB_SKILLS_REMOTE="${2:?--hub-skills-remote requires a value}"
        shift 2
        ;;
      --hub-mail-mcp-url)
        HUB_MAIL_MCP_URL="${2:?--hub-mail-mcp-url requires a value}"
        shift 2
        ;;
      --mail-token-env)
        MAIL_TOKEN_ENV="${2:?--mail-token-env requires a variable name}"
        shift 2
        ;;
      --skip-remote-sync)
        SKIP_REMOTE_SYNC=1
        shift
        ;;
      --host)
        WORKBENCH_HOST="${2:?--host requires an address}"
        shift 2
        ;;
      --port)
        WORKBENCH_PORT="${2:?--port requires a port number}"
        shift 2
        ;;
      --with-mail)
        WITH_MAIL=1
        shift
        ;;
      --no-mail)
        WITH_MAIL=0
        shift
        ;;
      --mail-port)
        MAIL_PORT="${2:?--mail-port requires a port number}"
        shift 2
        ;;
      --enable-patrol)
        ENABLE_PATROL=1
        shift
        ;;
      --skip-venv)
        SKIP_VENV=1
        shift
        ;;
      --no-pip)
        NO_PIP=1
        shift
        ;;
      --skip-systemd)
        SKIP_SYSTEMD=1
        shift
        ;;
      --non-interactive|-y)
        NON_INTERACTIVE=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        log_err "未知参数: $1"
        usage >&2
        exit 2
        ;;
    esac
  done

  if [[ -z "${MODE}" ]]; then
    log_err "请指定安装模式：--mode client 或 --mode standalone"
    usage >&2
    exit 2
  fi
  if [[ "${MODE}" != "client" && "${MODE}" != "standalone" ]]; then
    log_err "无效模式 '${MODE}'，仅支持 client 或 standalone"
    exit 2
  fi
  if [[ "${WORKBENCH_HOST}" == "0.0.0.0" || "${WORKBENCH_HOST}" == "::" ]]; then
    log_err "安全护栏：禁止将工作台监听在 ${WORKBENCH_HOST}（公网暴露风险）；请使用 127.0.0.1 或指定内网 IP。"
    exit 2
  fi
  if [[ ! "${WORKBENCH_PORT}" =~ ^[0-9]+$ ]] || (( WORKBENCH_PORT < 1 || WORKBENCH_PORT > 65535 )); then
    log_err "无效工作台端口: ${WORKBENCH_PORT}"
    exit 2
  fi
  if [[ ! "${MAIL_PORT}" =~ ^[0-9]+$ ]] || (( MAIL_PORT < 1 || MAIL_PORT > 65535 )); then
    log_err "无效 mcp_agent_mail 端口: ${MAIL_PORT}"
    exit 2
  fi
}

# ---- Resolve sandbox-safe paths ----
resolve_paths() {
  local raw_host
  raw_host="$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo 'linux')"
  raw_host="$(printf '%s' "${raw_host}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-')"
  [[ -n "${raw_host}" ]] || raw_host="node"
  if [[ -z "${NODE_NAME}" ]]; then
    NODE_NAME="wsl-${raw_host}"
  fi

  if [[ -n "${PREFIX}" ]]; then
    # Normalize PREFIX to absolute path without requiring it to already exist
    case "${PREFIX}" in
      /*) ;;
      *) PREFIX="$(pwd)/${PREFIX}" ;;
    esac
    PREFIX="${PREFIX%/}"
    HOME_ROOT="${PREFIX}/home"
    XIAOR_HOME="${XIAOR_HOME_ARG:-${PREFIX}/xiaor}"
    SKIP_SYSTEMD=1
  else
    HOME_ROOT="${HOME}"
    XIAOR_HOME="${XIAOR_HOME_ARG:-${XIAOR_HOME:-${HOME}/.xiaor}}"
  fi

  CONFIG_HOME="${HOME_ROOT}/.config"
  BIN_DIR="${HOME_ROOT}/.local/bin"
  STATE_HOME="${HOME_ROOT}/.local/state"
  SYSTEMD_USER_DIR="${CONFIG_HOME}/systemd/user"
  CLIENT_ENV="${CONFIG_HOME}/xiaor/client.env"
  MEM_SYNC_CONFIG="${CONFIG_HOME}/mem-sync/config.json"
  SKILLS_SYNC_CONFIG="${CONFIG_HOME}/skills-sync/config.json"
  XIAOR_CONFIG="${XIAOR_HOME}/xiaor.yaml"

  if [[ "${MODE}" == "client" ]]; then
    if [[ -z "${HUB_SSH}" ]]; then
      if [[ "${DRY_RUN}" -eq 1 ]]; then
        HUB_SSH="your-hub"
        log_warn "未指定 --hub-ssh，--dry-run 模式使用占位中枢地址 '${HUB_SSH}' 演示"
      elif [[ "${NON_INTERACTIVE}" -eq 0 && -t 0 ]]; then
        printf '请输入中枢 SSH 目标（例如 my-hub 或 user@100.64.x.y）: '
        read -r HUB_SSH
      fi
    fi
    if [[ -z "${HUB_SSH}" ]]; then
      log_err "client 模式必须提供 --hub-ssh（或设置环境变量 XIAOR_HUB_SSH）"
      exit 2
    fi

    local hub_host="${HUB_SSH#*@}"
    hub_host="${hub_host%%:*}"
    if [[ -z "${HUB_URL}" ]]; then
      HUB_URL="http://${hub_host}:${WORKBENCH_PORT}"
    fi
    if [[ -z "${HUB_MEM_REMOTE}" ]]; then
      HUB_MEM_REMOTE="ssh://${HUB_SSH}/data/ai-memory.git"
    fi
    if [[ -z "${HUB_SKILLS_REMOTE}" ]]; then
      HUB_SKILLS_REMOTE="ssh://${HUB_SSH}/data/skills-hub.git"
    fi
    if [[ -z "${HUB_MAIL_MCP_URL}" ]]; then
      HUB_MAIL_MCP_URL="${HUB_URL%/}/mcp/"
    fi
    MEM_REPO="${HOME_ROOT}/.ai-memory"
    SKILLS_REPO="${HOME_ROOT}/.skills-hub"
    MEM_ROLE="client"
    SKILLS_ROLE="client"
    AGENT_MAIL_URL=""
  else
    HUB_SSH=""
    HUB_URL="http://${WORKBENCH_HOST}:${WORKBENCH_PORT}"
    if [[ "${WORKBENCH_HOST}" == "127.0.0.1" ]]; then
      BROWSER_URL="http://localhost:${WORKBENCH_PORT}"
    else
      BROWSER_URL="${HUB_URL}"
    fi
    MEM_REPO="${XIAOR_HOME}/ai-memory"
    SKILLS_REPO="${XIAOR_HOME}/skills-hub"
    HUB_MEM_REMOTE="${XIAOR_HOME}/repos/ai-memory.git"
    HUB_SKILLS_REMOTE="${XIAOR_HOME}/repos/skills-hub.git"
    MEM_ROLE="primary"
    SKILLS_ROLE="primary"
    if [[ "${WITH_MAIL}" -eq 1 ]]; then
      AGENT_MAIL_URL="http://127.0.0.1:${MAIL_PORT}"
      HUB_MAIL_MCP_URL="http://127.0.0.1:${MAIL_PORT}/mcp/"
    else
      AGENT_MAIL_URL="disabled"
      HUB_MAIL_MCP_URL=""
    fi
  fi

  if [[ "${MODE}" == "client" ]]; then
    BROWSER_URL="${HUB_URL}"
  fi
}

# ---- Pre-flight checks ----
preflight_check() {
  log_info "=== 1. 环境前置体检 ==="

  local os_name
  os_name="$(uname -s)"
  if [[ -r /proc/version ]] && grep -qiE 'microsoft|wsl' /proc/version; then
    IS_WSL2=1
    log_ok "检测到 WSL2 环境 (${WSL_DISTRO_NAME:-Linux}, /proc/version 含 Microsoft)"
    if [[ "${XIAOR_HOME}" == /mnt/[a-z]/* || "${HOME_ROOT}" == /mnt/[a-z]/* ]]; then
      log_warn "目标目录位于 Windows 挂载盘 (/mnt/*)，Git/venv 性能与 POSIX 权限会显著下降，建议放在 WSL2 Linux 文件系统（如 ~/.xiaor）。"
    fi
  elif [[ "${os_name}" == "Linux" ]]; then
    log_info "检测到原生 Linux 环境（非 WSL2），完全兼容本安装脚本。"
  else
    log_warn "当前环境为 ${os_name}（非 WSL2/Ubuntu）。"
    if [[ "${DRY_RUN}" -eq 0 && -z "${PREFIX}" ]]; then
      log_err "在非 Linux 宿主机上禁止直接写入真实 \$HOME；请使用 --dry-run 或 --prefix <沙盒目录> 演练。"
      exit 1
    fi
  fi

  # systemd detection
  if [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    SYSTEMD_AVAILABLE=1
    log_ok "检测到 systemd --user 正常运行"
  else
    SYSTEMD_AVAILABLE=0
    log_warn "未检测到活跃的 systemd --user 服务。"
    cat >&2 <<'EOF'
       若你在 Windows WSL2 中运行且希望自动启用定时同步与工作台后台服务，请按以下步骤开启 systemd：
         1) 在 WSL2 终端执行：
              sudo tee /etc/wsl.conf >/dev/null <<'WSLCONF'
              [boot]
              systemd=true
              WSLCONF
         2) 在 Windows PowerShell 中重启 WSL2：
              wsl --shutdown
         3) 重新打开 WSL2 终端，执行 `systemctl --user status` 验证成功后，再次运行本脚本。
EOF
  fi

  # Python 3.10+ check (auto-discover python3.13..3.10 / python3)
  local py_candidates=()
  if [[ -n "${PYTHON_OVERRIDE}" ]]; then
    py_candidates+=("${PYTHON_OVERRIDE}")
  else
    py_candidates+=(python3.13 python3.12 python3.11 python3.10 python3)
  fi
  local cand resolved found_any=""
  PYTHON_BIN=""
  for cand in "${py_candidates[@]}"; do
    if resolved="$(command -v "${cand}" 2>/dev/null)"; then
      [[ -n "${found_any}" ]] || found_any="${resolved}"
      if "${resolved}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        PYTHON_BIN="${resolved}"
        break
      fi
    fi
  done
  if [[ -z "${PYTHON_BIN}" ]]; then
    if [[ -n "${found_any}" ]]; then
      local bad_ver
      bad_ver="$("${found_any}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || echo 'unknown')"
      log_err "需要 Python 3.10+，已找到的最高版本不满足要求（${found_any}: ${bad_ver}）。请安装 python3.10+ 或通过 --python 指定。"
    else
      log_err "未找到 python3。请先安装：sudo apt update && sudo apt install -y python3 python3-venv"
    fi
    exit 1
  fi
  PYTHON_VER="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
  log_ok "Python ${PYTHON_VER} (${PYTHON_BIN})"

  if [[ "${MODE}" == "standalone" && "${SKIP_VENV}" -eq 0 ]]; then
    if "${PYTHON_BIN}" -m venv --help >/dev/null 2>&1; then
      log_ok "python3 -m venv 可用"
    else
      log_err "当前 python3 缺少 venv 模块，请执行：sudo apt update && sudo apt install -y python3-venv"
      exit 1
    fi
  fi

  # git check
  if ! command -v git >/dev/null 2>&1; then
    log_err "未找到 git。请先安装：sudo apt update && sudo apt install -y git"
    exit 1
  fi
  log_ok "$(git --version)"

  # ssh check
  if command -v ssh >/dev/null 2>&1; then
    local ssh_ver
    ssh_ver="$(ssh -V 2>&1 | head -n 1)"
    log_ok "${ssh_ver}"
  else
    if [[ "${MODE}" == "client" ]]; then
      log_err "client 模式需要 ssh 客户端。请先安装：sudo apt update && sudo apt install -y openssh-client"
      exit 1
    else
      log_warn "未检测到 ssh（standalone 模式不强制要求，可后续按需安装 openssh-client）"
    fi
  fi

  if [[ ! -d "${TEMPLATES_DIR}" ]]; then
    log_err "缺少模板目录：${TEMPLATES_DIR}"
    exit 1
  fi
}

# ---- Filesystem & Template Helpers ----
ensure_dir() {
  local dir="$1"
  local mode="${2:-}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "mkdir -p ${dir}${mode:+ (chmod ${mode})}"
    return 0
  fi
  mkdir -p "${dir}"
  if [[ -n "${mode}" ]]; then
    chmod "${mode}" "${dir}"
  fi
}

install_executable() {
  local src="$1"
  local dst="$2"
  if [[ ! -f "${src}" ]]; then
    log_warn "源文件暂不存在，跳过安装：${src}"
    return 1
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "install -m 0755 ${src} -> ${dst}"
    return 0
  fi
  mkdir -p "$(dirname "${dst}")"
  cp "${src}" "${dst}"
  chmod 0755 "${dst}"
  log_ok "已安装可执行文件：${dst}"
}

# Render a template using explicit ${KEY} replacements via Python stdlib (no eval, no envsubst dep).
render_template() {
  local tmpl="$1"
  local dest="$2"
  local chmod_mode="${3:-0644}"
  local preserve_existing="${4:-0}"

  if [[ ! -f "${tmpl}" ]]; then
    log_err "模板文件不存在：${tmpl}"
    exit 1
  fi

  if [[ "${preserve_existing}" -eq 1 && -f "${dest}" ]]; then
    log_info "保留已有用户文件（不覆盖）：${dest}"
    return 0
  fi

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "render $(basename "${tmpl}") -> ${dest}"
    return 0
  fi

  mkdir -p "$(dirname "${dest}")"

  local patrol_bool="false"
  [[ "${ENABLE_PATROL}" -eq 1 ]] && patrol_bool="true"
  local mail_bool="false"
  [[ "${WITH_MAIL}" -eq 1 ]] && mail_bool="true"

  T_INSTALL_MODE="${MODE}" \
  T_NODE_NAME="${NODE_NAME}" \
  T_OWNER_NAME="${OWNER_NAME}" \
  T_HOME_ROOT="${HOME_ROOT}" \
  T_CONFIG_HOME="${CONFIG_HOME}" \
  T_XIAOR_HOME="${XIAOR_HOME}" \
  T_XIAOR_CONFIG="${XIAOR_CONFIG}" \
  T_BIN_DIR="${BIN_DIR}" \
  T_CLIENT_ENV="${CLIENT_ENV}" \
  T_HUB_SSH="${HUB_SSH}" \
  T_HUB_URL="${HUB_URL}" \
  T_HUB_MAIL_MCP_URL="${HUB_MAIL_MCP_URL}" \
  T_AGENT_MAIL_URL="${AGENT_MAIL_URL}" \
  T_MEM_SYNC_CONFIG="${MEM_SYNC_CONFIG}" \
  T_SKILLS_SYNC_CONFIG="${SKILLS_SYNC_CONFIG}" \
  T_MEM_ROLE="${MEM_ROLE}" \
  T_MEM_REPO="${MEM_REPO}" \
  T_MEM_REMOTE="${HUB_MEM_REMOTE}" \
  T_MEM_BRANCH="main" \
  T_SKILLS_ROLE="${SKILLS_ROLE}" \
  T_SKILLS_REPO="${SKILLS_REPO}" \
  T_SKILLS_REMOTE="${HUB_SKILLS_REMOTE}" \
  T_SKILLS_BRANCH="main" \
  T_WORKBENCH_HOST="${WORKBENCH_HOST}" \
  T_WORKBENCH_PORT="${WORKBENCH_PORT}" \
  T_WORKBENCH_DIR="${XIAOR_HOME}/workbench" \
  T_WORKBENCH_VENV="${XIAOR_HOME}/workbench/.venv" \
  T_WORKBENCH_STATIC_DIR="${XIAOR_HOME}/workbench/static" \
  T_WORKBENCH_EXEC="${WORKBENCH_EXEC:-${XIAOR_HOME}/workbench/.venv/bin/python3 -m backend.app}" \
  T_MAIL_DIR="${XIAOR_HOME}/mcp-agent-mail" \
  T_MAIL_VENV="${XIAOR_HOME}/mcp-agent-mail/.venv" \
  T_MAIL_PORT="${MAIL_PORT}" \
  T_PATROL_ENABLED="${patrol_bool}" \
  T_MAIL_ENABLED="${mail_bool}" \
  T_PYTHON_BIN="${PYTHON_BIN}" \
  "${PYTHON_BIN}" - "${tmpl}" "${dest}" <<'PY'
import os, pathlib, sys

tmpl_path = pathlib.Path(sys.argv[1])
dest_path = pathlib.Path(sys.argv[2])
text = tmpl_path.read_text(encoding="utf-8")

mapping = {
    k[2:]: v
    for k, v in os.environ.items()
    if k.startswith("T_")
}
for key, val in mapping.items():
    text = text.replace("${" + key + "}", val)

tmp = dest_path.with_name(dest_path.name + ".tmp")
tmp.write_text(text, encoding="utf-8")
os.replace(tmp, dest_path)
PY

  chmod "${chmod_mode}" "${dest}"
  log_ok "已生成：${dest}"
}

# ---- Safe MCP Config Merger (Claude Code / Codex / Antigravity) ----
# Strictly preserves all existing settings and other MCP servers.
merge_mcp_configs() {
  local mail_url="$1"
  if [[ -z "${mail_url}" ]]; then
    return 0
  fi

  log_info "=== 合并 WSL 本地 CLI 的 MCP 配置（指向 ${mail_url}，不覆盖已有 MCP） ==="

  local claude_cfg="${HOME_ROOT}/.claude.json"
  local codex_cfg="${HOME_ROOT}/.codex/config.toml"
  local agy_cfg="${HOME_ROOT}/.gemini/config/mcp_config.json"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "merge Claude Code MCP -> ${claude_cfg} (key: mcpServers.mcp_agent_mail)"
    log_dry "merge Codex MCP       -> ${codex_cfg} (table: [mcp_servers.mcp_agent_mail])"
    log_dry "merge Antigravity MCP -> ${agy_cfg} (key: mcpServers.mcp_agent_mail)"
    return 0
  fi

  "${PYTHON_BIN}" - "${claude_cfg}" "${codex_cfg}" "${agy_cfg}" "${mail_url}" "${MAIL_TOKEN_ENV}" <<'PY'
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sys

claude_path = pathlib.Path(sys.argv[1])
codex_path = pathlib.Path(sys.argv[2])
agy_path = pathlib.Path(sys.argv[3])
mail_url = sys.argv[4]
token_env = sys.argv[5].strip()
stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def backup_if_exists(path: pathlib.Path) -> None:
    if path.is_file() and path.stat().st_size > 0:
        bak = path.with_name(f"{path.name}.bak-xiaor-{stamp}")
        shutil.copy2(path, bak)


def atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def merge_json_mcp(path: pathlib.Path, entry: dict) -> list[str]:
    data = {}
    if path.is_file():
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"{path} root must be a JSON object")
            backup_if_exists(path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path} mcpServers must be a JSON object")
    preserved = [k for k in servers.keys() if k != "mcp_agent_mail"]
    servers["mcp_agent_mail"] = entry
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return preserved


def merge_codex_toml(path: pathlib.Path, url: str, token_var: str) -> None:
    lines_new = [
        "[mcp_servers.mcp_agent_mail]",
        f'url = "{url}"',
    ]
    if token_var:
        lines_new.append(f'bearer_token_env_var = "{token_var}"')
    block = "\n".join(lines_new) + "\n"

    if not path.is_file():
        atomic_write(path, block)
        return

    raw = path.read_text(encoding="utf-8")
    backup_if_exists(path)
    if not raw.strip():
        atomic_write(path, block)
        return

    header_re = re.compile(r'^\s*\[mcp_servers\.(?:"mcp_agent_mail"|mcp_agent_mail)\]\s*(#.*)?$')
    any_table_re = re.compile(r'^\s*\[.+\]\s*(#.*)?$')
    src_lines = raw.splitlines(keepends=True)

    out = []
    i = 0
    replaced = False
    while i < len(src_lines):
        if header_re.match(src_lines[i]):
            replaced = True
            out.append(block)
            i += 1
            while i < len(src_lines) and not any_table_re.match(src_lines[i]):
                i += 1
            continue
        out.append(src_lines[i])
        i += 1

    result = "".join(out)
    if not replaced:
        if result and not result.endswith("\n"):
            result += "\n"
        if result and not result.endswith("\n\n"):
            result += "\n"
        result += block

    atomic_write(path, result)


claude_entry = {"type": "http", "url": mail_url}
agy_entry = {"url": mail_url}
if token_env:
    claude_entry["headers"] = {"Authorization": f"Bearer ${{{token_env}}}"}
    agy_entry["headers"] = {"Authorization": f"Bearer ${{{token_env}}}"}

p_claude = merge_json_mcp(claude_path, claude_entry)
print(f"[ OK ] Claude Code MCP 已合并：{claude_path}（保留原有 MCP: {len(p_claude)} 个）")

merge_codex_toml(codex_path, mail_url, token_env)
print(f"[ OK ] Codex MCP 已合并：{codex_path}")

p_agy = merge_json_mcp(agy_path, agy_entry)
print(f"[ OK ] Antigravity MCP 已合并：{agy_path}（保留原有 MCP: {len(p_agy)} 个）")
PY
}

# ---- systemd helper ----
apply_systemd_units() {
  local units_to_enable=("$@")
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "systemctl --user daemon-reload"
    if [[ "${#units_to_enable[@]}" -gt 0 ]]; then
      log_dry "systemctl --user enable --now ${units_to_enable[*]}"
    fi
    return 0
  fi

  if [[ "${SKIP_SYSTEMD}" -eq 1 ]]; then
    log_info "已跳过 systemctl 操作（--prefix 沙盒或 --skip-systemd），unit 文件已渲染至：${SYSTEMD_USER_DIR}"
    return 0
  fi

  if [[ "${SYSTEMD_AVAILABLE}" -eq 0 ]]; then
    log_warn "systemd --user 未激活，unit 文件已就位但未自动启用：${SYSTEMD_USER_DIR}"
    return 0
  fi

  systemctl --user daemon-reload
  if [[ "${#units_to_enable[@]}" -gt 0 ]]; then
    systemctl --user enable --now "${units_to_enable[@]}"
    log_ok "已启用并启动 systemd 用户单元：${units_to_enable[*]}"
  fi
}

# ---- Detect Workbench launch command in xiaor-cluster/workbench ----
detect_workbench_exec() {
  local wb_dir="$1"
  local wb_venv="$2"
  local backend_dir="${wb_dir}/backend"
  if [[ -f "${backend_dir}/run.py" ]]; then
    printf '%s %s\n' "${wb_venv}/bin/python3" "${backend_dir}/run.py"
  elif [[ -f "${backend_dir}/main.py" ]]; then
    printf '%s -m backend.main\n' "${wb_venv}/bin/python3"
  elif [[ -f "${backend_dir}/app.py" ]]; then
    printf '%s -m backend.app\n' "${wb_venv}/bin/python3"
  elif [[ -f "${backend_dir}/server.py" ]]; then
    printf '%s %s\n' "${wb_venv}/bin/python3" "${backend_dir}/server.py"
  else
    printf '%s -m uvicorn backend.app:app --host %s --port %s\n' "${wb_venv}/bin/python3" "${WORKBENCH_HOST}" "${WORKBENCH_PORT}"
  fi
}

# ---- Standalone Local Git Repo Bootstrap ----
init_local_bare_and_clone() {
  local bare_repo="$1"
  local work_dir="$2"
  local kind="$3"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "git init --bare ${bare_repo} (0700, default branch main)"
    log_dry "bootstrap working clone ${work_dir} (${kind}) & push origin main"
    return 0
  fi

  mkdir -p "$(dirname "${bare_repo}")"
  chmod 0700 "$(dirname "${bare_repo}")"

  if [[ ! -d "${bare_repo}" ]]; then
    git init --bare "${bare_repo}" >/dev/null
    git --git-dir="${bare_repo}" symbolic-ref HEAD refs/heads/main
    chmod 0700 "${bare_repo}"
    log_ok "已初始化本地裸仓库：${bare_repo}"
  else
    log_info "复用已有本地裸仓库：${bare_repo}"
  fi

  if [[ ! -d "${work_dir}/.git" ]]; then
    mkdir -p "$(dirname "${work_dir}")"
    git clone "${bare_repo}" "${work_dir}" >/dev/null 2>&1 || true
    if [[ ! -d "${work_dir}/.git" ]]; then
      mkdir -p "${work_dir}"
      git -C "${work_dir}" init >/dev/null
      git -C "${work_dir}" symbolic-ref HEAD refs/heads/main
      git -C "${work_dir}" remote add origin "${bare_repo}"
    fi
    git -C "${work_dir}" checkout -B main >/dev/null 2>&1 || true
  fi

  git -C "${work_dir}" config user.name "${NODE_NAME}"
  git -C "${work_dir}" config user.email "${NODE_NAME}@xiaor.local"

  if [[ "${kind}" == "ai-memory" ]]; then
    if [[ ! -f "${work_dir}/MEMORY.md" ]]; then
      cat > "${work_dir}/MEMORY.md" <<'EOF'
# 共享记忆索引（MEMORY.md）

本仓库由 `mem-sync` 托管，作为单机或跨端共享记忆的唯一真相。

- [AGENTS-REGISTRY.md](AGENTS-REGISTRY.md) — 本机与集群 Agent 户口本
- [OPEN-DECISIONS.md](OPEN-DECISIONS.md) — 待主人拍板事项清单
EOF
    fi
    if [[ ! -f "${work_dir}/AGENTS-REGISTRY.md" ]]; then
      cat > "${work_dir}/AGENTS-REGISTRY.md" <<EOF
# Agent 户口本（AGENTS-REGISTRY）

| 名称 | 节点 | 模式 | 状态 | 说明 |
|---|---|---|---|---|
| 小r (router) | ${NODE_NAME} | standalone | active | 本地主助手与工作台入口 |
EOF
    fi
    if [[ ! -f "${work_dir}/OPEN-DECISIONS.md" ]]; then
      cat > "${work_dir}/OPEN-DECISIONS.md" <<'EOF'
# 待拍板事项（OPEN-DECISIONS）

暂无待拍板事项。
EOF
    fi
  elif [[ "${kind}" == "skills-hub" ]]; then
    local sub
    for sub in core equip academic tools _archive; do
      mkdir -p "${work_dir}/${sub}"
      [[ -f "${work_dir}/${sub}/.gitkeep" ]] || : > "${work_dir}/${sub}/.gitkeep"
    done
    render_template "${TEMPLATES_DIR}/skills-manifest.standalone.yaml.tmpl" "${work_dir}/manifest.yaml" 0644 1
  fi

  # Commit and push if bare repo has no main branch yet or working tree has bootstrap changes
  if ! git -C "${work_dir}" rev-parse --verify HEAD >/dev/null 2>&1 || [[ -n "$(git -C "${work_dir}" status --porcelain)" ]]; then
    git -C "${work_dir}" add -A
    if ! git -C "${work_dir}" diff --cached --quiet; then
      git -C "${work_dir}" -c user.name="${NODE_NAME}" -c user.email="${NODE_NAME}@xiaor.local" \
        commit -m "bootstrap(${NODE_NAME}): initialize standalone ${kind}" >/dev/null
    fi
  fi
  if ! git --git-dir="${bare_repo}" rev-parse --verify refs/heads/main >/dev/null 2>&1; then
    git -C "${work_dir}" push -u origin main >/dev/null
    log_ok "已完成 ${kind} 初始提交并推送至本地裸库"
  else
    git -C "${work_dir}" push origin main >/dev/null 2>&1 || true
    log_ok "已就绪本地工作克隆：${work_dir}"
  fi
}

# ---- Mode 1: Client installation ----
run_client_mode() {
  log_info "=== 2. 执行 WSL2 客户端模式部署（--mode client） ==="
  log_info "节点名: ${NODE_NAME} | 中枢 SSH: ${HUB_SSH} | 工作台: ${HUB_URL}"

  ensure_dir "${CONFIG_HOME}/xiaor" 0700
  ensure_dir "${CONFIG_HOME}/mem-sync" 0700
  ensure_dir "${CONFIG_HOME}/skills-sync" 0700
  ensure_dir "${BIN_DIR}" 0755
  ensure_dir "${STATE_HOME}/xiaor" 0700
  ensure_dir "${SYSTEMD_USER_DIR}" 0755

  render_template "${TEMPLATES_DIR}/client.env.tmpl" "${CLIENT_ENV}" 0600 0
  render_template "${TEMPLATES_DIR}/mem-sync.config.json.tmpl" "${MEM_SYNC_CONFIG}" 0600 0
  render_template "${TEMPLATES_DIR}/skills-sync.config.json.tmpl" "${SKILLS_SYNC_CONFIG}" 0600 0

  # Install CLIs
  install_executable "${CLUSTER_ROOT}/mem-sync/mem-sync" "${BIN_DIR}/mem-sync" || true
  if [[ -f "${CLUSTER_ROOT}/skills-sync/skills-sync" ]]; then
    install_executable "${CLUSTER_ROOT}/skills-sync/skills-sync" "${BIN_DIR}/skills-sync" || true
  else
    log_warn "仓库暂未包含 skills-sync/skills-sync，已先生成配置文件 ${SKILLS_SYNC_CONFIG}；待同步仓库后复制至 ${BIN_DIR}/skills-sync 即可。"
  fi
  render_template "${TEMPLATES_DIR}/router-client.sh.tmpl" "${BIN_DIR}/router" 0755 0

  # Render systemd user units
  render_template "${TEMPLATES_DIR}/systemd/xiaor-mem-sync.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-mem-sync.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-mem-sync.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-mem-sync.timer" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-skills-sync.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-skills-sync.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-skills-sync.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-skills-sync.timer" 0644 0

  # Initial remote sync if hub SSH is reachable
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "ssh -o BatchMode=yes -o ConnectTimeout=5 ${HUB_SSH} true"
    log_dry "${BIN_DIR}/mem-sync --config ${MEM_SYNC_CONFIG} init --node ${NODE_NAME} --remote ${HUB_MEM_REMOTE} --repo ${MEM_REPO} --role client"
    if [[ ! -e "${SKILLS_REPO}/.git" ]]; then
      log_dry "${BIN_DIR}/skills-sync --config ${SKILLS_SYNC_CONFIG} init --node ${NODE_NAME} --remote ${HUB_SKILLS_REMOTE} --repo ${SKILLS_REPO} --path-var XIAOR_HOME=${XIAOR_HOME}"
    fi
    log_dry "${BIN_DIR}/skills-sync --config ${SKILLS_SYNC_CONFIG} sync --quiet"
  elif [[ "${SKIP_REMOTE_SYNC}" -eq 1 ]]; then
    log_info "已按 --skip-remote-sync 跳过首次远程 SSH 同步。"
  else
    if ssh -o BatchMode=yes -o ConnectTimeout=5 "${HUB_SSH}" true >/dev/null 2>&1; then
      log_ok "SSH 中枢免密连通正常：${HUB_SSH}"
      if [[ -x "${BIN_DIR}/mem-sync" ]]; then
        HOME="${HOME_ROOT}" "${BIN_DIR}/mem-sync" --config "${MEM_SYNC_CONFIG}" init \
          --node "${NODE_NAME}" --remote "${HUB_MEM_REMOTE}" --repo "${MEM_REPO}" --role client >/dev/null \
          && log_ok "mem-sync 已初始化并拉取共享记忆：${MEM_REPO}" \
          || log_warn "mem-sync init 未完全成功，请稍后手动执行：mem-sync --config ${MEM_SYNC_CONFIG} sync"
      fi
      if [[ -x "${BIN_DIR}/skills-sync" ]]; then
        if [[ ! -e "${SKILLS_REPO}/.git" ]] && ! HOME="${HOME_ROOT}" "${BIN_DIR}/skills-sync" --config "${SKILLS_SYNC_CONFIG}" init \
          --node "${NODE_NAME}" --remote "${HUB_SKILLS_REMOTE}" --repo "${SKILLS_REPO}" --path-var "XIAOR_HOME=${XIAOR_HOME}"; then
          log_warn "skills-sync init 未成功，请确认中枢裸库后重试"
        elif HOME="${HOME_ROOT}" "${BIN_DIR}/skills-sync" --config "${SKILLS_SYNC_CONFIG}" sync --quiet; then
          log_ok "skills-sync 已完成首次同步：${SKILLS_REPO}"
        else
          log_warn "skills-sync 首次同步未完成，请确认中枢裸库后手动运行 skills-sync sync"
        fi
      fi
    else
      log_warn "当前无法通过免密 SSH 连接 ${HUB_SSH}（可能尚未配置 Headscale/SSH 密钥或处于离线沙盒）。"
      log_info "配好 SSH 后手动执行："
      log_info "  ${BIN_DIR}/mem-sync --config ${MEM_SYNC_CONFIG} init --node ${NODE_NAME} --remote ${HUB_MEM_REMOTE} --repo ${MEM_REPO}"
      if [[ ! -e "${SKILLS_REPO}/.git" ]]; then
        log_info "  ${BIN_DIR}/skills-sync --config ${SKILLS_SYNC_CONFIG} init --node ${NODE_NAME} --remote ${HUB_SKILLS_REMOTE} --repo ${SKILLS_REPO} --path-var XIAOR_HOME=${XIAOR_HOME}"
      fi
      log_info "  ${BIN_DIR}/skills-sync --config ${SKILLS_SYNC_CONFIG} sync"
    fi
  fi

  # Merge MCP configs for Claude Code / Codex / Antigravity
  merge_mcp_configs "${HUB_MAIL_MCP_URL}"

  # Enable systemd user timers
  local timers=("xiaor-mem-sync.timer")
  if [[ -x "${BIN_DIR}/skills-sync" || "${DRY_RUN}" -eq 1 ]]; then
    timers+=("xiaor-skills-sync.timer")
  fi
  apply_systemd_units "${timers[@]}"
}

# ---- Mode 2: Standalone installation ----
run_standalone_mode() {
  log_info "=== 2. 执行 WSL2 单机独立模式部署（--mode standalone） ==="
  log_info "XIAOR_HOME: ${XIAOR_HOME} | 节点名: ${NODE_NAME} | 监听: ${WORKBENCH_HOST}:${WORKBENCH_PORT}"

  ensure_dir "${XIAOR_HOME}" 0700
  ensure_dir "${XIAOR_HOME}/repos" 0700
  ensure_dir "${XIAOR_HOME}/board" 0755
  ensure_dir "${XIAOR_HOME}/router/core" 0755
  ensure_dir "${XIAOR_HOME}/router/workspace/notes" 0755
  ensure_dir "${XIAOR_HOME}/router/workspace/tracking" 0755
  ensure_dir "${XIAOR_HOME}/router/workspace/drafts" 0755
  ensure_dir "${XIAOR_HOME}/router/skills" 0755
  ensure_dir "${XIAOR_HOME}/router/logs" 0700
  ensure_dir "${XIAOR_HOME}/router/reports" 0755
  ensure_dir "${XIAOR_HOME}/router/sessions" 0700
  ensure_dir "${XIAOR_HOME}/router/state" 0700
  ensure_dir "${XIAOR_HOME}/secrets" 0700
  ensure_dir "${XIAOR_HOME}/workers" 0755
  ensure_dir "${XIAOR_HOME}/jobs" 0755
  ensure_dir "${XIAOR_HOME}/upload" 0700
  ensure_dir "${XIAOR_HOME}/workbench" 0755
  ensure_dir "${CONFIG_HOME}/xiaor" 0700
  ensure_dir "${CONFIG_HOME}/mem-sync" 0700
  ensure_dir "${CONFIG_HOME}/skills-sync" 0700
  ensure_dir "${BIN_DIR}" 0755
  ensure_dir "${STATE_HOME}/xiaor" 0700
  ensure_dir "${SYSTEMD_USER_DIR}" 0755

  # Bootstrap local Git repos
  init_local_bare_and_clone "${HUB_MEM_REMOTE}" "${MEM_REPO}" "ai-memory"
  init_local_bare_and_clone "${HUB_SKILLS_REMOTE}" "${SKILLS_REPO}" "skills-hub"

  local router_config="${XIAOR_HOME}/router/xiaor.yaml"
  local config_file backup
  if [[ "${RESET_CONFIG}" -eq 1 ]]; then
    for config_file in "${XIAOR_CONFIG}" "${router_config}"; do
      [[ -f "${config_file}" ]] || continue
      if [[ "${config_file}" == "${router_config}" && "${router_config}" -ef "${XIAOR_CONFIG}" ]]; then
        continue
      fi
      if [[ "${DRY_RUN}" -eq 1 ]]; then
        log_dry "备份 ${config_file}"
      else
        backup="$(mktemp "${config_file}.bak.XXXXXX")"
        cat "${config_file}" > "${backup}"
        log_ok "配置备份：${backup}"
      fi
    done
  elif [[ ! -e "${XIAOR_CONFIG}" && -f "${router_config}" ]]; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      log_dry "沿用已有配置 ${router_config} -> ${XIAOR_CONFIG}"
    else
      ln -s "router/xiaor.yaml" "${XIAOR_CONFIG}"
    fi
  fi
  render_template "${TEMPLATES_DIR}/xiaor.standalone.yaml.tmpl" "${XIAOR_CONFIG}" 0600 "$((1 - RESET_CONFIG))"
  render_template "${TEMPLATES_DIR}/persona.standalone.md.tmpl" "${XIAOR_HOME}/persona.md" 0644 1
  if [[ ! -f "${router_config}" || "${RESET_CONFIG}" -eq 1 ]]; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      log_dry "ln -sfn ../xiaor.yaml ${router_config}"
    else
      ln -sfn "../xiaor.yaml" "${router_config}"
    fi
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "ln -sfn ../persona.md ${XIAOR_HOME}/router/persona.md"
  else
    ln -sfn "../persona.md" "${XIAOR_HOME}/router/persona.md"
  fi
  render_template "${TEMPLATES_DIR}/client.env.tmpl" "${CLIENT_ENV}" 0600 0
  render_template "${TEMPLATES_DIR}/mem-sync.config.json.tmpl" "${MEM_SYNC_CONFIG}" 0600 0
  render_template "${TEMPLATES_DIR}/skills-sync.config.json.tmpl" "${SKILLS_SYNC_CONFIG}" 0600 0

  # Seed board LIVE-STATE.json & OPEN-DECISIONS.md so Workbench Tab 1 renders cleanly on first boot
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "seed ${XIAOR_HOME}/board/LIVE-STATE.json and OPEN-DECISIONS.md"
  else
    if [[ ! -f "${XIAOR_HOME}/board/LIVE-STATE.json" ]]; then
      "${PYTHON_BIN}" - "${XIAOR_HOME}/board/LIVE-STATE.json" "${NODE_NAME}" <<'PY'
import datetime as dt, json, pathlib, sys
p = pathlib.Path(sys.argv[1])
node = sys.argv[2]
payload = {
    "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    "mode": "standalone",
    "node": node,
    "devices": [{"name": node, "role": "standalone-hub", "status": "online"}],
    "workers": [],
    "alerts": [],
}
p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
      log_ok "已生成初始实况快照：${XIAOR_HOME}/board/LIVE-STATE.json"
    fi
    if [[ ! -f "${XIAOR_HOME}/board/OPEN-DECISIONS.md" ]]; then
      cp "${MEM_REPO}/OPEN-DECISIONS.md" "${XIAOR_HOME}/board/OPEN-DECISIONS.md"
    fi
  fi

  # Install CLIs
  install_executable "${CLUSTER_ROOT}/mem-sync/mem-sync" "${BIN_DIR}/mem-sync" || true
  if [[ -f "${CLUSTER_ROOT}/skills-sync/skills-sync" ]]; then
    install_executable "${CLUSTER_ROOT}/skills-sync/skills-sync" "${BIN_DIR}/skills-sync" || true
  fi
  render_template "${TEMPLATES_DIR}/router-client.sh.tmpl" "${BIN_DIR}/router" 0755 0

  # Copy router-core scripts & instructions if present
  if [[ -d "${CLUSTER_ROOT}/router-core" ]]; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      log_dry "sync ${CLUSTER_ROOT}/router-core/{*.py,instructions.md} -> ${XIAOR_HOME}/router/core/"
    else
      cp -f "${CLUSTER_ROOT}/router-core/"*.py "${XIAOR_HOME}/router/core/" 2>/dev/null || true
      if [[ -f "${CLUSTER_ROOT}/router-core/instructions.md" ]]; then
        cp -f "${CLUSTER_ROOT}/router-core/instructions.md" "${XIAOR_HOME}/router/core/instructions.md"
      fi
      log_ok "已同步 router-core 核心脚本至 ${XIAOR_HOME}/router/core/"
    fi
  fi

  # Stage unified 6-tab Web Workbench backend & static files
  local wb_dir="${XIAOR_HOME}/workbench"
  local wb_backend="${wb_dir}/backend"
  local wb_static="${wb_dir}/static"
  local wb_venv="${wb_dir}/.venv"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log_dry "sync ${CLUSTER_ROOT}/workbench/backend -> ${wb_backend}"
    log_dry "sync ${CLUSTER_ROOT}/workbench/static  -> ${wb_static}"
    if [[ "${SKIP_VENV}" -eq 0 ]]; then
      log_dry "${PYTHON_BIN} -m venv ${wb_venv}"
      if [[ "${NO_PIP}" -eq 0 ]]; then
        log_dry "${wb_venv}/bin/pip install -r ${wb_dir}/requirements.txt (if present)"
      fi
    fi
  else
    mkdir -p "${wb_backend}" "${wb_static}"
    if [[ -d "${CLUSTER_ROOT}/workbench/backend" ]]; then
      cp -R "${CLUSTER_ROOT}/workbench/backend/." "${wb_backend}/"
      log_ok "已同步工作台后端至 ${wb_backend}"
    else
      log_warn "仓库暂未找到 workbench/backend，已预建目录 ${wb_backend}"
    fi
    if [[ -f "${CLUSTER_ROOT}/workbench/requirements.txt" ]]; then
      cp "${CLUSTER_ROOT}/workbench/requirements.txt" "${wb_dir}/requirements.txt"
    fi
    if [[ -d "${CLUSTER_ROOT}/workbench/static" ]]; then
      cp -R "${CLUSTER_ROOT}/workbench/static/." "${wb_static}/"
      log_ok "已同步工作台前端静态资源至 ${wb_static}"
    else
      log_warn "仓库暂未找到 workbench/static，已预建目录 ${wb_static}"
    fi

    if [[ "${SKIP_VENV}" -eq 0 ]]; then
      if [[ ! -x "${wb_venv}/bin/python3" ]]; then
        "${PYTHON_BIN}" -m venv "${wb_venv}"
        log_ok "已创建工作台独立 Python venv：${wb_venv}"
      else
        log_info "复用已有工作台 venv：${wb_venv}"
      fi
      local req_file=""
      if [[ -f "${wb_dir}/requirements.txt" ]]; then
        req_file="${wb_dir}/requirements.txt"
      elif [[ -f "${wb_backend}/requirements.txt" ]]; then
        req_file="${wb_backend}/requirements.txt"
      fi
      if [[ "${NO_PIP}" -eq 0 && -n "${req_file}" ]]; then
        if "${wb_venv}/bin/pip" install --quiet -r "${req_file}"; then
          log_ok "已安装工作台 Python 依赖（${req_file}）"
        else
          log_warn "pip 安装工作台依赖失败（可能处于离线环境），请联网后手动运行：${wb_venv}/bin/pip install -r ${req_file}"
        fi
      elif [[ "${NO_PIP}" -eq 1 ]]; then
        log_info "已按 --no-pip 跳过 pip 依赖联网安装"
      fi
    else
      log_info "已按 --skip-venv 跳过 Python venv 创建"
    fi
  fi

  WORKBENCH_EXEC="$(detect_workbench_exec "${wb_dir}" "${wb_venv}")"

  # Verify local mem-sync & skills-sync work cleanly against local bare repos in standalone mode
  if [[ "${DRY_RUN}" -eq 0 && -x "${BIN_DIR}/mem-sync" ]]; then
    if HOME="${HOME_ROOT}" "${BIN_DIR}/mem-sync" --config "${MEM_SYNC_CONFIG}" sync --quiet >/dev/null 2>&1; then
      log_ok "本地 mem-sync 闭环校验通过"
    else
      log_warn "本地 mem-sync 首次校验返回非零（可运行 mem-sync --config ${MEM_SYNC_CONFIG} status 排查）"
    fi
  fi
  if [[ "${DRY_RUN}" -eq 0 && -x "${BIN_DIR}/skills-sync" ]]; then
    if HOME="${HOME_ROOT}" SKILLS_SYNC_STATE_DIR="${STATE_HOME}/skills-sync" \
      "${BIN_DIR}/skills-sync" --config "${SKILLS_SYNC_CONFIG}" status --json >/dev/null 2>&1; then
      log_ok "本地 skills-sync 状态与 manifest 校验通过"
    else
      log_warn "本地 skills-sync 首次校验返回非零（可运行 skills-sync --config ${SKILLS_SYNC_CONFIG} status 排查）"
    fi
  fi

  # Optional local mcp_agent_mail
  if [[ "${WITH_MAIL}" -eq 1 ]]; then
    log_info "=== 启用可选本地 mcp_agent_mail（127.0.0.1:${MAIL_PORT}） ==="
    local mail_dir="${XIAOR_HOME}/mcp-agent-mail"
    local mail_venv="${mail_dir}/.venv"
    ensure_dir "${mail_dir}/archive" 0700
    if [[ "${DRY_RUN}" -eq 1 ]]; then
      log_dry "${PYTHON_BIN} -m venv ${mail_venv} && install mcp-agent-mail"
    elif [[ "${SKIP_VENV}" -eq 0 ]]; then
      if [[ ! -x "${mail_venv}/bin/python3" ]]; then
        "${PYTHON_BIN}" -m venv "${mail_venv}"
        log_ok "已创建本地 mcp_agent_mail venv：${mail_venv}"
      fi
      if [[ "${NO_PIP}" -eq 0 ]]; then
        "${mail_venv}/bin/pip" install --quiet "mcp-agent-mail" \
          && log_ok "已安装 mcp_agent_mail Python 包" \
          || log_warn "未能自动 pip 安装 mcp-agent-mail，请参考官方仓库 Dicklesworthstone/mcp_agent_mail 在 ${mail_venv} 内手动安装"
      fi
    fi
    render_template "${TEMPLATES_DIR}/systemd/xiaor-agent-mail.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-agent-mail.service" 0644 0
    merge_mcp_configs "${HUB_MAIL_MCP_URL}"
  fi

  # Render systemd user units
  render_template "${TEMPLATES_DIR}/systemd/xiaor-workbench.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-workbench.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-mem-sync.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-mem-sync.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-mem-sync.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-mem-sync.timer" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-skills-sync.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-skills-sync.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-skills-sync.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-skills-sync.timer" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-patrol.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-patrol.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-patrol.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-patrol.timer" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-briefing.service.tmpl" "${SYSTEMD_USER_DIR}/xiaor-briefing.service" 0644 0
  render_template "${TEMPLATES_DIR}/systemd/xiaor-briefing.timer.tmpl" "${SYSTEMD_USER_DIR}/xiaor-briefing.timer" 0644 0

  # Enable active units (patrol & briefing stay disabled unless --enable-patrol was passed)
  local units=("xiaor-workbench.service" "xiaor-mem-sync.timer")
  if [[ -x "${BIN_DIR}/skills-sync" || "${DRY_RUN}" -eq 1 ]]; then
    units+=("xiaor-skills-sync.timer")
  fi
  if [[ "${WITH_MAIL}" -eq 1 ]]; then
    units+=("xiaor-agent-mail.service")
  fi
  if [[ "${ENABLE_PATROL}" -eq 1 ]]; then
    units+=("xiaor-patrol.timer" "xiaor-briefing.timer")
  fi
  apply_systemd_units "${units[@]}"
}

# ---- Final Summary ----
print_summary() {
  echo
  log_info "=== 安装摘要 (${MODE} 模式$( [[ "${DRY_RUN}" -eq 1 ]] && printf ' · DRY-RUN' )) ==="
  printf '  节点名          : %s\n' "${NODE_NAME}"
  printf '  XIAOR_HOME      : %s\n' "${XIAOR_HOME}"
  printf '  CLI 目录        : %s\n' "${BIN_DIR}"
  printf '  记忆仓库        : %s -> %s\n' "${MEM_REPO}" "${HUB_MEM_REMOTE}"
  printf '  技能仓库        : %s -> %s\n' "${SKILLS_REPO}" "${HUB_SKILLS_REMOTE}"
  if [[ -n "${HUB_MAIL_MCP_URL}" ]]; then
    printf '  MCP Mail 端点   : %s\n' "${HUB_MAIL_MCP_URL}"
  fi
  printf '  Windows 浏览器  : %s\n' "${BROWSER_URL}"
  echo
  if [[ "${MODE}" == "standalone" ]]; then
    printf '  巡检模块 patrol : %s（可随时在 %s 或 Web 第 6 页签开关）\n' \
      "$([[ "${ENABLE_PATROL}" -eq 1 ]] && echo '已开启' || echo '默认关闭')" "${XIAOR_CONFIG}"
    printf '  助手人设文件    : %s\n' "${XIAOR_HOME}/persona.md"
  fi
  echo
  echo "  若 ${BIN_DIR} 尚未加入 PATH，请在 ~/.bashrc 或 ~/.zshrc 追加："
  echo "    export PATH=\"${BIN_DIR}:\$PATH\""
  echo
  echo "  在 Windows 宿主机生成独立 PWA/App 桌面快捷方式（PowerShell 执行）："
  echo "    powershell.exe -ExecutionPolicy Bypass -File windows-pwa-shortcut.ps1 -Url \"${BROWSER_URL}\""
}

main() {
  parse_args "$@"
  resolve_paths
  preflight_check
  if [[ "${MODE}" == "client" ]]; then
    run_client_mode
  else
    run_standalone_mode
  fi
  print_summary
}

main "$@"
