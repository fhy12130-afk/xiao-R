"""确认门控和删除级联。"""


def test_pending_is_not_used_until_confirmed(core):
    turn = core.handle_message("我对芝麻过敏")
    assert turn.proposed and not turn.saved
    assert core.memory.list() == []  # 还没确认，不参与检索和提醒
    assert "芝麻" not in core.handle_message("帮我点个外卖").reply
    core.handle_message("好")
    assert [m["title"] for m in core.memory.list()] == ["芝麻过敏"]


def test_reject_removes_candidate_and_redacts_source(core):
    core.handle_message("我不吃香菜")
    core.handle_message("不用")
    assert core.memory.list(("active", "pending_confirm")) == []
    assert core.store.one("SELECT COUNT(*) AS n FROM context_items WHERE content LIKE '%香菜%'")["n"] == 0


def test_sensitive_memory_never_written_to_markdown(core):
    core.handle_message("我对芝麻过敏")
    core.handle_message("好")
    assert list(core.settings.vault_dir.rglob("*.md")) == []


def test_delete_cascades_everywhere(core):
    core.handle_message("我答应小王周五前把报告发给他")
    core.handle_message("好")
    mem = core.memory.list()[0]
    path = core.memory.vault.path_for(mem)
    assert path.exists() and core.scheduler.upcoming(mem["id"])
    core.handle_message(f"删除 #{mem['handle']}")
    assert core.memory.get(mem["id"]) is not None  # 只是请求，还没删
    reply = core.handle_message(f"确认删除 #{mem['handle']}").reply
    assert "已删除" in reply
    assert core.memory.get(mem["id"]) is None and not path.exists()
    assert core.store.one("SELECT COUNT(*) AS n FROM reminders WHERE memory_id = ?", (mem["id"],))["n"] == 0
    leftover = core.store.one("SELECT COUNT(*) AS n FROM context_items WHERE content LIKE '%小王%'")["n"]
    audit = core.store.one("SELECT COUNT(*) AS n FROM audit_log WHERE detail LIKE '%小王%'")["n"]
    assert leftover == 0 and audit == 0


def test_undo_only_recent(core, clock):
    core.handle_message("记得明天提醒我给房东转房租")
    clock.advance(minutes=11)
    assert "没有可以撤销" in core.handle_message("撤销").reply
    core.handle_message("记住我的工位在3楼")
    assert "已撤销" in core.handle_message("撤销").reply


def test_pending_expires_after_72_hours(core, clock):
    core.handle_message("我不吃香菜")
    clock.advance(hours=73)
    core.tick()
    assert core.memory.pending() == []
