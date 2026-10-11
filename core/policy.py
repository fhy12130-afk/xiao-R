"""v0.3 插件工具风险表：插件自报风险不会覆盖内核判断。"""
from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict, deque
from threading import RLock
import time
from typing import Literal

Risk = Literal["low", "medium", "high", "critical"]

CATEGORY_RISK: dict[str, Risk] = {
    "memory.search": "low", "memory.propose": "low", "profile.read": "low", "calendar.read": "low", "message.draft": "low",
    "notify.user": "low",
    "note.append": "low", "device.light": "low", "device.switch": "low", "info.read": "low",
    "calendar.create": "medium", "data.export": "medium", "calendar.export_ics": "medium",
    "device.climate": "medium", "device.media": "medium", "device.cover": "medium",
    "memory.delete": "high", "data.delete_all": "high", "file.overwrite": "high",
    "plugin.install": "high", "plugin.grant_change": "high", "message.send": "critical",
    "payment.pay": "critical", "post.publish": "critical", "device.lock": "critical",
    "device.alarm": "critical", "device.camera": "critical",
}
RISK_CATEGORIES = frozenset(CATEGORY_RISK)


@dataclass(frozen=True)
class ToolDecision:
    allowed: bool
    risk: Risk | None
    requires_confirmation: bool
    reason: str


def risk_for_category(category: str) -> Risk:
    try:
        return CATEGORY_RISK[category]
    except KeyError as exc:
        raise ValueError(f"未知风险类别：{category}") from exc


def authorize(category: str, *, requested_by: str = "system", tainted: bool = False) -> ToolDecision:
    risk = risk_for_category(category)
    if risk == "critical":
        return ToolDecision(False, risk, False, "critical 工具在 v1 一律禁用")
    if tainted and risk in {"medium", "high"}:
        return ToolDecision(True, risk, True, "上下文不可信，中风险以上必须确认")
    if risk == "high" or (risk == "medium" and requested_by != "user"):
        return ToolDecision(True, risk, True, "需要用户确认")
    return ToolDecision(True, risk, False, "低风险工具可执行")


class RateLimiter:
    """Small in-process category limiter used by agent tool calls.

    The limiter is deliberately attached to the execution boundary rather than
    to individual plugins.  A plugin cannot increase its own allowance, and a
    denied call can be audited without invoking the handler.
    """

    DEFAULT_LIMITS = {"low": 60, "medium": 20, "high": 5, "critical": 1}

    def __init__(self, limits: dict[str, int] | None = None, *, window_seconds: float = 60.0) -> None:
        self.limits = {**self.DEFAULT_LIMITS, **(limits or {})}
        self.window_seconds = float(window_seconds)
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._lock = RLock()

    def allow(self, category: str, risk: str | None = None) -> bool:
        """Consume one slot when available; unknown categories remain denied."""
        if risk is None:
            risk = risk_for_category(category)
        limit = int(self.limits.get(risk, 0))
        now = time.monotonic()
        with self._lock:
            calls = self._calls[category]
            while calls and now - calls[0] >= self.window_seconds:
                calls.popleft()
            if limit <= 0 or len(calls) >= limit:
                return False
            calls.append(now)
            return True

    def available(self, category: str, risk: str | None = None) -> bool:
        if risk is None:
            risk = risk_for_category(category)
        limit = int(self.limits.get(risk, 0))
        now = time.monotonic()
        with self._lock:
            calls = self._calls[category]
            while calls and now - calls[0] >= self.window_seconds:
                calls.popleft()
            return limit > 0 and len(calls) < limit

    def remaining(self, category: str) -> int:
        risk = risk_for_category(category)
        now = time.monotonic()
        with self._lock:
            calls = self._calls[category]
            while calls and now - calls[0] >= self.window_seconds:
                calls.popleft()
            return max(0, int(self.limits.get(risk, 0)) - len(calls))


class AgentPolicy:
    """Policy v2 facade: risk decision, taint and per-category rate limits."""

    def __init__(self, *, limiter: RateLimiter | None = None) -> None:
        self.limiter = limiter or RateLimiter()

    def authorize(self, category: str, *, requested_by: str = "agent", tainted: bool = False,
                  consume: bool = True) -> ToolDecision:
        decision = authorize(category, requested_by=requested_by, tainted=tainted)
        if decision.allowed and not (self.limiter.allow(category, decision.risk) if consume
                                     else self.limiter.available(category, decision.risk)):
            return ToolDecision(False, decision.risk, False, "工具类别达到每分钟调用上限")
        return decision


__all__ = ["CATEGORY_RISK", "RISK_CATEGORIES", "ToolDecision", "authorize", "risk_for_category", "RateLimiter", "AgentPolicy"]
