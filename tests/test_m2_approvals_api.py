import json

from fastapi.testclient import TestClient

from abs_lab.api import create_app
from core.contracts.models import Approval

H = {"X-ABS-Client": "m2-test"}


def _event_payload(body: str):
    line = next(line for line in body.splitlines() if line.startswith("data: ") and line != "data: {}")
    return json.loads(line[6:])


def test_message_stream_creates_separate_approvals(core):
    with TestClient(create_app(core, background=False)) as client:
        response = client.post("/api/v1/message/stream", json={"text": "我对花生过敏，我妈不吃辣"}, headers=H)
        assert response.status_code == 200
        payload = _event_payload(response.text)
        assert payload["ok"]
        assert len(payload["data"]["proposed"]) == 2
        approvals = client.get("/api/v1/approvals").json()["data"]["items"]
        assert len(approvals) == 2
        assert all(item["reason"] and item["evidence_ids"] for item in approvals)
        assert all(Approval.model_validate(item).kind == "save" for item in approvals)


def test_approval_resolution_is_idempotent_and_updates_memory(core):
    with TestClient(create_app(core, background=False)) as client:
        client.post("/api/v1/message/stream", json={"text": "我对花生过敏"}, headers=H)
        approval = client.get("/api/v1/approvals").json()["data"]["items"][0]
        first = client.post(f"/api/v1/approvals/{approval['id']}", json={"decision": "approve"}, headers=H).json()
        again = client.post(f"/api/v1/approvals/{approval['id']}", json={"decision": "reject"}, headers=H).json()
        assert first["data"]["approval"]["status"] == "approved"
        assert again["data"]["approval"]["status"] == "approved"
        assert core.memory.list()[0]["status"] == "active"
