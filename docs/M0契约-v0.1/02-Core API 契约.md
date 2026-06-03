# 02-Core API 契约

> 所属：M0 Core API 契约
> 状态：**v0.1 冻结**
> 主笔：fhy
> 评审重点：接口是否足够让 adapter、记忆层、前端并行开发。
> 版本前缀：所有端点统一走 `/api/v1/...`（例如 `POST /api/v1/capture`）。下文路径为简洁省略前缀。

---

## 1. 文档目的

本文档定义 AI 后台秘书 Core 服务对外暴露的最小 API。

Core API 是所有模块的统一入口。原则是：

```text
前端、Input Adapter、Action Adapter
  都不直接读数据库
  都不直接调用引擎内部函数
  都通过 Core API 通信
```

本文档要让团队知道：

- adapter 捕获到数据后，应该调用哪个接口？
- 前端要发起 Pull 查询，应该调用哪个接口？
- 前端要展示每日简报，应该调用哪个接口？
- 系统有新浮现事件时，怎么推送给前端？
- 请求和响应 JSON 应该长什么样？

---

## 2. 这个文档的意义

Core API 的意义是把系统内部复杂性藏起来，让每个模块只依赖稳定接口。

如果没有这份 API 契约，会出现：

- cxy 写桌面端时不知道该调哪个接口。
- cxy 写 adapter 时直接往数据库写，破坏模块边界。
- lcr 的记忆层被多个模块直接调用，后期无法重构。
- fhy 的引擎逻辑和前端耦合，导致一改 RAG 前端就坏。
- 团队无法用 mock 并行开发，必须等 Core 全部写完。

API 契约的核心价值是：先让大家面向接口开发，真实实现可以后补。

---

## 3. API 设计原则

### 3.1 REST 负责请求-响应

普通操作使用 HTTP REST，例如捕获、查询、获取简报、提交动作。

### 3.2 WebSocket 负责主动推送

系统主动浮现、简报提醒、Action 状态变化，使用 WebSocket 推送。

### 3.3 响应必须可追溯

凡是返回模型生成内容，都必须包含来源列表，至少能追到 `ContextItem.id`。

### 3.4 错误要结构化

接口失败时，不只返回字符串错误，而要有错误码、错误信息、是否可重试。

---

## 4. API 总览

| 方法 | 路径 | 用途 | 调用方 |
|---|---|---|---|
| `POST` | `/capture` | 上报一条或多条上下文 | Input Adapter |
| `POST` | `/query` | 用户 Pull 查询 | 前端 |
| `GET` | `/brief` | 获取每日/周期简报 | 前端 |
| `GET` | `/surface` | 获取当前浮现事件 | 前端 |
| `POST` | `/action` | 请求执行动作 | 前端或引擎 |
| `GET` | `/health` | 健康检查 | 开发/CI |
| `WS` | `/events` | 推送简报、浮现、Action 状态 | 前端 |

---

## 5. 通用响应格式

所有 REST 接口建议使用统一外壳：

```json
{
  "ok": true,
  "data": {},
  "error": null,
  "request_id": "req_20260601_000001"
}
```

失败时：

```json
{
  "ok": false,
  "data": null,
  "error": {
    "code": "INVALID_CONTEXT_ITEM",
    "message": "Missing required field: content",
    "retryable": false
  },
  "request_id": "req_20260601_000002"
}
```

意义：

- 前端可以统一判断 `ok`。
- 日志可以通过 `request_id` 追踪一次请求。
- 错误可被测试和自动化处理。

---

## 6. `POST /capture`

### 6.1 目的

Input Adapter 用这个接口把外部数据上报给 Core。

例如：

- git adapter 把 commit 转成 `ContextItem` 后上报。
- 日历 adapter 把会议事件转成 `ContextItem` 后上报。
- Obsidian 插件未来也可以把用户手动标记的笔记片段上报。

### 6.2 请求示例

```json
{
  "items": [
    {
      "modality": "text",
      "source": {
        "type": "git",
        "name": "ai-background-secretary",
        "uri": "file:///C:/projects/ai-background-secretary"
      },
      "timestamp": "2026-06-01T10:00:00Z",
      "content": "Commit abc123: Fix login bug in auth module.",
      "structured_fields": {
        "commit_hash": "abc123",
        "author": "fhy",
        "branch": "main"
      },
      "source_ref": {
        "type": "git_commit",
        "value": "abc123"
      },
      "tags": ["git", "dev"],
      "confidence": 1.0
    }
  ]
}
```

注意：

- adapter 可以不传 `id` 和 `created_at`，由 Core 补齐。
- adapter 必须传 `content`、`timestamp`、`source.type`。

### 6.3 响应示例

```json
{
  "ok": true,
  "data": {
    "accepted": 1,
    "rejected": 0,
    "items": [
      {
        "id": "ctx_20260601_000001",
        "status": "accepted"
      }
    ]
  },
  "error": null,
  "request_id": "req_20260601_000001"
}
```

### 6.4 完成指标

- cxy 能用 mock git adapter 调用该接口。
- lcr 能从该接口接收到的 item 写入记忆层。
- Core 能校验必填字段，缺字段时返回结构化错误。
- 同一条来源重复上报时，系统有去重策略或至少有日志记录。

---

## 7. `POST /query`

### 7.1 目的

用户主动问系统问题，也就是 Pull 模糊检索和 RAG 问答。

### 7.2 请求示例

```json
{
  "question": "我上周有没有改过登录相关的东西？",
  "top_k": 5,
  "filters": {
    "source_types": ["git"],
    "time_range": {
      "start": "2026-05-25T00:00:00Z",
      "end": "2026-06-01T23:59:59Z"
    }
  }
}
```

### 7.3 响应示例

```json
{
  "ok": true,
  "data": {
    "answer": "有。你上周至少有一次登录相关修改：commit abc123 修改了 auth module，用于修复登录 bug。",
    "confidence": 0.82,
    "sources": [
      {
        "context_id": "ctx_20260601_000001",
        "source_ref": {
          "type": "git_commit",
          "value": "abc123"
        },
        "snippet": "Commit abc123: Fix login bug in auth module.",
        "score": 0.91
      }
    ]
  },
  "error": null,
  "request_id": "req_20260601_000010"
}
```

### 7.4 完成指标

- 回答必须带 `sources`。
- 如果没有足够来源，回答应该说“不确定”或“没有找到”，不能编造。
- `top_k` 可配置。
- 能按来源类型和时间范围过滤。

---

## 8. `GET /brief`

### 8.1 目的

前端获取每日简报或周期简报。

简报不是简单列表，而是系统对最近上下文的整理，例如：

- 今天有哪些重要事件？
- 哪些项目有进展？
- 哪些事情可能需要提醒用户？

### 8.2 请求示例

```text
GET /brief?date=2026-06-01
```

### 8.3 响应示例

```json
{
  "ok": true,
  "data": {
    "date": "2026-06-01",
    "title": "今日简报",
    "summary": "今天主要围绕 M0 契约和登录模块修复展开。",
    "sections": [
      {
        "title": "项目进展",
        "items": [
          {
            "text": "AI 后台秘书项目开始 M0 契约设计。",
            "sources": ["ctx_20260601_000001"]
          }
        ]
      }
    ]
  },
  "error": null,
  "request_id": "req_20260601_000020"
}
```

### 8.4 完成指标

- 简报里的每条关键信息都能追到来源。
- 前端可以直接展示 `title`、`summary`、`sections`。
- 没有数据时返回空简报，而不是接口失败。

---

## 9. `GET /surface`

### 9.1 目的

获取系统认为“现在值得浮现给用户”的内容。

例如：

- 用户正在写 M0 文档，系统提醒“你昨天有一条关于 schema 的笔记”。
- 用户打开某个项目，系统浮现最近相关 commit 或会议。

### 9.2 请求示例

```text
GET /surface?context=ai-background-secretary&limit=5
```

### 9.3 响应示例

```json
{
  "ok": true,
  "data": {
    "items": [
      {
        "surface_id": "surf_20260601_000001",
        "title": "你可能需要回看 M0 契约草稿",
        "reason": "当前上下文与昨天的 schema 讨论高度相关。",
        "context_ids": ["ctx_20260601_000001"],
        "priority": "medium"
      }
    ]
  },
  "error": null,
  "request_id": "req_20260601_000030"
}
```

### 9.4 完成指标

- 每个浮现项都必须解释 `reason`。
- 每个浮现项都必须关联来源 `context_ids`。
- v0.1 可以先用简单规则，不必一开始就用复杂模型。

---

## 10. `POST /action`

Action 细节见 [[03-Action 契约草稿]]。本接口只保留入口说明。

---

## 11. `WS /events`

### 11.1 目的

Core 主动向前端推送事件。

事件类型包括：

- `brief_ready`：简报生成完成。
- `surface_created`：有新的浮现内容。
- `action_requires_confirmation`：动作需要用户确认。
- `action_completed`：动作完成。
- `action_failed`：动作失败。

### 11.2 消息示例

```json
{
  "event_id": "evt_20260601_000001",
  "type": "surface_created",
  "created_at": "2026-06-01T10:30:00Z",
  "payload": {
    "surface_id": "surf_20260601_000001",
    "title": "你可能需要回看 M0 契约草稿"
  }
}
```

### 11.3 完成指标

- 前端能订阅事件。
- 每条事件有 `event_id`、`type`、`created_at`、`payload`。
- 事件类型有明确枚举，不能随意发字符串。

---

## 12. 已决策（原待评审问题）

- **API version**：需要。所有端点统一加 `/api/v1/` 前缀，例如 `POST /api/v1/capture`。便于未来不破坏旧前端地升级。
- **`/brief` 生成方式**：v0.1 **懒生成**——请求时现算，不预跑、不缓存。后续有性能压力再加缓存。
- **`/surface` 推送 vs 轮询**：v0.1 **以前端轮询为主**（`GET /surface`），WS 推送作为增强能力，前端可二选一或都用。
- **`/query` 历史**：v0.1 **不强制保存**，但响应里保留 `request_id`，未来要做历史时可据此补。

---

created: 2026-06-01
updated: 2026-06-02
tags: [#project/ai-background-secretary, #type/api, #status/frozen, #module/M0]
