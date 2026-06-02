# cxy 开发指南 —— 边界清晰的 adapter + UI（详细版）

> 你的角色：做接口清晰、不依赖别人、做错了也不影响主线的活。每个任务都有 fhy 兜底 review。
> 对应模块：环境搭建 → M3 Input Adapter（git/日历）→ M6 桌面 App 骨架。
> **这份指南是给新手写的，会把工具、命令、概念都讲清楚。卡住超过半天就喊 fhy，别硬磕。**

---

## 0. 先理解你在整个项目里的位置

整个系统的数据流是这样的：

```
你写的 adapter（捕获 git/日历数据）
   → 转成统一格式 ContextItem
   → 发给 Core（fhy 的引擎 + lcr 的记忆层）
   → 你写的桌面 App 显示结果
```

你负责**两头**：最前面的数据捕获（adapter）和最后面的界面展示（App）。中间的复杂部分（存储、检索、AI）是 lcr 和 fhy 的事，你不用碰。

**为什么让你做这两头？** 因为它们的接口最清晰——输入明确（git log / 日历）、输出明确（ContextItem / API 响应）。你不用懂 AI 也能做对。

---

## 1. 工具准备（从零开始，逐个装）

### 1.1 Git —— 代码版本管理工具

**它是什么**：记录代码每次修改的工具，让三个人能协作而不互相覆盖。

**装没装**：打开终端（Windows 按 `Win+R`，输入 `cmd` 回车），输入：
```bash
git --version
```
如果显示版本号（如 `git version 2.53.0`）就装好了。没有的话去 https://git-scm.com 下载安装。

**最常用的 5 个命令**（先记这几个就够）：
```bash
git clone <仓库地址>     # 第一次把项目下载到本地
git pull                # 拉取队友的最新代码
git add -A              # 把你的修改加入暂存
git commit -m "说明"    # 提交一次修改，附带说明
git push                # 把你的提交上传到 GitHub
```

### 1.2 Python —— 项目用的编程语言

**装没装**：
```bash
python --version
```
应显示 `Python 3.14.x`（或 3.10 以上）。没有去 https://python.org 下载。
**安装时务必勾选 "Add Python to PATH"**，否则命令找不到。

### 1.3 VS Code —— 代码编辑器（推荐）

**它是什么**：写代码的软件，比记事本好用一万倍，有语法高亮、自动补全、内置终端。

下载：https://code.visualstudio.com
装完后建议装两个扩展（左侧方块图标里搜）：
- **Python**（微软出的，必装）
- **Pylance**（代码提示）

### 1.4 虚拟环境（venv）—— 隔离项目依赖

**它是什么**：给每个项目单独建一个"依赖盒子"，避免不同项目的库打架。这是 Python 项目的标准做法，不是可选项。

怎么用（下面第 2 节会带你走一遍）。

---

## 2. 把项目跑起来（手把手）

### 第 1 步：克隆项目

fhy 会把 GitHub 仓库地址发给你，类似 `https://github.com/xxx/ai-background-secretary.git`。

```bash
cd C:\Users\你的用户名\projects   # 进到你想放代码的目录（没有就先 mkdir projects）
git clone https://github.com/xxx/ai-background-secretary.git
cd ai-background-secretary
```

### 第 2 步：建虚拟环境并激活

```bash
python -m venv .venv          # 建一个叫 .venv 的虚拟环境
.venv\Scripts\activate        # 激活它（Windows）
```
激活成功后，命令行前面会出现 `(.venv)` 字样。**以后每次开新终端写这个项目，都要先激活。**

### 第 3 步：安装依赖

```bash
pip install -e ".[dev]"
```
这会把项目需要的库（FastAPI、Pydantic 等）装进虚拟环境。

> ⚠️ **可能踩的坑**：如果卡在 "Building wheel for pydantic-core" 很久不动，是因为 Python 版本太新没有预编译包。解决：
> ```bash
> pip install --only-binary=:all: -e ".[dev]"
> ```

### 第 4 步：验证环境 OK

```bash
pytest
```
看到 `21 passed` 就说明环境完全正常。

### 第 5 步：启动 mock server

```bash
uvicorn abs_core.server.app:app --reload
```
然后浏览器打开 http://127.0.0.1:8000/docs

你会看到一个**交互式 API 文档页面**（Swagger UI）。这是你最重要的工具——它列出了所有接口，你可以直接点 "Try it out" 测试，不用写代码。**桌面 App 要对接的所有接口，都在这里能看到真实响应长什么样。**

按 `Ctrl+C` 停止 server。

---

## 3. 核心概念：ContextItem（你必须吃透）

你的 adapter 的唯一产出就是 ContextItem。先看一条真实例子（git commit 转成的）：

```json
{
  "modality": "text",
  "source": {
    "type": "git",
    "name": "ai-background-secretary",
    "uri": "file:///C:/projects/ai-background-secretary"
  },
  "timestamp": "2026-06-01T09:30:00Z",
  "content": "Commit abc123: 修复登录模块的 bug",
  "structured_fields": {
    "commit_hash": "abc123",
    "author": "fhy",
    "branch": "main"
  },
  "source_ref": { "type": "git_commit", "value": "abc123" },
  "tags": ["git", "dev"],
  "confidence": 1.0
}
```

**逐字段解释**（哪些你必须填，哪些可以不管）：

| 字段 | 必填？ | 你要做什么 |
|------|--------|-----------|
| `modality` | 必填 | git/日历都填 `"text"` |
| `source.type` | 必填 | git 填 `"git"`，日历填 `"calendar"` |
| `source.name` | 建议 | 仓库名 / 日历名 |
| `timestamp` | 必填 | 事情发生的时间，**UTC 格式带 Z**，如 `2026-06-01T09:30:00Z` |
| `content` | 必填 | 一句人能读懂的话，描述发生了什么 |
| `structured_fields` | 建议 | 把 commit hash、作者等塞这里 |
| `source_ref` | 强烈建议 | 指向原始对象，用于追溯。git 填 commit hash |
| `tags` | 可选 | 至少填来源标签如 `["git"]` |
| `confidence` | 可选 | 你的数据都是真实的，填 `1.0` |
| `id` / `created_at` | **不要填** | Core 会自动生成，你别管 |

> 关键点：你不用手写这个 JSON。代码里用 Python 类：
> ```python
> from abs_core.schema import ContextItem, Source, SourceRef
> item = ContextItem(
>     modality="text",
>     source=Source(type="git", name="my-repo"),
>     timestamp="2026-06-01T09:30:00Z",
>     content="Commit abc123: 修复登录 bug",
>     source_ref=SourceRef(type="git_commit", value="abc123"),
>     tags=["git"],
> )
> ```
> 如果你字段填错了（比如漏了 content），Pydantic 会立刻报错告诉你。这就是契约的好处——错误当场暴露。

---

## 4. 你的任务清单（按周）

| 任务 | 截止 | 完成标志 |
|------|------|---------|
| 环境 + 仓库跑通（练手） | 第 1 周末 | 你能 clone、装依赖、跑 pytest、起 server |
| M3：git 提交捕获 | 第 3 周末 | `git log` → 一批合法 ContextItem |
| M3：日历捕获 | 第 4 周末 | 日历事件 → 合法 ContextItem |
| M6：桌面 App 骨架 | 第 6 周末 | 能连 Core API，显示简报、发 Pull 问题收答案 |

---

## 5. 任务一：git adapter（最容易上手，先做这个）

### 5.1 目标

读取一个 git 仓库的提交历史，每条 commit 转成一个 ContextItem。

### 5.2 怎么拿 git 数据

Python 有现成库，或者直接调用 git 命令。推荐用 `subprocess` 调 git（简单直接）：

```python
import subprocess

def get_commits(repo_path: str):
    # 用特殊分隔符拿到结构化的 commit 信息
    fmt = "%H|%an|%aI|%s"  # hash|作者|ISO时间|标题
    out = subprocess.run(
        ["git", "-C", repo_path, "log", f"--pretty=format:{fmt}", "-n", "50"],
        capture_output=True, text=True, encoding="utf-8",
    ).stdout
    commits = []
    for line in out.splitlines():
        h, author, date, subject = line.split("|", 3)
        commits.append({"hash": h, "author": author, "date": date, "subject": subject})
    return commits
```

### 5.3 转成 ContextItem

```python
from abs_core.schema import ContextItem, Source, SourceRef

def commit_to_context_item(commit, repo_name):
    return ContextItem(
        modality="text",
        source=Source(type="git", name=repo_name),
        timestamp=commit["date"],     # git 的 %aI 已经是 ISO 格式
        content=f"Commit {commit['hash'][:7]} by {commit['author']}: {commit['subject']}",
        structured_fields={
            "commit_hash": commit["hash"],
            "author": commit["author"],
        },
        source_ref=SourceRef(type="git_commit", value=commit["hash"]),
        tags=["git", "dev"],
        confidence=1.0,
    )
```

### 5.4 上报给 Core

```python
import httpx  # 已经装好的 HTTP 库

def report(items):
    payload = {"items": [item.model_dump(mode="json") for item in items]}
    resp = httpx.post("http://127.0.0.1:8000/api/v1/capture", json=payload)
    print(resp.json())   # 看 Core 返回的 accepted 数量
```

### 5.5 建议放哪

```
src/abs_core/
├── adapters/
│   ├── __init__.py
│   └── git_adapter.py    ← 你的代码放这
```

### 5.6 怎么算做完

- 跑你的 adapter，能打印出一批合法的 ContextItem（不报 Pydantic 错误）。
- 调 `/capture` 接口，返回 `accepted` 数量等于你的 commit 数。
- 给 fhy review 一下字段对不对。

---

## 6. 任务二：日历 adapter

和 git 类似，只是数据源换成日历。Windows 日历数据获取较麻烦，**建议先支持 `.ics` 文件**（标准日历格式，Outlook/Google 都能导出）。

Python 库：`pip install ics`（用之前先和 fhy 说一声，加依赖要登记）。

转换逻辑和 git 一样：每个日历事件 → 一个 ContextItem，`source.type="calendar"`，`source_ref.type="calendar_event"`。

---

## 7. 任务三：桌面 App 骨架（Tauri）

### 7.1 Tauri 是什么

**它是什么**：用网页技术（HTML/CSS/JS）写桌面应用的框架，比 Electron 更轻。界面用前端写，后端是 Rust（但你 v0.1 几乎不用碰 Rust）。

### 7.2 你需要的工具

- **Node.js**：https://nodejs.org （装 LTS 版本）。前端开发的运行环境。
- **Rust**：https://rustup.rs （Tauri 后端需要，装一次即可）。
- 装完验证：`node --version` 和 `cargo --version` 都有输出。

### 7.3 v0.1 只做三件事

1. 一个**简报页面**：调 `GET /api/v1/brief`，把返回的 title/summary/sections 显示出来。
2. 一个**Pull 输入框**：用户输入问题，调 `POST /api/v1/query`，显示 answer 和 sources。
3. **显示来源**：每个答案下面列出 sources（这是项目的核心卖点——可追溯）。

### 7.4 怎么对接 API

你不用懂后端，只要会发 HTTP 请求。先在 http://127.0.0.1:8000/docs 看清楚每个接口返回什么，然后前端用 `fetch` 调用：

```javascript
// 获取简报
const res = await fetch("http://127.0.0.1:8000/api/v1/brief?date=2026-06-01");
const data = await res.json();
console.log(data.data.title);    // "今日简报"
console.log(data.data.sections); // 分区列表

// 发 Pull 查询
const res2 = await fetch("http://127.0.0.1:8000/api/v1/query", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ question: "M0 为什么要先做？", top_k: 5 }),
});
const ans = await res2.json();
console.log(ans.data.answer);   // 答案
console.log(ans.data.sources);  // 来源列表
```

**重点**：mock server 已经会返回这些数据了。所以你**现在就能开始做界面**，不用等 fhy/lcr 完成真实功能。

---

## 8. 你需要自己想办法解决的部分

这些是留给你思考和成长的，遇到先自己查、自己试，再问：

1. **git adapter 增量捕获**：每次都读全部 commit 会重复。怎么只读上次之后的新 commit？（提示：记录上次读到的 commit hash）
2. **时间格式转换**：不同数据源的时间格式不一样，怎么统一成 UTC 的 ISO 8601？（提示：Python 的 `datetime` 和 `dateutil` 库）
3. **日历数据源选择**：`.ics` 文件、Outlook API、还是 Google Calendar API？各有什么难度？先调研再定。
4. **桌面 App 的 UI 设计**：简报怎么排版好看？来源怎么展示才清楚？可以参考你喜欢的笔记软件。
5. **错误处理**：Core 没启动时，App 怎么提示用户而不是白屏崩溃？

**遇到问题的正确姿势**：
1. 先看报错信息（很多时候它直接告诉你哪错了）。
2. 复制报错去搜索引擎 / 问 AI。
3. 看 http://127.0.0.1:8000/docs 确认接口长什么样。
4. **卡超过半天，截图 + 描述发给 fhy。** 这不丢人，这是团队约定。

---

## 9. 日常工作流程（养成习惯）

```bash
# 每天开始工作
cd C:\Users\你的用户名\projects\ai-background-secretary
git pull                      # 先拉队友最新代码
.venv\Scripts\activate        # 激活虚拟环境

# 写代码...写代码...

# 提交前
pytest                        # 确认没搞坏现有测试
git add -A
git commit -m "M3: 完成 git adapter 基础捕获"   # 说明写清楚做了啥
git push                      # 上传
```

> **commit 说明怎么写**：用一句话说清"做了什么"。好例子："M3: git adapter 支持增量捕获"。坏例子："update"、"修改"、"123"。

---

## 10. 求助清单（贴在显示器上）

| 卡在哪 | 找谁 / 怎么办 |
|--------|--------------|
| 环境装不上、命令找不到 | 先搜报错，再问 fhy |
| 不知道 ContextItem 字段填啥 | 看本指南第 3 节 + 契约文档 01 |
| 不知道接口返回啥 | 开 http://127.0.0.1:8000/docs |
| adapter 字段对不对 | 让 fhy review |
| git 冲突了不会解 | **立刻停手问 fhy，别乱操作** |
| 任何卡超过半天 | 截图 + 描述发 fhy |

---

created: 2026-06-02
