"""Structured learning signals with retention and source gates.

Signals intentionally contain only a type, a compact value and identifiers.  They
never accept message content; the table has no free-form message/body column.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

SIGNAL_TYPES = frozenset({
    "reminder_reaction", "candidate_decision", "edit", "task_feedback",
    "device_event", "active_time", "reply_style", "source_rule",
})
FORBIDDEN_VALUE_KEYS = frozenset({"content", "body", "message", "text", "prompt", "raw"})
MAX_VALUE_LENGTH = 512
RETENTION_DAYS = 180


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db(value):
    """Return ``(connection, lock, execute, one, all)`` for Store or sqlite."""
    if hasattr(value, "conn") and hasattr(value, "execute"):
        return value.conn, value.lock, value.execute, value.one, value.all
    if isinstance(value, sqlite3.Connection):
        value.row_factory = sqlite3.Row
        return value, None, lambda sql, params=(): _execute(value, sql, params), lambda sql, p=(): _one(value, sql, p), lambda sql, p=(): _all(value, sql, p)
    conn = sqlite3.connect(str(value), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn, None, lambda sql, params=(): _execute(conn, sql, params), lambda sql, p=(): _one(conn, sql, p), lambda sql, p=(): _all(conn, sql, p)


def _execute(conn, sql, params=()):
    cur = conn.execute(sql, params)
    conn.commit()
    return cur


def _one(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _all(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _json_value(value: Any) -> str:
    """Encode a scalar or a small structured value without allowing正文."""
    if isinstance(value, dict):
        bad = FORBIDDEN_VALUE_KEYS.intersection(value)
        if bad:
            raise ValueError("学习信号不能保存消息正文")
        if len(value) > 16:
            raise ValueError("信号字段过多")
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 64 or isinstance(item, (dict, list)):
                raise ValueError("信号值必须是扁平结构化数据")
            if isinstance(item, str) and len(item) > 128:
                raise ValueError("信号值过长")
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    elif isinstance(value, (str, int, float, bool)):
        text = str(value)
    else:
        raise TypeError("信号值只能是字符串、数字、布尔值或扁平字典")
    if len(text) > MAX_VALUE_LENGTH:
        raise ValueError("信号值过长")
    return text


def decode_value(value: str) -> str | dict[str, str]:
    """Decode values produced by :func:`SignalService.record` for rules."""
    try:
        data = json.loads(value)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (TypeError, json.JSONDecodeError):
        pass
    # A convenient fixture format: ``key=value;key=value``.  It remains a
    # compact value and is never interpreted as a message.
    if "=" in value:
        out: dict[str, str] = {}
        for part in value.split(";"):
            if "=" in part:
                key, item = part.split("=", 1)
                out[key.strip()] = item.strip()
        if out:
            return out
    return value


class SignalService:
    """Store and query the 180-day structured signal stream."""

    def __init__(self, db, *, retention_days: int = RETENTION_DAYS):
        self.conn, self.lock, self._execute, self._one, self._all = _db(db)
        self.retention_days = retention_days
        self._ensure_table()

    def _ensure_table(self) -> None:
        sql = """
        CREATE TABLE IF NOT EXISTS signals (
          id TEXT PRIMARY KEY,
          type TEXT NOT NULL,
          subject_id TEXT,
          value TEXT NOT NULL,
          ts TEXT NOT NULL,
          plugin_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts);
        CREATE INDEX IF NOT EXISTS idx_signals_subject ON signals(subject_id);
        CREATE INDEX IF NOT EXISTS idx_signals_type_ts ON signals(type, ts);
        """
        if self.lock:
            with self.lock:
                self.conn.executescript(sql); self.conn.commit()
        else:
            self.conn.executescript(sql); self.conn.commit()

    def source_enabled(self, plugin_id: str | None) -> bool:
        """Passive/plugin sources default off; builtin active input is allowed."""
        if not plugin_id or plugin_id.startswith("builtin"):
            return True
        try:
            row = self._one("SELECT value FROM settings WHERE key=?", (f"learning_source:{plugin_id}",))
        except sqlite3.OperationalError:
            return False
        return bool(row and str(row.get("value", "")).lower() == "true")

    def record(self, signal_type: str, value: Any, *, subject_id: str | None = None,
               ts: str | None = None, plugin_id: str | None = None,
               signal_id: str | None = None) -> dict | None:
        if signal_type not in SIGNAL_TYPES:
            raise ValueError(f"未知学习信号类型：{signal_type}")
        # External/passive inputs are data by default and do not train the
        # profile until the user explicitly opens that source.
        if not self.source_enabled(plugin_id):
            return None
        encoded = _json_value(value)
        if subject_id is not None and len(str(subject_id)) > 200:
            raise ValueError("subject_id 过长")
        item = {"id": signal_id or f"sig_{uuid.uuid4().hex[:20]}", "type": signal_type,
                "subject_id": subject_id, "value": encoded, "ts": ts or _now(), "plugin_id": plugin_id}
        self._execute("INSERT INTO signals(id,type,subject_id,value,ts,plugin_id) VALUES(?,?,?,?,?,?)",
                      (item["id"], item["type"], item["subject_id"], item["value"], item["ts"], item["plugin_id"]))
        return item

    def list(self, *, signal_type: str | None = None, since: str | None = None,
             until: str | None = None, subject_id: str | None = None, limit: int = 1000) -> list[dict]:
        sql, params = "SELECT id,type,subject_id,value,ts,plugin_id FROM signals WHERE 1=1", []
        if signal_type:
            sql += " AND type=?"; params.append(signal_type)
        if since:
            sql += " AND ts>=?"; params.append(since)
        if until:
            sql += " AND ts<?"; params.append(until)
        if subject_id:
            sql += " AND subject_id=?"; params.append(subject_id)
        sql += " ORDER BY ts,id LIMIT ?"; params.append(int(limit))
        return self._all(sql, tuple(params))

    def delete_for_memory(self, memory_id: str) -> int:
        """Delete evidence signals that point at a memory (privacy cascade)."""
        cur = self._execute("DELETE FROM signals WHERE subject_id=?", (memory_id,))
        return int(cur.rowcount)

    def prune(self, *, now: str | None = None) -> int:
        anchor = datetime.fromisoformat((now or _now()).replace("Z", "+00:00"))
        cutoff = (anchor - timedelta(days=self.retention_days)).isoformat()
        cur = self._execute("DELETE FROM signals WHERE ts < ?", (cutoff,))
        return int(cur.rowcount)

    def summarize(self, *, since: str | None = None, limit: int = 1000) -> list[dict]:
        rows = self.list(since=since, limit=limit)
        counts: dict[tuple[str, str], int] = {}
        for row in rows:
            value = decode_value(row["value"])
            key = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, dict) else str(value)
            counts[(row["type"], key)] = counts.get((row["type"], key), 0) + 1
        return [{"type": typ, "value": json.loads(val) if val.startswith("{") else val, "count": count}
                for (typ, val), count in sorted(counts.items())]

    # Adapter-friendly names used by input modules.
    emit = record
    collect = record

# Compatibility names make the component convenient for source adapters.
SignalStore = SignalService
SignalCollector = SignalService

__all__ = ["RETENTION_DAYS", "SIGNAL_TYPES", "SignalCollector", "SignalService", "SignalStore", "decode_value"]
