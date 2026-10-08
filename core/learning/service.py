"""M5 learning coordinator used by the application core.

The storage classes in this package are intentionally small and useful on
their own.  This adapter joins them to the approval and reminder surfaces:
signals remain structured, proposals remain inert until approval, and active
traits can only narrow the user's configured proactivity.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .profile import ProfileStore
from .rules import RuleEngine
from .signals import SignalService


_RANK = {"quiet": 0, "standard": 1, "active": 2}
_TIME_KEYS = {"min_reminder_time", "reminder_not_before", "quiet_before", "earliest_reminder"}


class LearningService:
    def __init__(self, store, clock=None):
        self.store = store
        self.clock = clock
        self.signals = SignalService(store)
        self.profile = ProfileStore(store)
        self.rules = RuleEngine(self.signals, self.profile)

    # ProfileStore compatibility surface used by API clients.
    def list(self, **kwargs): return self.profile.list(**kwargs)
    def get(self, trait_id): return self.profile.get(trait_id)
    def create(self, **kwargs): return self.profile.create(**kwargs)
    def update(self, trait_id, **kwargs): return self.profile.update(trait_id, **kwargs)
    def pause(self, trait_id): return self.profile.pause(trait_id)
    def delete(self, trait_id): return self.profile.delete(trait_id)
    def export(self):
        data = self.profile.export()
        data["signals"] = self.signals.list(limit=10000)
        return data
    def set_learning_paused(self, paused: bool): return self.profile.set_learning_paused(paused)
    def is_learning_paused(self) -> bool: return self.profile.is_learning_paused()
    def set_source_enabled(self, plugin_id: str, enabled: bool): return self.profile.set_source_enabled(plugin_id, enabled)
    def source_enabled(self, plugin_id: str | None): return self.profile.source_enabled(plugin_id)

    def record(self, signal_type: str, value: Any, *, subject_id: str | None = None,
               plugin_id: str | None = None, ts: str | None = None):
        if self.is_learning_paused():
            return None
        return self.signals.record(signal_type, value, subject_id=subject_id,
                                   plugin_id=plugin_id, ts=ts)

    def propose(self, *, now: str | datetime | None = None) -> list[dict]:
        return self.rules.propose(now=now)

    def effective_proactivity(self, configured: str) -> str:
        """Apply a profile as a ceiling; a profile never makes the assistant
        more proactive than the user setting.
        """
        configured = configured if configured in _RANK else "standard"
        result = configured
        for trait in self.profile.list(status="active"):
            if "care" not in trait.get("applies_to", []):
                continue
            if trait.get("key") not in {"proactivity", "care_threshold", "active_threshold"}:
                continue
            value = str(trait.get("value", "")).lower()
            if value in _RANK and _RANK[value] < _RANK[result]:
                result = value
        return result

    def style_prompt(self) -> str:
        for trait in self.profile.list(status="active"):
            if "style" in trait.get("applies_to", []) and trait.get("key") == "response_length" and str(trait.get("value", "")).lower() in {"short", "brief", "简短"}:
                return "回复尽量简短。"
        return ""

    def reminder_not_before(self):
        """Return the earliest local time (hour, minute) from active traits."""
        earliest: tuple[int, int] | None = None
        for trait in self.profile.list(status="active"):
            if "reminder_timing" not in trait.get("applies_to", []):
                continue
            if trait.get("key") not in _TIME_KEYS:
                continue
            value = str(trait.get("value", "")).strip()
            match = re.search(r"(?<!\d)(\d{1,2})(?:\s*[:：点时]\s*(\d{1,2}))?", value)
            if not match:
                match = re.search(r"(\d{1,2})\s*点", str(trait.get("statement", "")))
            if not match:
                continue
            hour, minute = int(match.group(1)), int(match.group(2) or 0)
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                candidate = (hour, minute)
                if earliest is None or candidate > earliest:
                    earliest = candidate
        return earliest

    def resolve_proposal(self, approval: dict, decision: str, fields: dict | None = None):
        trait_id = approval.get("payload_ref")
        trait = self.profile.get(trait_id) if trait_id else None
        if not trait:
            return None
        fields = fields or {}
        if decision == "approve":
            return self.profile.update(trait_id, status="active")
        if decision == "reject":
            return self.profile.update(trait_id, status="rejected")
        if decision == "edit":
            allowed = {k: v for k, v in fields.items() if k in {"domain", "key", "value", "statement", "applies_to", "confidence"}}
            allowed["status"] = "active"
            return self.profile.update(trait_id, **allowed)
        raise ValueError(f"未知画像审批决定：{decision}")

    def materialize_proposals(self, approvals, *, now: str | datetime | None = None) -> list[dict]:
        """Persist proposals and create quiet inbox approvals idempotently."""
        if self.is_learning_paused():
            return []
        made = []
        anchor = now if isinstance(now, datetime) else None
        if anchor is None:
            anchor = self.clock.now() if self.clock else datetime.now(timezone.utc)
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        for proposal in self.propose(now=now):
            existing = self.profile.get(proposal["id"])
            if existing and existing.get("status") == "rejected":
                # A rejection suppresses the same proposal for 30 days.
                continue
            if existing and existing.get("status") in {"active", "paused", "review"}:
                continue
            if existing is None:
                self.profile.create(**{k: proposal[k] for k in (
                    "domain", "key", "value", "statement", "origin", "status", "confidence",
                    "evidence_ids", "applies_to", "sensitive", "first_seen", "last_seen", "half_life_days")},
                    trait_id=proposal["id"])
            recent_rejection = False
            for old in approvals.list("rejected"):
                if old.get("payload_ref") != proposal["id"] or not old.get("created_at"):
                    continue
                try:
                    rejected_at = datetime.fromisoformat(old["created_at"].replace("Z", "+00:00"))
                    if rejected_at.tzinfo is None: rejected_at = rejected_at.replace(tzinfo=timezone.utc)
                    recent_rejection = anchor - rejected_at < timedelta(days=30)
                except ValueError:
                    pass
                if recent_rejection: break
            if recent_rejection:
                continue
            approval = approvals.create(
                kind="profile", title="新的画像建议", detail=proposal["statement"], risk="low",
                reason="根据最近行为的结构化统计提出，确认后才会影响秘书行为。",
                evidence_ids=proposal["evidence_ids"], reversible=True, payload_ref=proposal["id"],
                presentation="inbox", idempotency_key=f"profile:{proposal['id']}"
            )
            made.append({**proposal, "approval_id": approval["id"]})
        return made


__all__ = ["LearningService"]
