# 04-Mock 数据与联调样例

> 所属：M0 mock 数据
> 状态：**v0.1 冻结**
> 主笔：fhy
> 评审重点：这些样例是否足够让三个人不等真实实现就开始开发。
> 配套：本文档的 mock 数据已在代码骨架 `ai-background-secretary` 中固化为 fixtures，mock server 直接返回。

---

## 1. 文档目的

本文档提供一组最小 mock 数据和联调样例。

它的作用是让团队在 Core、记忆层、adapter、前端都还没完全实现时，也能并行开发。

简单说：

```text
没有真实数据时，用 mock 数据。
没有真实 Core 时，用 mock API。
没有真实前端时，用 JSON 响应先联调。
```

---

## 2. 这个文档的意义

M0 定完之后，最重要的是让每个人马上能动起来。

mock 数据可以解决几个问题：

- cxy 不需要等 lcr 的记忆层完成，就能写 git adapter 输出。
- lcr 不需要等 cxy 的 adapter 完成，就能用 mock `ContextItem` 测存储和检索。
- fhy 不需要等真实数据源完成，就能用 mock 数据调 RAG 和简报。
- 前端不需要等真实 Core 完成，就能先按 mock 响应做界面。

---

## 3. Mock 数据设计原则

### 3.1 少而真实

不要造几十条没意义的数据。先造 3-5 条足够真实的数据，让系统能跑通端到端链路。

### 3.2 覆盖关键来源

v0.1 至少覆盖：

- git commit
- 日历事件
- 手动笔记或 Obsidian 片段

### 3.3 每条都要可追溯

每条 mock 都必须有 `source` 和 `source_ref`，否则无法测试“答案来源可追溯”。

---

## 4. Mock ContextItem 样例

### 4.1 git commit 样例

```json
{
  "id": "ctx_mock_git_001",
  "modality": "text",
  "source": {
    "type": "git",
    "name": "ai-background-secretary",
    "uri": "file:///C:/projects/ai-background-secretary"
  },
  "timestamp": "2026-06-01T09:30:00Z",
  "content": "Commit abc123 in ai-background-secretary: create initial FastAPI project skeleton and health check endpoint.",
  "structured_fields": {
    "commit_hash": "abc123",
    "author": "fhy",
    "branch": "main",
    "files_changed": ["src/main.py", "tests/test_health.py"]
  },
  "source_ref": {
    "type": "git_commit",
    "value": "abc123"
  },
  "embedding_ref": null,
  "tags": ["git", "dev", "core"],
  "confidence": 1.0,
  "created_at": "2026-06-01T09:30:10Z"
}
```

---

### 4.2 日历事件样例

```json
{
  "id": "ctx_mock_calendar_001",
  "modality": "text",
  "source": {
    "type": "calendar",
    "name": "personal_calendar",
    "uri": null
  },
  "timestamp": "2026-06-01T14:00:00Z",
  "content": "Calendar event: M0 contract review with fhy, lcr, and cxy. Topic: ContextItem schema and Core API boundaries.",
  "structured_fields": {
    "title": "M0 contract review",
    "participants": ["fhy", "lcr", "cxy"],
    "end_time": "2026-06-01T15:00:00Z",
    "location": "online"
  },
  "source_ref": {
    "type": "calendar_event",
    "value": "event_m0_review_001"
  },
  "embedding_ref": null,
  "tags": ["calendar", "meeting", "m0"],
  "confidence": 1.0,
  "created_at": "2026-06-01T13:50:00Z"
}
```

---

### 4.3 Obsidian 笔记样例

```json
{
  "id": "ctx_mock_obsidian_001",
  "modality": "text",
  "source": {
    "type": "obsidian",
    "name": "AI 后台秘书 project notes",
    "uri": "obsidian://open?vault=Obsidian%20Vault&file=03-Projects/AI-%E5%90%8E%E5%8F%B0%E7%A7%98%E4%B9%A6/%E5%9B%A2%E9%98%9F%E5%BC%80%E5%8F%91%E4%B8%8E%E5%88%86%E5%B7%A5v1"
  },
  "timestamp": "2026-05-31T20:00:00Z",
  "content": "Project rule: schema and Core API must be defined before parallel development. All modules should communicate through contracts.",
  "structured_fields": {
    "note_path": "03-Projects/AI-后台秘书/团队开发与分工v1.md",
    "section": "5.2 模块间通信规则"
  },
  "source_ref": {
    "type": "obsidian_note",
    "value": "03-Projects/AI-后台秘书/团队开发与分工v1.md#5.2"
  },
  "embedding_ref": null,
  "tags": ["obsidian", "architecture", "m0"],
  "confidence": 1.0,
  "created_at": "2026-06-01T10:05:00Z"
}
```

---

## 5. Mock `/capture` 请求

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
      "timestamp": "2026-06-01T09:30:00Z",
      "content": "Commit abc123 in ai-background-secretary: create initial FastAPI project skeleton and health check endpoint.",
      "structured_fields": {
        "commit_hash": "abc123",
        "author": "fhy",
        "branch": "main"
      },
      "source_ref": {
        "type": "git_commit",
        "value": "abc123"
      },
      "tags": ["git", "dev", "core"],
      "confidence": 1.0
    }
  ]
}
```

---

## 6. Mock `/query` 请求与响应

### 6.1 请求

```json
{
  "question": "M0 为什么要先做？",
  "top_k": 5,
  "filters": {
    "source_types": ["obsidian", "calendar", "git"]
  }
}
```

### 6.2 响应

```json
{
  "ok": true,
  "data": {
    "answer": "M0 要先做，是因为 schema 和 Core API 是团队并行开发的共同契约。如果不先定义，adapter、记忆层、引擎和前端会各自假设数据格式，后期集成风险很高。",
    "confidence": 0.88,
    "sources": [
      {
        "context_id": "ctx_mock_obsidian_001",
        "source_ref": {
          "type": "obsidian_note",
          "value": "03-Projects/AI-后台秘书/团队开发与分工v1.md#5.2"
        },
        "snippet": "schema and Core API must be defined before parallel development",
        "score": 0.94
      },
      {
        "context_id": "ctx_mock_calendar_001",
        "source_ref": {
          "type": "calendar_event",
          "value": "event_m0_review_001"
        },
        "snippet": "Topic: ContextItem schema and Core API boundaries.",
        "score": 0.81
      }
    ]
  },
  "error": null,
  "request_id": "req_mock_query_001"
}
```

---

## 7. 三个人如何使用这些 mock

### 7.1 fhy

用 mock 数据测试：

- Pull RAG 是否能根据问题召回相关 `ContextItem`。
- 回答是否带来源。
- 没有来源时是否拒绝编造。

### 7.2 lcr

用 mock 数据测试：

- Markdown 文件能否保存原文。
- SQLite 能否保存结构化字段。
- 向量索引能否根据 `content` 检索。
- `context_id` 能否把 SQLite、Markdown、向量记录串起来。

### 7.3 cxy

用 mock 数据测试：

- git adapter 输出是否符合 `ContextItem`。
- 桌面端能否展示 `/brief`、`/query` 的 mock 响应。
- UI 是否能展示来源和置信度。

---

## 8. 完成指标

本文档完成后，应满足以下条件：

- 至少有 3 条不同来源的 `ContextItem` mock。
- 每条 mock 都能通过 schema 检查。
- 每条 mock 都有 `source` 和 `source_ref`。
- 有 `/capture` 请求样例。
- 有 `/query` 请求和响应样例。
- 三个人都能用这些 mock 独立开始开发，不需要等待真实模块完成。

---

created: 2026-06-01
updated: 2026-06-02
tags: [#project/ai-background-secretary, #type/mock, #status/frozen, #module/M0]
