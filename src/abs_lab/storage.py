"""SQLite 存储。SQLite 是唯一的真实数据源，Markdown 只是给人看的镜像。"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS context_items (
  id TEXT PRIMARY KEY, modality TEXT NOT NULL, source_type TEXT NOT NULL,
  source_name TEXT, timestamp TEXT NOT NULL, content TEXT NOT NULL,
  structured_fields TEXT NOT NULL DEFAULT '{}', source_ref TEXT, tags TEXT NOT NULL DEFAULT '[]',
  confidence REAL NOT NULL DEFAULT 1.0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
  handle INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
  obj TEXT, domains TEXT NOT NULL DEFAULT '[]', sensitivity TEXT NOT NULL DEFAULT 'normal',
  status TEXT NOT NULL, counterpart TEXT, direction TEXT, due_at TEXT,
  due_has_time INTEGER NOT NULL DEFAULT 0, recurrence TEXT, source_context_id TEXT NOT NULL,
  confidence REAL NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, confirmed_at TEXT,
  vault_hash TEXT
);
CREATE TABLE IF NOT EXISTS reminders (
  id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, kind TEXT NOT NULL, fire_at TEXT NOT NULL,
  status TEXT NOT NULL, reason TEXT NOT NULL, fired_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS care_decisions (
  id TEXT PRIMARY KEY, trigger TEXT NOT NULL, outcome TEXT NOT NULL,
  memory_ids TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL, context_id TEXT,
  created_at TEXT NOT NULL, reaction TEXT
);
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY, action_type TEXT NOT NULL, task_desc TEXT NOT NULL,
  params TEXT NOT NULL DEFAULT '{}', risk_level TEXT NOT NULL, status TEXT NOT NULL,
  requested_by TEXT NOT NULL, result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, event TEXT NOT NULL,
  ref_id TEXT, detail TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_rem_fire ON reminders(status, fire_at);
"""

SCHEMA_VERSION = "2"

DEFAULT_SETTINGS = {
    "proactivity": "standard",  # quiet / standard / active，见 care.py
    "persona": "butler",
    "channel_private": "true",  # 当前通道是否只有用户本人能看到
    "llm_share_sensitive": "false",  # 敏感记忆默认不发给云端模型
}

_JSON_COLUMNS = {"structured_fields", "source_ref", "tags", "domains", "memory_ids", "params", "result"}


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Store:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA busy_timeout = 5000")
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
            self.conn.executescript(SCHEMA)
            try:
                # M1 的显式迁移器兼容旧数据库；保留下面的 _migrate 作为
                # 极简安装回退，避免 v0.2 数据因缺少新包而无法打开。
                from core.migrations import migrate
                migrate(self.conn)
            except ImportError:
                self._migrate()
            for key, value in DEFAULT_SETTINGS.items():
                self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value))
            self.conn.commit()

    def _migrate(self) -> None:
        """原地升级 v0.1 的数据库，不丢数据。每一步都可以重复执行。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(memories)")}
        if "vault_hash" not in cols:
            self.conn.execute("ALTER TABLE memories ADD COLUMN vault_hash TEXT")
        self.conn.execute("INSERT INTO settings(key, value) VALUES ('schema_version', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (SCHEMA_VERSION,))

    @staticmethod
    def _row(row: sqlite3.Row | None, json_detail: bool = False) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        for key, value in data.items():
            if key in _JSON_COLUMNS or (json_detail and key == "detail"):
                data[key] = json.loads(value) if value else None
        if "due_has_time" in data:
            data["due_has_time"] = bool(data["due_has_time"])
        return data

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [self._row(r, json_detail="audit_log" in sql) for r in rows]

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return self._row(row, json_detail="audit_log" in sql)

    def get_setting(self, key: str) -> str:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else DEFAULT_SETTINGS.get(key, "")

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def audit(self, ts: str, event: str, ref_id: str | None = None, **detail: Any) -> None:
        """审计日志只记 id 和动作，不记记忆正文，避免删除后正文还留在日志里。"""
        self.execute("INSERT INTO audit_log(ts, event, ref_id, detail) VALUES (?, ?, ?, ?)",
                     (ts, event, ref_id, json.dumps(detail, ensure_ascii=False)))
