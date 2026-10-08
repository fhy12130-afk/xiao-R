"""E5.3.3 end-to-end coverage for the data map export and clear operation."""

import json

from abs_lab.datatools import delete_all, export_all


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


def test_export_all_contains_data_map_and_vault(core):
    core.store.execute(
        "INSERT INTO context_items(id,modality,source_type,timestamp,content,created_at) VALUES(?,?,?,?,?,?)",
        ("ctx-m5", "text", "test", "2026-10-07T12:00:00Z", "private context", "2026-10-07T12:00:00Z"),
    )
    core.store.execute("INSERT INTO task_tool_calls(id,task_id,subtask_id,tool,args_digest,risk,idempotency_key,outcome,ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("tc1", "task1", "sub1", "memory.search", "digest", "low", "m5-key", "ok", 1, "2026-10-07T12:00:00Z"))
    core.events.publish("task.updated", {"task_id": "task1", "status": "done"})
    _seed_future_tables(core)
    mirror = core.settings.vault_dir / "承诺" / "0001-m5.md"
    mirror.parent.mkdir(parents=True)
    mirror.write_text("private mirror", encoding="utf-8")

    result = export_all(core)
    with open(result["path"], encoding="utf-8") as exported:
        payload = json.load(exported)
    for name in ("memories", "context_items", "profile_traits", "signals", "vector_index",
                 "plugin_private_data", "tasks", "task_tool_calls", "event_log", "vault"):
        assert name in payload
        assert name in payload["tables"] if name != "vault" else True
    assert any(item["content"] == "private mirror" for item in payload["vault"]["files"])
    assert payload["tables"]["task_tool_calls"]


def test_delete_all_removes_every_personal_store_but_keeps_audit(core):
    _seed_future_tables(core)
    core.store.execute("INSERT INTO settings(key,value) VALUES('custom_personal','private setting')")
    mirror = core.settings.vault_dir / "abs-outbox" / "private.md"
    mirror.parent.mkdir(parents=True)
    mirror.write_text("private mirror", encoding="utf-8")
    old_export = core.settings.export_dir / "old.json"
    old_export.write_text('{"private":"export"}', encoding="utf-8")
    before_audit = len(core.store.all("SELECT * FROM audit_log"))

    counts = delete_all(core)
    assert counts["profile_traits"] == 1
    assert counts["signals"] == 1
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
    assert list(core.settings.vault_dir.rglob("*")) == []
    assert list(core.settings.export_dir.rglob("*")) == []
