"""Obsidian 双向同步：在文件里改、勾选、删除，都能正确读回；敏感记忆不写文件。"""
from conftest import confirm


def path_of(core, handle):
    return core.memory.vault.path_for(core.memory.get(handle))


def test_edit_due_and_title_in_file(core):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    p = path_of(core, mem["handle"])
    text = p.read_text(encoding="utf-8").replace("due: 2026-10-09", "due: 2026-10-10 15:00")
    p.write_text(text.replace("# 答应小王把报告发给他", "# 周六给小王报告"), encoding="utf-8")
    reply = core.handle_message("在吗").reply
    mem = core.memory.get(mem["handle"])
    assert "读回" in reply and mem["title"] == "周六给小王报告" and mem["due_at"] == "2026-10-10T07:00:00Z"
    assert core.scheduler.upcoming(mem["id"])[0]["fire_at"] == "2026-10-10T05:00:00Z"  # 提醒跟着改


def test_checkbox_marks_done(core):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    p = path_of(core, mem["handle"])
    p.write_text(p.read_text(encoding="utf-8").replace("- [ ] 完成", "- [x] 完成"), encoding="utf-8")
    core.tick()
    assert core.memory.get(mem["handle"])["status"] == "done" and core.scheduler.upcoming() == []


def test_deleting_file_asks_instead_of_deleting(core):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    path_of(core, mem["handle"]).unlink()
    reply = core.handle_message("在吗").reply
    assert "要删除这条记忆吗" in reply and core.memory.get(mem["handle"]) is not None
    core.handle_message(f"取消删除 #{mem['handle']}")
    assert path_of(core, mem["handle"]).exists()


def test_unchanged_file_is_not_reimported(core):
    confirm(core, "我答应小王周五前把报告发给他")
    assert core.sync_vault() == [] and core.sync_vault() == []


def test_sensitive_and_marked_sensitive_have_no_file(core):
    confirm(core, "我对芝麻过敏")
    mem = confirm(core, "我答应小王周五前把报告发给他")
    assert path_of(core, mem["handle"]).exists()
    core.handle_message(f"标为敏感 #{mem['handle']}")
    assert list(core.settings.vault_dir.rglob("*.md")) == []
