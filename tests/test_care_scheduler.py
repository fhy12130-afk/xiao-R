"""提醒时间、提醒原因、推迟、安静模式、敏感信息不在非私密通道出现、人格只改语气。"""


def confirm(core, text):
    core.handle_message(text)
    core.handle_message("好")
    return core.memory.list()[-1]


def test_deadline_reminder_fires_with_reason(core, clock):
    mem = confirm(core, "我答应小王周五前把报告发给他")
    rem = core.scheduler.upcoming(mem["id"])[0]
    assert rem["fire_at"] == "2026-10-09T01:00:00Z"  # 周五 9:00（北京时间）
    clock.advance(days=1, hours=13, minutes=1)
    fired = core.tick()
    assert len(fired) == 1 and "小王" in fired[0]["text"] and f"#{mem['handle']}" in fired[0]["text"]
    assert core.tick() == []  # 不会重复发


def test_appointment_reminder_30_minutes_before(core):
    mem = confirm(core, "下周三下午3点和导师开会")
    assert core.scheduler.upcoming(mem["id"])[0]["fire_at"] == "2026-10-14T06:30:00Z"  # 14:30 北京时间


def test_snooze_and_done(core, clock):
    core.handle_message("半小时后提醒我关火")
    clock.advance(minutes=31)
    assert core.tick()
    assert "再提醒" in core.handle_message("推迟 #1 10分钟").reply
    clock.advance(minutes=11)
    assert core.tick()
    core.handle_message("完成 #1")
    assert core.memory.get(1)["status"] == "done" and core.scheduler.upcoming() == []


def test_followup_suppressed_in_quiet_mode(core, clock):
    confirm(core, "师兄让我帮他看一下简历")  # 没有期限，3 天后跟进
    core.handle_message("/主动程度 安静")
    clock.advance(days=4)
    assert core.tick() == []
    turn = core.handle_message("/主动程度 标准")  # 每条消息处理完都会检查一次提醒
    assert len(turn.reminders) == 1


def test_allergy_surfaces_on_food_task_even_in_quiet(core):
    confirm(core, "我对芝麻过敏")
    core.handle_message("/主动程度 安静")
    assert "芝麻" in core.handle_message("帮我推荐一下晚饭").reply
    assert "芝麻" not in core.handle_message("我刚吃完饭").reply  # 只是提到吃饭，不是在安排


def test_sensitive_hidden_on_non_private_channel(core):
    confirm(core, "我对芝麻过敏")
    core.store.set_setting("channel_private", "false")
    assert "芝麻" not in core.handle_message("帮我推荐一下晚饭").reply
    silent = core.store.one("SELECT COUNT(*) AS n FROM care_decisions WHERE outcome = 'silent'")["n"]
    assert silent == 1


def test_commitment_mentioned_when_person_comes_up(core):
    confirm(core, "我答应小王周五前把报告发给他")
    reply = core.handle_message("明天下午要和小王吃饭").reply
    assert "你提到了小王" in reply


def test_persona_changes_tone_not_policy(core):
    core.handle_message("/人格 nagging")
    reply = core.handle_message("我答应妈妈周末回家").reply
    assert "好不好" in reply and core.memory.list() == []  # 换了语气，仍然要先确认


def test_answers_cite_and_refuse(core):
    confirm(core, "我答应小王周五前把报告发给他")
    assert "#1" in core.handle_message("我答应过小王什么？").reply
    assert "没有找到" in core.handle_message("我答应过小李什么？").reply
