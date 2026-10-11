"""Regression coverage for the M2 question, care, retrieval and approval boundaries."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from abs_lab.api import create_app
from abs_lab.retrieval import asked_object, search
from core.care import decide, daily_budget
from core.router import route


H = {"X-ABS-Client": "m2-robustness"}


def test_question_words_are_pull_queries_even_without_question_mark():
    assert route("下周三有什么安排", source_type="chat")[0].kind == "ask"
    assert route("谁托我改开题报告来着", source_type="chat")[0].kind == "ask"
    assert route("我是不是对海鲜过敏？", source_type="chat")[0].kind == "ask"


def test_explicit_memory_request_wins_over_question_marker():
    intent = route("记住我对花生过敏，可以吗？", source_type="chat")[0]
    assert intent.kind == "remember"


def test_care_normalizes_inputs_and_never_rewards_negative_usage():
    assert daily_budget(" ACTIVE ") == 10
    decision = decide(mode=" ACTIVE ", used=-100, evidence_ids=["ctx_1", "ctx_1", ""])
    assert decision.budget_remaining == 10
    assert decision.evidence_ids == ["ctx_1"]


def test_pull_query_requires_the_asked_object_or_field(core):
    # Seed three records through the product's memory path, then ensure a
    # category/person/time overlap does not answer an unknown object or field.
    from abs_lab.extractor import Candidate

    now = core.clock.now()
    for content, category, counterpart, due in [
        ("我对菠萝过敏", "allergy", None, None),
        ("这周五晚上七点约了大鹏吃火锅", "appointment", "大鹏", now + timedelta(days=2)),
        ("下周三上午九点去医院复查甲状腺", "appointment", None, now + timedelta(days=7)),
    ]:
        candidate = Candidate("preference" if category == "allergy" else "commitment", category,
                             content, content[:24], ["food"] if category == "allergy" else ["schedule"],
                             sensitivity="normal", counterpart=counterpart, due=due)
        core.memory.add(candidate, core.memory.log_context(content), active=True)

    assert asked_object("我是不是对海鲜过敏？") == "海鲜"
    assert search(core.memory.list(), "我是不是对海鲜过敏？", core.clock) == []
    assert search(core.memory.list(), "跟大鹏吃火锅是在哪家店？", core.clock) == []
    assert search(core.memory.list(), "下周三去医院复查谁陪我去？", core.clock) == []


def test_approval_api_rejects_unknown_decision(core):
    with TestClient(create_app(core, background=False)) as client:
        response = client.post("/api/v1/approvals/approval_missing",
                               json={"decision": "maybe"}, headers=H)
        assert response.status_code == 422

