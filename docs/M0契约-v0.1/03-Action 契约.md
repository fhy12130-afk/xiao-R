# 03-Action 契约

> 所属：M0 Action 契约
> 状态：**v0.1 冻结**
> 主笔：fhy
> 评审重点：动作执行是否安全、是否可审计、是否能扩展到不同 adapter。

---

## 1. 文档目的

本文档定义 AI 后台秘书中“执行动作”的统一契约。

项目不是只做记忆和问答，长期目标是“还能帮你干活”。但动作执行天然有风险，例如：

- 执行 shell 命令。
- 修改文件。
- 调用 Claude Code 或 Codex。
- 往日历写事件。
- 未来可能发送消息或操作外部服务。

因此必须在一开始就定义清楚：动作请求长什么样、风险怎么分级、什么情况下必须确认、执行结果怎么记录。

---

## 2. 这个文档的意义

Action 是项目里最容易出安全事故的模块。没有契约会导致：

- 模型一句话就触发危险操作。
- 高风险动作没有用户确认。
- 动作执行后没有日志，出问题无法追溯。
- 不同 Action Adapter 的输入输出格式不一致，Core 无法统一调度。
- cxy/lcr/fhy 对“可自动执行”的边界理解不同。

所以 Action 契约的目标不是让系统一开始就很强，而是让系统一开始就安全、可控、可审计。

---

## 3. 设计原则

### 3.1 默认保守

不确定风险时，按更高风险处理。

### 3.2 高风险动作必须确认

涉及删除、覆盖、发送、付款、公开发布、不可逆修改的动作，必须先得到用户确认。

### 3.3 模型不能直接执行动作

LLM 可以提出动作建议，但不能绕过 Core API 直接调用 adapter。

### 3.4 全流程记录日志

动作从提出、确认、执行到完成都要有日志。

---

## 4. ActionRequest v0.1

### 4.1 顶层结构

```json
{
  "action_id": "act_20260601_000001",
  "action_type": "shell.run",
  "task_desc": "List files in the project root",
  "params": {
    "command": "ls"
  },
  "context_ids": ["ctx_20260601_000001"],
  "requested_by": {
    "type": "user",
    "id": "fhy"
  },
  "risk_level": "low",
  "requires_confirmation": false,
  "created_at": "2026-06-01T10:00:00Z"
}
```

---

## 5. 字段说明

### 5.1 `action_id`

**类型**：string  
**是否必填**：必填，由 Core 生成

用途：唯一标识一次动作请求。

---

### 5.2 `action_type`

**类型**：string  
**是否必填**：必填

建议格式：

```text
adapter.operation
```

示例：

- `shell.run`
- `file.write`
- `file.read`
- `calendar.create_event`
- `claude_code.run`
- `codex.run`

意义：

Core 根据 `action_type` 决定交给哪个 Action Adapter。

---

### 5.3 `task_desc`

**类型**：string  
**是否必填**：必填

用途：用自然语言描述用户想做什么，方便日志和确认界面展示。

---

### 5.4 `params`

**类型**：object  
**是否必填**：必填

用途：具体动作参数。

示例：

```json
{
  "path": "docs/m0.md",
  "content": "..."
}
```

不同 `action_type` 有不同 `params` schema。v0.1 先定义 shell 和 file 两类即可。

---

### 5.5 `context_ids`

**类型**：string array  
**是否必填**：可选

用途：说明这个动作基于哪些上下文产生。

意义：后续出问题时可以追溯“为什么系统建议做这个动作”。

---

### 5.6 `requested_by`

**类型**：object  
**是否必填**：必填

示例：

```json
{
  "type": "user",
  "id": "fhy"
}
```

或者：

```json
{
  "type": "engine",
  "id": "daily_brief_agent"
}
```

意义：区分动作是用户主动请求，还是系统建议。

---

### 5.7 `risk_level`

**类型**：string  
**是否必填**：必填

候选值：

- `low`
- `medium`
- `high`
- `critical`

风险分级建议：

| 风险等级 | 含义 | 是否必须确认 | 示例 |
|---|---|---|---|
| `low` | 只读或无副作用 | 否 | 读取文件、列目录 |
| `medium` | 可逆写入或本地小范围修改 | 建议确认 | 新建草稿文件 |
| `high` | 可能覆盖、删除、执行命令、影响项目状态 | 必须确认 | 删除文件、运行 shell |
| `critical` | 外部发送、付款、公开发布、不可逆操作 | 必须确认，且要二次确认 | 发消息、付款、发布到公网 |

---

### 5.8 `requires_confirmation`

**类型**：boolean  
**是否必填**：必填

规则：

- `low` 可以为 false。
- `medium` 可按策略决定。
- `high` 必须为 true。
- `critical` 必须为 true，且未来可增加二次确认。

---

## 6. ActionResult v0.1

### 6.1 成功示例

```json
{
  "action_id": "act_20260601_000001",
  "status": "completed",
  "result": {
    "summary": "Command completed successfully.",
    "output": "README.md\ndocs\nsrc"
  },
  "log_ref": "log_act_20260601_000001",
  "started_at": "2026-06-01T10:00:02Z",
  "finished_at": "2026-06-01T10:00:03Z"
}
```

### 6.2 等待确认示例

```json
{
  "action_id": "act_20260601_000002",
  "status": "requires_confirmation",
  "confirmation": {
    "title": "确认执行 shell 命令",
    "message": "该动作将运行命令: rm temp.txt",
    "risk_level": "high"
  },
  "log_ref": "log_act_20260601_000002"
}
```

### 6.3 失败示例

```json
{
  "action_id": "act_20260601_000003",
  "status": "failed",
  "error": {
    "code": "COMMAND_NOT_ALLOWED",
    "message": "This command is blocked by policy.",
    "retryable": false
  },
  "log_ref": "log_act_20260601_000003"
}
```

---

## 7. `POST /action` 请求示例

```json
{
  "action_type": "file.write",
  "task_desc": "Create a draft M0 contract file",
  "params": {
    "path": "docs/m0-contract.md",
    "content": "# M0 Contract\n..."
  },
  "context_ids": ["ctx_20260601_000001"]
}
```

响应示例：

```json
{
  "ok": true,
  "data": {
    "action_id": "act_20260601_000010",
    "status": "requires_confirmation",
    "confirmation": {
      "title": "确认写入文件",
      "message": "系统将创建或覆盖 docs/m0-contract.md",
      "risk_level": "medium"
    }
  },
  "error": null,
  "request_id": "req_20260601_000040"
}
```

---

## 8. v0.1 先支持的 Action Adapter

### 8.1 `file.read`

读取本地文件。默认低风险。

### 8.2 `file.write`

写入本地文件。默认中风险。如果覆盖已有文件，升为高风险。

### 8.3 `shell.run`

执行 shell 命令。默认高风险。v0.1 应只允许白名单命令。

建议先允许：

```text
ls
pwd
git status
git log
pytest
```

建议禁止：

```text
rm
del
format
git reset --hard
git push --force
```

---

## 9. 完成指标

本文档完成后，应满足以下条件：

- fhy 能根据本文档设计 Action 调度器。
- cxy 能看懂未来桌面端确认弹窗需要展示什么字段。
- lcr 能知道 Action 日志应该关联哪些 context。
- 每个 Action 都有 `action_id`、`action_type`、`risk_level`、`status`。
- 高风险动作不会直接执行，必须返回 `requires_confirmation`。
- 执行成功、等待确认、执行失败三种结果都有 JSON 示例。
- v0.1 明确只支持 file 和 shell 两类最小动作，不扩散到微信、付款、公开发布等高风险场景。

---

## 10. 已决策（原待评审问题）

- **`shell.run` 阶段 1 是否做**：做，但**严格白名单**。v0.1 仅允许 `ls` / `pwd` / `git status` / `git log` / `pytest`，其余一律返回 `COMMAND_NOT_ALLOWED`。
- **`file.write` 覆盖已有文件**：一律升为 `high` 风险，必须确认。新建文件为 `medium`。
- **Action 沙箱**：v0.1 用"路径限制 + 命令白名单"，不上完整沙箱。路径限制指写入只允许在配置的工作目录内。
- **`critical` 风险**：**阶段 1 完全禁用**。任何被判定为 `critical` 的动作，Core 直接拒绝并返回结构化错误 `CRITICAL_ACTION_DISABLED`，不进入确认流程。

---

created: 2026-06-01
updated: 2026-06-02
tags: [#project/ai-background-secretary, #type/contract, #status/frozen, #module/M0, #module/M4]
