"""v0.2 Web 接口：搜索、人物、修改、两步清空、静态文件白名单、后台线程的提醒推送。"""
import time

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from abs_lab.api import create_app  # noqa: E402

H = {"X-ABS-Client": "test"}


@pytest.fixture
def client(core):
    return TestClient(create_app(core, background=False))


def say(client, text):
    return client.post("/api/v1/message", json={"text": text}, headers=H).json()["data"]


def test_search_people_patch(client):
    mid = say(client, "我答应小王周五前把报告发给他")["proposed"][0]["id"]
    client.post(f"/api/v1/memories/{mid}/confirm", headers=H)
    found = client.get("/api/v1/memories", params={"q": "报告"}).json()["data"]["items"]
    assert [m["id"] for m in found] == [mid]
    assert client.get("/api/v1/people").json()["data"]["items"][0]["name"] == "小王"
    res = client.patch(f"/api/v1/memories/{mid}", json={"due": "周六下午3点", "sensitivity": "sensitive"}, headers=H)
    mem = res.json()["data"]["memory"]
    assert mem["due_at"] == "2026-10-10T07:00:00Z" and mem["sensitivity"] == "sensitive"


def test_clear_needs_second_step(client, core):
    say(client, "记住我的工位在3楼")
    req = client.post("/api/v1/data/clear", headers=H).json()["data"]
    assert req["status"] == "requires_confirmation" and core.memory.list() != []
    assert client.post(f"/api/v1/action/{req['action_id']}/confirm", headers=H).json()["data"]["status"] == "completed"
    assert core.memory.list() == []


def test_export_is_a_write_operation(client):
    assert client.post("/api/v1/data/export").status_code == 403  # 没有 X-ABS-Client
    assert client.post("/api/v1/data/export", headers=H).json()["data"]["status"] == "completed"


def test_static_whitelist(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/core.py").status_code == 404
    assert client.get("/static/..%2Fcore.py").status_code == 404


def test_background_thread_pushes_reminders(core, clock, monkeypatch):
    core.settings.tick_seconds = 0.05
    core.handle_message("半小时后提醒我关火")
    clock.advance(minutes=31)
    with TestClient(create_app(core)) as c:  # 进入 with 才会启动后台线程
        time.sleep(0.4)
        items = c.get("/api/v1/surface").json()["data"]["items"]
    assert len(items) == 1 and "关火" in items[0]["text"]
