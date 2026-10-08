"""Privacy-gated daily reflection for M5 P1.

Reflection receives only the structured signal summary and validates every
model proposal locally. A model can suggest a profile, but it cannot activate
one or introduce a new evidence id.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .profile import FORBIDDEN_INFERENCE_DOMAINS, PROFILE_DOMAINS, PROFILE_TARGETS, ProfileStore
from .signals import SignalService


class ReflectionService:
    def __init__(self, profile: ProfileStore, signals: SignalService, store=None, llm=None, clock=None,
                 *, daily_budget: int = 1):
        self.profile, self.signals, self.store = profile, signals, store
        self.llm, self.clock, self.daily_budget = llm, clock, daily_budget

    def _now(self, now=None) -> datetime:
        value = now or (self.clock.now() if self.clock else datetime.now(timezone.utc))
        if isinstance(value, str): value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None: value = value.replace(tzinfo=timezone.utc)
        return value

    def _setting(self, key: str) -> str:
        return self.store.get_setting(key) if self.store else ""

    def _set_setting(self, key: str, value: str) -> None:
        if self.store: self.store.set_setting(key, value)

    @staticmethod
    def _json(raw: Any) -> list[dict]:
        if isinstance(raw, list): return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, dict):
            for key in ("proposals", "profiles", "items"):
                if isinstance(raw.get(key), list): return [item for item in raw[key] if isinstance(item, dict)]
        text = str(raw or "")
        match = re.search(r"\[.*\]", text, re.S)
        if not match: return []
        try: return ReflectionService._json(json.loads(match.group(0)))
        except (TypeError, json.JSONDecodeError): return []

    def run(self, *, now=None) -> dict:
        anchor = self._now(now)
        if self.profile.is_learning_paused(): return {"status": "paused", "proposals": []}
        day = anchor.date().isoformat()
        if self._setting("learning_reflection:last_run") == day:
            return {"status": "already_run", "proposals": []}
        if not self.llm: return {"status": "no_model", "proposals": []}
        rows = self.signals.summarize(since=(anchor - timedelta(days=7)).isoformat(), limit=500)
        prompt = ("根据以下结构化统计提出画像建议，只输出 JSON 数组。每项必须包含 domain,key,value,statement,"
                  "evidence_ids,applies_to,confidence。不要推断敏感类别，不要复制消息正文。\n" +
                  json.dumps(rows, ensure_ascii=False))
        try:
            raw = self.llm.chat("你是隐私优先的反思器。", prompt)
        except Exception:
            return {"status": "model_error", "proposals": []}
        # Consume the one daily budget even when a malicious model returns bad JSON.
        self._set_setting("learning_reflection:last_run", day)
        valid_ids = {row["id"] for row in self.signals.list(since=(anchor - timedelta(days=7)).isoformat(), limit=5000)}
        accepted = []
        for item in self._json(raw)[:20]:
            domain = item.get("domain")
            evidence = item.get("evidence_ids")
            targets = item.get("applies_to", [])
            if (domain not in PROFILE_DOMAINS or domain in FORBIDDEN_INFERENCE_DOMAINS or
                    not isinstance(evidence, list) or not evidence or not set(evidence) <= valid_ids or
                    not isinstance(targets, list) or any(target not in PROFILE_TARGETS for target in targets)):
                continue
            try:
                trait = self.profile.create(domain=domain, key=str(item.get("key", "")), value=str(item.get("value", "")),
                                            statement=str(item.get("statement", "")), origin="inferred", status="proposed",
                                            confidence=float(item.get("confidence", 0.5)), evidence_ids=evidence,
                                            applies_to=targets, sensitive=False, first_seen=anchor.isoformat(), last_seen=anchor.isoformat())
            except (TypeError, ValueError):
                continue
            accepted.append(trait)
        return {"status": "done", "proposals": accepted}


__all__ = ["ReflectionService"]
