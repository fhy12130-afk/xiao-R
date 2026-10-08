import time

import pytest

from core.contracts.models import Plan, SubTask
from core.tasks import (
    Planner, PlanValidator, TaskEngine, TaskExecutor, TaskStore, ToolSpec,
    InvalidTransition, Scheduler, build_report,
)


def test_task_state_and_restart_recovery(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    task = TaskEngine(store).create("周五是几号", require_approval=False)
    assert task.status == "done"
    with pytest.raises(InvalidTransition):
        store.transition(task.id, "running")
    pending = TaskEngine(store).create("打开客厅灯", require_approval=True)
    assert pending.status == "failed"  # no registered tool handler
    pending = TaskEngine(store).create("创建日历", require_approval=True)
    assert pending.status == "awaiting_approval"
    store.transition(pending.id, "running")
    assert store.recover_interrupted()[0].status == "failed"
    store.close()


def test_planner_classifies_and_validator_rejects_cycle_and_critical():
    planner = Planner()
    assert planner.classify("周五是几号") == "S0"
    assert planner.classify("帮我订餐厅") == "clarify"
    plan = Plan(summary="bad", risk_ceiling="critical", est_usd=0, est_seconds=1, subtasks=[
        SubTask(id="a", goal="a", depends_on=["b"], tools=["message.send"], model_role="worker", success_check="x", max_steps=1, status="waiting"),
        SubTask(id="b", goal="b", depends_on=["a"], tools=[], model_role="worker", success_check="x", max_steps=1, status="waiting"),
    ])
    result = PlanValidator().validate(plan)
    assert not result and any("环" in error or "critical" in error for error in result.errors)


def test_executor_whitelist_taint_confirmation_and_idempotency():
    calls = []
    store = TaskStore(":memory:")
    engine = TaskEngine(store, tools={"calendar.create": ToolSpec("calendar.create", "calendar.create", lambda **kw: calls.append(kw) or {"summary": "created", "sources": ["calendar:1"]})})
    task = engine.create("创建日历", require_approval=True)
    assert task.status == "awaiting_approval"
    st = task.plan.subtasks[0].model_copy(update={"tainted": True})
    first = TaskExecutor(engine.executor.tools, store=store).execute(task, st, args={"title": "x"})
    assert first.status == "denied" and not calls
    second = TaskExecutor(engine.executor.tools, store=store).execute(task, st, args={"title": "x"}, confirmed=True)
    third = TaskExecutor(engine.executor.tools, store=store).execute(task, st, args={"title": "x"}, confirmed=True)
    assert second.status == "ok" and third.summary == "幂等调用已存在" and len(calls) == 1


def test_scheduler_dag_parallel_and_report():
    starts = {}; ends = {}
    def worker(st):
        starts[st.id] = time.monotonic(); time.sleep(.04); ends[st.id] = time.monotonic()
        from core.tasks.model import ExecutionResult
        return ExecutionResult("ok", st.id, (f"src:{st.id}",))
    nodes = [SubTask(id=x, goal=x, model_role="worker", success_check="非空", max_steps=1, status="waiting", depends_on=deps)
             for x, deps in (("a", []), ("b", []), ("c", ["a", "b"]))]
    got = Scheduler(max_concurrency=2).run(nodes, worker)
    assert starts["c"] >= max(ends["a"], ends["b"])
    report = build_report("ok", got)
    assert report.sources and len(report.per_subtask) == 3
