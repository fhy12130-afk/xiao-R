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
import stat
import subprocess
import tempfile
import zipfile
import uuid
from contextlib import closing, contextmanager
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
        uri = db_path.absolute().as_uri()
        conn = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA schema_version").fetchone()
        except sqlite3.Error as exc:
            conn.close()
            # A read-only WAL database without an shm index may need to
            # create that index. mode=rw still forbids creating a missing DB.
            if "unable to open database file" not in str(exc).lower():
                raise
            conn = sqlite3.connect(uri + "?mode=rw", uri=True, timeout=5.0)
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


class _CorruptSource(MigrationError):
    """The source is damaged, as opposed to busy, inaccessible or full."""


def _private_temp(destination: Path) -> Path:
    fd, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    return Path(name)


def _check_backup_source(source_path: Path) -> None:
    try:
        source_report = integrity_check(source_path)
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        # sqlite_errorcode was added in 3.11. These are SQLite's canonical
        # CORRUPT/NOTADB messages on older supported Python versions.
        if code in (11, 26) or (not code and str(exc) in
                               ("database disk image is malformed", "file is not a database")):
            raise _CorruptSource(f"source database is damaged: {source_path}") from exc
        raise MigrationError(f"source database could not be checked: {source_path}") from exc
    if not source_report["ok"]:
        raise _CorruptSource(f"source database failed integrity check: {source_report}")


def _copy_verified(src: sqlite3.Connection, temp: Path) -> None:
    with closing(sqlite3.connect(temp)) as dst:
        src.backup(dst)
    try:
        report = integrity_check(temp)
    except sqlite3.DatabaseError as exc:
        raise MigrationError(f"backup could not be checked: {temp}") from exc
    if not report["ok"]:
        raise MigrationError(f"backup failed integrity check: {report}")


def backup_database(source: str | Path, destination: str | Path) -> Path:
    """Create an atomic SQLite backup and verify both source and result."""

    source_path = Path(source).expanduser()
    destination_path = Path(destination).expanduser()
    _check_backup_source(source_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temp = _private_temp(destination_path)
    try:
        with closing(connect(source_path)) as src:
            _checkpoint(src)
            _copy_verified(src, temp)
        os.replace(temp, destination_path)
        return destination_path
    finally:
        if temp.exists():
            temp.unlink()


def _check_abs_schema(path: Path) -> None:
    # Derive the required columns from the oldest supported ABS schema.
    # Pre-migration backups need not have a schema_migrations table.
    with closing(connect(path, readonly=True)) as actual, closing(sqlite3.connect(":memory:")) as base:
        _migration_1_base_schema(base)
        tables = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        actual_tables = {row[0] for row in actual.execute(tables)}
        for (table,) in base.execute(tables):
            if table not in actual_tables:
                raise MigrationError(f"backup is missing ABS table {table}")
            columns = f'PRAGMA table_info("{table}")'
            required = {row[1] for row in base.execute(columns)}
            missing = required - {row[1] for row in actual.execute(columns)}
            if missing:
                raise MigrationError(f"backup is missing ABS columns in {table}: {sorted(missing)}")


_SIDECARS = ("-wal", "-shm", "-journal")
RAW_SNAPSHOT_COMMENT = b"abs-lab pre-restore raw snapshot v1"


def _restore_files(path: Path) -> dict[Path, os.stat_result]:
    """Inspect the directory entries themselves, including dangling symlinks."""
    files = {}
    for suffix in ("", *_SIDECARS):
        candidate = Path(f"{path}{suffix}")
        try:
            entry = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise MigrationError(f"restore requires a single-link regular file: {candidate}")
        files[candidate] = entry
    return files


def _verify_restore_target(
    path: Path, original: dict[Path, os.stat_result],
) -> dict[Path, os.stat_result]:
    files = _restore_files(path)
    if path not in files and files:
        raise MigrationError("orphaned SQLite sidecars at restore destination")
    if (path in files) != (path in original):
        raise MigrationError(f"restore destination changed: {path}")
    # SQLite can create/remove sidecars on open/close. Any entry present
    # at both checks must still name the same file.
    for candidate in files.keys() & original.keys():
        if not os.path.samestat(files[candidate], original[candidate]):
            raise MigrationError(f"restore destination changed: {candidate}")
    return files


def _publish_snapshot(staged: Path, snapshot: Path) -> None:
    if _restore_files(snapshot):
        raise MigrationError(f"pre-restore snapshot path already exists: {snapshot}")
    # Never replace an entry created after the check.
    os.link(staged, snapshot)


@contextmanager
def _offline_target(path: Path, files: list[Path]):
    """Coordinate with SQLite byte-range locks during physical recovery."""
    if os.name == "nt":
        # Windows SQLite opens files without FILE_SHARE_DELETE. Replacing
        # the target below therefore also tests for open DB handles.
        yield None
        return

    import fcntl
    # Idle rollback-journal connections need not hold a byte-range lock.
    # Check for these as well, including handles from this process.
    lsof = shutil.which("lsof")
    if lsof:
        result = subprocess.run([lsof, "-nP", "-Fp", "--", *(str(p) for p in files)],
                                capture_output=True, timeout=10)
        if result.returncode != 1 or result.stdout or result.stderr:
            raise MigrationError("cannot confirm the damaged destination is offline")
    elif Path("/proc/self/fd").is_dir():
        targets = {(st.st_dev, st.st_ino) for st in (p.stat() for p in files)}
        for process in Path("/proc").iterdir():
            if not process.name.isdigit():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                for entry in (process / "fd").iterdir():
                    try:
                        info = entry.stat()
                    except FileNotFoundError:
                        continue
                    if (info.st_dev, info.st_ino) in targets:
                        raise MigrationError("damaged destination is open")
            except (FileNotFoundError, ProcessLookupError):
                continue
    else:
        raise MigrationError("cannot check for open database handles")
    with path.open("r+b") as stream:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield stream


def _restore_damaged(
    temp: Path, destination: Path, snapshot: Path, original: dict[Path, os.stat_result],
) -> None:
    def state():
        files = _verify_restore_target(destination, original)
        return {p: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) for p, st in files.items()}

    before = state()
    originals = list(before)
    with _offline_target(destination, originals) as main_file:
        if before != state():
            raise MigrationError("damaged database changed before snapshot")
        # A corrupt DB cannot be backed up through SQLite. Preserve its
        # bytes and journal together, including a potentially hot WAL.
        archive = _private_temp(temp)
        try:
            with zipfile.ZipFile(archive, "w") as raw:
                raw.comment = RAW_SNAPSHOT_COMMENT
                for path in originals:
                    if path == destination and main_file is not None:
                        # Closing any other fd for this inode would drop the
                        # process's POSIX record lock.
                        with raw.open(path.name, "w", force_zip64=True) as entry:
                            shutil.copyfileobj(main_file, entry)
                    else:
                        raw.write(path, path.name)
            with zipfile.ZipFile(archive) as raw:
                if raw.testzip() is not None:
                    raise MigrationError("raw pre-restore snapshot failed CRC verification")
            if before != state():
                raise MigrationError("damaged database changed during snapshot")
            _publish_snapshot(archive, snapshot.with_suffix(".zip"))
        finally:
            archive.unlink(missing_ok=True)

        if before != state():
            raise MigrationError("damaged database changed before replacement")
        moved = []
        try:
            # Keep the old files available for rollback until the replacement
            # is installed. No installed database ever sees stale WAL pages.
            for path in originals[1:]:
                saved = temp.parent / path.name
                os.replace(path, saved)
                moved.append((saved, path))
            os.replace(temp, destination)
        except BaseException:
            for saved, original_path in reversed(moved):
                os.replace(saved, original_path)
            raise
        for saved, _ in moved:
            saved.unlink()


def restore_database(backup: str | Path, destination: str | Path) -> Path:
    """Restore a verified backup atomically, then remove stale WAL sidecars."""

    backup_path = Path(backup).expanduser()
    destination_path = Path(destination).expanduser()
    original = _restore_files(destination_path)
    if original and destination_path not in original:
        raise MigrationError("orphaned SQLite sidecars at restore destination")
    try:
        report = integrity_check(backup_path)
    except sqlite3.DatabaseError as exc:
        raise MigrationError(f"backup could not be checked: {backup_path}") from exc
    if not report["ok"]:
        raise MigrationError(f"backup failed integrity check: {report}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    # SQLite opens journals by name. Keep all staging databases and their
    # sidecars in a private directory on the destination filesystem.
    with tempfile.TemporaryDirectory(dir=destination_path.parent) as staging:
        temp = _private_temp(Path(staging) / "restore")
        with closing(connect(backup_path, readonly=True)) as src:
            _copy_verified(src, temp)
        _check_abs_schema(temp)
        _verify_restore_target(destination_path, original)
        if not original:
            # Atomically install only if the target is still absent.
            os.link(temp, destination_path)
            return destination_path

        snapshot = destination_path.with_name(
            f"{destination_path.name}.pre-restore-{uuid.uuid4().hex}.sqlite3"
        )
        if _restore_files(snapshot):
            raise MigrationError(f"pre-restore snapshot path already exists: {snapshot}")
        try:
            _check_backup_source(destination_path)
        except _CorruptSource:
            _restore_damaged(temp, destination_path, snapshot, original)
            return destination_path

        # Take the snapshot and restore through the same live handle. mode=rw
        # cannot create a replacement DB, and opening it runs no write PRAGMAs.
        with closing(connect(temp, readonly=True)) as src:
            _verify_restore_target(destination_path, original)
            uri = destination_path.absolute().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True)) as dst:
                _verify_restore_target(destination_path, original)
                staged_snapshot = _private_temp(Path(staging) / "snapshot")
                _copy_verified(dst, staged_snapshot)
                pinned = _verify_restore_target(destination_path, original)
                snapshot_entry = staged_snapshot.lstat()
                _publish_snapshot(staged_snapshot, snapshot)
                staged_snapshot.unlink()
                _verify_restore_target(snapshot, {snapshot: snapshot_entry})
                if _verify_restore_target(destination_path, pinned).keys() != pinned.keys():
                    raise MigrationError("SQLite sidecars changed before restore")
                src.backup(dst)
        return destination_path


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
