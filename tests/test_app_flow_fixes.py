"""Regressions for bugs that broke the app experience (audit 2026-10-11).

Each test names the user-visible failure it guards against.
"""
import json

from fastapi.testclient import TestClient

from abs_lab.api import create_app
from abs_lab.config import Settings
from abs_lab.core import Core
from abs_lab.datatools import delete_all

H = {"X-ABS-Client": "test"}


def _stream(client, text):
    response = client.post("/api/v1/message/stream", json={"text": text}, headers=H)
    assert response.status_code == 200
    line = next(x for x in response.text.splitlines() if x.startswith("data: ") and x != "data: {}")
    return json.loads(line[6:])["data"]


def test_commitment_with_task_word_is_saved_not_sent_to_task_engine(core):
    # 「发给」 and 「提醒我」 are router task words; the app used to answer
    # 「任务已接收。」 and save nothing.
    with TestClient(create_app(core, background=False)) as client:
        data = _stream(client, "我答应小王周五前把报告发给他")
        assert "task" not in data
        assert len(data["proposed"]) == 1 and data["proposed"][0]["counterpart"] == "小王"
        assert data["reply_plain"] and "回复「好」" not in data["reply_plain"]
        data = _stream(client, "提醒我明天交作业")
        assert "task" not in data and data["saved"]


def test_real_task_requests_still_reach_the_task_engine(core):
    with TestClient(create_app(core, background=False)) as client:
        data = _stream(client, "帮我订个餐厅")
        assert data["task"]["complexity"] == "clarify"


def test_approving_a_save_card_schedules_the_reminder(core):
    with TestClient(create_app(core, background=False)) as client:
        mem = _stream(client, "我答应小王周五前把报告发给他")["proposed"][0]
        body = client.post(f"/api/v1/approvals/{mem['approval_id']}", json={"decision": "approve"}, headers=H).json()
        assert body["data"]["approval"]["status"] == "approved"
        assert "提醒你" in body["data"]["message"]
        upcoming = client.get("/api/v1/reminders").json()["data"]["upcoming"]
        assert [r for r in upcoming if r["memory_id"] == mem["id"]]


def test_confirming_elsewhere_closes_the_card_and_cards_do_not_time_out(core, clock):
    with TestClient(create_app(core, background=False)) as client:
        first = _stream(client, "我答应小王周五前把报告发给他")["proposed"][0]
        second = _stream(client, "每周三下午3点组会")["proposed"][0]
        clock.advance(minutes=30)  # the old 10-minute TTL silently expired cards
        pending = {a["payload_ref"] for a in client.get("/api/v1/inbox").json()["data"]["items"]}
        assert {first["id"], second["id"]} <= pending
        client.post(f"/api/v1/memories/{first['id']}/confirm", headers=H)
        client.post(f"/api/v1/memories/{second['id']}/reject", headers=H)
        assert client.get("/api/v1/inbox").json()["data"]["items"] == []
        cards = {a["payload_ref"]: a["status"] for a in client.get("/api/v1/approvals?status=").json()["data"]["items"]}
        assert cards[first["id"]] == "approved" and cards[second["id"]] == "rejected"


def test_profile_suggestion_is_one_card_however_many_messages(core, clock):
    for _ in range(6):  # each message records one active_time signal
        core.handle_message("今天天气不错")
        core.tick()
        clock.advance(minutes=1)
    cards = [a for a in core.approvals.list("") if a["kind"] == "profile"]
    details = [a["detail"] for a in cards]
    assert cards and len(details) == len(set(details))


def test_clear_keeps_config_and_later_writes_survive_restart(tmp_path, clock, monkeypatch):
    cfg = tmp_path / "config.env"
    cfg.write_text("ABS_TZ=Asia/Shanghai\n", encoding="utf-8")
    monkeypatch.setenv("ABS_CONFIG_FILE", str(cfg))
    core = Core(Settings(data_dir=tmp_path, offline=True), clock)
    core.handle_message("记住：我喜欢喝美式")
    delete_all(core)
    assert cfg.exists()
    core.handle_message("记住：我对芒果过敏")
    # Simulate the app being reopened without a clean shutdown.
    reopened = Core(Settings(data_dir=tmp_path, offline=True), clock)
    assert [m["title"] for m in reopened.memory.list()] == [m["title"] for m in core.memory.list()]
    assert reopened.memory.list()


def test_retry_gets_a_plan_card_and_cancel_closes_it(core):
    with TestClient(create_app(core, background=False)) as client:
        task = client.post("/api/v1/tasks", json={"request": "创建日历"}, headers=H).json()["data"]
        assert task["approval"] is not None
        client.post(f"/api/v1/tasks/{task['task']['id']}/cancel", headers=H)
        cards = client.get("/api/v1/approvals?status=").json()["data"]["items"]
        assert next(c for c in cards if c["payload_ref"] == task["task"]["id"])["status"] == "rejected"

        failed = client.post("/api/v1/tasks", json={"request": "创建日历"}, headers=H).json()["data"]["task"]
        core.task_store.transition(failed["id"], "running")
        core.task_store.recover_interrupted()
        retry = client.post(f"/api/v1/tasks/{failed['id']}/retry", headers=H).json()["data"]
        assert retry["task"]["id"] != failed["id"]
        assert retry["task"]["status"] == "awaiting_approval" and retry["approval"] is not None


def test_bad_inbox_status_is_a_clean_400(core):
    with TestClient(create_app(core, background=False)) as client:
        response = client.get("/api/v1/inbox?status=bogus")
        assert response.status_code == 400 and response.json()["error"]["code"] == "INVALID_STATUS"


def test_model_roles_patch_is_typed_and_cannot_borrow_plugin_secrets(core):
    with TestClient(create_app(core, background=False)) as client:
        url = "/api/v1/models/roles"
        assert client.patch(url, json={"roles": {"fast": {"allow_sensitive": "false"}}}, headers=H).status_code == 422
        assert client.patch(url, json={"roles": {"fast": {"api_key_ref": "tulpa.token"}}}, headers=H).status_code == 422
        assert client.patch(url, json={"roles": {"fast": {"api_key_ref": "planner.api_key"}}}, headers=H).status_code == 422
        assert client.patch(url, json={"roles": {"fast": {"base_url": "file:///etc/passwd"}}}, headers=H).status_code == 422
        good = client.patch(url, json={"roles": {"fast": {"model": "m", "allow_sensitive": False}}}, headers=H)
        assert good.status_code == 200 and good.json()["data"]["roles"]["fast"]["allow_sensitive"] is False


def test_static_serves_app_files_only(core):
    with TestClient(create_app(core, background=False)) as client:
        ok = client.get("/static/app.js")
        assert ok.status_code == 200 and ok.headers["cache-control"] == "no-cache"
        assert client.get("/static/tokens.css").status_code == 200
        for bad in ("index.html", "core.py", "..%2Fapi.py", "nope.js", ".hidden.js", "App.js"):
            assert client.get(f"/static/{bad}").status_code == 404, bad
