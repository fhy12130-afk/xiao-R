"""v0.2 内核：重复提醒、逾期询问、推迟不打乱重复、为别人安排时想起他的偏好、修改、导出和清空、迁移。"""
import sqlite3

from conftest import confirm

from abs_lab.storage import SCHEMA, Store


def test_recurring_reminder_rolls_forward(core, clock):
    mem = confirm(core, "每周三下午3点组会")
    clock.advance(days=6, hours=18, minutes=31)  # 下周三 14:31
    fired = core.tick()
    assert len(fired) == 1 and "每周" in fired[0]["text"]
    nxt = core.scheduler.upcoming(mem["id"])
    assert [r["fire_at"] for r in nxt] == ["2026-10-21T06:30:00Z"]  # 再下一周
    assert "下一次" in core.handle_message(f"完成 #{mem['handle']}").reply
    assert core.memory.get(mem["handle"])["status"] == "active"  # 重复的事完成的是这一次


def test_overdue_question_next_morning(core, clock):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    clock.set(clock.now().replace(day=9, hour=9, minute=1))
    assert core.tick()
    clock.set(clock.now().replace(day=10, hour=10, minute=1))
    fired = core.tick()
    assert len(fired) == 1 and "完成了吗" in fired[0]["text"]
    core.handle_message(f"完成 #{mem['handle']}")
    assert core.scheduler.upcoming() == []


def test_snooze_keeps_recurring_series(core, clock):
    mem = confirm(core, "每天早上8点提醒我吃药")
    clock.set(clock.now().replace(day=8, hour=8, minute=0))
    assert core.tick()
    core.handle_message(f"推迟 #{mem['handle']} 10分钟")
    kinds = sorted(r["kind"] for r in core.scheduler.upcoming(mem["id"]))
    assert kinds == ["due", "snooze"]  # 明天那次还在


def test_person_pref_when_arranging_for_them(core):
    core.handle_message("我妈不吃辣，小王喜欢喝美式")
    core.handle_message("好")
    reply = core.handle_message("周末帮我妈订个餐厅").reply
    assert "我妈不吃辣" in reply and "美式" not in reply
    assert "我妈" not in core.handle_message("我妈今天打电话了").reply  # 只是提到，没在安排


def test_edit_time_and_content(core):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    assert "10月10日" in core.handle_message(f"改时间 #{mem['handle']} 周六下午3点").reply
    core.handle_message(f"改内容 #{mem['handle']} 我答应小王下周一前把报告发给他")
    assert core.memory.get(mem["handle"])["due_at"].startswith("2026-10-12")


def test_yes_no_allergy_questions(core):
    confirm(core, "我对花生过敏")
    assert core.handle_message("我对花生过敏吗？").reply.startswith("是的")
    reply = core.handle_message("我对海鲜过敏吗？").reply
    assert "没有记录过" in reply and "花生" in reply


def test_people_search_export_clear(core):
    confirm(core, "我答应小王周五前把报告发给他")
    assert "小王" in core.handle_message("/人物").reply
    assert "#1" in core.handle_message("/搜索 报告").reply
    assert "已导出 1 条" in core.handle_message("/导出数据").reply
    core.handle_message("/清空数据")
    assert core.memory.list() != []  # 只是请求
    assert "已清空" in core.handle_message("确认清空所有数据").reply
    assert core.memory.list() == [] and "没有等待确认的清空请求" in core.handle_message("确认清空所有数据").reply


def test_migrates_v01_database(tmp_path):
    db = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA.replace(",\n  vault_hash TEXT", ""))
    conn.execute("INSERT INTO memories(id, kind, category, title, content, status, source_context_id, confidence, "
                 "created_at, updated_at) VALUES ('mem_old', 'fact', 'note', 't', 'c', 'active', 'ctx', 1, 'x', 'x')")
    conn.commit()
    conn.close()
    store = Store(db)
    cols = {r["name"] for r in store.all("PRAGMA table_info(memories)")}
    assert "vault_hash" in cols and store.one("SELECT title FROM memories WHERE id = 'mem_old'")["title"] == "t"
    assert store.get_setting("schema_version") == "2"
