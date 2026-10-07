"""M2 展示策略兼容入口。"""
from __future__ import annotations

from datetime import datetime, time
from core.care import CareDecision, decide


def choose_presentation(*, proactivity: str = "standard", risk: str = "low", category: str = "",
                         source: str = "chat", urgent: bool = False, used: int = 0,
                         now: datetime | None = None, evidence_ids: list[str] | None = None,
                         quiet_start: time = time(22, 0), quiet_end: time = time(8, 0)) -> CareDecision:
    return decide(mode=proactivity, risk=risk, category=category, source=source, urgent=urgent, used=used,
                  now=now, evidence_ids=evidence_ids, quiet_start=quiet_start, quiet_end=quiet_end)


__all__ = ["CareDecision", "choose_presentation"]
