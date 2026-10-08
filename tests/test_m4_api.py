"""M4 task HTTP surface stays available while the engine remains injectable."""

from fastapi.testclient import TestClient
import json

from abs_lab.api import create_app

H = {"X-ABS-Client": "m4-test"}


def _event_payload(body: str):
    line = next(line for line in body.splitlines() if line.startswith("data: ") and line != "data: {}")
    return json.loads(line[6:])


class FakeTasks:
    def __init__(self):
        self.rows = {"task_1": {"id": "task_1", "status": "awaiting_approval", "request": "整理承诺"}}

    def list(self, status=None):
        values = list(self.rows.values())
        return [row for row in values if not status or row["status"] == status]

    def create(self, request, context_id=None, require_approval=True):
        row = {"id": "task_2", "request": request, "context_id": context_id or "ctx_unknown",
               "status": "awaiting_approval"}
        self.rows[row["id"]] = row
        return row

    def get(self, task_id):
        return self.rows.get(task_id)

    def cancel(self, task_id):
        row = self.rows[task_id]
        row["status"] = "cancelled"
        return row


def test_task_endpoints_are_injected_without_changing_m2(core):
    core.tasks = FakeTasks()
    core.create_task = None
    with TestClient(create_app(core, background=False)) as client:
        listed = client.get("/api/v1/tasks").json()
        assert listed["ok"] and listed["data"]["items"][0]["id"] == "task_1"

        created = client.post("/api/v1/tasks", json={"request": "整理承诺"}, headers=H).json()
        assert created["ok"] and created["data"]["task"]["status"] == "awaiting_approval"
        task_id = created["data"]["task"]["id"]
        assert client.get(f"/api/v1/tasks/{task_id}").json()["data"]["task"]["id"] == task_id
        cancelled = client.post(f"/api/v1/tasks/{task_id}/cancel", headers=H).json()
        assert cancelled["data"]["task"]["status"] == "cancelled"


def test_task_endpoints_are_graceful_before_m4_engine(core):
    core.tasks = None
    with TestClient(create_app(core, background=False)) as client:
        assert client.get("/api/v1/tasks").status_code == 503


def test_clarify_task_returns_questions_without_plan_approval(core):
    with TestClient(create_app(core, background=False)) as client:
        response = client.post("/api/v1/message/stream", json={"text": "帮我订个餐厅"}, headers=H)
        assert response.status_code == 200
        payload = _event_payload(response.text)
        task = payload["data"]["task"]
        assert task["complexity"] == "clarify" and task["status"] == "planning"
        assert "补充" in payload["data"]["reply"]
        assert payload["data"]["approval"] is None
