"""Safe subtask executor with whitelist, policy and idempotency gates."""
from __future__ import annotations

import hashlib
import inspect
import json
import time
from collections.abc import Mapping
from typing import Any, Callable

from core.contracts.models import SubTask, ToolCall, Task
from core.policy import AgentPolicy, RateLimiter
from .model import ExecutionResult, ToolSpec, new_id
from .store import TaskStore

class ToolDenied(PermissionError): pass

class TaskExecutor:
    def __init__(self, tools: Mapping[str, ToolSpec | Callable[..., Any]] | None = None,
                 *, store: TaskStore | None = None, policy: AgentPolicy | None = None,
                 rate_limits: Mapping[str, int] | None = None) -> None:
        self.tools: dict[str, ToolSpec] = {}
        for name, value in (tools or {}).items():
            if isinstance(value, ToolSpec): self.tools[name] = value
            else:
                self.tools[name] = ToolSpec(name=name, category=name, handler=value)
        self.store = store if store is not None else TaskStore()
        self.policy = policy or AgentPolicy(limiter=RateLimiter(dict(rate_limits or {})))

    def execute(self, task: Task, subtask: SubTask, *, args: Mapping[str, Any] | None = None,
                confirmed: bool = False, idempotency_key: str | None = None) -> ExecutionResult:
        arguments = dict(args or {})
        key = idempotency_key or self.idempotency_key(task.id, subtask.id, arguments)
        prior = self.store.tool_call(key)
        if prior:
            return self._existing(prior)
        if not subtask.tools:
            return ExecutionResult("ok", "子任务无需工具", idempotency_key=key)

        # Check the whole batch before its first side effect. A confirmation
        # preview can then be retried safely under the original key.
        specs = []
        for name in subtask.tools:
            spec = self.tools.get(name)
            if not spec or not spec.available:
                return self._record(task, subtask, name, key, "denied", "工具不在白名单或不可用", None)
            try:
                decision = self.policy.authorize(spec.category, requested_by="agent", tainted=subtask.tainted, consume=False)
            except ValueError:
                return self._record(task, subtask, name, key, "denied", "未知风险类别，已拒绝", None)
            if not decision.allowed:
                return self._record(task, subtask, name, key, "denied", decision.reason, decision.risk)
            if decision.requires_confirmation and not confirmed:
                return self._record(task, subtask, name, key, "denied", "需要用户确认", decision.risk,
                                    approval_id=f"approval_{key[:12]}")
            specs.append((name, spec, decision.risk))

        first_name, _, first_risk = specs[0]
        reservation = ToolCall(id=new_id("call"), subtask_id=subtask.id, tool=first_name,
                               args_digest=key.rsplit(":", 1)[-1], risk=first_risk or "low",
                               idempotency_key=key, outcome="in_progress", ms=0)
        owner = self.store.record_tool_call(reservation, task_id=task.id)
        if owner.id != reservation.id:
            return self._existing(owner)
        actions = []
        sources = []
        for name, spec, risk in specs:
            # Consume the category slot only for an actual execution.  A
            # confirmation preview must not spend the worker's rate budget.
            decision = self.policy.authorize(spec.category, requested_by="agent", tainted=subtask.tainted, consume=True)
            if not decision.allowed:
                return self._record(task, subtask, name, key, "denied", decision.reason, risk, reservation=reservation)
            started = time.perf_counter()
            try:
                value = spec.handler(**arguments)
                if inspect.isawaitable(value):
                    # Async handlers are intentionally not executed from a
                    # sync worker; callers should supply a sync adapter.
                    raise RuntimeError("异步工具需要同步适配器")
                if isinstance(value, Mapping):
                    summary = str(value.get("summary", value.get("result", value)))
                    sources.extend(str(s) for s in value.get("sources", []) or [])
                else: summary = str(value)
                actions.append(summary)
            except Exception as exc:
                return self._record(task, subtask, name, key, "failed", f"工具失败：{exc}", risk,
                                    reservation=reservation, ms=(time.perf_counter()-started)*1000)
        return self._record(task, subtask, name, key, "ok", "; ".join(actions), risk,
                            reservation=reservation, sources=sources)

    @staticmethod
    def idempotency_key(task_id: str, subtask_id: str, args: Mapping[str, Any] | None = None) -> str:
        digest = hashlib.sha256(json.dumps(dict(args or {}), ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:20]
        return f"{task_id}:{subtask_id}:{digest}"

    def _record(self, task: Task, subtask: SubTask, tool: str, key: str, outcome: str, summary: str,
                risk: str | None, *, approval_id: str | None = None, ms: float = 0.0,
                sources: list[str] | None = None, reservation: ToolCall | None = None) -> ExecutionResult:
        # Record confirmation previews separately so they do not consume the execution key.
        audit_key = f"{key}:approval-preview" if outcome == "denied" and approval_id else key
        call = ToolCall(id=reservation.id if reservation else new_id("call"), subtask_id=subtask.id,
                        tool=tool, args_digest=key.rsplit(":", 1)[-1], risk=risk or "low",
                        approval_id=approval_id, idempotency_key=audit_key, outcome=outcome, ms=max(ms, 0.0))
        if reservation:
            self.store.finish_tool_call(call)
        else:
            saved = self.store.record_tool_call(call, task_id=task.id)
            if saved.id != call.id and not approval_id:
                return self._existing(saved)
            call = saved
        return ExecutionResult(outcome, summary, tuple(sources or ()), approval_id, key, call)

    @staticmethod
    def _existing(call: ToolCall) -> ExecutionResult:
        return ExecutionResult(call.outcome, "幂等调用已存在", idempotency_key=call.idempotency_key, tool_call=call)


__all__ = ["TaskExecutor", "ToolDenied"]
