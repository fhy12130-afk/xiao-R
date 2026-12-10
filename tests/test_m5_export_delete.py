"""E5.3.3 end-to-end coverage for the data map export and clear operation."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from abs_lab.config import Settings
from abs_lab.core import Core
from conftest import confirm
from core.tasks.tools import build_builtin_tools

from abs_lab.datatools import delete_all, export_all


@pytest.fixture
def external_vault(tmp_path, clock):
    settings = Settings(data_dir=tmp_path / "data", vault_override=str(tmp_path / "My Obsidian"), offline=True)
    return Core(settings, clock)


def _mixed_vault(core):
    mirror = core.memory.vault.path_for(confirm(core, "我答应小王周五前把报告发给他"))
    link = core.memory.vault.path_for(confirm(core, "记住：我喜欢柠檬茶"))
    own_note = mirror.parent / "读书笔记.md"
    own_note.write_text("自己的笔记", encoding="utf-8")
    attachment = core.settings.vault_dir / "附件" / "图像.bin"
    attachment.parent.mkdir()
    attachment.write_bytes(bytes(range(256)))
    link.unlink()
    link.symlink_to(own_note)
    outbox_note = Path(build_builtin_tools(core)["note.append"].handler(content="任务结果")["sources"][0])
    user_outbox = outbox_note.with_name("20260101-111111-111111.md")
    user_outbox.write_text("另一款应用的记录", encoding="utf-8")
    return mirror, outbox_note, own_note, attachment, user_outbox, link


def _seed_future_tables(core):
    """Simulate M5 profile/signal/vector/plugin tables on an M4 database."""
    core.store.conn.executescript(
        """
        INSERT INTO profile_traits(id,domain,key,value,statement,origin,status,confidence,evidence_ids,applies_to,sensitive,first_seen,last_seen,half_life_days)
          VALUES ('p1','personal','quiet','true','我喜欢清静','test','active',1.0,'[]','[]',0,'2026-10-07T12:00:00Z','2026-10-07T12:00:00Z',30);
        INSERT INTO signals(id,type,subject_id,value,ts,plugin_id)
          VALUES ('s1','approval','task1','明天有提醒','2026-10-07T12:00:00Z','builtin.chat');
        CREATE TABLE IF NOT EXISTS vector_index (id TEXT PRIMARY KEY, embedding TEXT);
        CREATE TABLE IF NOT EXISTS plugin_private_data (id TEXT PRIMARY KEY, value TEXT);
        INSERT INTO vector_index VALUES ('v1', 'private vector');
        INSERT INTO plugin_private_data VALUES ('x1', 'plugin secret');
        """
    )
    core.store.conn.commit()


def test_export_all_contains_data_map_and_vault(external_vault):
    core = external_vault
    core.store.execute(
        "INSERT INTO context_items(id,modality,source_type,timestamp,content,created_at) VALUES(?,?,?,?,?,?)",
        ("ctx-m5", "text", "test", "2026-10-07T12:00:00Z", "private context", "2026-10-07T12:00:00Z"),
    )
    core.store.execute("INSERT INTO task_tool_calls(id,task_id,subtask_id,tool,args_digest,risk,idempotency_key,outcome,ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("tc1", "task1", "sub1", "memory.search", "digest", "low", "m5-key", "ok", 1, "2026-10-07T12:00:00Z"))
    core.events.publish("task.updated", {"task_id": "task1", "status": "done"})
    _seed_future_tables(core)
    mirror, outbox_note, *third_party = _mixed_vault(core)

    result = export_all(core)
    with open(result["path"], encoding="utf-8") as exported:
        payload = json.load(exported)
    for name in ("memories", "context_items", "profile_traits", "signals", "vector_index",
                 "plugin_private_data", "tasks", "task_tool_calls", "event_log", "vault"):
        assert name in payload
        assert name in payload["tables"] if name != "vault" else True
    files = {item["path"]: item["content"] for item in payload["vault"]["files"]}
    assert files == {str(path.relative_to(core.settings.vault_dir)): path.read_text(encoding="utf-8")
                     for path in (mirror, outbox_note)}
    assert all(str(path.relative_to(core.settings.vault_dir)) not in files for path in third_party)
    assert payload["tables"]["task_tool_calls"]


def test_delete_all_removes_every_personal_store_but_keeps_audit(external_vault):
    core = external_vault
    _seed_future_tables(core)
    core.store.execute("INSERT INTO settings(key,value) VALUES('custom_personal','private setting')")
    mirror, outbox, note, attachment, user_outbox, link = _mixed_vault(core)
    old_export = Path(export_all(core)["path"])
    own_data = core.settings.data_dir / "user.txt"
    own_data.write_text("用户资料", encoding="utf-8")
    other_export = core.settings.export_dir / "old.json"
    other_export.write_text("{}", encoding="utf-8")
    before_audit = len(core.store.all("SELECT * FROM audit_log"))
    profiles = len(core.store.all("SELECT * FROM profile_traits"))
    signals = len(core.store.all("SELECT * FROM signals"))

    counts = delete_all(core)
    assert counts["profile_traits"] == profiles > 0
    assert counts["signals"] == signals > 0
    assert counts["task_tool_calls"] == 0
    assert core.store.all("SELECT * FROM profile_traits") == []
    assert core.store.all("SELECT * FROM signals") == []
    assert core.store.all("SELECT * FROM vector_index") == []
    assert core.store.all("SELECT * FROM plugin_private_data") == []
    assert core.store.all("SELECT * FROM event_log") == []
    assert core.store.all("SELECT * FROM audit_log")
    assert len(core.store.all("SELECT * FROM audit_log")) == before_audit + 1
    assert core.store.get_setting("custom_personal") == ""
    assert core.store.get_setting("proactivity") == "standard"
    assert not mirror.exists() and not outbox.exists() and not old_export.exists()
    assert note.read_text(encoding="utf-8") == "自己的笔记"
    assert attachment.read_bytes() == bytes(range(256))
    assert link.is_symlink() and link.readlink() == note
    assert user_outbox.read_text(encoding="utf-8") == "另一款应用的记录"
    assert own_data.read_text(encoding="utf-8") == "用户资料"
    assert other_export.read_text(encoding="utf-8") == "{}"

def test_clear_preserves_hardlinked_exports_and_only_removes_abs_snapshots(core):
    own_path = core.settings.data_dir / "own.json"
    own_path.write_text("my file")
    hardlink = core.settings.export_dir / "abs-export-20261007-120000.json"
    os.link(own_path, hardlink)
    prefix = core.settings.db_path.name + ".pre-restore-"
    snapshot = core.settings.data_dir / (prefix + "a" * 32 + ".sqlite3")
    unrelated = core.settings.data_dir / (prefix + "b" * 32 + ".sqlite3")
    dst = sqlite3.connect(snapshot)
    core.store.conn.backup(dst)
    dst.close()
    db = sqlite3.connect(unrelated)
    db.execute("CREATE TABLE marker (id)")
    db.close()

    delete_all(core)
    assert hardlink.samefile(own_path) and own_path.read_text() == "my file"
    assert not snapshot.exists() and unrelated.exists()
