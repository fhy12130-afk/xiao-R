"""M5 profile HTTP contract tests, independent of the learning worker."""

from fastapi.testclient import TestClient

from abs_lab.api import create_app

H = {"X-ABS-Client": "m5-profile-test"}


class FakeLearning:
    def __init__(self):
        self.paused = False
        self.rows = {}
        self.n = 0

    def list(self, status=None, domain=None):
        rows = list(self.rows.values())
        return [r for r in rows if (not status or r["status"] == status)
                and (not domain or r["domain"] == domain)]

    def create(self, **fields):
        self.n += 1
        row = {"id": f"profile_{self.n}", "domain": fields["domain"], "key": fields["key"],
               "value": fields.get("value", ""), "statement": fields["statement"],
               "origin": fields.get("origin", "explicit"), "status": fields.get("status", "active"),
               "confidence": fields.get("confidence", 1.0), "evidence_ids": fields.get("evidence_ids", []),
               "applies_to": fields.get("applies_to", []), "sensitive": fields.get("sensitive", False),
               "first_seen": "2026-10-08T00:00:00+00:00", "last_seen": "2026-10-08T00:00:00+00:00",
               "half_life_days": fields.get("half_life_days", 30.0)}
        self.rows[row["id"]] = row
        return row

    def update(self, trait_id, **fields):
        row = self.rows[trait_id]
        row.update(fields)
        return row

    def pause(self, trait_id):
        self.rows[trait_id]["status"] = "paused"
        return self.rows[trait_id]

    def delete(self, trait_id):
        return self.rows.pop(trait_id)

    def export(self):
        return {"traits": list(self.rows.values())}

    def set_learning_paused(self, paused):
        self.paused = bool(paused)

    def is_learning_paused(self):
        return self.paused


def test_profile_lifecycle_and_learning_switch(core):
    core.learning = FakeLearning()
    with TestClient(create_app(core, background=False)) as client:
        created = client.post("/api/v1/profile/traits", headers=H, json={
            "domain": "communication", "key": "reply_style", "value": "short",
            "statement": "回复尽量简短", "evidence_ids": ["sig_1"],
        })
        assert created.status_code == 200
        trait_id = created.json()["data"]["trait"]["id"]

        listed = client.get("/api/v1/profile/traits?domain=communication")
        assert listed.json()["data"]["items"][0]["id"] == trait_id
        edited = client.patch(f"/api/v1/profile/traits/{trait_id}", headers=H,
                              json={"statement": "回复尽量短一些"})
        assert edited.json()["data"]["trait"]["statement"] == "回复尽量短一些"
        paused = client.post(f"/api/v1/profile/traits/{trait_id}/pause", headers=H)
        assert paused.json()["data"]["trait"]["status"] == "paused"

        switched = client.post("/api/v1/profile/pause", headers=H, json={"paused": True})
        assert switched.json()["data"]["paused"] is True
        assert client.get("/api/v1/profile/pause").json()["data"]["paused"] is True
        assert client.get("/api/v1/profile/export").json()["data"]["traits"]
        deleted = client.delete(f"/api/v1/profile/traits/{trait_id}", headers=H)
        assert deleted.json()["data"]["deleted"] is True


def test_profile_api_is_graceful_before_learning_is_loaded(core):
    core.learning = None
    with TestClient(create_app(core, background=False)) as client:
        response = client.get("/api/v1/profile/traits")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "LEARNING_UNAVAILABLE"

