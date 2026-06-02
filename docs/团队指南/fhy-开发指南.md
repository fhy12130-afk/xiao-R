# fhy 开发指南 —— 负责人 / 架构 / 最硬的核心

> 你的角色：定方向、定接口、啃最硬的核心、给 cxy 兜底。
> 对应模块：M0（已完成）→ M2（引擎/调度）→ M4（Action Adapter）→ 集成。

---

## 1. 你现在拿到了什么

```
C:\Users\22494\projects\ai-background-secretary
├── src/abs_core/
│   ├── schema/       ← 你主笔的 M0 契约，代码化了
│   ├── mock/         ← 3 条 mock 数据 + 各端点 mock 响应
│   └── server/       ← FastAPI mock server（团队联调用）
├── tests/            ← 21 个测试，全过
├── docs/团队指南/     ← 你正在看的文件
└── pyproject.toml    ← 项目配置
```

配套文档在 Obsidian vault：`03-Projects/AI-后台秘书/M0-契约-v0.1/`（冻结版）。

---

## 2. 你的第一周任务清单

| # | 任务 | 完成标志 |
|---|------|---------|
| 1 | 组织 M0 评审会 | lcr/cxy 逐项对照 05 评审清单打勾，无歧义 |
| 2 | 确认 git config | 设置真实姓名/邮箱，推送到 GitHub 私有仓库 |
| 3 | 邀请 lcr/cxy 到仓库 | 两人能 clone 并跑通 `pytest` |
| 4 | 冻结 M0 v0.1 | 评审通过后在 README 标注冻结日期 |

---

## 3. M2 引擎/调度（你的核心战场）

### 3.1 你要解决的问题

- **事件抽取**：从 ContextItem.content 中提取结构化事件（谁、何时、做了什么）。
- **重要性判断**：哪些值得浮现（surface），哪些只归档。
- **Pull RAG 编排**：用户问问题时，向量检索 → 召回 top-k ContextItem → LLM 生成带来源的答案。

### 3.2 你依赖什么

- 输入来自 M1 记忆层（lcr 负责）：通过 ContextItem 结构拿到 content、structured_fields、source_ref。
- 向量检索接口：先用 mock（直接返回 mock fixtures），等 lcr 的 M1 就绪后切到真实接口。
- LLM 接口：建议先抽象一个 `llm_client.py`（接口类），v0.1 接云 API（OpenAI/Anthropic/国产均可），后续可切本地。

### 3.3 建议目录规划

```
src/abs_core/
├── engine/
│   ├── __init__.py
│   ├── llm_client.py      # LLM 抽象接口
│   ├── event_extractor.py # 事件抽取
│   ├── importance.py      # 重要性判断
│   └── rag.py             # Pull RAG 编排
```

### 3.4 关键设计决策（你来拍板）

- prompt 版本管理：每个 prompt 带版本号，改 prompt 要跑评测集对比。
- 幻觉控制：如果 top-k 召回为空或相关度过低，拒绝回答（返回 "没有找到"）。
- 来源追溯：答案的每个关键断言都要标注来自哪条 ContextItem。

---

## 4. M4 Action Adapter（第 5 周）

M0 里已经把 ActionRequest/ActionResult/风险裁定写成了可运行代码（`server/app.py` 里的 `_handle_action`）。你要做的是：

1. 把 mock 的 `_handle_action` 变成真实调度器：根据 `action_type` 分发给具体 adapter。
2. 实现 `file.read` / `file.write` / `shell.run` 三个 adapter（真实执行，不是 mock）。
3. 安全约束保持不变：白名单、路径限制、high 必须确认、critical 禁用。

---

## 5. 集成与兜底

- **每周 review cxy 的 PR**：关注的不是代码质量（新手允许粗糙），而是契约对齐——adapter 输出的 ContextItem 字段对不对。
- **联调节奏**：cxy 的 adapter → 你的 mock server → lcr 的记忆层。哪条链路卡了你负责判断是契约问题还是实现问题。
- **契约变更**：如果 M1/M2 开发中发现 M0 有问题，你负责发起变更，走 05 文档第 9 节流程。

---

## 6. 你需要自己想办法解决的部分

以下是架构层面的开放设计题，没有标准答案，需要你研究后拍板：

1. **LLM 选型与切换策略**：哪个 API 做默认（成本/效果权衡）？接口怎么抽象才能一行切换？
2. **prompt engineering 策略**：事件抽取和 RAG 的 prompt 怎么设计？few-shot 还是 chain-of-thought？
3. **评测集设计**：配合 lcr 的 M9，你需要定义"好答案"的标准——命中率怎么算、幻觉怎么检测。
4. **浮现算法**：什么信息值得主动打扰用户？时间衰减？相关度阈值？事件类型优先级？
5. **M1 和 M2 的接口边界**：lcr 的记忆层给你暴露什么接口（纯检索 vs 带排序 vs 带过滤）？你们需要对齐。

---

## 7. 日常开发命令

```bash
# 拉起环境
cd C:\Users\22494\projects\ai-background-secretary
.venv\Scripts\activate
pytest                              # 跑测试
uvicorn abs_core.server.app:app --reload  # 起 mock server

# 写代码后
pytest                              # 确认不破坏现有测试
git add -A && git commit -m "M2: ..." && git push
```

---

created: 2026-06-02
