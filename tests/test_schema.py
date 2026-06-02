"""M0 契约层测试。

覆盖：
1. mock 数据能通过 Pydantic schema 校验（契约一致性）。
2. 所有 REST 端点冒烟测试（返回符合契约的响应）。
3. Action 安全裁定逻辑（白名单、确认流程、critical 禁用）。
4. WebSocket 事件推送。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from abs_core.mock import (
    MOCK_BRIEF_RESPONSE,
    MOCK_CONTEXT_ITEMS,
    MOCK_QUERY_RESPONSE,
    MOCK_SURFACE_RESPONSE,
)
from abs_core.schema import (
    BriefResponseData,
    ContextItem,
    QueryResponseData,
    SurfaceResponseData,
)
from abs_core.server.app import API_PREFIX, app

client = TestClient(app)


# ─── Schema 校验：mock 数据必须符合契约 ───────────────────────

@pytest.mark.parametrize("item", MOCK_CONTEXT_ITEMS, ids=lambda i: i["id"])
def test_mock_context_items_valid(item):
    """每条 mock ContextItem 都能通过 schema 校验。"""
    parsed = ContextItem.model_validate(item)
    assert parsed.id == item["id"]
    assert parsed.source.type == item["source"]["type"]
    assert parsed.content


def test_mock_context_items_have_source_ref():
    """每条 mock 都有 source_ref（来源可追溯要求）。"""
    for item in MOCK_CONTEXT_ITEMS:
        assert item["source_ref"] is not None
        assert item["source_ref"]["value"]


def test_mock_context_items_cover_three_sources():
    """mock 覆盖 git / 日历 / obsidian 三类来源。"""
    types = {item["source"]["type"] for item in MOCK_CONTEXT_ITEMS}
    assert {"git", "calendar", "obsidian"}.issubset(types)


def test_mock_query_response_valid():
    """mock /query 响应符合契约，且带来源。"""
    parsed = QueryResponseData.model_validate(MOCK_QUERY_RESPONSE)
    assert parsed.answer
    assert len(parsed.sources) > 0
    for src in parsed.sources:
        assert src.context_id


def test_mock_brief_response_valid():
    """mock /brief 响应符合契约。"""
    parsed = BriefResponseData.model_validate(MOCK_BRIEF_RESPONSE)
    assert parsed.title
    assert len(parsed.sections) > 0


def test_mock_surface_response_valid():
    """mock /surface 响应符合契约，每项有 reason 和 context_ids。"""
    parsed = SurfaceResponseData.model_validate(MOCK_SURFACE_RESPONSE)
    assert len(parsed.items) > 0
    for item in parsed.items:
        assert item.reason
        assert item.context_ids


# ─── 端点冒烟测试 ──────────────────────────────────────────────

def test_health():
    resp = client.get(f"{API_PREFIX}/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["data"]["status"] == "ok"
    assert body["request_id"].startswith("req_")


def test_capture_generates_ids():
    """capture 为每条 item 生成 id 并标记 accepted。"""
    payload = {
        "items": [
            {
                "modality": "text",
                "source": {"type": "git", "name": "demo"},
                "timestamp": "2026-06-01T10:00:00Z",
                "content": "test commit",
            }
        ]
    }
    resp = client.post(f"{API_PREFIX}/capture", json=payload)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["accepted"] == 1
    assert data["rejected"] == 0
    assert data["items"][0]["status"] == "accepted"
    assert data["items"][0]["id"].startswith("ctx_")


def test_capture_rejects_empty_items():
    """capture 空 items 列表应被 schema 拒绝（422）。"""
    resp = client.post(f"{API_PREFIX}/capture", json={"items": []})
    assert resp.status_code == 422


def test_query_returns_sources():
    """query 回答必须带来源。"""
    resp = client.post(
        f"{API_PREFIX}/query",
        json={"question": "M0 为什么要先做？", "top_k": 5},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["answer"]
    assert len(data["sources"]) > 0


def test_brief_with_date():
    resp = client.get(f"{API_PREFIX}/brief", params={"date": "2026-06-02"})
    assert resp.status_code == 200
    assert resp.json()["data"]["date"] == "2026-06-02"


def test_surface_respects_limit():
    resp = client.get(f"{API_PREFIX}/surface", params={"limit": 1})
    assert resp.status_code == 200
    assert len(resp.json()["data"]["items"]) <= 1


def test_context_items_endpoint():
    resp = client.get(f"{API_PREFIX}/context-items")
    assert resp.status_code == 200
    assert len(resp.json()["data"]["items"]) == 3


# ─── Action 安全裁定测试（M0 核心）───────────────────────────

def test_action_file_read_is_low_risk():
    """file.read 低风险，直接完成，无需确认。"""
    resp = client.post(
        f"{API_PREFIX}/action",
        json={
            "action_type": "file.read",
            "task_desc": "Read a file",
            "params": {"path": "README.md"},
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "completed"
    assert data["log_ref"]


def test_action_file_write_requires_confirmation():
    """file.write 需要确认。"""
    resp = client.post(
        f"{API_PREFIX}/action",
        json={
            "action_type": "file.write",
            "task_desc": "Write a draft file",
            "params": {"path": "draft.md", "content": "..."},
        },
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "requires_confirmation"
    assert data["confirmation"]["risk_level"] == "medium"


def test_action_file_overwrite_is_high_risk():
    """file.write 覆盖已有文件升为 high。"""
    resp = client.post(
        f"{API_PREFIX}/action",
        json={
            "action_type": "file.write",
            "task_desc": "Overwrite a file",
            "params": {"path": "existing.md", "content": "...", "overwrite": True},
        },
    )
    data = resp.json()["data"]
    assert data["status"] == "requires_confirmation"
    assert data["confirmation"]["risk_level"] == "high"


def test_action_shell_whitelisted_requires_confirmation():
    """白名单内的 shell 命令需要确认（high 风险）。"""
    resp = client.post(
        f"{API_PREFIX}/action",
        json={
            "action_type": "shell.run",
            "task_desc": "List files",
            "params": {"command": "ls"},
        },
    )
    data = resp.json()["data"]
    assert data["status"] == "requires_confirmation"
    assert data["confirmation"]["risk_level"] == "high"


def test_action_shell_non_whitelisted_rejected():
    """非白名单 shell 命令被拒绝。"""
    resp = client.post(
        f"{API_PREFIX}/action",
        json={
            "action_type": "shell.run",
            "task_desc": "Remove a file",
            "params": {"command": "rm temp.txt"},
        },
    )
    data = resp.json()["data"]
    assert data["status"] == "failed"
    assert data["error"]["code"] == "COMMAND_NOT_ALLOWED"


# ─── WebSocket 测试 ────────────────────────────────────────────

def test_websocket_pushes_surface_event():
    """连接后立即收到一条 surface_created 事件。"""
    with client.websocket_connect(f"{API_PREFIX}/events") as ws:
        event = ws.receive_json()
        assert event["type"] == "surface_created"
        assert event["event_id"].startswith("evt_")
        assert "payload" in event
