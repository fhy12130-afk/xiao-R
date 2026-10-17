"""M1 migration, backup, and single-writer smoke tests."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from core.db import AsyncSQLiteWriter
from core.migrations import (
    backup_database,
    connect,
    current_version,
    integrity_check,
    migrate,
    restore_database,
)


def test_migrate_legacy_database_preserves_rows_and_enables_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE memories(
          handle INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
          kind TEXT NOT NULL, category TEXT NOT NULL, title TEXT NOT NULL,
          content TEXT NOT NULL, obj TEXT, domains TEXT NOT NULL DEFAULT '[]',
          sensitivity TEXT NOT NULL DEFAULT 'normal', status TEXT NOT NULL,
          counterpart TEXT, direction TEXT, due_at TEXT,
          due_has_time INTEGER NOT NULL DEFAULT 0, recurrence TEXT,
          source_context_id TEXT NOT NULL, confidence REAL NOT NULL,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, confirmed_at TEXT
        );
        INSERT INTO settings(key, value) VALUES ('legacy', 'yes');
        INSERT INTO memories(id, kind, category, title, content, status,
          source_context_id, confidence, created_at, updated_at)
          VALUES ('m1', 'fact', 'fact', 'title', 'body', 'active',
          'ctx1', 1.0, '2026-01-01', '2026-01-01');
        """
    )
    conn.commit()
    conn.close()

    assert migrate(db_path) == 4
    report = integrity_check(db_path)
    assert report["ok"] is True

    conn = connect(db_path, readonly=True)
    try:
        assert current_version(conn) == 4
        assert conn.execute("SELECT value FROM settings WHERE key='legacy'").fetchone()[0] == "yes"
        assert conn.execute("SELECT content FROM memories WHERE id='m1'").fetchone()[0] == "body"
        assert conn.execute("SELECT vault_hash FROM memories WHERE id='m1'").fetchone()[0] is None
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_backup_restore_roundtrip(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    restored = tmp_path / "restored.sqlite3"
    migrate(source)
    conn = connect(source)
    conn.execute("INSERT INTO settings(key, value) VALUES ('answer', '42')")
    conn.commit()
    conn.close()

    backup_database(source, backup)
    restore_database(backup, restored)
    assert integrity_check(backup)["ok"] is True
    assert integrity_check(restored)["ok"] is True
    conn = connect(restored, readonly=True)
    try:
        assert conn.execute("SELECT value FROM settings WHERE key='answer'").fetchone()[0] == "42"
    finally:
        conn.close()


def test_cli_restore_does_not_open_core_before_replacing_database(tmp_path: Path, monkeypatch) -> None:
    """Restoring while Core owns a connection used to lose the restored rows."""
    source = tmp_path / "source.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    destination = tmp_path / "abs.sqlite3"
    migrate(source)
    conn = connect(source)
    conn.execute("INSERT INTO settings(key, value) VALUES ('answer', 'from-backup')")
    conn.commit()
    conn.close()
    backup_database(source, backup)
    migrate(destination)
    conn = connect(destination)
    conn.execute("INSERT INTO settings(key, value) VALUES ('answer', 'old')")
    conn.commit()
    conn.close()

    from abs_lab import cli
    monkeypatch.setattr(cli, "Core", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("restore must not open Core")))
    assert cli.main(["--data-dir", str(tmp_path), "restore", str(backup)]) == 0

    conn = connect(destination, readonly=True)
    try:
        assert conn.execute("SELECT value FROM settings WHERE key='answer'").fetchone()[0] == "from-backup"
    finally:
        conn.close()


def test_async_writer_serializes_concurrent_writes(tmp_path: Path) -> None:
    async def scenario() -> int:
        writer = AsyncSQLiteWriter(tmp_path / "writer.sqlite3", queue_size=8)
        async with writer:
            async def write(index: int) -> None:
                await writer.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?)",
                    (f"k{index}", str(index)),
                )

            await asyncio.gather(*(write(index) for index in range(200)))
            return await writer.read(
                lambda conn: conn.execute(
                    "SELECT COUNT(*) FROM settings WHERE key LIKE 'k%'"
                ).fetchone()[0]
            )

    assert asyncio.run(scenario()) == 200
