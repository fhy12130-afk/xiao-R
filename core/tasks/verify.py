"""Post-execution success checks."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable
from core.contracts.models import SubTask
from .scheduler import ScheduledResult

@dataclass(frozen=True)
class Verification:
    ok: bool
    reason: str = ""
    retries: int = 0

class Verifier:
    def check(self, subtask: SubTask, result: ScheduledResult) -> Verification:
        if result.error: return Verification(False, result.error)
        if not result.result or result.result.status != "ok": return Verification(False, "子任务未成功")
        # The default contract check is intentionally conservative: an empty
        # summary cannot establish success. Specific check DSLs can be added
        # without changing the execution boundary.
        if "非空" in subtask.success_check and not result.result.summary.strip():
            return Verification(False, "结果为空")
        return Verification(True)

    def all(self, results: Iterable[ScheduledResult], subtasks: dict[str, SubTask]) -> dict[str, Verification]:
        return {item.subtask.id: self.check(subtasks[item.subtask.id], item) for item in results}

__all__ = ["Verifier", "Verification"]
