# 01-ContextItem Schema

> 所属：M0 schema + 契约
> 状态：**v0.1 冻结**
> 主笔：fhy
> 评审重点：lcr 看是否方便存储和检索；cxy 看是否方便 adapter 生成。

---

## 1. 文档目的

本文档定义 AI 后台秘书中最核心的数据结构：`ContextItem`。

`ContextItem` 可以理解为“系统记住的一条上下文”。无论这条信息来自 git、日历、浏览记录、Obsidian、语音、穿戴设备，进入 Core 之前都要先被转换成统一格式。

换句话说：

```text
不同输入源的数据
  → Input Adapter 清洗和转换
  → ContextItem
  → Core / Memory / Engine 统一处理
```

本文档的目标不是设计一个完美的长期标准，而是先设计一个足够清楚、足够稳定、足够能跑通 MVP 的 v0.1。

---

## 2. 这个文档的意义

如果没有统一的 `ContextItem`，后面会出现这些问题：

- git adapter、日历 adapter、浏览 adapter 各自发明数据格式，记忆层无法统一存储。
- RAG 查询时不知道哪些字段能作为来源，导致答案不可追溯。
- 简报和浮现系统不知道一条信息的重要性、时间和上下文关系。
- lcr 做记忆层时需要不断问 fhy/cxy：“这个字段到底有没有？”
- cxy 写 adapter 时不知道哪些字段必须传，哪些字段可以先留空。

所以 `ContextItem` 是项目中最重要的基础契约之一。它不是数据库表，也不是某个 Python 类，而是所有模块共同遵守的数据协议。

---

## 3. 设计原则

### 3.1 本地优先

原始内容应尽量保存到本地 vault 或本地索引中。字段设计要方便人类回看，也要方便机器检索。

### 3.2 来源可追溯

每条信息必须知道来自哪里。Pull 问答的答案必须能指回来源，避免模型编造。

### 3.3 先简单，后扩展

v0.1 不追求覆盖所有未来场景。只要能覆盖 git、日历、手动输入、简报和 Pull 查询即可。

### 3.4 Adapter 只负责转换，不负责理解

Input Adapter 的职责是把外部数据转换成 `ContextItem`。复杂理解、事件抽取、重要性判断由 Core Engine 负责。

---

## 4. ContextItem v0.1 字段定义

### 4.1 顶层结构

```json
{
  "id": "ctx_20260601_000001",
  "modality": "text",
  "source": {
    "type": "git",
    "name": "local_repo",
    "uri": "file:///C:/projects/ai-background-secretary"
  },
  "timestamp": "2026-06-01T10:00:00Z",
  "content": "Fix login bug in auth module",
  "structured_fields": {
    "commit_hash": "abc123",
    "author": "fhy",
    "repo": "ai-background-secretary"
  },
  "source_ref": {
    "type": "git_commit",
    "value": "abc123"
  },
  "embedding_ref": null,
  "tags": ["git", "dev"],
  "confidence": 1.0,
  "created_at": "2026-06-01T10:00:05Z"
}
```

---

## 5. 字段逐项说明

### 5.1 `id`

**类型**：string  
**是否必填**：必填  
**由谁生成**：优先由 Core 生成；adapter 可以临时生成，但 Core 最终要保证唯一。

用途：

- 唯一标识一条上下文。
- 记忆层、向量索引、日志、来源追踪都要用它关联。

建议格式：

```text
ctx_YYYYMMDD_随机或递增编号
```

v0.1 不强制格式，只强制唯一。

---

### 5.2 `modality`

**类型**：string  
**是否必填**：必填  
**候选值**：`text`、`image`、`audio`、`video`、`mixed`

用途：说明这条上下文的主要模态。

MVP 阶段建议只处理：

- `text`：git commit、日历事件、Obsidian 文本、手动输入。
- `mixed`：预留给未来带附件或多模态内容。

---

### 5.3 `source`

**类型**：object  
**是否必填**：必填

示例：

```json
{
  "type": "git",
  "name": "local_repo",
  "uri": "file:///C:/projects/demo"
}
```

字段说明：

- `type`：来源类型，例如 `git`、`calendar`、`obsidian`、`manual`。
- `name`：来源名称，方便人类识别。
- `uri`：来源地址，可为空，但如果能提供就尽量提供。

意义：

`source` 用于回答“这条信息从哪里来”。它面向系统级来源，例如 git、日历、Obsidian，而不是某个具体 commit 或某个具体日历事件。

---

### 5.4 `timestamp`

**类型**：ISO 8601 string  
**是否必填**：必填

用途：表示这条上下文在真实世界中发生的时间。

注意：

- git commit 的 `timestamp` 是 commit 时间。
- 日历事件的 `timestamp` 是事件开始时间。
- 手动输入的 `timestamp` 是用户记录时间。
- `timestamp` 不等于系统写入时间，系统写入时间用 `created_at`。

---

### 5.5 `content`

**类型**：string  
**是否必填**：必填

用途：给人和模型看的主要文本内容。

要求：

- 必须是可读文本。
- 不要只放 ID 或机器字段。
- 要能单独读懂大概发生了什么。

示例：

```text
Commit abc123 in ai-background-secretary: Fix login bug in auth module.
```

---

### 5.6 `structured_fields`

**类型**：object  
**是否必填**：可选，但强烈建议 adapter 尽量填

用途：保存特定来源的结构化字段。

git 示例：

```json
{
  "commit_hash": "abc123",
  "author": "fhy",
  "repo": "ai-background-secretary",
  "branch": "main",
  "files_changed": ["src/auth.py", "tests/test_auth.py"]
}
```

日历示例：

```json
{
  "title": "M0 contract review",
  "participants": ["fhy", "lcr", "cxy"],
  "location": "online",
  "end_time": "2026-06-01T11:00:00Z"
}
```

意义：

`content` 适合给 LLM 读，`structured_fields` 适合给程序过滤、排序、统计。

---

### 5.7 `source_ref`

**类型**：object  
**是否必填**：强烈建议必填；如果没有明确来源，可以为 null

用途：指向外部世界中的具体原始对象。

示例：

```json
{
  "type": "git_commit",
  "value": "abc123"
}
```

或者：

```json
{
  "type": "calendar_event",
  "value": "event_789"
}
```

意义：

这是“答案来源可追溯”的关键字段。Pull RAG 给出答案时，应该能告诉用户：这句话来自哪条 ContextItem，再进一步来自哪个 commit、日历事件或笔记。

---

### 5.8 `embedding_ref`

**类型**：string 或 null  
**是否必填**：可选

用途：指向向量索引中的 embedding。

MVP 阶段可以先设为 null，由记忆层写入后再补。

---

### 5.9 `tags`

**类型**：string array  
**是否必填**：可选

用途：给上下文打标签，便于过滤和简报。

示例：

```json
["git", "dev", "m0"]
```

v0.1 不要求标签体系完美，但建议 adapter 至少填来源标签，例如 `git`、`calendar`。

---

### 5.10 `confidence`

**类型**：number，范围 0-1  
**是否必填**：可选，默认 1.0

用途：表示这条上下文的可信度。

规则：

- 结构化来源，例如 git commit、日历事件，通常是 1.0。
- LLM 抽取出来的信息可以低一些，例如 0.6-0.9。
- 低可信内容不能直接触发高风险 Action。

---

### 5.11 `created_at`

**类型**：ISO 8601 string  
**是否必填**：必填，由 Core 写入

用途：记录这条上下文进入系统的时间。

区别：

- `timestamp`：事情发生的时间。
- `created_at`：系统记录它的时间。

---

## 6. v0.1 最小必填字段

为了让 adapter 和记忆层好实现，v0.1 建议最小必填字段为：

```text
id
modality
source.type
timestamp
content
created_at
```

强烈建议提供：

```text
source.name
source_ref
structured_fields
tags
confidence
```

可以后补：

```text
embedding_ref
```

---

## 7. 完成指标

本文档完成后，应满足以下条件：

- cxy 能照着本文档把一条 git commit 转成合法 `ContextItem`。
- cxy 能照着本文档把一条日历事件转成合法 `ContextItem`。
- lcr 能根据字段设计出 SQLite 表或等价索引结构。
- lcr 能知道哪些字段用于全文检索，哪些字段用于结构化过滤。
- fhy 能知道 RAG 的输入文本来自 `content`，来源追溯来自 `source_ref`。
- 每个字段都有类型、是否必填、用途和示例。
- 文档中没有含糊字段，例如“meta 随便放”“source 看情况”。

---

## 8. 已决策（原待评审问题）

- `id`：adapter 可临时生成，**Core 最终统一生成并保证全局唯一**。adapter 传入的 id 视为建议值，Core 可覆盖。
- `timestamp`：**统一 UTC**（ISO 8601 带 `Z` 后缀），前端展示时再转本地时间。
- `structured_fields`：**v0.1 不限制内部 schema**，但每个 adapter 必须在各自文档中列出自己填充的字段名、类型和含义。
- `confidence`：**结构化来源 adapter 默认 1.0**；LLM 抽取结果由引擎填（建议 0.6-0.9 区间）。低于 0.5 的内容不参与简报和浮现。

---

created: 2026-06-01
updated: 2026-06-02
tags: [#project/ai-background-secretary, #type/schema, #status/frozen, #module/M0]
