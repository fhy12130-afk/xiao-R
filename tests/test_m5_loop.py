from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.clock import Clock
from abs_lab.config import Settings
from abs_lab.core import Core


def _core(tmp_path):
    return Core(Settings(data_dir=tmp_path, offline=True),
                Clock(fixed=datetime(2026, 10, 8, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))))


def test_profile_proposal_approval_adapts_and_delete_restores_default(tmp_path):
    core = _core(tmp_path)
    for day in range(1, 4):
        core.learning.record(
            "reminder_reaction",
            {"category": "work", "reaction": "snooze", "minutes": 60, "preferred_hour": 9},
            ts=f"2026-10-0{day}T10:00:00+00:00",
        )
    proposals = core.learning.materialize_proposals(
        core.approvals, now="2026-10-08T20:00:00+08:00"
    )
    assert len(proposals) == 1
    approval = core.approvals.get(proposals[0]["approval_id"])
    assert approval["kind"] == "profile" and approval["presentation"] == "inbox"
    core.approvals.resolve(approval["id"], "approve")
    trait = core.learning.get(proposals[0]["id"])
    assert trait["status"] == "active" and trait["value"] == "09:00"

    core.handle_message("明天早上8点提醒我开会")
    assert core.scheduler.upcoming()[0]["fire_at"].endswith("01:00:00Z")  # 北京时间 09:00
    core.learning.delete(trait["id"])
    core.scheduler.plan(core.memory.get(1))
    assert core.scheduler.upcoming()[0]["fire_at"].endswith("00:00:00Z")  # 默认北京时间 08:00


def test_learning_boundaries_and_pause(tmp_path):
    core = _core(tmp_path)
    assert core.learning.signals.record("device_event", {"device": "lamp", "action": "off"}, plugin_id="wechat") is None
    with pytest.raises(ValueError):
        core.learning.signals.record("reply_style", {"message": "原始消息"})
    try:
        core.learning.create(domain="politics", key="belief", value="x", statement="x", origin="inferred")
    except ValueError:
        pass
    else:
        raise AssertionError("forbidden inference was accepted")
    core.learning.set_learning_paused(True)
    assert core.learning.record("active_time", {"hour": 9, "active": 1}) is None
    assert core.learning.propose() == []
