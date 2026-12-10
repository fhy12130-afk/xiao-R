"""Offline-friendly orchestration of planner, validator, scheduler and report."""
from __future__ import annotations
from typing import Any, Mapping, Callable

from core.contracts.models import Budget, SubTaskResult, Spent, Task
import time
from core.events import EventBus
from .model import make_task, replace_task
from .store import TaskStore
from .planner import Planner
from .validator import PlanValidator
from .worker import TaskExecutor, ToolSpec
from .scheduler import Scheduler
from .verify import Verifier
from .report import build_report

class TaskRetryConflict(ValueError):
    """A fresh attempt could repeat an action from the previous run."""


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
        if complexity == "clarify":
            # A clarify plan is a question, not an approval card and must not
            # enter the worker loop with an empty DAG.
            task = replace_task(task)
        elif (complexity in {"S2", "S3"}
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

    def retry(self, task_id: str) -> Task:
        """Create a fresh attempt while preserving the failed task as history."""
        task = self.get(task_id)
        if task.status != "failed":
            return task
        by_subtask = {st.id: st.tools for st in task.plan.subtasks} if task.plan else {}
        read_only = {"memory.search", "info.read", "profile.read", "calendar.read"}
        for call in self.store.calls(task.id):
            if call.outcome == "in_progress":
                raise TaskRetryConflict("上次工具调用的结果尚未确认，请先核实执行记录。")
            tools = by_subtask.get(call.subtask_id) or [call.tool]
            if call.outcome == "denied" and (call.approval_id or len(tools) == 1):
                continue
            if any(name not in self.executor.tools or self.executor.tools[name].category not in read_only
                   for name in tools):
                raise TaskRetryConflict("上次执行已调用可能产生副作用的工具，请先核实结果。")
        return self.create(task.request, context_id=task.context_id, require_approval=True)

    def approve(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task.status == "awaiting_approval":
            task = self.store.transition(task.id, "running"); self._task_event(task); return self._run(task, confirmed=True)
        return task
    start = approve
    start_approved = approve

    def _run(self, task: Task, *, confirmed: bool = False) -> Task:
        assert task.plan is not None
        started = time.perf_counter()
        results = self.scheduler.run(
            task.plan.subtasks,
            lambda st: self.executor.execute(
                task, st, confirmed=confirmed,
                args={"request": task.request, "goal": st.goal},
            ),
        )
        task = self.store.transition(task.id, "verifying")
        checks = self.verifier.all(results, {st.id: st for st in task.plan.subtasks})
        ok = all(check.ok for check in checks.values())
        by_id = {item.subtask.id: item for item in results}
        subtasks = []
        for subtask in task.plan.subtasks:
            item = by_id.get(subtask.id)
            if item is None:
                subtasks.append(subtask)
                continue
            result = item.result
            status = "done" if result and result.status == "ok" else ("skipped" if item.error == "cancelled" else "failed")
            subtasks.append(subtask.model_copy(update={
                "status": status,
                "result": SubTaskResult(
                    summary=result.summary if result else (item.error or "未完成"),
                    sources=list(result.sources) if result else [],
                ),
            }))
        elapsed = max(0.0, time.perf_counter() - started)
        plan = task.plan.model_copy(update={"subtasks": subtasks})
        spent = task.spent.model_copy(update={"seconds": task.spent.seconds + elapsed})
        report = build_report(plan.summary, results, usd=spent.usd, seconds=spent.seconds)
        task = replace_task(task, plan=plan, spent=spent, report=report)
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
