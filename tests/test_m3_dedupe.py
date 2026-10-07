from datetime import datetime, timezone, timedelta

from core.dedupe import can_merge, dedupe_key, merge_evidence


def item(content, person="小王", day="2026-10-08"):
    return {"kind": "commitment", "category": "i_promised", "title": content,
            "content": content, "counterpart": person, "due_at": day,
            "created_at": "2026-10-07T12:00:00+00:00"}


def test_same_person_similar_text_merges_within_three_days():
    now = datetime(2026, 10, 8, tzinfo=timezone.utc)
    assert can_merge(item("答应小王周五发报告"), item("答应小王周五把报告发给他"), now=now)
    assert dedupe_key(item("答应小王周五发报告")) == dedupe_key(item("答应小王周五发报告"))
    merged = merge_evidence({"evidence_ids": ["ctx_1"], "dedupe_key": "x"}, {"evidence_ids": ["ctx_2"]})
    assert merged["evidence_ids"] == ["ctx_1", "ctx_2"]


def test_different_people_never_merge():
    assert not can_merge(item("答应周五发报告", "小王"), item("答应周五发报告", "小李"),
                         now=datetime(2026, 10, 8, tzinfo=timezone.utc))
