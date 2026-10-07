"""v0.3 插件工具风险表：插件自报风险不会覆盖内核判断。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Risk = Literal["low", "medium", "high", "critical"]

CATEGORY_RISK: dict[str, Risk] = {
    "memory.search": "low", "profile.read": "low", "calendar.read": "low", "message.draft": "low",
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


__all__ = ["CATEGORY_RISK", "RISK_CATEGORIES", "ToolDecision", "authorize", "risk_for_category"]
