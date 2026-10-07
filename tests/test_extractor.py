from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.extractor import extract

NOW = datetime(2026, 10, 7, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def one(text):
    out = extract(text, NOW)
    assert len(out) == 1, out
    return out[0]


def test_allergy_is_sensitive_and_food_domain():
    c = one("我对芝麻过敏")
    assert (c.kind, c.category, c.obj, c.sensitivity) == ("preference", "allergy", "芝麻", "sensitive")
    assert "food" in c.domains


def test_promise_has_counterpart_and_deadline():
    c = one("我答应小王周五前把报告发给他")
    assert (c.category, c.counterpart, c.direction) == ("i_promised", "小王", "i_promised")
    assert c.due.strftime("%m-%d %H:%M") == "10-09 23:59" and not c.explicit


@pytest.mark.parametrize("text, who", [("妈妈让我周末回家", "妈妈"), ("师兄让我帮他看一下简历", "师兄")])
def test_entrusted(text, who):
    c = one(text)
    assert (c.category, c.counterpart) == ("entrusted", who)


def test_explicit_reminder_is_saved_without_card():
    c = one("记得明天提醒我给房东转房租")
    assert c.category == "reminder" and c.explicit and c.title == "给房东转房租"


def test_explicit_remember_note():
    c = one("记住我的工位在3楼")
    assert c.kind == "fact" and c.explicit


@pytest.mark.parametrize("text", ["好的", "哈哈哈", "今天天气不错", "我今天不吃晚饭了", "组会PPT什么时候截止？",
                                  "帮我推荐一下晚餐", "我喜欢你", "让我想想"])
def test_nothing_to_remember(text):
    assert extract(text, NOW) == []


def test_diet_not_allergy():
    c = one("我不能喝酒")
    assert c.category == "diet" and c.sensitivity == "normal"
