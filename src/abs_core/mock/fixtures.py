"""Mock 数据 fixtures — M0 联调用。

对应文档：04-Mock 数据与联调样例.md

提供 git / 日历 / Obsidian 三类样例 ContextItem，以及 /query、/brief、/surface
的 mock 响应数据。三个模块不用等真实实现即可联调。
"""

from __future__ import annotations

from typing import Any


# ─── Mock ContextItem ──────────────────────────────────────────

MOCK_GIT_ITEM: dict[str, Any] = {
    "id": "ctx_mock_git_001",
    "modality": "text",
    "source": {
        "type": "git",
        "name": "ai-background-secretary",
        "uri": "file:///C:/projects/ai-background-secretary",
    },
    "timestamp": "2026-06-01T09:30:00Z",
    "content": (
        "Commit abc123 in ai-background-secretary: create initial FastAPI "
        "project skeleton and health check endpoint."
    ),
    "structured_fields": {
        "commit_hash": "abc123",
        "author": "fhy",
        "branch": "main",
        "files_changed": ["src/main.py", "tests/test_health.py"],
    },
    "source_ref": {"type": "git_commit", "value": "abc123"},
    "embedding_ref": None,
    "tags": ["git", "dev", "core"],
    "confidence": 1.0,
    "created_at": "2026-06-01T09:30:10Z",
}

MOCK_CALENDAR_ITEM: dict[str, Any] = {
    "id": "ctx_mock_calendar_001",
    "modality": "text",
    "source": {
        "type": "calendar",
        "name": "personal_calendar",
        "uri": None,
    },
    "timestamp": "2026-06-01T14:00:00Z",
    "content": (
        "Calendar event: M0 contract review with fhy, lcr, and cxy. "
        "Topic: ContextItem schema and Core API boundaries."
    ),
    "structured_fields": {
        "title": "M0 contract review",
        "participants": ["fhy", "lcr", "cxy"],
        "end_time": "2026-06-01T15:00:00Z",
        "location": "online",
    },
    "source_ref": {"type": "calendar_event", "value": "event_m0_review_001"},
    "embedding_ref": None,
    "tags": ["calendar", "meeting", "m0"],
    "confidence": 1.0,
    "created_at": "2026-06-01T13:50:00Z",
}

MOCK_OBSIDIAN_ITEM: dict[str, Any] = {
    "id": "ctx_mock_obsidian_001",
    "modality": "text",
    "source": {
        "type": "obsidian",
        "name": "AI 后台秘书 project notes",
        "uri": (
            "obsidian://open?vault=Obsidian%20Vault&file="
            "03-Projects/AI-%E5%90%8E%E5%8F%B0%E7%A7%98%E4%B9%A6/"
            "%E5%9B%A2%E9%98%9F%E5%BC%80%E5%8F%91%E4%B8%8E%E5%88%86%E5%B7%A5v1"
        ),
    },
    "timestamp": "2026-05-31T20:00:00Z",
    "content": (
        "Project rule: schema and Core API must be defined before parallel "
        "development. All modules should communicate through contracts."
    ),
    "structured_fields": {
        "note_path": "03-Projects/AI-后台秘书/团队开发与分工v1.md",
        "section": "5.2 模块间通信规则",
    },
    "source_ref": {
        "type": "obsidian_note",
        "value": "03-Projects/AI-后台秘书/团队开发与分工v1.md#5.2",
    },
    "embedding_ref": None,
    "tags": ["obsidian", "architecture", "m0"],
    "confidence": 1.0,
    "created_at": "2026-06-01T10:05:00Z",
}

MOCK_CONTEXT_ITEMS: list[dict[str, Any]] = [
    MOCK_GIT_ITEM,
    MOCK_CALENDAR_ITEM,
    MOCK_OBSIDIAN_ITEM,
]


# ─── Mock /query 响应 ──────────────────────────────────────────

MOCK_QUERY_RESPONSE: dict[str, Any] = {
    "answer": (
        "M0 要先做，是因为 schema 和 Core API 是团队并行开发的共同契约。"
        "如果不先定义，adapter、记忆层、引擎和前端会各自假设数据格式，"
        "后期集成风险很高。"
    ),
    "confidence": 0.88,
    "sources": [
        {
            "context_id": "ctx_mock_obsidian_001",
            "source_ref": {
                "type": "obsidian_note",
                "value": "03-Projects/AI-后台秘书/团队开发与分工v1.md#5.2",
            },
            "snippet": "schema and Core API must be defined before parallel development",
            "score": 0.94,
        },
        {
            "context_id": "ctx_mock_calendar_001",
            "source_ref": {
                "type": "calendar_event",
                "value": "event_m0_review_001",
            },
            "snippet": "Topic: ContextItem schema and Core API boundaries.",
            "score": 0.81,
        },
    ],
}


# ─── Mock /brief 响应 ──────────────────────────────────────────

MOCK_BRIEF_RESPONSE: dict[str, Any] = {
    "date": "2026-06-01",
    "title": "今日简报",
    "summary": "今天主要围绕 M0 契约和登录模块修复展开。",
    "sections": [
        {
            "title": "项目进展",
            "items": [
                {
                    "text": "AI 后台秘书项目开始 M0 契约设计。",
                    "sources": ["ctx_mock_git_001"],
                },
                {
                    "text": "下午有一场 M0 契约评审会，三人对齐 schema 与 API 边界。",
                    "sources": ["ctx_mock_calendar_001"],
                },
            ],
        },
    ],
}


# ─── Mock /surface 响应 ────────────────────────────────────────

MOCK_SURFACE_RESPONSE: dict[str, Any] = {
    "items": [
        {
            "surface_id": "surf_20260601_000001",
            "title": "你可能需要回看 M0 契约草稿",
            "reason": "当前上下文与昨天的 schema 讨论高度相关。",
            "context_ids": ["ctx_mock_obsidian_001"],
            "priority": "medium",
        },
    ],
}
