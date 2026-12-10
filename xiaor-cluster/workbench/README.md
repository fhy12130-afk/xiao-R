# Router Web Workbench（统一 6 页签工作台 + 原生 `mcp_agent_mail` 集成）

本目录包含统一 Web 工作台后端源码（`backend/`）、前后端统一接口契约（[`API_SPEC.md`](./API_SPEC.md)）及依赖清单（[`requirements.txt`](./requirements.txt)）。

## 1. 设计原则

- **纯 Python 3.12 独立 venv**：不污染宿主机系统 Python，不要求宿主机安装 Node / Go / Cargo。
- **单一真相**：所有 Worker 会话、任务与 `PAUSE` 开关直接调用现有 `agentctl`，不另起第二套调度账本；共享记忆直接读写 `mem-sync` 仓库并沿用 `memory-manager` 单条解析规范；技能矩阵对接 `skills-sync` 与 `manifest.yaml`；跨端通信 panel 透明反代原生开源 [`Dicklesworthstone/mcp_agent_mail`](https://github.com/Dicklesworthstone/mcp_agent_mail)（零修改上游源码）。
- **零硬编码与内网安全**：全部路径与监听地址由环境变量注入，拒绝绑定 `0.0.0.0` / `::`（除非显式设置 `WORKBENCH_ALLOW_PUBLIC=1`）。中枢模式仅监听 `127.0.0.1` + Headscale/Tailscale 内网 IP；WSL2 单机模式仅监听 `127.0.0.1:8788`。

## 2. 环境变量说明

| 变量 | 默认值 | 说明 |
|---|---|---|
| `XIAOR_HOME` | `/data/agents`（不存在时 `~/.xiaor`） | 运行态根目录 |
| `XIAOR_CONFIG` | `${XIAOR_HOME}/router/xiaor.yaml` | 主配置文件路径 |
| `WORKBENCH_HOST` | `127.0.0.1` | 绑定 IP，支持逗号分隔多地址（如 `127.0.0.1,<tailnet-ip>`） |
| `WORKBENCH_PORT` | `8788` | HTTP 监听端口 |
| `WORKBENCH_STATIC_DIR` | `${XIAOR_HOME}/workbench/static` | 免构建前端静态文件目录 |
| `WORKBENCH_MODE` | 自动识别（存在 `workers/` 则 `cluster`，否则 `standalone`） | 运行模式 |
| `XIAOR_WORKBENCH_TOKEN` | `workbench.auth_token` 或空 | 配置后重启。浏览器输入令牌登录，API 客户端发送 `Authorization: Bearer <token>` 或 `X-Xiaor-Token` |
| `XIAOR_ALLOWED_ORIGINS` | `workbench.allowed_origins` 或空 | 额外信任的完整来源，包含协议、主机和端口。环境变量用逗号分隔，YAML 用列表 |
| `XIAOR_ALLOWED_HOSTS` | 空 | 用逗号分隔的额外工作台主机名，例如反向代理使用的域名。回环主机、具体监听地址和已配置来源的主机自动获准 |
| `AGENT_MAIL_URL` | `http://127.0.0.1:8765` | 本机 `mcp_agent_mail` 内部地址；置空表示关闭第 3 页签 |
| `AGENT_MAIL_TOKEN` | 空 | 可选内部 Bearer Token |
| `BESZEL_URL` | 读取 `xiaor.yaml` | 可选 Beszel 监控入口 URL |

## 3. 原生 `mcp_agent_mail` 部署与跨端接入规范

### 3.1 服务隔离部署
1. 克隆上游仓库至 `${XIAOR_HOME}/mcp-agent-mail/src`（不修改上游源码），建立独立 venv `${XIAOR_HOME}/mcp-agent-mail/.venv` 并执行 `pip install -e ./src`。
2. 在 `${XIAOR_HOME}/mcp-agent-mail/.env` 中配置仅监听回环端口：
   ```dotenv
   HTTP_HOST=127.0.0.1
   HTTP_PORT=8765
   HTTP_PATH=/mcp/
   DATABASE_URL=sqlite+aiosqlite:///${XIAOR_HOME}/mcp-agent-mail/data/storage.sqlite3
   STORAGE_ROOT=${XIAOR_HOME}/mcp-agent-mail/mailbox_repo
   ```
3. 由工作台后端同域反代 `/mail`、`/mail/*`（自动剥离阻断 iframe 的 `X-Frame-Options` 与收紧的 `frame-ancestors`）以及 `/mcp/`，外部仅通过工作台内网端口访问。

### 3.2 预留集群身份与防套娃规矩

所有接入 `mcp_agent_mail` 的成员统一注册到集群共享项目（默认项目标识 `${XIAOR_HOME}`）：

| 身份名（程序标识） | 角色定位 | 权限与边界 |
|---|---|---|
| `SilverOwl` (`xiaor-hub`) | 24/7 唯一主体助手与总调度 | 可读写、汇总、向主人汇报、按装备卡调度重型 Worker |
| `SilentLantern` (`hpc-ops`) | 仿真流水线重装备 | 仅可上报状态与只读查阅其他成员交付；**禁止直接向其他重装备派重活** |
| `AmberFox` (`ml-train`) | 模型训练重装备 | 仅可上报状态与只读查阅其他成员交付；**禁止直接向其他重装备派重活** |
| `JadeHawk` (`mac-client`) | Mac 本地 AI 客户端（Antigravity / Claude / Codex） | 跨端讨论、只读查交付、向小r 同步上下文 |
| `CobaltLynx` (`wsl-client`) | Windows WSL2 本地 AI 客户端 | 跨端讨论、只读查交付、向小r 同步上下文 |

> **硬规矩（防套娃）**：允许跨设备/跨装备只读互查交付与讨论；严禁重装备之间互相直接派重活，一切重型任务调度一律经小r 统筹并尊重各 Worker 的 `PAUSE` 开关。

### 3.3 Mac / WSL2 客户端 MCP 接入示例

在客户端 MCP 配置中加入（将 `<hub-tailnet-ip>` 替换为中枢 Headscale 内网 IP）：

```json
{
  "mcpServers": {
    "mcp-agent-mail": {
      "type": "http",
      "url": "http://<hub-tailnet-ip>:8788/mcp/"
    }
  }
}
```

## 4. 本地 / 独立模式快速启动

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
WORKBENCH_HOST=127.0.0.1 WORKBENCH_PORT=8788 \
  PYTHONPATH=. .venv/bin/python -m backend.main
```
