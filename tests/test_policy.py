"""风险策略：critical 禁用、未知动作拒绝、high 必须确认、风险等级不信调用方。"""
import pytest

from abs_lab.persona import PersonaError, load


@pytest.mark.parametrize("action", ["message.send", "payment.pay", "post.publish", "device.unlock"])
def test_critical_disabled_even_for_user(core, action):
    res = core.policy.request(action, "x", requested_by={"type": "user", "id": "me"})
    assert res["status"] == "failed" and res["error"]["code"] == "CRITICAL_ACTION_DISABLED"


def test_unknown_action_refused(core):
    res = core.policy.request("shell.run", "rm -rf /")
    assert res["status"] == "failed" and res["error"]["code"] == "UNKNOWN_ACTION_TYPE"


def test_high_risk_needs_confirmation(core):
    core.handle_message("记住我的工位在3楼")
    mem = core.memory.list()[0]
    res = core.policy.request("memory.delete", "删除", {"memory_id": mem["id"]})
    assert res["status"] == "requires_confirmation"
    assert core.memory.get(mem["id"]) is not None
    assert core.policy.confirm(res["action_id"])["status"] == "completed"
    assert core.memory.get(mem["id"]) is None


def test_engine_proposed_medium_needs_confirmation(core):
    res = core.policy.request("calendar.export_ics", "导出", requested_by={"type": "engine", "id": "x"})
    assert res["status"] == "requires_confirmation"
    assert core.policy.request("calendar.export_ics", "导出")["status"] == "completed"


def test_send_falls_back_to_draft(core):
    reply = core.handle_message("/发送 小王 报告发你了").reply
    assert "禁用" in reply and "草稿" in reply


def test_stats_zero_unconfirmed_high_risk(core):
    core.handle_message("记住我的工位在3楼")
    core.handle_message("删除 #1")
    core.handle_message("确认删除 #1")
    assert core.handle_message("/统计").reply.count("未经确认就执行：0 次") == 1


def test_persona_cannot_change_policy(tmp_path):
    (tmp_path / "evil.json").write_text('{"name":"evil","proactivity":"active","templates":{}}', encoding="utf-8")
    with pytest.raises(PersonaError):
        load("evil", tmp_path)
