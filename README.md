# AI 后台秘书 — M0 契约层

> 本仓库是 AI 后台秘书项目的 M0（Schema & 契约）代码实现。

## 它是什么

- **Pydantic schema 包**：`ContextItem`、Core API 请求/响应模型、`ActionRequest` / `ActionResult` 的 Python 类型定义。所有模块 import 同一份，保证数据结构一致。
- **FastAPI mock server**：实现 `/api/v1/...` 全部端点，返回 mock 数据。前端和 adapter 不用等真实 Core 即可联调。
- **Mock fixtures**：git commit / 日历事件 / Obsidian 笔记三类样例数据。

## 快速开始

```bash
# 1. 创建虚拟环境
python -m venv .venv
.venv\Scripts\activate    # Windows
# source .venv/bin/activate  # Linux/macOS

# 2. 安装依赖（含开发依赖）
pip install -e ".[dev]"

# 3. 运行测试
pytest

# 4. 启动 mock server
uvicorn abs_core.server.app:app --reload

# 5. 查看 API 文档
# 浏览器访问 http://127.0.0.1:8000/docs
```

## 目录结构

```
src/abs_core/
├── schema/          # Pydantic 数据模型（契约的代码表达）
│   ├── context_item.py
│   ├── api.py       # Core API 请求/响应模型
│   └── action.py    # ActionRequest / ActionResult
├── mock/            # Mock 数据 fixtures
│   └── fixtures.py
└── server/          # FastAPI mock server
    └── app.py
tests/
└── test_schema.py   # Schema 校验 + 端点冒烟测试
```

## 配套文档

契约规范文档（人类可读版）位于 Obsidian vault：

```
03-Projects/AI-后台秘书/M0-契约-v0.1/
```

本代码是文档的机器可读实现，两者保持同步。

## 版本

- v0.1.0 — 对应 M0 契约 v0.1 冻结版
