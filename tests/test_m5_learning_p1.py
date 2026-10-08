import json
from datetime import datetime, timezone

from core.tasks.planner import Planner
from abs_lab.clock import Clock
from abs_lab.config import Settings
from abs_lab.core import Core


class FakeReflection:
    def __init__(self, payload):
        self.payload = payload

    def chat(self, _system, _prompt):
        return self.payload


def test_reflection_is_daily_gated_and_rejects_bad_model(tmp_path):
    core = Core(Settings(data_dir=tmp_path, offline=True), Clock(fixed=datetime(2026, 10, 8, tzinfo=timezone.utc)))
    signal = core.learning.signals.record("reply_style", {"request": "short"}, ts="2026-10-07T00:00:00+00:00")
    core.learning.reflection.llm = FakeReflection(json.dumps([
        {"domain": "politics", "key": "belief", "value": "x", "statement": "x", "evidence_ids": [signal["id"]], "applies_to": [], "confidence": .9},
        {"domain": "communication", "key": "response_length", "value": "short", "statement": "回复简短", "evidence_ids": ["forged"], "applies_to": ["style"], "confidence": .9},
    ]))
    result = core.learning.reflect(now="2026-10-08T20:00:00+00:00")
    assert result["status"] == "done" and result["proposals"] == []
    assert core.learning.reflect(now="2026-10-08T21:00:00+00:00")["status"] == "already_run"


def test_profile_decay_marks_old_inference_for_review(tmp_path):
    core = Core(Settings(data_dir=tmp_path, offline=True), Clock(fixed=datetime(2026, 10, 8, tzinfo=timezone.utc)))
    core.learning.create(domain="communication", key="response_length", value="short", statement="回复简短",
                                 origin="inferred", status="active", confidence=.8, applies_to=["style"],
                                 first_seen="2026-08-01T00:00:00+00:00", last_seen="2026-08-01T00:00:00+00:00", half_life_days=30)
    changed = core.learning.profile.decay(now="2026-10-08T00:00:00+00:00")
    assert changed and changed[0]["status"] == "review" and changed[0]["confidence"] < .3
    # Running maintenance again must keep the original evidence timestamp;
    # decay cannot refresh an old inference by merely inspecting it.
    core.learning.profile.decay(now="2026-10-09T00:00:00+00:00")
    assert core.learning.profile.list(status="review")[0]["last_seen"] == "2026-08-01T00:00:00+00:00"


def test_planner_reads_relevant_profile_for_train_booking():
    plan = Planner().plan("帮我订高铁票")
    assert any("profile.read" in subtask.tools for subtask in plan.subtasks)


def test_profile_context_uses_domain_hint_without_leaking_sensitive_traits(tmp_path):
    core = Core(Settings(data_dir=tmp_path, offline=True))
    travel = core.learning.create(domain="travel", key="seat_preference", value="aisle",
                                  statement="喜欢靠过道", origin="explicit", status="active",
                                  confidence=1.0, applies_to=["planner"])
    sensitive = core.learning.create(domain="food", key="allergy", value="x", statement="敏感",
                                     origin="explicit", status="active", confidence=1.0,
                                     applies_to=["planner"], sensitive=True)
    result = core.learning.profile_context("帮我订高铁票")
    assert [row["id"] for row in result] == [travel["id"]]
    assert sensitive["id"] not in [row["id"] for row in result]
