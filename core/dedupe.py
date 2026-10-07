"""被动候选的稳定去重键和三日内合并规则。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any

_SPACE = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)


def _value(item: Any, key: str, default: Any = None) -> Any:
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def _norm(value: Any) -> str:
    text = str(value or "").strip().lower()
    return _SPACE.sub("", _PUNCT.sub("", text))


def dedupe_key(item: Any) -> str:
    """类别、涉及人、时间和标题组成可解释的稳定键。"""
    category = _norm(_value(item, "category") or _value(item, "kind"))
    person = _norm(_value(item, "counterpart"))
    due = str(_value(item, "due_at") or "")[:10]
    title = _norm(_value(item, "title") or _value(item, "content"))[:80]
    raw = "|".join((category, person, due, title))
    return "dedupe_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _same_person(left: Any, right: Any) -> bool:
    return _norm(_value(left, "counterpart")) == _norm(_value(right, "counterpart"))


def can_merge(left: Any, right: Any, *, now: datetime | None = None, window_days: int = 3) -> bool:
    if (_value(left, "category") or _value(left, "kind")) != (_value(right, "category") or _value(right, "kind")):
        return False
    # 一个明确涉及人物、另一个没有人物时也不合并，避免吞掉不同上下文。
    if not _same_person(left, right):
        return False
    left_due, right_due = str(_value(left, "due_at") or "")[:10], str(_value(right, "due_at") or "")[:10]
    if left_due != right_due:
        return False
    if now is not None:
        def created(item: Any) -> datetime | None:
            raw = _value(item, "created_at") or _value(item, "timestamp")
            if not raw:
                return None
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        timestamp = created(left) or created(right)
        if timestamp and abs((now - timestamp).total_seconds()) > window_days * 86400:
            return False
    a, b = _norm(_value(left, "title") or _value(left, "content")), _norm(_value(right, "title") or _value(right, "content"))
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.72


def merge_evidence(existing: dict[str, Any], incoming: dict[str, Any], *, evidence_ids: list[str] | None = None) -> dict[str, Any]:
    """合并只累加依据，不覆盖原候选正文。"""
    merged = dict(existing)
    ids: list[str] = []
    for source in (existing.get("evidence_ids") or [], incoming.get("evidence_ids") or [], evidence_ids or []):
        for value in source:
            if value and value not in ids:
                ids.append(value)
    merged["evidence_ids"] = ids
    merged["dedupe_key"] = existing.get("dedupe_key") or incoming.get("dedupe_key") or dedupe_key(existing)
    return merged


__all__ = ["can_merge", "dedupe_key", "merge_evidence"]
