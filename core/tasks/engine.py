"""Offline-friendly orchestration of planner, validator, scheduler and report."""
from __future__ import annotations
from typing import Any, Mapping, Callable

from core.contracts.models import Budget, Task
from core.events import EventBus
from .model import make_task, replace_task
from .store import TaskStore
from .planner import Planner
from .validator import PlanValidator
from .worker import TaskExecutor, ToolSpec
from .scheduler import Scheduler
from .verify import Verifier
from .report import build_report

class TaskEngine:
    def __init__(self, store: TaskStore, *, tools: Mapping[str, ToolSpec | Callable[..., Any]] | None = None,
                 event_bus: EventBus | None = None, planner: Planner | None = None) -> None:
        self.store = store; self.event_bus = event_bus; self.planner = planner or Planner()
        self.validator = PlanValidator(); self.executor = TaskExecutor(tools, store=store); self.verifier = Verifier()
        self.scheduler = Scheduler(on_update=self._subtask_event)
        self.store.recover_interrupted()

    def create(self, request: str, *, context_id: str = "ctx_unknown", require_approval: bool = True,
               tools: list[str] | None = None, budget: Budget | None = None) -> Task:
        complexity = self.planner.classify(request)
        task = make_task(request, context_id=context_id, complexity=complexity, budget=budget)
        plan = self.planner.plan(request, context_id=context_id, tools=tools or list(self.executor.tools) or None)
        checked = self.validator.validate(plan, tools=self.executor.tools or None, budget=task.budget)
        if not checked.ok:
            task = replace_task(task, status="failed", plan=plan, report=build_report("计划校验失败：" + "; ".join(checked.errors), []))
            self.store.save(task); self._task_event(task); return task
        task = replace_task(task, plan=plan)
        if (complexity in {"S2", "S3", "clarify"}
                or require_approval and checked.requires_approval):
            # Multi-step plans are shown to the user before any worker starts,
            # even when every individual tool is low risk.
            task = replace_task(task, status="awaiting_approval")
        else:
            task = replace_task(task, status="running")
        self.store.save(task); self._task_event(task)
        if task.status == "running": return self._run(task)
        return task

    def handle_message(self, request: str, *, context_id: str = "ctx_unknown") -> Task:
        return self.create(request, context_id=context_id)

    def get(self, task_id: str) -> Task: return self.store.require(task_id)
    def list(self, *, status: str | None = None) -> list[Task]: return self.store.list(status=status)

    def cancel(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task.status in {"done", "failed", "cancelled"}: return task
        self.scheduler.cancel(); task = self.store.transition(task.id, "cancelled"); self._task_event(task); return task

    def approve(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task.status == "awaiting_approval":
            task = self.store.transition(task.id, "running"); self._task_event(task); return self._run(task, confirmed=True)
        return task
    start = approve
    start_approved = approve

    def _run(self, task: Task, *, confirmed: bool = False) -> Task:
        assert task.plan is not None
        results = self.scheduler.run(task.plan.subtasks, lambda st: self.executor.execute(task, st, confirmed=confirmed))
        task = self.store.transition(task.id, "verifying")
        checks = self.verifier.all(results, {st.id: st for st in task.plan.subtasks})
        ok = all(check.ok for check in checks.values())
        report = build_report(task.plan.summary, results, usd=task.spent.usd, seconds=task.spent.seconds)
        task = replace_task(task, report=report)
        task = self.store.save(task)
        task = self.store.transition(task.id, "done" if ok else "failed")
        self._task_event(task)
        if self.event_bus:
            try: self.event_bus.publish("task.report", {"task_id": task.id, "report": report.model_dump(mode="json")})
            except Exception: pass
        return task

    def _task_event(self, task: Task) -> None:
        if self.event_bus:
            try: self.event_bus.publish("task.updated", {"task_id": task.id, "status": task.status})
            except Exception: pass
    def _subtask_event(self, subtask: Any) -> None:
        if self.event_bus:
            try: self.event_bus.publish("subtask.updated", {"subtask_id": subtask.id, "status": subtask.status})
            except Exception: pass

__all__ = ["TaskEngine"]
