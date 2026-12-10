"""SQLite persistence for M4 tasks, subtasks and tool-call audit records."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from core.contracts.models import Task, ToolCall
from core.migrations import migrate
from .model import now_iso, transition_status


class TaskStore:
    """A small synchronous store; one process owns writes through SQLite WAL."""

    def __init__(self, db_path: str | Path | sqlite3.Connection = ":memory:") -> None:
        self._owns = not isinstance(db_path, sqlite3.Connection)
        self.lock = threading.RLock()
        if self._owns:
            # Scheduler workers record tool calls from worker threads.
            database = Path(db_path).expanduser()
            if str(db_path) != ":memory:":
                database.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(database), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            migrate(self.conn)
        else:
            self.conn = db_path
            self.conn.row_factory = sqlite3.Row
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.lock:
            self.conn.executescript("""
          CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, request TEXT NOT NULL, context_id TEXT NOT NULL,
            complexity TEXT NOT NULL, status TEXT NOT NULL, plan TEXT,
            report TEXT, budget TEXT NOT NULL, spent TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
          );
          CREATE TABLE IF NOT EXISTS subtasks (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            payload TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL
          );
          CREATE TABLE IF NOT EXISTS task_tool_calls (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL, subtask_id TEXT NOT NULL,
            tool TEXT NOT NULL, args_digest TEXT NOT NULL, risk TEXT NOT NULL,
            approval_id TEXT, idempotency_key TEXT UNIQUE NOT NULL,
            outcome TEXT NOT NULL, ms REAL NOT NULL, created_at TEXT NOT NULL
          );
          CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
          CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id);
            """)
            self.conn.commit()

    def close(self) -> None:
        if self._owns:
            self.conn.close()

    def save(self, task: Task) -> Task:
        with self.lock:
            self.conn.execute(
            """INSERT INTO tasks(id,request,context_id,complexity,status,plan,report,budget,spent,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET request=excluded.request,
               context_id=excluded.context_id, complexity=excluded.complexity, status=excluded.status,
               plan=excluded.plan, report=excluded.report, budget=excluded.budget, spent=excluded.spent,
               updated_at=excluded.updated_at""",
            (task.id, task.request, task.context_id, task.complexity, task.status,
             _dump(task.plan), _dump(task.report), _dump(task.budget), _dump(task.spent),
             task.created_at, task.updated_at),
        )
            if task.plan:
                for subtask in task.plan.subtasks:
                    self.conn.execute(
                    """INSERT INTO subtasks(id,task_id,payload,status,updated_at) VALUES(?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,status=excluded.status,updated_at=excluded.updated_at""",
                    (subtask.id, task.id, _dump(subtask), subtask.status, task.updated_at),
                )
            self.conn.commit()
        return task

    # Explicit aliases make the store convenient at service boundaries.
    create = save
    update = save
    save_task = save

    def subtasks(self, task_id: str) -> list:
        from core.contracts.models import SubTask
        with self.lock:
            rows = self.conn.execute("SELECT payload FROM subtasks WHERE task_id=? ORDER BY rowid", (task_id,)).fetchall()
        return [SubTask.model_validate(json.loads(row["payload"])) for row in rows]

    def transition_subtask(self, task_id: str, subtask_id: str, target: str):
        with self.lock:
            task = self.require(task_id)
            if not task.plan: raise KeyError(subtask_id)
            found = next((st for st in task.plan.subtasks if st.id == subtask_id), None)
            if found is None: raise KeyError(subtask_id)
            transition_status(found.status, target, subtask=True)
            replacement = found.model_copy(update={"status": target})
            plan = task.plan.model_copy(update={"subtasks": [replacement if st.id == subtask_id else st for st in task.plan.subtasks]})
            self.save(task.model_copy(update={"plan": plan, "updated_at": now_iso()}))
            return replacement

    def get(self, task_id: str) -> Task | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _task(row) if row else None

    def require(self, task_id: str) -> Task:
        task = self.get(task_id)
        if not task:
            raise KeyError(task_id)
        return task

    def list(self, *, status: str | None = None, limit: int = 100) -> list[Task]:
        with self.lock:
            query = "SELECT * FROM tasks"
            params: list[object] = []
            if status:
                query += " WHERE status=?"; params.append(status)
            query += " ORDER BY created_at DESC LIMIT ?"; params.append(limit)
            rows = self.conn.execute(query, params).fetchall()
        return [_task(row) for row in rows]

    def transition(self, task_id: str, target: str) -> Task:
        task = self.require(task_id)
        transition_status(task.status, target)
        task = task.model_copy(update={"status": target, "updated_at": now_iso()})
        return self.save(task)

    def recover_interrupted(self) -> list[Task]:
        """Mark tasks left mid-run failed so restart never silently replays tools."""
        with self.lock:
            rows = self.conn.execute("SELECT id FROM tasks WHERE status IN ('running','verifying')").fetchall()
            recovered = []
            for row in rows:
                task = self.require(row["id"])
                task = task.model_copy(update={"status": "failed", "updated_at": now_iso()})
                self.save(task); recovered.append(task)
        return recovered

    def record_tool_call(self, call: ToolCall, *, task_id: str) -> ToolCall:
        """Insert the first attempt (or reservation) and return its owner."""
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO task_tool_calls
                   (id,task_id,subtask_id,tool,args_digest,risk,approval_id,idempotency_key,outcome,ms,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(idempotency_key) DO NOTHING""",
                (call.id, task_id, call.subtask_id, call.tool, call.args_digest, call.risk,
                 call.approval_id, call.idempotency_key, call.outcome, call.ms, now_iso()),
            )
            row = self.conn.execute("SELECT * FROM task_tool_calls WHERE idempotency_key=?",
                                    (call.idempotency_key,)).fetchone()
            return _tool(row)

    def finish_tool_call(self, call: ToolCall) -> ToolCall:
        with self.lock, self.conn:
            updated = self.conn.execute(
                """UPDATE task_tool_calls SET tool=?,risk=?,approval_id=?,outcome=?,ms=?
                   WHERE id=? AND idempotency_key=? AND outcome='in_progress'""",
                (call.tool, call.risk, call.approval_id, call.outcome, call.ms,
                 call.id, call.idempotency_key),
            )
            if not updated.rowcount:
                raise RuntimeError("工具调用预留记录已变化")
        return call

    def tool_call(self, idempotency_key: str) -> ToolCall | None:
        with self.lock:
            row = self.conn.execute("SELECT * FROM task_tool_calls WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return _tool(row) if row else None

    def calls(self, task_id: str) -> list[ToolCall]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM task_tool_calls WHERE task_id=? ORDER BY created_at", (task_id,)).fetchall()
        return [_tool(r) for r in rows]


def _dump(value: object) -> str | None:
    if value is None: return None
    if hasattr(value, "model_dump"): value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load(value: str | None) -> dict | None:
    return json.loads(value) if value else None


def _task(row: sqlite3.Row) -> Task:
    return Task.model_validate({"id": row["id"], "request": row["request"], "context_id": row["context_id"],
      "complexity": row["complexity"], "status": row["status"], "plan": _load(row["plan"]), "report": _load(row["report"]),
      "budget": _load(row["budget"]), "spent": _load(row["spent"]), "created_at": row["created_at"], "updated_at": row["updated_at"]})


def _tool(row: sqlite3.Row) -> ToolCall:
    return ToolCall(id=row["id"], subtask_id=row["subtask_id"], tool=row["tool"], args_digest=row["args_digest"],
      risk=row["risk"], approval_id=row["approval_id"], idempotency_key=row["idempotency_key"], outcome=row["outcome"], ms=row["ms"])


__all__ = ["TaskStore"]
