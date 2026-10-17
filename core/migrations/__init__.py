"""Versioned SQLite migrations and backup/restore helpers for M1.

The v0.2 application grew its schema through an inline ``_migrate`` method.
M1 gives that schema a small, explicit migration runner.  Migrations are
idempotent and deliberately use only the Python standard library so the
storage foundation can be used before the rest of the new ``core`` package is
installed.

The public entry point is :func:`migrate`.  It enables WAL before applying
migrations and records completed versions in ``schema_migrations``.  Existing
v0.1/v0.2 databases are accepted: every migration uses ``IF NOT EXISTS`` (or a
column probe) and therefore upgrades in place without copying or rewriting
existing rows.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable


class MigrationError(RuntimeError):
    """Raised when a migration or database safety check fails."""


@dataclass(frozen=True)
class Migration:
    """One ordered schema change."""

    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """Open a configured SQLite connection.

    ``readonly`` uses SQLite's URI mode and never creates a missing file.  For
    writable connections WAL and a finite busy timeout are enabled on every
    connection.  ``busy_timeout`` is still useful for readers that briefly
    overlap the single writer while a WAL checkpoint is in progress.
    """

    db_path = Path(path).expanduser()
    if readonly:
        if not db_path.exists():
            raise FileNotFoundError(db_path)
        # Keep the literal POSIX path here: resolving /var through macOS's
        # /private symlink can make SQLite look for WAL sidecars at a second
        # path.  Windows needs a proper file URI because drive-letter paths
        # contain backslashes and a colon.
        uri_path = db_path.resolve().as_uri() if os.name == "nt" else f"file:{db_path}"
        uri = f"{uri_path}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            # Opening a WAL file can succeed, but the first schema read may
            # fail when the copied database has no ``-shm`` sidecar.  Probe it
            # now so callers never receive a half-open read-only connection.
            conn.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError as exc:
            # A WAL database copied by sqlite3.Connection.backup may not have
            # a sibling ``-shm`` file yet.  SQLite cannot open that file in
            # URI read-only mode because it would need to create the shared
            # memory index.  Fall back to a normal connection with
            # ``query_only``: no writes are permitted, while the check remains
            # usable for backups and restores.
            if "unable to open database file" not in str(exc).lower():
                raise
            try:
                conn.close()
            except UnboundLocalError:
                pass
            conn = sqlite3.connect(db_path, timeout=5.0)
            conn.execute("PRAGMA query_only = ON")
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    if not readonly:
        # journal_mode is persistent and returns the resulting mode.  Do not
        # fail merely because a read-only connection is open; SQLite will
        # retry under busy_timeout and callers receive a useful error then.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _execute_script(conn: sqlite3.Connection, script: str) -> None:
    """Execute a schema script without sqlite3.executescript's implicit COMMIT.

    ``executescript`` commits any open transaction before running, which made
    a failed migration leave half of its DDL applied.  The migration runner
    owns the transaction, so feed complete statements to ``execute`` instead.
    """
    statement = ""
    for line in script.splitlines():
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            if statement.strip():
                conn.execute(statement)
            statement = ""
    if statement.strip():
        conn.execute(statement)


def _migration_1_base_schema(conn: sqlite3.Connection) -> None:
    """Materialise the v0.2 schema when opening a fresh M1 database."""

    _execute_script(conn,
        """
        CREATE TABLE IF NOT EXISTS context_items (
          id TEXT PRIMARY KEY, modality TEXT NOT NULL, source_type TEXT NOT NULL,
          source_name TEXT, timestamp TEXT NOT NULL, content TEXT NOT NULL,
          structured_fields TEXT NOT NULL DEFAULT '{}', source_ref TEXT,
          tags TEXT NOT NULL DEFAULT '[]', confidence REAL NOT NULL DEFAULT 1.0,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memories (
          handle INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
          kind TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL,
          content TEXT NOT NULL, obj TEXT, domains TEXT NOT NULL DEFAULT '[]',
          sensitivity TEXT NOT NULL DEFAULT 'normal', status TEXT NOT NULL,
          counterpart TEXT, direction TEXT, due_at TEXT,
          due_has_time INTEGER NOT NULL DEFAULT 0, recurrence TEXT,
          source_context_id TEXT NOT NULL, confidence REAL NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, confirmed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS reminders (
          id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, kind TEXT NOT NULL,
          fire_at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
          fired_at TEXT, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS care_decisions (
          id TEXT PRIMARY KEY, trigger TEXT NOT NULL, outcome TEXT NOT NULL,
          memory_ids TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL,
          context_id TEXT, created_at TEXT NOT NULL, reaction TEXT
        );
        CREATE TABLE IF NOT EXISTS actions (
          id TEXT PRIMARY KEY, action_type TEXT NOT NULL, task_desc TEXT NOT NULL,
          params TEXT NOT NULL DEFAULT '{}', risk_level TEXT NOT NULL,
          status TEXT NOT NULL, requested_by TEXT NOT NULL, result TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, event TEXT NOT NULL,
          ref_id TEXT, detail TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS settings (
          key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_mem_status ON memories(status);
        CREATE INDEX IF NOT EXISTS idx_rem_fire ON reminders(status, fire_at);
        """
    )


def _migration_2_legacy_columns(conn: sqlite3.Connection) -> None:
    """Add columns that v0.2 added inline, preserving old rows."""

    _ensure_column(conn, "memories", "vault_hash", "TEXT")
    conn.execute(
        "INSERT INTO settings(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("2",),
    )


def _migration_3_m1_indexes(conn: sqlite3.Connection) -> None:
    """Indexes used by the M1 writer, backup checks, and inbox queries."""

    _execute_script(conn,
        """
        CREATE INDEX IF NOT EXISTS idx_context_timestamp ON context_items(timestamp);
        CREATE INDEX IF NOT EXISTS idx_context_source ON context_items(source_type, source_name);
        CREATE INDEX IF NOT EXISTS idx_memory_updated ON memories(updated_at);
        CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
        CREATE TABLE IF NOT EXISTS event_log (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
          type TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL,
          sensitive INTEGER NOT NULL DEFAULT 0, source_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_event_created ON event_log(created_at);
        """
    )


def _migration_4_m3_plugin_ingest(conn: sqlite3.Connection) -> None:
    """M3 source provenance, retention, dedupe and plugin grants."""
    for table, column, definition in (
        ("context_items", "plugin_id", "TEXT NOT NULL DEFAULT 'builtin.chat'"),
        ("context_items", "trust", "TEXT NOT NULL DEFAULT 'trusted'"),
        ("context_items", "author", "TEXT NOT NULL DEFAULT 'self'"),
        ("context_items", "retain_until", "TEXT"),
        ("context_items", "content_hash", "TEXT"),
        ("memories", "origin", "TEXT NOT NULL DEFAULT 'chat'"),
        ("memories", "plugin_id", "TEXT"),
        ("memories", "reason", "TEXT NOT NULL DEFAULT ''"),
        ("memories", "evidence_ids", "TEXT NOT NULL DEFAULT '[]'"),
        ("memories", "dedupe_key", "TEXT NOT NULL DEFAULT ''"),
        ("memories", "updates_memory_id", "TEXT"),
        ("memories", "expires_at", "TEXT"),
    ):
        _ensure_column(conn, table, column, definition)
    _execute_script(conn,
        """
        DROP INDEX IF EXISTS idx_context_content_ref;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_context_content_ref ON context_items(plugin_id, content_hash, source_ref);
        CREATE INDEX IF NOT EXISTS idx_context_retain ON context_items(retain_until);
        CREATE INDEX IF NOT EXISTS idx_memory_dedupe ON memories(dedupe_key, created_at);
        CREATE INDEX IF NOT EXISTS idx_memory_origin ON memories(origin, plugin_id);
        CREATE TABLE IF NOT EXISTS signals (
          id TEXT PRIMARY KEY, type TEXT NOT NULL, subject_id TEXT,
          value TEXT NOT NULL, ts TEXT NOT NULL, plugin_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts);
        CREATE INDEX IF NOT EXISTS idx_signals_subject ON signals(subject_id);
        CREATE INDEX IF NOT EXISTS idx_signals_type_ts ON signals(type, ts);
        CREATE TABLE IF NOT EXISTS profile_traits (
          id TEXT PRIMARY KEY, domain TEXT NOT NULL, key TEXT NOT NULL,
          value TEXT NOT NULL, statement TEXT NOT NULL, origin TEXT NOT NULL,
          status TEXT NOT NULL, confidence REAL NOT NULL,
          evidence_ids TEXT NOT NULL DEFAULT '[]', applies_to TEXT NOT NULL DEFAULT '[]',
          sensitive INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL,
          last_seen TEXT NOT NULL, half_life_days REAL NOT NULL DEFAULT 30
        );
        CREATE INDEX IF NOT EXISTS idx_profile_status ON profile_traits(status);
        CREATE INDEX IF NOT EXISTS idx_profile_domain ON profile_traits(domain,key);
        CREATE TABLE IF NOT EXISTS plugin_grants (
          plugin_id TEXT PRIMARY KEY, manifest_sha256 TEXT NOT NULL, granted TEXT NOT NULL,
          granted_at TEXT NOT NULL, revoked_at TEXT
        );
        CREATE TABLE IF NOT EXISTS plugin_cursors (
          plugin_id TEXT PRIMARY KEY, cursor TEXT, updated_at TEXT NOT NULL, invalid_count INTEGER NOT NULL DEFAULT 0,
          duplicate_count INTEGER NOT NULL DEFAULT 0
        );
        -- M4 task execution tables are additive to the M3 migration so a
        -- freshly opened Core database is ready before TaskStore is created.
        CREATE TABLE IF NOT EXISTS tasks (
          id TEXT PRIMARY KEY, request TEXT NOT NULL, context_id TEXT NOT NULL,
          complexity TEXT NOT NULL, status TEXT NOT NULL, plan TEXT, report TEXT,
          budget TEXT NOT NULL, spent TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subtasks (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
          payload TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS task_tool_calls (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, subtask_id TEXT NOT NULL,
          tool TEXT NOT NULL, args_digest TEXT NOT NULL, risk TEXT NOT NULL,
          approval_id TEXT, idempotency_key TEXT UNIQUE NOT NULL, outcome TEXT NOT NULL,
          ms REAL NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
        CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id);
        """
    )
    conn.execute("INSERT INTO settings(key, value) VALUES ('schema_version', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("4",))


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "base_schema", _migration_1_base_schema),
    Migration(2, "legacy_columns", _migration_2_legacy_columns),
    Migration(3, "m1_indexes", _migration_3_m1_indexes),
    Migration(4, "m3_plugin_ingest", _migration_4_m3_plugin_ingest),
)


def _ensure_migration_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          applied_at TEXT NOT NULL
        )
        """
    )


def current_version(conn: sqlite3.Connection) -> int:
    """Return the highest recorded migration, or zero for a new database."""

    _ensure_migration_table(conn)
    row = conn.execute("SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations").fetchone()
    return int(row["version"] if row else 0)


def migrate(
    path_or_connection: str | Path | sqlite3.Connection,
    migrations: Iterable[Migration] = MIGRATIONS,
) -> int:
    """Apply pending migrations and return the resulting schema version.

    A caller may pass an existing connection (the async writer does this to
    keep one connection in its worker) or a path.  Each migration is committed
    independently, so a failed migration leaves earlier versions durable and
    can be retried safely after the bug is fixed.
    """

    owns_connection = not isinstance(path_or_connection, sqlite3.Connection)
    conn = connect(path_or_connection) if owns_connection else path_or_connection
    try:
        # WAL must be enabled before migrations and before any writer starts.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _ensure_migration_table(conn)
        conn.commit()
        known = sorted(migrations, key=lambda item: item.version)
        recorded = current_version(conn)
        for migration in known:
            if migration.version <= recorded:
                continue
            if migration.version != recorded + 1:
                raise MigrationError(
                    f"missing migration between {recorded} and {migration.version}"
                )
            try:
                conn.execute("BEGIN")
                migration.apply(conn)
                conn.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (migration.version, migration.name, utc_now()),
                )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                raise MigrationError(
                    f"migration {migration.version} ({migration.name}) failed"
                ) from exc
            recorded = migration.version
        return recorded
    finally:
        if owns_connection:
            conn.close()


def integrity_check(path: str | Path) -> dict[str, object]:
    """Run SQLite's full integrity check and return a machine-readable report."""

    db_path = Path(path).expanduser()
    conn = connect(db_path, readonly=True)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        messages = [str(row[0]) for row in rows]
        ok = messages == ["ok"]
        foreign_keys = [str(row[0]) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
        return {
            "path": str(db_path),
            "ok": ok and not foreign_keys,
            "integrity_check": messages,
            "foreign_key_errors": foreign_keys,
        }
    finally:
        conn.close()


def _checkpoint(conn: sqlite3.Connection) -> None:
    # A passive checkpoint is safe when another process is reading.  TRUNCATE
    # is attempted only after the copy is complete, and a busy result is not a
    # reason to reject an otherwise valid backup.
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def backup_database(source: str | Path, destination: str | Path) -> Path:
    """Create an atomic SQLite backup and verify both source and result."""

    source_path = Path(source).expanduser()
    destination_path = Path(destination).expanduser()
    try:
        source_report = integrity_check(source_path)
    except sqlite3.DatabaseError as exc:
        raise MigrationError(f"source database could not be checked: {source_path}") from exc
    if not source_report["ok"]:
        raise MigrationError(f"source database failed integrity check: {source_report}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temp = destination_path.with_name(
        f".{destination_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        src = connect(source_path)
        try:
            _checkpoint(src)
            dst = sqlite3.connect(temp)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        try:
            report = integrity_check(temp)
        except sqlite3.DatabaseError as exc:
            raise MigrationError(f"backup could not be checked: {temp}") from exc
        if not report["ok"]:
            raise MigrationError(f"backup failed integrity check: {report}")
        os.replace(temp, destination_path)
        return destination_path
    finally:
        if temp.exists():
            temp.unlink()


def restore_database(backup: str | Path, destination: str | Path) -> Path:
    """Restore a verified backup atomically, then remove stale WAL sidecars."""

    backup_path = Path(backup).expanduser()
    destination_path = Path(destination).expanduser()
    try:
        report = integrity_check(backup_path)
    except sqlite3.DatabaseError as exc:
        raise MigrationError(f"backup could not be checked: {backup_path}") from exc
    if not report["ok"]:
        raise MigrationError(f"backup failed integrity check: {report}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temp = destination_path.with_name(
        f".{destination_path.name}.{os.getpid()}.{uuid.uuid4().hex}.restore"
    )
    try:
        src = connect(backup_path, readonly=True)
        try:
            dst = sqlite3.connect(temp)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        try:
            restored = integrity_check(temp)
        except sqlite3.DatabaseError as exc:
            raise MigrationError(f"restored database could not be checked: {temp}") from exc
        if not restored["ok"]:
            raise MigrationError(f"restored database failed integrity check: {restored}")
        os.replace(temp, destination_path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{destination_path}{suffix}")
            sidecar.unlink(missing_ok=True)
        return destination_path
    finally:
        if temp.exists():
            temp.unlink()


__all__ = [
    "MIGRATIONS",
    "Migration",
    "MigrationError",
    "backup_database",
    "connect",
    "current_version",
    "integrity_check",
    "migrate",
    "restore_database",
]
