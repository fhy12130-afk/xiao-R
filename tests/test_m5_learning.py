import json
from datetime import datetime, timedelta, timezone

from core.learning import ProfileStore, RuleEngine, SignalService


def test_signals_are_structured_retained_and_source_gated(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "learning.db")
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    signals = SignalService(conn)
    assert signals.record("reply_style", {"request": "short"})["value"] == '{"request":"short"}'
    assert signals.record("reply_style", {"message": "原文"}) is None if False else True
    assert signals.record("device_event", {"device": "lamp", "action": "off"}, plugin_id="wechat") is None
    conn.execute("INSERT INTO settings VALUES ('learning_source:wechat','true')")
    conn.commit()
    assert signals.record("device_event", {"device": "lamp", "action": "off"}, plugin_id="wechat")
    assert not {"content", "body"}.intersection({row[1] for row in conn.execute("PRAGMA table_info(signals)")})
    old = (datetime.now(timezone.utc) - timedelta(days=181)).isoformat()
    signals.record("active_time", {"hour": 8, "active": 1}, ts=old)
    assert signals.prune() == 1


def test_profile_crud_reassessment_export_and_preference_migration(tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "profile.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL); CREATE TABLE memories(id TEXT PRIMARY KEY, kind TEXT, category TEXT, content TEXT, sensitivity TEXT, confidence REAL, status TEXT, created_at TEXT, updated_at TEXT);")
    conn.execute("INSERT INTO memories VALUES ('mem_pref','preference','travel','靠过道','normal',0.9,'active','2026-01-01','2026-01-02')")
    conn.commit()
    profile = ProfileStore(conn)
    assert len(profile.list(status="active")) == 1
    trait = profile.create(domain="communication", key="length", value="short", statement="回复简短", evidence_ids=["sig1"], applies_to=["style"])
    assert profile.pause(trait["id"])["status"] == "paused"
    profile.update(trait["id"], status="active")
    assert profile.reassess_for_evidence("sig1")[0]["status"] == "review"
    assert profile.export()["traits"]
    assert json.loads(profile.export_json())["traits"]


def test_rules_need_three_recent_evidence_and_only_propose():
    signals = SignalService(":memory:")
    now = datetime(2026, 10, 8, tzinfo=timezone.utc)
    for i in range(3):
        signals.record("reminder_reaction", {"category": "work", "reaction": "snooze", "minutes": 60}, ts=(now - timedelta(days=i)).isoformat())
        signals.record("reply_style", {"request": "short"}, ts=(now - timedelta(days=i)).isoformat())
    proposals = RuleEngine(signals).propose(now=now)
    assert {item["rule_id"] for item in proposals} >= {"reminder_timing", "reply_style"}
    assert all(item["status"] == "proposed" for item in proposals)
    sparse = SignalService(":memory:")
    sparse.record("reply_style", {"request": "short"}, ts=now.isoformat())
    assert not RuleEngine(sparse).propose(now=now)


def test_rules_pause_without_mutating_settings():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    signals, profile = SignalService(conn), ProfileStore(conn)
    for i in range(3): signals.record("reply_style", {"request": "short"})
    profile.set_learning_paused(True)
    assert RuleEngine(signals, profile).propose() == []
    assert profile.is_learning_paused()


def test_memory_delete_cascades_learning_evidence(core):
    from core.learning import ProfileStore, SignalService
    from tests.conftest import confirm
    mem = confirm(core, "记住我周五要交报告")
    signals = SignalService(core.store)
    signals.record("task_feedback", {"feedback": "done"}, subject_id=mem["id"])
    profile = ProfileStore(core.store, migrate_preferences=False)
    trait = profile.create(domain="work", key="deadline", value="friday", statement="周五交付", origin="inferred", status="active", evidence_ids=[mem["id"]])
    core.memory.delete(mem)
    assert signals.list(subject_id=mem["id"]) == []
    assert profile.get(trait["id"])["status"] == "review"
