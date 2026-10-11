"""M2 关心/打扰预算决策，独立于旧 v0.2 care 文案。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Literal

Mode = Literal["quiet", "standard", "active"]
Surface = Literal["inline", "inbox", "toast", "modal"]
_BUDGETS = {"quiet": 0, "standard": 5, "active": 10}

@dataclass(frozen=True)
class CareDecision:
    surface: Surface
    allowed: bool
    reason: str
    budget_remaining: int
    evidence_ids: list[str]


def daily_budget(mode: str) -> int:
    # Settings may come from an edited config file.  Normalize the value and
    # use the conservative, predictable standard budget for unknown modes.
    key = str(mode or "standard").strip().lower()
    return _BUDGETS.get(key, _BUDGETS["standard"])


def decide(*, mode: str = "standard", risk: str = "low", category: str = "", source: str = "chat",
           urgent: bool = False, used: int = 0, now: datetime | None = None,
           quiet_start: time = time(22, 0), quiet_end: time = time(8, 0),
           evidence_ids: list[str] | None = None) -> CareDecision:
    """决定候选的展示面。安全/高风险事件不被预算吞掉，但安静时段只进收件箱。"""
    now = now or datetime.now().astimezone()
    mode = str(mode or "standard").strip().lower()
    risk = str(risk or "low").strip().lower()
    category = str(category or "").strip().lower()
    source = str(source or "chat").strip().lower()
    evidence_ids = list(dict.fromkeys(str(item) for item in (evidence_ids or []) if item))
    # Negative usage can otherwise increase the remaining budget beyond the
    # configured limit when a caller reports a bad counter value.
    try:
        used = max(0, int(used))
    except (TypeError, ValueError):
        used = 0
    quiet = (now.time() >= quiet_start or now.time() < quiet_end) if quiet_start > quiet_end else (quiet_start <= now.time() < quiet_end)
    safety = risk in {"high", "critical"} or category in {"safety", "allergy", "diet"} or urgent
    limit = daily_budget(mode)
    remaining = max(0, limit - used)
    if quiet:
        return CareDecision("inbox", True, "安静时段仅进入收件箱", remaining, evidence_ids)
    if not safety and remaining <= 0:
        return CareDecision("inbox", True, "达到每日主动预算，转入收件箱", remaining, evidence_ids)
    if risk in {"critical", "high"}:
        return CareDecision("modal", True, "高风险操作需要显式确认", remaining, evidence_ids)
    if risk == "medium":
        return CareDecision("inline", True, "中风险候选显示内联确认卡", remaining, evidence_ids)
    if source in {"passive", "adapter", "tulpa"}:
        return CareDecision("inbox", True, "非主动来源不打断当前对话", remaining, evidence_ids)
    return CareDecision("toast" if mode == "active" else "inline", True, "主动消息可在当前界面提示", remaining, evidence_ids)


__all__ = ["CareDecision", "daily_budget", "decide"]
