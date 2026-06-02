# lcr 开发指南 —— 核心引擎 / 记忆层 / 检索

> 你的角色：啃需要工程深度的核心。记忆层是整个系统的地基之上的第一层。
> 对应模块：M1（记忆层）→ M9（评测集）→ 配合 fhy 联调 M2。

---

## 1. 你现在拿到了什么

```
src/abs_core/schema/context_item.py   ← 你存储的对象，逐字段看一遍
src/abs_core/mock/fixtures.py         ← 3 条真实 mock 数据，直接拿来测存储
src/abs_core/server/app.py            ← /capture 接口，你的记忆层最终接在这后面
```

配套契约文档：`03-Projects/AI-后台秘书/M0-契约-v0.1/01-ContextItem Schema.md`

---

## 2. M1 记忆层：你要做的事

记忆层 = 三种存储的协同：

| 存储 | 放什么 | 技术 |
|------|--------|------|
| Markdown vault | content 原文（人可读、Obsidian 兼容） | 文件系统 |
| SQLite | 结构化字段、索引、关联 | sqlite3（标准库） |
| 向量库 | content 的 embedding | LanceDB 或 sqlite-vec（二选一，见开放问题） |

**核心要求**：三种存储通过 `ContextItem.id` 串起来。给定一个 id，能拿到原文、结构化字段、向量。

### 2.1 ContextItem 字段 → 存储映射（你来设计）

参考契约文档 01 第 6 节的必填/可选字段。建议的初步映射：

- `id` → SQLite 主键 + Markdown 文件名 + 向量记录 id（三者一致）
- `content` → Markdown 正文 + 向量库（embedding 源）
- `source` / `source_ref` / `timestamp` / `tags` / `confidence` → SQLite 列（用于过滤）
- `structured_fields` → SQLite 存 JSON 列（v0.1 不拆字段）
- `embedding_ref` → 写入向量后回填

### 2.2 建议目录规划

```
src/abs_core/
├── memory/
│   ├── __init__.py
│   ├── store.py          # 统一入口：write(item) / get(id) / search(query, top_k)
│   ├── markdown_store.py  # Markdown 读写
│   ├── sqlite_store.py    # SQLite 索引
│   └── vector_store.py    # 向量库封装（嵌入模型可配置）
```

---

## 3. 你的任务清单

| 任务 | 截止 | 完成标志 |
|------|------|---------|
| Markdown + SQLite + 向量库读写 | 第 3 周末 | 用 3 条 mock 写入，能按语义检索 top-k |
| 向量检索调优 + 嵌入模型可配置 | 第 4 周末 | 本地 bge-m3 / 云 API 可切换，延迟可接受 |
| M9 评测集框架 + 30 条样本 | 第 5 周末 | 一条命令跑出检索命中率，可回归 |
| 配合 fhy 联调 M2 | 第 5-6 周 | Pull 端到端跑通 |

---

## 4. 怎么用 mock 数据立即开始

不用等 cxy 的 adapter，直接：

```python
from abs_core.mock import MOCK_CONTEXT_ITEMS
from abs_core.schema import ContextItem

for raw in MOCK_CONTEXT_ITEMS:
    item = ContextItem.model_validate(raw)
    # item.id, item.content, item.source.type, item.structured_fields ...
    your_store.write(item)

# 然后测检索
results = your_store.search("M0 为什么要先做", top_k=5)
```

---

## 5. 你需要自己想办法解决的部分

这些是有工程深度的设计题，需要你调研+实验后决定：

1. **向量库选型**：LanceDB vs sqlite-vec。维度对比：嵌入式程度、检索性能、Python 易用度、是否需要单独进程。跑个小 benchmark 给团队结论（这是开放问题 #2，由你拍板）。
2. **嵌入模型可配置**：怎么设计接口，让"本地 bge-m3"和"云 API embedding"一行配置切换？延迟和效果各是什么量级？
3. **检索质量调优**：纯向量检索够不够？要不要加 BM25 混合检索？top-k 设多少？相关度阈值怎么定？
4. **Markdown 文件组织**：一条 ContextItem 一个文件，还是按日期/来源聚合？怎么和 Obsidian 已有的 vault 结构不冲突？
5. **去重策略**：同一个 git commit 被上报两次怎么办？用 source_ref 做唯一键？（契约文档 02 第 6.4 节提到这点）
6. **评测集构建**：30 条样本从哪来——自己造问答对，还是用真实脱敏数据？命中率怎么定义（top-5 里有正确来源就算命中）？

---

## 6. 联调边界（和 fhy 对齐）

你的记忆层给 fhy 的 M2 引擎暴露什么接口，需要你俩明确约定。建议最小接口：

```python
def search(query: str, top_k: int, filters: dict | None) -> list[SearchResult]:
    """返回 [(ContextItem, score), ...]，按相关度降序。"""
```

fhy 的 RAG 只依赖这个接口，不碰你的存储内部。这样你重构存储不影响他。

---

## 7. 日常命令

```bash
cd C:\Users\22494\projects\ai-background-secretary
.venv\Scripts\activate
pytest
# 写完 M1 后，把你的测试也加进 tests/
git add -A && git commit -m "M1: ..." && git push
```

---

created: 2026-06-02
