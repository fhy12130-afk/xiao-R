"""Task execution models and the M4 task state machine.

The wire-shaped models stay in :mod:`core.contracts.models`; this module adds
small constructors and transition checks used by the execution runtime.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal
import uuid

from core.contracts.models import Budget, Plan, Spent, SubTask, Task, TaskReport, ToolCall

TaskStatus = Literal["planning", "awaiting_approval", "running", "verifying", "done", "failed", "cancelled"]
SubTaskStatus = Literal["waiting", "running", "done", "failed", "skipped"]

# Terminal states cannot be re-entered.  ``running`` and ``verifying`` are
# deliberately separate so a restart can recover running tasks cleanly.
TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "planning": frozenset({"awaiting_approval", "running", "failed", "cancelled"}),
    "awaiting_approval": frozenset({"running", "failed", "cancelled"}),
    "running": frozenset({"verifying", "failed", "cancelled"}),
    "verifying": frozenset({"done", "failed", "running", "cancelled"}),
    "done": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}
SUBTASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "waiting": frozenset({"running", "skipped"}),
    "running": frozenset({"done", "failed", "skipped"}),
    "done": frozenset(), "failed": frozenset(), "skipped": frozenset(),
}


class InvalidTransition(ValueError):
    """Raised when a task or subtask status jump is not allowed."""


def transition_status(current: str, target: str, *, subtask: bool = False) -> str:
    table = SUBTASK_TRANSITIONS if subtask else TASK_TRANSITIONS
    if target not in table.get(current, frozenset()):
        kind = "subtask" if subtask else "task"
        raise InvalidTransition(f"illegal {kind} transition: {current} -> {target}")
    return target


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def make_task(
    request: str,
    *,
    context_id: str = "ctx_unknown",
    complexity: str = "S0",
    budget: Budget | None = None,
    task_id: str | None = None,
    status: TaskStatus = "planning",
) -> Task:
    now = now_iso()
    return Task(
        id=task_id or new_id("task"), request=request, context_id=context_id,
        complexity=complexity, status=status,
        budget=budget or Budget(usd=0.25, seconds=120.0),
        created_at=now, updated_at=now,
    )


def replace_task(task: Task, **changes: Any) -> Task:
    """Return a validated copy while refreshing ``updated_at``."""
    changes.setdefault("updated_at", now_iso())
    if "status" in changes:
        transition_status(task.status, changes["status"])
    return task.model_copy(update=changes)


@dataclass(frozen=True)
class ToolSpec:
    """Runtime tool descriptor used by planner, validator and executor."""

    name: str
    category: str
    handler: Callable[..., Any]
    requires_confirmation: bool = False
    available: bool = True


@dataclass(frozen=True)
class ExecutionResult:
    status: Literal["ok", "denied", "failed", "in_progress"]
    summary: str
    sources: tuple[str, ...] = ()
    approval_id: str | None = None
    idempotency_key: str | None = None
    tool_call: ToolCall | None = None


__all__ = [
    "TASK_TRANSITIONS", "SUBTASK_TRANSITIONS", "InvalidTransition", "transition_status",
    "now_iso", "new_id", "make_task", "replace_task", "ToolSpec", "ExecutionResult",
    "Task", "Plan", "SubTask", "TaskReport", "ToolCall", "Budget", "Spent",
]
