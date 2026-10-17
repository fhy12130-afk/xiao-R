"""Web 接口：外壳格式、写操作必须带 X-ABS-Client、删除要确认。"""
import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from abs_lab.api import create_app  # noqa: E402

H = {"X-ABS-Client": "test"}


@pytest.fixture
def client(core):
    return TestClient(create_app(core))


def test_health_envelope(client):
    body = client.get("/api/v1/health").json()
    assert body["ok"] and body["error"] is None and body["request_id"].startswith("req_")


def test_tauri_origin_is_allowlisted_without_wildcard(client):
    preflight = client.options(
        "/api/v1/message",
        headers={
            "Origin": "http://tauri.localhost",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-abs-client",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://tauri.localhost"
    foreign = client.get("/api/v1/health", headers={"Origin": "https://example.invalid"})
    assert "access-control-allow-origin" not in foreign.headers


def test_write_requires_client_header(client):
    assert client.post("/api/v1/message", json={"text": "我对芝麻过敏"}).status_code == 403


def test_message_confirm_and_delete_flow(client):
    data = client.post("/api/v1/message", json={"text": "我答应小王周五前把报告发给他"}, headers=H).json()["data"]
    mid = data["proposed"][0]["id"]
    client.post(f"/api/v1/memories/{mid}/confirm", headers=H)
    items = client.get("/api/v1/memories?status=active").json()["data"]["items"]
    assert items[0]["source_text"] == "我答应小王周五前把报告发给他"
    pending = client.delete(f"/api/v1/memories/{mid}", headers=H).json()["data"]
    assert pending["status"] == "requires_confirmation"
    done = client.delete(f"/api/v1/memories/{mid}?confirm=true", headers=H).json()["data"]
    assert done["status"] == "completed"
    assert client.get("/api/v1/memories?status=active").json()["data"]["items"] == []


def test_critical_action_via_api(client):
    res = client.post("/api/v1/action", json={"action_type": "payment.pay", "task_desc": "付款"}, headers=H).json()
    assert res["data"]["error"]["code"] == "CRITICAL_ACTION_DISABLED"


def test_token_required_when_set(core, monkeypatch):
    monkeypatch.setenv("ABS_API_TOKEN", "secret")
    c = TestClient(create_app(core))
    assert c.get("/api/v1/health").status_code == 401
    assert c.get("/api/v1/health", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_capture_m0_shape(client):
    item = {"source": {"type": "calendar"}, "timestamp": "2026-10-08T01:00:00Z", "content": "组会"}
    data = client.post("/api/v1/capture", json=[item], headers=H).json()["data"]
    assert data["accepted"] == 1 and data["items"][0]["id"].startswith("ctx_")


def test_non_private_api_redacts_sensitive_memory(core):
    core.store.set_setting("channel_private", "false")
    with TestClient(create_app(core, background=False)) as c:
        data = c.post("/api/v1/message", json={"text": "我对芝麻过敏"}, headers=H).json()["data"]
        encoded = str(data)
        assert "芝麻" not in encoded and "我对芝麻过敏" not in encoded
        assert "原话" not in data["reply"]
        mem = data["proposed"][0]
        assert mem["title"] == "敏感内容，已隐藏" and mem["content"] is None and mem["redacted"] is True

        inbox = c.get("/api/v1/inbox").json()["data"]["items"]
        assert inbox and "芝麻" not in str(inbox[0])
        listed = c.get("/api/v1/memories").json()["data"]["items"]
        assert listed[0]["content"] is None and listed[0]["source_text"] is None
