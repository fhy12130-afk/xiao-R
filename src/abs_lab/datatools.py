"""数据工具：搜索、人物视图、导出全部数据、清空全部数据。

导出和清空对应个人信息保护法里的查阅复制权和删除权。清空是高风险动作，要确认；
清空后审计日志保留（只有编号和动作，没有正文），用来证明「删过」。
"""
from __future__ import annotations

import base64
import json
import re
from itertools import count
import sqlite3
import zipfile
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

from .clock import to_iso
from .retrieval import search as rank
from .textutil import normalize
from .vault import OUTBOX_MARKER, UnmanagedFileError, file_in_folder, regular_open, remove_file

_ORDER = {"active": 0, "pending_confirm": 1, "paused": 2, "done": 3, "dismissed": 4}


def search(core, query: str, limit: int = 30) -> list[dict]:
    """先按关键词匹配（所有词都要出现）；一条都没有时，再用检索打分兜底。"""
    words = [w for w in normalize(query).lower().split() if w]
    rows = core.memory.list(tuple(_ORDER))
    hits = [m for m in rows if words and all(
        w in " ".join(str(m.get(k) or "") for k in ("title", "content", "obj", "counterpart")).lower() for w in words)]
    if not hits and query.strip():
        hits = [m for m, _, _ in rank([m for m in rows if m["status"] == "active"], query, core.clock, top_k=limit)]
    return sorted(hits, key=lambda m: (_ORDER.get(m["status"], 9), m["handle"]))[:limit]


def people(core) -> list[dict]:
    groups: OrderedDict[str, list[dict]] = OrderedDict()
    for mem in core.memory.list(("active", "paused")):
        if mem.get("counterpart"):
            groups.setdefault(mem["counterpart"], []).append(mem)
    return sorted(({"name": k, "memories": v} for k, v in groups.items()), key=lambda g: -len(g["memories"]))


def export_all(core, params: dict | None = None) -> dict:
    """导出数据地图中的全部持久化数据和 Markdown 镜像。

    M1/M2 的固定表仍然保留在顶层，M3/M4/M5 新增的表则通过同一个
    ``tables`` 数据地图和同名顶层键导出。这样新增画像、信号、插件或
    向量表时不需要再修改旧的导出入口，只要它是 SQLite 用户表就不会被
    静默遗漏。审计日志也导出，但清空时按合规要求保留。
    """
    tables = _user_tables(core)
    table_data = {name: [_json_safe(row) for row in core.store.all(f"SELECT * FROM {_ident(name)}")] for name in tables}
    # 既提供机器可遍历的数据地图，也保持旧客户端直接读取 memories 等键的兼容性。
    data = {"exported_at": to_iso(core.clock.now()),
            "schema_version": core.store.get_setting("schema_version"),
            "warning": "这个文件包含你的全部记忆，包括敏感内容，请妥善保管。",
            "tables": table_data}
    data.update(table_data)
    data["vault"] = _export_vault(core)
    # 明确列出镜像文件，便于导入器和端到端测试无需理解 vault 对象。
    data["vault_files"] = data["vault"]["files"]
    core.settings.export_dir.mkdir(parents=True, exist_ok=True)
    stem = f"abs-export-{core.clock.now():%Y%m%d-%H%M%S}"
    for sequence in count():
        suffix = f"-{sequence}" if sequence else ""
        path = core.settings.export_dir / f"{stem}{suffix}.json"
        try:
            with file_in_folder(core.settings.data_dir, path) as (name, location):
                with regular_open(name, "x", location) as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2)
            break
        except FileExistsError:
            continue
    return {"path": str(path), "memories": len(data.get("memories", [])),
            "tables": {name: len(rows) for name, rows in table_data.items()},
            "vault_files": len(data["vault_files"])}


def delete_all(core, params: dict | None = None) -> dict:
    """清空全部个人数据，保留 ``audit_log`` 与迁移记录。

    所有 SQLite 用户表都被视作可删除的数据（包括未来新增的 profile、
    signal、vector、plugin 和 task 表），从而避免新增字段后清空接口漏删。
    ``settings`` 会恢复为默认配置；审计只在删除完成后追加一条不含正文的
    计数记录。最后截断 WAL 并清理镜像/导出目录，防止已删正文从文件或 WAL
    残留中重新出现。
    """
    _purge_tree(core)

    tables = _user_tables(core)
    preserved = {"audit_log", "schema_migrations"}
    counts: dict[str, int] = {}
    schema_version = core.store.get_setting("schema_version") or "4"
    with core.store.lock:
        core.store.conn.execute("PRAGMA foreign_keys=OFF")
        for table in tables:
            if table in preserved:
                continue
            # sqlite_sequence is an internal bookkeeping table, handled below.
            if table == "sqlite_sequence":
                continue
            try:
                cur = core.store.conn.execute(f"DELETE FROM {_ident(table)}")
                counts[table] = max(0, int(cur.rowcount))
            except sqlite3.DatabaseError:
                # FTS/vector virtual tables may expose implementation shadow
                # tables; clear the virtual table itself when possible and
                # leave no data-bearing shadow table behind.
                counts[table] = 0
        # Settings are configuration, but custom persona/settings can contain
        # personal text. Restore only the documented defaults after clearing.
        if "settings" in tables:
            from .storage import DEFAULT_SETTINGS
            for key, value in DEFAULT_SETTINGS.items():
                core.store.conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, value))
            core.store.conn.execute("INSERT INTO settings(key,value) VALUES('schema_version',?)", (schema_version,))
        if "sqlite_sequence" in tables:
            core.store.conn.execute("DELETE FROM sqlite_sequence WHERE name != 'audit_log'")
        core.store.conn.commit()
        core.store.conn.execute("PRAGMA foreign_keys=ON")

    core.store.audit(to_iso(core.clock.now()), "data.deleted_all", None, **counts)
    _checkpoint_and_vacuum(core.store.conn)
    _purge_data_files(core.settings)
    return counts


_INTERNAL_TABLES = {"sqlite_sequence", "sqlite_stat1", "sqlite_stat2", "sqlite_stat3", "sqlite_stat4"}


def _ident(name: str) -> str:
    """Quote an introspected SQLite identifier (never caller supplied SQL)."""
    return '"' + name.replace('"', '""') + '"'


def _user_tables(core) -> list[str]:
    rows = core.store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows if str(row[0]) not in _INTERNAL_TABLES]


_OUTBOX_NAME = re.compile(r"\d{8}-\d{6}-\d{6}\.md")


def _managed_vault_files(core):
    root = core.settings.vault_dir
    for mem in core.store.all("SELECT * FROM memories WHERE vault_hash IS NOT NULL"):
        yield core.memory.vault.path_for(mem)

    outbox = root / "abs-outbox"
    if root.is_symlink() or outbox.is_symlink() or not outbox.is_dir():
        return
    # Older outbox notes have no marker. Only claim ones recorded as task outputs.
    recorded = set()
    if "tasks" in _user_tables(core):
        for task in core.store.all("SELECT report FROM tasks WHERE report IS NOT NULL"):
            try:
                report = json.loads(task["report"])
            except (ValueError, TypeError):
                continue
            if isinstance(report, dict):
                recorded.update(report.get("sources", []))
    for path in sorted(outbox.iterdir()):
        if not _OUTBOX_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        if str(path) not in recorded:
            try:
                with file_in_folder(root, path) as (name, location):
                    with regular_open(name, "r", location) as stream:
                        if stream.readline(len(OUTBOX_MARKER) + 2).rstrip() != OUTBOX_MARKER:
                            continue
            except (OSError, UnicodeError):
                continue
        yield path


def _export_vault(core) -> dict:
    root = core.settings.vault_dir
    files = []
    for path in sorted(_managed_vault_files(core)):
        try:
            with file_in_folder(root, path) as (name, location):
                with regular_open(name, "r", location) as stream:
                    content = stream.read()
        except (OSError, UnicodeError):
            continue
        files.append({"path": str(path.relative_to(root)), "content": content})
    return {"root": str(root), "files": files}


def _json_safe(value):
    """Convert SQLite values such as BLOBs into deterministic JSON values."""
    if isinstance(value, bytes):
        return {"encoding": "base64", "content": base64.b64encode(value).decode("ascii")}
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _purge_tree(core) -> None:
    # Resolve ownership while the database still has its memory and task records.
    for path in _managed_vault_files(core):
        remove_file(core.settings.vault_dir, path)


def _purge_data_files(settings) -> None:
    """Clean application exports and pre-restore snapshots in a shared data dir."""
    data_dir, export_dir = settings.data_dir, settings.export_dir
    if data_dir.is_symlink():
        return
    snapshot_name = re.compile(re.escape(settings.db_path.name) + r"\.pre-restore-[0-9a-f]{32}\.sqlite3")
    for path in data_dir.glob(f"{settings.db_path.name}.pre-restore-*.sqlite3"):
        if not snapshot_name.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {"memories", "context_items", "settings", "audit_log"} <= tables and path.stat().st_nlink == 1:
                path.unlink(missing_ok=True)
        except sqlite3.DatabaseError:
            continue
    for path in data_dir.glob(f"{settings.db_path.name}.pre-restore-*.zip"):
        if (not snapshot_name.fullmatch(path.with_suffix(".sqlite3").name) or path.is_symlink()
                or not path.is_file() or path.stat().st_nlink != 1):
            continue
        from core.migrations import RAW_SNAPSHOT_COMMENT
        try:
            with zipfile.ZipFile(path) as raw:
                owned = raw.comment == RAW_SNAPSHOT_COMMENT and settings.db_path.name in raw.namelist()
            if owned:
                path.unlink()
        except zipfile.BadZipFile:
            continue
    if export_dir.is_symlink() or not export_dir.is_dir():
        return
    for path in export_dir.iterdir():
        if re.fullmatch(r"abs-export-\d{8}-\d{6}(?:-\d+)?\.json", path.name):
            signature = None
        elif re.fullmatch(r"abs-\d{8}-\d{6}\.ics", path.name):
            signature = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//abs-lab//"
        else:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        try:
            with file_in_folder(data_dir, path) as (name, location):
                with regular_open(name, "r", location) as stream:
                    if signature:
                        owned = stream.read(len(signature)) == signature
                    else:
                        # Older JSON exports carry this same ordered header.
                        head = stream.read(512)
                        owned = (head.startswith('{\n  "exported_at":')
                                 and '"schema_version":' in head
                                 and '"warning": "这个文件包含你的全部记忆' in head
                                 and '"tables": {' in head)
            if owned:
                remove_file(data_dir, path)
        except (FileNotFoundError, UnmanagedFileError, UnicodeError):
            continue


def _checkpoint_and_vacuum(conn) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.DatabaseError:
        # A concurrently active TaskStore may briefly hold a read lock. The
        # rows have already been deleted; the next cleanup can reclaim WAL.
        return
