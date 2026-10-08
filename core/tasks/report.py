"""Task report generation with source provenance."""
from __future__ import annotations
from typing import Iterable
from core.contracts.models import TaskCost, TaskReport, TaskReportItem
from .scheduler import ScheduledResult

def build_report(summary: str, results: Iterable[ScheduledResult], *, pending_approvals: list[str] | None = None,
                 usd: float = 0.0, seconds: float = 0.0) -> TaskReport:
    items: list[TaskReportItem] = []; actions: list[str] = []; sources: list[str] = []
    for item in results:
        if item.result:
            text = item.result.summary
            if item.result.sources:
                text += "（来源：" + ", ".join(item.result.sources) + "）"
                sources.extend(item.result.sources)
            else:
                text += "（来源：未提供）"
        else: text = item.error or "未完成"
        items.append(TaskReportItem(id=item.subtask.id, summary=text))
        if item.result and item.result.status == "ok": actions.append(item.subtask.id)
    return TaskReport(summary=summary, per_subtask=items, actions_taken=actions,
                      pending_approvals=list(pending_approvals or []), sources=sources,
                      cost=TaskCost(usd=max(0.0, usd), seconds=max(0.0, seconds)))

class Reporter:
    def build(self, *args, **kwargs): return build_report(*args, **kwargs)

__all__ = ["build_report", "Reporter"]
