# Router Web Workbench 统一接口契约（API_SPEC v1）

> 本文档定义「一体化 6 页签 Router Web 工作台」前后端之间的唯一接口契约，覆盖 REST、SSE 流式对话、文件上传、静态托管以及原生开源 `mcp_agent_mail` 同域反代。
> 适用于 24/7 中枢模式（Headscale 内网绑定）与 WSL2 单机独立模式（`127.0.0.1:8788`）。

---

## 0. 全局约定

### 0.1 服务地址与环境变量

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `XIAOR_HOME` | `/data/agents`（不存在时回退 `~/.xiaor`） | 运行态根目录，零硬编码路径 |
| `XIAOR_CONFIG` | `${XIAOR_HOME}/router/xiaor.yaml` | 外部主配置（含 `patrol`、`beszel` 等） |
| `WORKBENCH_HOST` | `127.0.0.1` | 监听地址，支持逗号分隔多地址（如 `127.0.0.1,<headscale-ip>`），严禁 `0.0.0.0` |
| `WORKBENCH_PORT` | `8788` | 工作台监听端口 |
| `WORKBENCH_STATIC_DIR` | `${XIAOR_HOME}/workbench/static` | 前端静态资源根目录（托管 `/`、`/css/*`、`/js/*`、`/manifest.webmanifest`、`/sw.js`） |
| `AGENT_MAIL_URL` | `http://127.0.0.1:8765` | 本机原生 `mcp_agent_mail` 内部地址；置空表示关闭第 3 页签模块 |
| `BESZEL_URL` | 读取 `xiaor.yaml` 中配置 | 可选 Beszel 监控入口 URL |

### 0.2 通用响应格式

- 所有 JSON API 位于 `/api/*` 前缀下，返回 `Content-Type: application/json; charset=utf-8` 与 `Cache-Control: no-store`。
- 成功响应均包含 `"ok": true`；失败响应包含：
  ```json
  {
    "ok": false,
    "error": "人类可读的中文错误信息",
    "code": "TARGET_NOT_FOUND"
  }
  ```
- 常用状态码：`200` 成功、`400` 参数非法、`404` 资源不存在、`409` 冲突/并发互斥、`500` 内部异常、`503` 依赖模块未启用或暂不可达。

### 0.3 健康检查与能力探测

#### `GET /api/health`
用于前端启动时检测后端模式及各可选模块是否已启用（如 WSL2 单机模式可能未启用 `agent_mail` 或 `patrol`）。

```json
{
  "ok": true,
  "version": "1.0.0",
  "mode": "cluster",
  "ts": "2026-12-08T21:10:00+08:00",
  "features": {
    "agentctl": true,
    "mem_sync": true,
    "skills_sync": true,
    "agent_mail": true,
    "patrol": true,
    "beszel": true
  },
  "urls": {
    "mail_ui": "/mail",
    "mcp_endpoint": "/mcp/",
    "beszel_url": "http://<hub-ip>:8090"
  }
}
```

---

## 1. 页签 1：总览驾驶舱（Overview）

### `GET /api/overview`
Query: `?fresh=0|1`（默认 `0` 毫秒级读缓存；`1` 尝试刷新 `world-state`）。
各子块独立容错：任一子系统不可用时返回 `available: false` 而非整接口报错。

`ultra_quota` 调用 `agy-task --status --cached-only`，通过本地缓存查看周额度，不触发网络刷新。`cache_age_sec` 是缓存年龄，未命中时为 `null`。四道的 `*_5h` 和 `*_24h` 是已完成且计入守卫额度的调用数，运行中的预占单列在 `inflight_by_lane`。批处理道沿用 API 的 `batch_*` 字段名，其余三道及合计直接采用守卫的字段。所有上限均为当前生效值。旧守卫缺失的数值返回 `null`，界面显示问号。

`*_max_5h` 为 `0` 表示取消该道的 5 小时限制。此时卡片按 24 小时用量显示进度，并标明 5 小时不限。批处理道默认取消 5 小时限制，每 24 小时最多 120 次。任一道取消 5 小时限制时，`aggregate_max_5h` 也为 `0`，其余各道的独立限制仍然有效。各道 `*_max_day` 必须大于零，`aggregate_max_day` 始终为四道日上限之和。

`tunables.state` 的 `default`、`loaded`、`degraded`、`rejected` 分别表示默认配置、已加载配置、沿用最近有效快照、拒收无效文件并回退默认值。显式环境变量仍有更高优先级。`sources` 逐字段标明实际来源，`revision` 是当前配置或快照的摘要，无文件时可为 `null`，`warnings` 仅包含脱敏告警。

Codex 订阅状态取自最近的 `live_state.raw.models.codex_sub` 快照。`can_launch` 表示采样时能否准入，`blocked_by` 给出阻塞原因，`tunables` 随同额度与活跃槽位一起显示。

```json
{
  "ok": true,
  "updated_at": "2026-12-08T21:10:00+08:00",
  "mode": "cluster",
  "live_state": {
    "available": true,
    "updated_str": "12-08 21:00:19",
    "gpu": {
      "cards": [
        {
          "host": "workstation-1",
          "gpu": 0,
          "name": "RTX 4080",
          "util": 0.0,
          "mem_mb": 572,
          "mem_total_mb": 16376,
          "age_s": 19,
          "state": "空闲"
        }
      ],
      "clearml_queues": {},
      "autodl_queues": {}
    },
    "hpc": {
      "nas": {
        "disks": ["/vol1=258G(36%)"],
        "role_locks": [],
        "pull_locks": 0,
        "arch_done_count": 183
      },
      "workstation": {},
      "recent_hpc_board": []
    },
    "infra": {
      "beszel_hosts": [{"name": "hub", "status": "up"}],
      "disks": {"/": "余353GB/413GB(9%)"},
      "mem": "可用9978MB/15911MB",
      "services": {"xiaor-wechat": "active"}
    },
    "research": {
      "open_reviews": [
        {"id": "...", "gate": "B", "status": "pending_user", "title": "..."}
      ],
      "health": ""
    },
    "raw": {}
  },
  "ultra_quota": {
    "available": true,
    "interactive_5h": 4,
    "interactive_max_5h": 60,
    "interactive_24h": 18,
    "interactive_max_day": 240,
    "batch_5h": 2,
    "batch_max_5h": 0,
    "batch_24h": 9,
    "batch_max_day": 120,
    "selftask_5h": 1,
    "selftask_max_5h": 25,
    "selftask_24h": 3,
    "selftask_max_day": 90,
    "xiaor_bg_5h": 0,
    "xiaor_bg_max_5h": 50,
    "xiaor_bg_24h": 4,
    "xiaor_bg_max_day": 200,
    "aggregate_5h": 7,
    "aggregate_max_5h": 0,
    "aggregate_24h": 34,
    "aggregate_max_day": 650,
    "inflight_by_lane": {"interactive": 0, "batch": 1, "selftask": 0, "xiaor-bg": 0},
    "batch_pacing_sec": 3.0,
    "execution_lock_enabled": false,
    "cache_age_sec": 78,
    "tunables": {
      "version": 1,
      "state": "default",
      "path": "/data/agents/router/tunables/agy-task.json",
      "revision": null,
      "sources": {
        "max_5h": "default", "max_day": "default",
        "interactive_max_5h": "default", "interactive_max_day": "default",
        "selftask_max_5h": "default", "selftask_max_day": "default",
        "xiaor_bg_max_5h": "default", "xiaor_bg_max_day": "default",
        "batch_pacing_sec": "default"
      },
      "warnings": []
    },
    "by_module_24h": {},
    "cooldown": null
  },
  "agents_registry": {
    "available": true,
    "path": "AGENTS-REGISTRY.md",
    "entries": [
      {
        "node": "中枢",
        "agent": "小r（唯一主体助手）",
        "entry": "微信 + Web 工作台",
        "model": "Gemini Ultra / Claude",
        "role": "个人全能助手与总调度",
        "status": "活跃"
      }
    ],
    "raw_md": "..."
  },
  "mem_sync": {
    "available": true,
    "ok": true,
    "node": "hub-router",
    "role": "assistant",
    "head": "49b9cd5",
    "dirty_files": 0,
    "ahead": 0,
    "behind": 0,
    "last_sync_str": "2026-12-08T21:00:19+08:00",
    "last_state": "synced",
    "open_conflicts": []
  },
  "skills_sync": {
    "available": true,
    "ok": true,
    "head": "abc1234",
    "broken_links": 0,
    "targets_count": 4,
    "skills_count": 20,
    "raw": {}
  },
  "open_decisions": {
    "available": true,
    "count": 2,
    "items": [
      {
        "index": 1,
        "title": "待决事项标题",
        "source": "hpc-ops",
        "age": "约 6 小时",
        "question": "需要拍板的具体问题",
        "options": "建议选项说明"
      }
    ],
    "pending_reviews": [],
    "raw_md": "..."
  },
  "recent_mail": {
    "available": true,
    "enabled": true,
    "ui_url": "/mail",
    "messages": [
      {
        "id": 1,
        "project": "xiaor-cluster",
        "project_slug": "xiaor-cluster",
        "thread_id": "t-1",
        "subject": "主题",
        "sender": "xiaor",
        "recipients": ["hpc-ops"],
        "importance": "normal",
        "created_ts": "2026-12-08T21:05:00+08:00",
        "snippet": "摘要正文...",
        "url": "/mail/xiaor-cluster/message/1"
      }
    ]
  },
  "targets_summary": [
    {
      "name": "router",
      "kind": "claude",
      "running": false,
      "sched": false,
      "paused": false,
      "pause_note": "",
      "sessions": 12,
      "activity": 1796734000
    }
  ]
}
```

### `POST /api/overview/refresh`
触发即时刷新并返回与 `GET /api/overview` 同结构的最新数据。

---

## 2. 页签 2：对话与 Worker（Chat & Workers）

> 严格封装现有 `agentctl`，绝不另起第二套调度或会话账本。

### 2.1 目标列表与单目标聚合

#### `GET /api/chat/targets`
封装 `agentctl targets`。
```json
{
  "ok": true,
  "targets": [
    {
      "name": "router",
      "kind": "claude",
      "cwd": "/data/agents/router",
      "branch": "main",
      "dirty": 0,
      "running": false,
      "sessions": 24,
      "latest": {"id": "...", "title": "...", "turns": 4, "tokens": 12000, "percent": 1.2, "model": "...", "mtime": 1796734000, "last": "...", "size": 4096},
      "activity": 1796734000,
      "lastJob": {"id": "...", "state": "done", "started": 1796733000},
      "sched": false,
      "paused": false,
      "pause_note": ""
    }
  ]
}
```

#### `GET /api/chat/targets/{target}/overview`
封装 `agentctl overview <target>`（一次拿到 `sessions`、`commands`、`todos`、`config`、`jobs`，并叠加工作台自定义会话标题/置顶元数据）。

```json
{
  "ok": true,
  "target": "router",
  "sessions": [],
  "commands": {"target": "router", "kind": "claude", "builtin": [], "skills": [], "plugins": []},
  "todos": {"todos": [], "source": "", "board": ""},
  "config": {"name": "router", "kind": "claude", "model": "", "perm": "bypassPermissions", "effort": "", "skills": [], "mcp": []},
  "jobs": []
}
```

### 2.2 会话管理与历史记录

#### `GET /api/chat/targets/{target}/sessions`
封装 `agentctl sessions <target>`，并合并工作台 UI 元数据（`custom_title`、`pinned`）。
```json
{
  "ok": true,
  "sessions": [
    {
      "id": "uuid",
      "title": "显示标题（若有 custom_title 则优先）",
      "raw_title": "原始标题",
      "custom_title": null,
      "pinned": false,
      "turns": 5,
      "tokens": 18420,
      "percent": 1.8,
      "model": "claude-sonnet-4-6",
      "mtime": 1796734000,
      "last": "2026-12-08T12:55:00Z",
      "size": 12345,
      "initiator": "user",
      "rewound_from": null
    }
  ]
}
```

#### `GET /api/chat/targets/{target}/sessions/{sid}/transcript`
Query: `?limit=500&job=<job_id>`。封装 `agentctl transcript <target> <sid> <limit> [--job <jid>]`。
```json
{
  "ok": true,
  "id": "uuid",
  "cursor": null,
  "model": "claude-sonnet-4-6",
  "tokens": 18420,
  "percent": 1.8,
  "messages": [
    {
      "role": "user",
      "ts": "2026-12-08T12:55:00Z",
      "blocks": [{"kind": "text", "text": "你好"}]
    },
    {
      "role": "assistant",
      "ts": "2026-12-08T12:55:05Z",
      "blocks": [
        {"kind": "thinking", "text": "先查一下状态..."},
        {"kind": "tool", "name": "Bash", "text": "ls -la", "todos": null},
        {"kind": "text", "text": "已完成检查。"}
      ]
    },
    {
      "role": "tool",
      "ts": "2026-12-08T12:55:04Z",
      "blocks": [{"kind": "result", "text": "total 8...", "error": false}]
    }
  ]
}
```

#### `PATCH /api/chat/targets/{target}/sessions/{sid}`
修改会话展示标题或置顶状态（存于工作台元数据 sidecar，不破坏 `agentctl` JSONL）。
Request: `{"title": "新标题", "pinned": true}`（字段均可选）。
Response: `{"ok": true, "sid": "...", "title": "新标题", "pinned": true}`。

#### `DELETE /api/chat/targets/{target}/sessions/{sid}`
封装 `agentctl delsession <target> <sid>`。
Response: `{"ok": true, "sid": "..."}`。

### 2.3 Todos、斜杠命令、运行中任务与 PAUSE 调度开关

- `GET /api/chat/targets/{target}/todos` → `{ok, todos, source, board, at?}`
- `GET /api/chat/targets/{target}/commands` → `{ok, target, kind, builtin, skills, plugins}`
- `GET /api/chat/targets/{target}/jobs` → `{ok, jobs: [{id, target, state, started, resume, sid, initiator}]}`
- `GET /api/chat/targets/{target}/config` → `{ok, config: {...}}`
- `PATCH /api/chat/targets/{target}/config` → body `{model?, perm?, effort?}`，调用 `agentctl config model|perm|effort`
- `POST /api/chat/targets/{target}/schedule`
  Request: `{"action": "pause" | "resume" | "toggle", "reason": "可选暂停说明"}`
  Response:
  ```json
  {
    "ok": true,
    "worker": "ml-train",
    "sched": true,
    "paused": true,
    "pause_note": "2026-12-08 21:00 手动暂停自动调度",
    "paused_at": 1796734800.0
  }
  ```

### 2.4 发送消息与 SSE 实时流式响应

#### `POST /api/chat/targets/{target}/send`
底层调用 `agentctl start <target>` 启动后台任务并实时 tail `${XIAOR_HOME}/jobs/<job_id>/events.jsonl` 以 SSE 推送，同时兼容“运行中插话（inject）”与浏览器断线重连。

Request JSON:
```json
{
  "prompt": "帮我看一下今天集群状态",
  "resume": "可选 session_id（空表示新会话）",
  "model": "可选模型名",
  "fork": false,
  "images": ["/data/agents/upload/1796734800-screenshot.png"],
  "perm": "可选权限档位",
  "effort": "可选推理强度"
}
```

Response: `Content-Type: text/event-stream; charset=utf-8`（`X-Accel-Buffering: no`，`Cache-Control: no-cache`）。

SSE 事件类型定义（每条 `event: <type>\ndata: <json>\n\n`）：
1. `event: job` — 任务建立或插话成功立即推送：
   `{"job_id": "20261208-211000-ab12cd", "target": "router", "injected": false, "offset": 0}`
2. `event: meta` — 解析到会话 ID / 模型 / 用量时推送：
   `{"session_id": "uuid", "model": "...", "tokens": 12000, "percent": 1.2, "offset": 512}`
3. `event: delta` — 归一化后的增量/块级内容（统一屏蔽 Claude / Codex / Gemini 原始格式差异）：
   ```json
   {"kind": "thinking", "text": "增量思考文本", "append": true, "offset": 640}
   {"kind": "text", "text": "增量正文文本", "append": true, "offset": 720}
   {"kind": "tool", "name": "Bash", "text": "df -h", "todos": null, "append": false, "offset": 850}
   {"kind": "result", "text": "Filesystem...", "error": false, "append": false, "offset": 980}
   ```
   - `append: true` 表示流式增量片段，应拼接到当前同类型块末尾；
   - `append: false` 表示完整块（如完整工具调用、工具返回、或非流式 CLI 输出的整段文本）。
4. `event: raw` — 原始 CLI `stream-json` 行（保留 `offset` 字段，便于高级调试）。
5. `event: done` — 任务结束时推送并关闭流：
   `{"job_id": "...", "state": "done" | "failed" | "cancelled", "session_id": "uuid", "error": "", "offset": 4096}`
6. 心跳注释：空闲超过 15 秒发送 `: keepalive\n\n`。

#### `GET /api/chat/jobs/{job_id}/stream`
Query: `?offset=0`。断线重连或从其他设备接看正在运行的任务，事件格式与 `/send` 完全一致。

#### `POST /api/chat/jobs/{job_id}/inject`
对正在运行的任务插话（steering），封装 `agentctl inject <job_id>`。
Request: `{"text": "顺便也检查一下磁盘"}` → Response: `{"ok": true}`。

#### `POST /api/chat/jobs/{job_id}/cancel`
取消正在运行的任务，封装 `agentctl cancel <job_id>`。
Response: `{"ok": true}`。

### 2.5 文件与图片上传

#### `POST /api/chat/upload`
`Content-Type: multipart/form-data`，支持单字段 `file` 或多文件 `files`（单文件上限 30 MB）。
落盘至 `${XIAOR_HOME}/upload/<unix_ts>-<safe_filename>`。
```json
{
  "ok": true,
  "files": [
    {
      "name": "1796734800-chart.png",
      "orig_name": "chart.png",
      "path": "/data/agents/upload/1796734800-chart.png",
      "size": 45120,
      "mime": "image/png",
      "is_image": true,
      "preview_url": "/api/chat/upload/1796734800-chart.png"
    }
  ]
}
```

#### `GET /api/chat/upload/{filename}`
安全读取上传目录中的文件（仅允许 basename，禁止路径穿越）供前端缩略图预览。

---

## 3. 页签 3：共享通信面板（Shared Agent Mail）

### 3.1 同域反代路由（原生 `mcp_agent_mail`）

| 路径 | 上游目标 | 说明 |
|---|---|---|
| `/mail`、`/mail/{path:path}` | `${AGENT_MAIL_URL}/mail...` | 完整透明反代原生 `mcp_agent_mail` Web UI 与其内部 `/mail/api/*` 接口（支持 GET/POST/PUT/DELETE/SSE/WebSocket），自动移除阻断 iframe 的 `X-Frame-Options` 与收紧的 `frame-ancestors`，重写内部 `Location` 跳转到同域相对路径 |
| `/mcp`、`/mcp/{path:path}` | `${AGENT_MAIL_URL}/mcp...` | 反代原生 `mcp_agent_mail` MCP HTTP 端点，供 Mac / WSL2 内网客户端直连 |

### 3.2 通信状态与摘要接口

#### `GET /api/mail/status`
```json
{
  "ok": true,
  "enabled": true,
  "reachable": true,
  "ui_url": "/mail",
  "mcp_url": "/mcp/",
  "projects_count": 1,
  "agents_count": 5,
  "recent_count": 12,
  "health": {"status": "ok"},
  "guidance": ""
}
```
当 `AGENT_MAIL_URL` 为空或服务未启动时，`enabled`/`reachable` 返回 `false`，`guidance` 返回中文开启引导，前端据此展示优雅引导页而非 iframe 白屏。

#### `GET /api/mail/recent`
Query: `?limit=15`。供页签 1 预览与页签 3 顶部状态栏使用。
```json
{
  "ok": true,
  "available": true,
  "messages": [
    {
      "id": 1,
      "project": "xiaor-cluster",
      "project_slug": "xiaor-cluster",
      "thread_id": "cluster-coordination",
      "subject": "主题",
      "sender": "xiaor",
      "recipients": ["hpc-ops"],
      "importance": "normal",
      "created_ts": "2026-12-08T21:05:00+08:00",
      "snippet": "正文摘要...",
      "url": "/mail/xiaor-cluster/message/1"
    }
  ]
}
```

#### `GET /api/mail/identities`
返回预留的集群成员身份清单、跨机通信规则（允许只读查交付、禁止跨装备直接派重活）以及不含密钥的 MCP 接入配置示例。

---

## 4. 页签 4：共享记忆中心（Memory Center）

> 兼容现有 `memory-manager` 的单条解析规范（frontmatter 剥离、列表/段落/标题/代码块切条、`sha1[:16]` 条目 ID、首个 `<= today` 的 `YYYY-MM-DD` 日期提取、软删回收站可恢复），并原生整合 `mem-sync` 同步与冲突处理。

### 4.1 状态与文件浏览

#### `GET /api/memory/status`
```json
{
  "ok": true,
  "available": true,
  "node": "my-hub-router",
  "role": "assistant",
  "repo": "/data/agents/router/ctx/claude/projects/-data-agents-router/memory",
  "remote": "/data/ai-memory.git",
  "head": "49b9cd5",
  "dirty_files": 0,
  "ahead": 0,
  "behind": 0,
  "last_sync_str": "2026-12-08T21:00:19+08:00",
  "last_state": "synced",
  "open_conflicts": [],
  "index_check": {"ok": true, "total_md": 50, "indexed": 48, "unlisted": [], "missing": []},
  "trash_count": 0
}
```

#### `GET /api/memory/files`
Query: `?q=<关键字>&include_entries=1|0`（默认 `1`）。
```json
{
  "ok": true,
  "files": [
    {
      "name": "MEMORY.md",
      "description": "索引文件",
      "type": "index",
      "in_index": true,
      "entry_count": 42,
      "mtime": 1796734000,
      "size": 21406,
      "entries": [
        {
          "id": "a1b2c3d4e5f60708",
          "line": 12,
          "text": "- 2026-12-08 建立全集群唯一 Agent 户口本",
          "date": "2026-12-08",
          "approx": false
        }
      ]
    }
  ],
  "index_missing": []
}
```

#### `GET /api/memory/files/{name}`
返回单文件详情，含 `raw`（完整 Markdown 原文）与 `entries`（按条解析结果）。

### 4.2 按条增删改与整文件操作

- `POST /api/memory/files/{name}/entries`
  Request: `{"text": "新记忆正文", "auto_date": true}`（`auto_date: true` 时若正文不含日期前缀，自动补 `- YYYY-MM-DD `）。
  Response: `{"ok": true, "entry": {...}, "file": {...}}`
- `PUT /api/memory/files/{name}/entries/{entry_id}`
  Request: `{"text": "修改后的单条文本"}`（修改前原版本记入回收站便于回滚）。
  Response: `{"ok": true, "entry": {...}, "trash_id": "..."}`
- `DELETE /api/memory/files/{name}/entries/{entry_id}`
  软删除单条（写入回收站 `memory-trash.jsonl`），Response: `{"ok": true, "trash_id": "..."}`。
- `PUT /api/memory/files/{name}`
  整文件保存/新建，Request: `{"content": "完整 Markdown"}`，Response: `{"ok": true, "file": {...}}`。
- `DELETE /api/memory/files/{name}`
  整文件软删除（禁止删 `MEMORY.md`，自动移除索引引用并记入回收站），Response: `{"ok": true, "trash_id": "..."}`。

### 4.3 回收站恢复、冲突处理与手动同步

- `GET /api/memory/trash` → `{"ok": true, "records": [{"id", "kind", "file", "line", "text", "deleted_at"}]}`（按删除时间倒序）。
- `POST /api/memory/trash/{trash_id}/restore` → `{"ok": true}`。
- `GET /api/memory/conflicts`
  ```json
  {
    "ok": true,
    "conflicts": [
      {
        "filename": "20261208-210000-node-foo.md.conflict.md",
        "target_file": "foo.md",
        "occurred_at": "2026-12-08T21:00:00+08:00",
        "node": "mac-primary",
        "conflict_type": "UU",
        "winner": "...",
        "content": "完整冲突归档原文",
        "marked_diff": "合并冲突标记块",
        "remote_content": "落败/远端对照版本",
        "current_content": "当前主文件内容"
      }
    ]
  }
  ```
- `POST /api/memory/conflicts/{filename}/resolve`
  Request: `{"action": "mark_resolved" | "apply_remote" | "apply_custom", "custom_content": "...", "sync": true}`
  Response: `{"ok": true, "resolved": "<filename>", "sync": {...}}`。
- `POST /api/memory/sync`
  触发 `mem-sync sync --json`，Response: `{"ok": true, "result": {...}}`。

---

## 5. 页签 5：Skills & MCP 中心

### 5.1 中央 Skills 矩阵与在线编辑

#### `GET /api/skills/status`
封装 `skills-sync status --json`。
```json
{
  "ok": true,
  "available": true,
  "hub_dir": "/data/agents/skills-hub",
  "remote": "/data/skills-hub.git",
  "head": "abc1234",
  "broken_links": 0,
  "targets": [],
  "raw": {}
}
```

#### `GET /api/skills/matrix`
返回完整「技能 × (设备/Agent/CLI)」矩阵数据。
```json
{
  "ok": true,
  "available": true,
  "categories": ["core", "equip", "academic", "tools", "_archive"],
  "skills": [
    {
      "id": "core/patrol-briefing",
      "name": "patrol-briefing",
      "category": "core",
      "description": "小r 0-token 守护巡检与每日简报",
      "rel_path": "core/patrol-briefing/SKILL.md",
      "archived": false
    }
  ],
  "targets": [
    {
      "id": "my-hub/router",
      "node": "my-hub",
      "cli": "router",
      "label": "my-hub · 小r (router)",
      "dir": "/data/agents/router/skills",
      "enabled_skills": ["core/patrol-briefing", "core/obsidian-notes"],
      "active_links": ["patrol-briefing"],
      "broken_links": []
    }
  ],
  "manifest_path": "/data/agents/skills-hub/manifest.yaml"
}
```

#### `POST /api/skills/matrix/toggle`
勾选/取消勾选某个目标上的技能（调用 `skills-sync enable/disable` 或写回 `manifest.yaml`，可选立即 `apply`）。
Request: `{"target_id": "my-hub/router", "skill_id": "core/patrol-briefing", "enabled": true, "apply": true}`
Response: `{"ok": true, "target": {...}, "applied": true, "output": "..."}`。

#### `POST /api/skills/sync`
Request: `{"action": "both" | "sync" | "apply"}`
Response: `{"ok": true, "sync_result": {...}, "apply_result": {...}}`。

#### `GET /api/skills/doc/{category}/{name}`
在线读取 `SKILL.md` 原文与 frontmatter。
```json
{
  "ok": true,
  "id": "core/patrol-briefing",
  "category": "core",
  "name": "patrol-briefing",
  "content": "---\nname: patrol-briefing\n...",
  "frontmatter": {"name": "patrol-briefing", "description": "..."}
}
```

#### `PUT /api/skills/doc/{category}/{name}`
在线保存 `SKILL.md`（校验必须以 `---` frontmatter 开头、路径安全、原子写入），可选自动 `sync`。
Request: `{"content": "---\n...", "sync": false}` → Response: `{"ok": true, "id": "core/patrol-briefing", "synced": false}`。

### 5.2 各目标 MCP 管理

#### `GET /api/mcp/targets`
列出 `router` 及全部有效 Worker 当前已启用与已禁用的 MCP 服务器（已禁用项安全暂存在目标目录下的 `mcp-disabled.json` sidecar，开关不丢配置）。
```json
{
  "ok": true,
  "targets": [
    {
      "target": "router",
      "kind": "claude",
      "servers": [
        {
          "name": "mcp-agent-mail",
          "type": "http",
          "url": "http://127.0.0.1:8765/mcp/",
          "command": "",
          "args": [],
          "enabled": true
        }
      ]
    }
  ]
}
```

- `POST /api/mcp/targets/{target}/toggle` — Request: `{"name": "mcp-agent-mail", "enabled": false}` → `{"ok": true, "target": "...", "name": "...", "enabled": false}`
- `POST /api/mcp/targets/{target}/servers` — Request: `{"name", "old?", "type": "stdio"|"http"|"sse", "command?", "args?", "env?", "url?", "headers?"}` → 封装 `agentctl config mcp-save`
- `DELETE /api/mcp/targets/{target}/servers/{name}` — 封装 `agentctl config mcp-del`
- `POST /api/mcp/targets/{target}/check` — 封装 `agentctl config mcp-check`，返回 `{"ok": true, "out": "...", "err": ""}`

---

## 6. 页签 6：唤醒与巡检中心（Patrol & Timers）

### 6.1 巡检与简报配置（读写 `xiaor.yaml`）

#### `GET /api/patrol/config`
```json
{
  "ok": true,
  "config_path": "/data/agents/router/xiaor.yaml",
  "exists": true,
  "patrol": {
    "enabled": true,
    "interval_minutes": 20,
    "briefing_times": ["11:50", "23:00"],
    "quiet_hours": {"start": "00:00", "end": "09:00"},
    "alert_levels": {
      "auto_heal": "silent",
      "high": "wechat",
      "decision": "wechat"
    }
  },
  "beszel": {
    "url": "http://<hub-ip>:8090",
    "embed_allowed": false
  }
}
```

#### `PUT /api/patrol/config`
局部合并更新 `xiaor.yaml`（自动留 `.bak` 备份、原子写回，保留其他配置段）。
Request:
```json
{
  "patrol": {
    "enabled": false,
    "interval_minutes": 30,
    "briefing_times": ["11:50", "23:00"],
    "quiet_hours": {"start": "00:00", "end": "09:00"}
  },
  "beszel": {
    "url": "http://<hub-ip>:8090",
    "embed_allowed": false
  }
}
```
Response: 同 `GET /api/patrol/config`。

#### `POST /api/patrol/run`
手动试跑一次巡检或简报（默认 `dry_run: true`，绝不误发真实微信）。
Request: `{"mode": "check" | "briefing", "dry_run": true}`
Response: `{"ok": true, "mode": "check", "dry_run": true, "exit_code": 0, "output": "...", "ran_at": "..."}`。

### 6.2 小r 闹钟（`remind` / `self` / `selftask`）

读写 `${XIAOR_HOME}/router/core/state/router.sqlite` 的 `router_timers` 表，校验规则与 `alwayson.py` 完全一致。

#### `GET /api/patrol/timers`
Query: `?status=open|all`（默认 `open`）。
```json
{
  "ok": true,
  "timers": [
    {
      "id": 4,
      "due_at": "2026-12-09 09:00",
      "due_ts": 1796778000,
      "note": "检查昨晚任务收口情况",
      "kind": "self",
      "status": "open",
      "created_at": "2026-12-08 21:10"
    }
  ]
}
```

#### `POST /api/patrol/timers`
Request:
```json
{
  "when": "+2h",
  "note": "提醒内容或自唤醒任务说明",
  "kind": "remind"
}
```
- `when` 支持 `+30m`、`+2h`、`+1d`、`HH:MM`、`YYYY-MM-DD HH:MM`。
- `kind` 支持 `remind`（定时提醒主人）、`self`（自唤醒闹钟，间隔 `>=10m`，同时最多 5 个）、`selftask`（后台慢活，同时最多 3 个）。
Response: `{"ok": true, "timer": {...}}`。

#### `DELETE /api/patrol/timers/{timer_id}`
取消指定待触发闹钟（置 `status='cancelled'`）。Response: `{"ok": true, "id": 4}`。

### 6.3 最近巡检与简报历史

#### `GET /api/patrol/history`
Query: `?limit=30`。聚合 `patrol` 日志/状态、每日简报、`DAILY-DIGEST.md`、`selfrun.log` 与最近触发的定时事件。
```json
{
  "ok": true,
  "items": [
    {
      "id": "patrol-20261208-2100",
      "ts": "2026-12-08T21:00:00+08:00",
      "kind": "patrol" | "briefing" | "timer" | "selfrun" | "digest",
      "level": "info" | "warn" | "error",
      "title": "0-token 守护巡检 · 正常",
      "summary": "死锁 0 · 信箱 0 · 冲突 0 · 微信网关正常",
      "source": "patrol.log"
    }
  ]
}
```
