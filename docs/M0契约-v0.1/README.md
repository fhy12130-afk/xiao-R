# AI 后台秘书 M0 契约 v0.1（冻结版）

> 状态：**v0.1 冻结**。团队按本版本开工，后续改动遵循 05 文档第 9 节《契约变更规则》。
> 所属项目：[[../团队开发与分工v1|AI 后台秘书 —— 项目章程与团队分工 v1]]
> 建议使用方式：先读本文件，再按顺序读 01-05。
> 草稿历史保留在 `drafts/M0-contract-v0.1/`。
> 配套代码骨架：`C:\Users\22494\projects\ai-background-secretary`（Pydantic schema + FastAPI mock server）。

---

## 1. 这组文档是什么

M0 是整个项目的地基，主要包括两件事：

1. **Schema**：项目里所有模块共同使用的数据结构，例如上下文条目、查询请求、动作请求。
2. **Core API 契约**：模块之间怎么通信，例如 adapter 怎么上报数据、前端怎么发起查询、Action 怎么请求确认。

本组文档是团队开工前的“共同语言”，配套有一份可运行的代码骨架（schema 包 + mock server）作为机器可读的契约实现。文档回答“为什么这样设计”，代码保证“大家用的是同一份结构”。它要回答：

- cxy 写 git adapter 时，应该把 `git log` 转成什么格式？
- lcr 写记忆层时，应该接收什么输入、返回什么结果？
- fhy 写引擎和 RAG 时，应该依赖哪些字段，而不是猜测别人会给什么？
- 前端展示答案时，怎么拿到来源，怎么做到可追溯？

---

## 2. 为什么 M0 必须先做

项目里最容易出问题的地方不是某个模型调用失败，而是“三个人对同一个词的理解不一样”。例如：

- cxy 以为 `source` 是字符串，lcr 以为 `source` 是对象。
- fhy 以为每条数据都有时间戳，adapter 实际没传。
- 前端想展示来源，但记忆层没有保存 source_ref。
- Action Adapter 以为可以直接执行，Core 以为高风险动作必须先确认。

这些问题如果后面才发现，修起来会很痛苦。M0 的意义就是提前把边界说清楚：谁负责输入，谁负责处理，谁负责输出，哪些字段必须有，哪些字段可以后补。

---

## 3. 本轮 M0 v0.1 的目标

v0.1 不追求完美，只追求能让团队并行开工。

本轮目标是：

- 定义最小可用的 `ContextItem` 数据结构。
- 定义最小可用的 `Core API` 端点和请求/响应示例。
- 定义最小可用的 `ActionRequest` / `ActionResult` / 风险确认机制。
- 给出 3-5 条 mock 数据，供 cxy、lcr、fhy 同时开发。
- 给出评审清单，确保三个人对契约没有歧义。

---

## 4. 文档阅读顺序

建议按这个顺序读：

1. [[01-ContextItem Schema|01-ContextItem Schema]]
2. [[02-Core API 契约|02-Core API 契约]]
3. [[03-Action 契约|03-Action 契约]]
4. [[04-Mock 数据与联调样例|04-Mock 数据与联调样例]]
5. [[05-M0 评审清单与完成指标|05-M0 评审清单与完成指标]]

---

## 5. M0 v0.1 完成指标

当下面这些事情都成立时，M0 v0.1 才算完成：

- fhy 能根据 `ContextItem` 写事件抽取和 Pull RAG 的输入处理。
- lcr 能根据 `ContextItem` 写 Markdown + SQLite + 向量索引的存储逻辑。
- cxy 能根据 `ContextItem` 写 git adapter 的 mock 输出。
- cxy 能根据 Core API 文档知道 adapter 应该调用哪个接口。
- 三个人都能看懂 `/capture`、`/query`、`/brief`、`/surface`、`/action` 的输入输出。
- 每个接口至少有一个请求 JSON 和一个响应 JSON 示例。
- 每个高风险 Action 都有“先确认、再执行”的契约说明。
- 文档里没有“之后再说”“随便传”“看情况”这种会导致实现歧义的地方。

---

## 6. v0.1 决策记录（待评审问题的定论）

草稿阶段各文档末尾的"待评审问题"已在本轮全部拍板，定论如下，作为冻结依据：

**ContextItem schema**

- `id`：adapter 可临时生成，Core 最终统一生成并保证全局唯一（以 Core 为准）。
- `timestamp` / `created_at`：统一存 UTC（ISO 8601，带 `Z`），前端展示时转本地时间。
- `structured_fields`：v0.1 不限制内部 schema，但每个 adapter 必须单独文档化自己填的字段。
- `confidence`：结构化来源 adapter 默认 1.0，LLM 抽取结果由引擎填（0.6-0.9）。

**Core API**

- 所有端点加版本前缀 `/api/v1/...`。
- `/brief`：v0.1 懒生成（请求时生成，不预跑、不缓存）。
- `/surface`：v0.1 以前端轮询为主，WS 推送作为增强。
- `/query` 历史：v0.1 不强制保存，留扩展位。

**Action 契约**

- `shell.run`：阶段 1 即支持，但严格白名单（仅 `ls` / `pwd` / `git status` / `git log` / `pytest`）。
- `file.write`：覆盖已存在文件时风险一律升为 `high`。
- 沙箱：v0.1 用"路径限制 + 命令白名单"，不上完整沙箱。
- `critical` 风险：阶段 1 完全禁用，Core 直接拒绝并返回结构化错误。

---

## 7. 配套代码骨架

文档定稿后，配套生成了一份可运行的代码骨架，位置：

```text
C:\Users\22494\projects\ai-background-secretary
```

它包含：

- **Pydantic schema 包**：把本文档定义的 `ContextItem`、Core API 请求/响应、`ActionRequest` / `ActionResult` 用 Python 类型表达，作为代码级 single source of truth。三个模块 import 同一份，避免各自手写出现差异。
- **FastAPI mock server**：实现 `/api/v1/...` 全部端点，返回本契约 04 文档里的 mock 响应。cxy/lcr 不用等真实实现即可联调。
- **测试**：保证 mock 数据能通过 schema 校验、端点能正常响应。

启动后访问 `http://127.0.0.1:8000/docs` 可看到自动生成的 OpenAPI 文档（即这份契约的交互式版本）。

---

## 8. fhy 当前最该做的事

1. **组织一次 M0 评审**：让 lcr 从记忆层角度挑问题，让 cxy 从 adapter/UI 角度挑问题，对照 05 文档逐项打勾。
2. **拉起代码骨架联调**：三人各自 clone 代码仓库，跑通 mock server，确认 import 的是同一份 schema。
3. **正式冻结 v0.1**：评审通过后，后续所有变更走 05 文档第 9 节的变更规则。

---

created: 2026-06-01
updated: 2026-06-02
tags: [#project/ai-background-secretary, #type/contract, #status/frozen, #module/M0]
