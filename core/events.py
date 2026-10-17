"""进程内事件总线和 SQLite 七天事件日志。"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

EVENT_TYPES = {
    "candidate.created", "candidate.resolved", "approval.requested", "approval.resolved",
    "reminder.fired", "surface.created", "task.updated", "subtask.updated", "task.report",
    "profile.proposed", "plugin.health", "memory.changed",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EventBus:
    def __init__(self, db: sqlite3.Connection | str | None = None, *, retention_days: int = 7):
        self.conn = db if isinstance(db, sqlite3.Connection) else sqlite3.connect(str(db or ":memory:"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.retention_days = retention_days
        self.lock = threading.RLock()
        self._subscribers: dict[str, tuple[Callable[[dict[str, Any]], None], bool]] = {}
        self.conn.execute("""CREATE TABLE IF NOT EXISTS event_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
            type TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL,
            sensitive INTEGER NOT NULL DEFAULT 0, source_id TEXT
        )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_event_created ON event_log(created_at)")
        self.conn.commit()
        self.prune()

    def publish(self, type: str, payload: dict[str, Any] | None = None, *, sensitive: bool = False,
                source_id: str | None = None) -> dict[str, Any]:
        if type not in EVENT_TYPES:
            raise ValueError(f"未知事件类型：{type}")
        with self.lock:
            event_id = f"evt_{uuid.uuid4().hex[:16]}"
            event = {"event_id": event_id, "type": type, "created_at": _now(),
                     "payload": payload or {}, "sensitive": bool(sensitive)}
            self.conn.execute("INSERT INTO event_log(event_id,type,created_at,payload,sensitive,source_id) VALUES(?,?,?,?,?,?)",
                              (event_id, type, event["created_at"], json.dumps(payload or {}, ensure_ascii=False), int(sensitive), source_id))
            self.conn.commit()
            self.prune()
            # 顺序由同一把锁保证；回调异常不影响其他订阅方。
            for callback, private in list(self._subscribers.values()):
                try:
                    callback(self._visible(event, private))
                except Exception:
                    continue
            return event

    @staticmethod
    def _visible(event: dict[str, Any], private: bool) -> dict[str, Any]:
        if event.get("sensitive") and not private:
            out = dict(event)
            out["payload"] = {"redacted": True, "message": "有一条敏感事件，请到私密通道查看"}
            return out
        return dict(event)

    def subscribe(self, callback: Callable[[dict[str, Any]], None], *, private: bool = False) -> Callable[[], None]:
        token = uuid.uuid4().hex
        with self.lock:
            self._subscribers[token] = (callback, private)
        def unsubscribe() -> None:
            with self.lock:
                self._subscribers.pop(token, None)
        return unsubscribe

    def replay(self, since: str | int | None = None, *, private: bool = False, limit: int = 500) -> list[dict[str, Any]]:
        with self.lock:
            if since is None or since == "":
                # New clients need the newest events; replaying the oldest
                # rows makes the live UI look stale once the log grows.
                rows = self.conn.execute(
                    "SELECT * FROM (SELECT * FROM event_log ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                    (limit,),
                ).fetchall()
            else:
                value = str(since)
                if value.isdigit():
                    rows = self.conn.execute("SELECT * FROM event_log WHERE seq > ? ORDER BY seq LIMIT ?",
                                             (int(value), limit)).fetchall()
                else:
                    anchor = self.conn.execute("SELECT seq FROM event_log WHERE event_id = ?", (value,)).fetchone()
                    seq = int(anchor[0]) if anchor else 0
                    rows = self.conn.execute("SELECT * FROM event_log WHERE seq > ? ORDER BY seq LIMIT ?",
                                             (seq, limit)).fetchall()
        result = []
        for row in rows:
            event = {"event_id": row["event_id"], "type": row["type"], "created_at": row["created_at"],
                     "payload": json.loads(row["payload"]), "sensitive": bool(row["sensitive"])}
            result.append(self._visible(event, private))
        return result

    def prune(self) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).isoformat()
        cur = self.conn.execute("DELETE FROM event_log WHERE created_at < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    def latest_id(self) -> str | None:
        row = self.conn.execute("SELECT event_id FROM event_log ORDER BY seq DESC LIMIT 1").fetchone()
        return row[0] if row else None
