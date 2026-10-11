"""Deterministic M5 habit rules.

Rules only aggregate recent structured signals and return profile proposals.  No
rule mutates settings or activates a profile trait.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
from statistics import median

from .signals import SignalService, decode_value

WINDOW_DAYS = 14
MIN_EVIDENCE = 3


def _dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _fields(row: dict) -> dict[str, str]:
    value = decode_value(row.get("value", ""))
    if isinstance(value, dict): return value
    return {"value": str(value)}


def _device_fields(fields: dict[str, str]) -> tuple[str | None, str | None]:
    device, action = fields.get("device"), fields.get("action")
    if device and action:
        return device, action
    raw = fields.get("value", "")
    for separator in (":", "|", "/"):
        if separator in raw:
            device, action = raw.split(separator, 1)
            return device.strip(), action.strip()
    return device, action


def proposal_id(rule_id: str, key: str, value: str) -> str:
    """Stable id for one (rule, key, value) habit.

    The id used to include the newest signal id, so every chat message (one
    ``active_time`` signal each) minted a new proposal and another inbox card
    with the same text.  New evidence now refreshes the same proposal.
    """
    digest = hashlib.sha256(f"{rule_id}\x1f{key}\x1f{value}".encode("utf-8")).hexdigest()[:16]
    return f"proposal_{rule_id}_{digest}"


def _proposal(rule_id: str, *, domain: str, key: str, value: str, statement: str,
              rows: list[dict], applies_to: list[str], confidence: float = 0.7) -> dict:
    evidence = [row["id"] for row in rows]
    return {"id": proposal_id(rule_id, key, value), "rule_id": rule_id,
            "domain": domain, "key": key, "value": value, "statement": statement,
            "origin": "inferred", "status": "proposed", "confidence": min(1.0, confidence),
            "evidence_ids": evidence, "applies_to": applies_to, "sensitive": False,
            "first_seen": rows[0]["ts"], "last_seen": rows[-1]["ts"], "half_life_days": 30.0}


class RuleEngine:
    """Six non-ML rules that require three observations in a 14-day window."""

    def __init__(self, signals: SignalService, profile=None):
        self.signals = signals
        self.profile = profile

    def propose(self, *, now: str | datetime | None = None) -> list[dict]:
        if self.profile is not None and self.profile.is_learning_paused():
            return []
        anchor = _dt(now) if isinstance(now, str) else now
        if anchor is None: anchor = datetime.now(timezone.utc)
        if anchor.tzinfo is None: anchor = anchor.replace(tzinfo=timezone.utc)
        since = (anchor - timedelta(days=WINDOW_DAYS)).isoformat()
        rows = self.signals.list(since=since, until=(anchor + timedelta(seconds=1)).isoformat(), limit=10000)
        out: list[dict] = []
        out.extend(self._reminder_timing(rows))
        out.extend(self._active_time(rows))
        out.extend(self._dismissal(rows))
        out.extend(self._repeated_tasks(rows))
        out.extend(self._devices(rows))
        out.extend(self._reply_style(rows))
        # The same key should produce one pending proposal at a time.
        seen: set[tuple[str, str]] = set()
        result = []
        for item in out:
            key = (item["rule_id"], item["key"])
            if key in seen: continue
            seen.add(key); result.append(item)
        return result

    def _reminder_timing(self, rows: list[dict]) -> list[dict]:
        groups: dict[str, list[tuple[dict, int]]] = defaultdict(list)
        for row in rows:
            if row["type"] != "reminder_reaction": continue
            f = _fields(row)
            if f.get("reaction") not in {"snooze", "postpone", "推迟"}: continue
            try: minutes = int(float(f.get("minutes", f.get("delay_minutes", "0"))))
            except ValueError: continue
            category = f.get("category") or f.get("kind")
            if category and minutes > 0: groups[category].append((row, minutes))
        out = []
        for category, vals in groups.items():
            if len(vals) < MIN_EVIDENCE: continue
            selected = [r for r, _ in vals]
            typical = round(median([m for _, m in vals]))
            hours = []
            for row, _ in vals:
                fields = _fields(row)
                try:
                    hour = int(fields.get("preferred_hour", fields.get("hour", "-1")))
                    if 0 <= hour <= 23: hours.append(hour)
                except ValueError: pass
            if len(hours) >= MIN_EVIDENCE:
                hour = int(round(median(hours)))
                out.append(_proposal("reminder_timing", domain="reminder", key="min_reminder_time",
                                     value=f"{hour:02d}:00",
                                     statement=f"你经常把提醒推迟到 {hour}:00，建议早于这个时间不要提醒。",
                                     rows=selected, applies_to=["reminder_timing"], confidence=min(0.95, .55 + .1 * len(vals))))
            else:
                out.append(_proposal("reminder_timing", domain="reminder", key=f"snooze:{category}", value=str(typical),
                                     statement=f"{category} 类提醒经常推迟约 {typical} 分钟，建议调整默认提醒时间。",
                                     rows=selected, applies_to=["reminder_timing"], confidence=min(0.95, .55 + .1 * len(vals))))
        return out

    def _active_time(self, rows: list[dict]) -> list[dict]:
        active, quiet = Counter(), Counter()
        evidence: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for row in rows:
            if row["type"] != "active_time": continue
            f = _fields(row)
            try: hour = int(f.get("hour", f.get("value", "-1")))
            except ValueError: continue
            if not 0 <= hour <= 23: continue
            is_active = f.get("active", f.get("value", "1")).lower() in {"1", "true", "yes", "active"}
            is_quiet = f.get("quiet", "false").lower() in {"1", "true", "yes"} or not is_active
            if is_active: active[hour] += 1; evidence[("active", hour)].append(row)
            if is_quiet: quiet[hour] += 1; evidence[("quiet", hour)].append(row)
        out = []
        for hour, count in active.items():
            if count >= MIN_EVIDENCE:
                out.append(_proposal("active_period", domain="schedule", key="active_hour", value=str(hour),
                                     statement=f"你通常在 {hour}:00 左右活跃，可作为安排提醒的参考。",
                                     rows=evidence[("active", hour)], applies_to=["care", "planner"], confidence=.7))
        for hour, count in quiet.items():
            if count >= MIN_EVIDENCE and hour >= 18:
                out.append(_proposal("quiet_hours", domain="schedule", key="quiet_after", value=str(hour),
                                     statement=f"你通常在 {hour}:00 后不活跃，建议减少打扰。",
                                     rows=evidence[("quiet", hour)], applies_to=["care"], confidence=.7))
        return out

    def _dismissal(self, rows: list[dict]) -> list[dict]:
        groups: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            if row["type"] != "reminder_reaction": continue
            f = _fields(row); category = f.get("category") or f.get("kind")
            if not category: continue
            groups[category].append(row)
        out = []
        for category, items in groups.items():
            if len(items) < MIN_EVIDENCE: continue
            dismissed = sum(_fields(item).get("reaction") in {"dismiss", "unused", "no_longer_needed", "不用了"} for item in items)
            ratio = dismissed / len(items)
            if dismissed >= MIN_EVIDENCE and ratio >= .6:
                out.append(_proposal("reminder_dismissal", domain="reminder", key=f"reduce:{category}", value=f"{ratio:.2f}",
                                     statement=f"{category} 类提醒经常被标记为不用了（{ratio:.0%}），建议减少提醒。",
                                     rows=items, applies_to=["care"], confidence=min(.95, ratio)))
        return out

    def _repeated_tasks(self, rows: list[dict]) -> list[dict]:
        groups: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            if row["type"] != "task_feedback": continue
            f = _fields(row)
            if f.get("feedback") not in {"repeat", "again", "repeated", "重复"}: continue
            if f.get("task_key"): groups[f["task_key"]].append(row)
        out = []
        for key, items in groups.items():
            if len(items) >= MIN_EVIDENCE:
                out.append(_proposal("repeated_task", domain="work", key=f"habit:{key}", value="true",
                                     statement=f"任务「{key}」经常重复，建议做成习惯指令。", rows=items,
                                     applies_to=["planner"], confidence=.75))
        return out

    def _devices(self, rows: list[dict]) -> list[dict]:
        groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for row in rows:
            if row["type"] != "device_event": continue
            f = _fields(row); device, action = _device_fields(f)
            if device and action: groups[(device, action)].append(row)
        out = []
        for (device, action), items in groups.items():
            if len(items) >= MIN_EVIDENCE:
                out.append(_proposal("device_pattern", domain="device", key=f"{device}:{action}", value=action,
                                     statement=f"你通常会在相似时间执行「{device} {action}」，仅作为提醒建议。",
                                     rows=items, applies_to=["planner"], confidence=.75))
        return out

    def _reply_style(self, rows: list[dict]) -> list[dict]:
        items = []
        for row in rows:
            if row["type"] != "reply_style": continue
            f = _fields(row)
            if f.get("preference", f.get("request", f.get("length", f.get("value")))) in {"short", "brief", "简短", "shorter"}:
                items.append(row)
        if len(items) < MIN_EVIDENCE: return []
        return [_proposal("reply_style", domain="communication", key="response_length", value="short",
                          statement="你经常要求回复简短，后续可优先使用更短的表达。", rows=items,
                          applies_to=["style"], confidence=min(.95, .55 + .1 * len(items)))]


def proposals(signals: SignalService, *, now: str | datetime | None = None, profile=None) -> list[dict]:
    return RuleEngine(signals, profile=profile).propose(now=now)


StatisticalRules = RuleEngine

__all__ = ["MIN_EVIDENCE", "WINDOW_DAYS", "RuleEngine", "StatisticalRules", "proposals"]
