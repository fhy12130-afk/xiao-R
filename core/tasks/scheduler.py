"""DAG scheduler with bounded parallelism and cooperative cancellation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, Future, TimeoutError
from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable, Iterable
import time

from core.contracts.models import SubTask
from .model import ExecutionResult

@dataclass(frozen=True)
class ScheduledResult:
    subtask: SubTask
    result: ExecutionResult | None
    error: str | None = None

class Scheduler:
    def __init__(self, *, max_concurrency: int = 4, timeout_seconds: float = 120.0,
                 on_update: Callable[[SubTask], None] | None = None) -> None:
        if max_concurrency < 1: raise ValueError("max_concurrency must be positive")
        self.max_concurrency = max_concurrency; self.timeout_seconds = timeout_seconds
        self.on_update = on_update; self.cancel_event = Event(); self._lock = Lock()

    def cancel(self) -> None: self.cancel_event.set()

    def run(self, subtasks: Iterable[SubTask], worker: Callable[[SubTask], ExecutionResult]) -> list[ScheduledResult]:
        # A Scheduler instance can be reused for multiple tasks; cancellation
        # is scoped to one run.
        self.cancel_event.clear()
        pending = {st.id: st for st in subtasks}; done: dict[str, ScheduledResult] = {}
        with ThreadPoolExecutor(max_workers=self.max_concurrency) as pool:
            active: dict[Future[ExecutionResult], SubTask] = {}
            started_at: dict[Future[ExecutionResult], float] = {}
            while pending or active:
                if self.cancel_event.is_set():
                    for st in pending.values(): done[st.id] = ScheduledResult(st.model_copy(update={"status":"skipped"}), None, "cancelled")
                    pending.clear()
                    for future, st in list(active.items()): future.cancel(); done[st.id] = ScheduledResult(st.model_copy(update={"status":"skipped"}), None, "cancelled")
                    started_at.clear()
                    active.clear(); break
                ready = [st for st in pending.values() if all(dep in done and done[dep].result and done[dep].result.status == "ok" for dep in st.depends_on)]
                blocked = [st for st in pending.values() if any(dep in done and (done[dep].result is None or done[dep].result.status != "ok") for dep in st.depends_on)]
                for st in blocked:
                    done[st.id] = ScheduledResult(st.model_copy(update={"status":"skipped"}), None, "dependency failed"); pending.pop(st.id, None); self._emit(done[st.id].subtask)
                for st in ready[: max(0, self.max_concurrency-len(active))]:
                    pending.pop(st.id, None); running = st.model_copy(update={"status":"running"}); self._emit(running)
                    future = pool.submit(worker, running)
                    active[future] = running; started_at[future] = time.monotonic()
                if not active:
                    if pending:  # cycle or missing dependency; finish cleanly
                        for st in pending.values(): done[st.id] = ScheduledResult(st.model_copy(update={"status":"failed"}), None, "dependency cycle or missing dependency")
                        pending.clear()
                    continue
                completed = []
                for future, st in list(active.items()):
                    if not future.done() and time.monotonic() - started_at.get(future, time.monotonic()) > self.timeout_seconds:
                        future.cancel(); completed.append((future, st, "timeout")); continue
                    if not future.done(): continue
                    completed.append((future, st, None))
                if not completed:
                    # Waiting in short increments makes cancellation responsive.
                    for future, st in list(active.items()):
                        try:
                            result = future.result(timeout=min(0.05, self.timeout_seconds))
                            completed.append((future, st, None)); break
                        except TimeoutError: break
                for future, st, timeout_reason in completed:
                    active.pop(future, None); started_at.pop(future, None)
                    if timeout_reason:
                        done[st.id] = ScheduledResult(st.model_copy(update={"status":"failed"}), None, timeout_reason)
                        self._emit(done[st.id].subtask); continue
                    try:
                        result = future.result(timeout=0)
                        status = "done" if result.status == "ok" else "failed"
                        current = st.model_copy(update={"status": status})
                        done[st.id] = ScheduledResult(current, result)
                    except Exception as exc:
                        done[st.id] = ScheduledResult(st.model_copy(update={"status":"failed"}), None, str(exc))
                    self._emit(done[st.id].subtask)
        return [done[k] for k in sorted(done)]

    def _emit(self, subtask: SubTask) -> None:
        if self.on_update:
            try: self.on_update(subtask)
            except Exception: pass

__all__ = ["Scheduler", "ScheduledResult"]
