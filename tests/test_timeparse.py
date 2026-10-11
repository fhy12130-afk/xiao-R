from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.timeparse import parse_time

NOW = datetime(2026, 10, 7, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))  # 周三 20:00


@pytest.mark.parametrize("text, expected, deadline", [
    ("明天", "2026-10-08 09:00", False),
    ("周五前把报告发给他", "2026-10-09 23:59", True),
    ("下周三下午3点开会", "2026-10-14 15:00", False),
    ("今晚8点打电话", "2026-10-07 20:00", False),
    ("明早9点的航班", "2026-10-08 09:00", False),
    ("3天后交作业", "2026-10-10 09:00", False),
    ("3天后下午3点开会", "2026-10-10 15:00", False),
    ("半小时后提醒我关火", "2026-10-07 20:30", False),
    ("一个半小时后提醒我收衣服", "2026-10-07 21:30", False),
    ("10月20日之前交材料", "2026-10-20 23:59", True),
    ("月底前交房租", "2026-10-31 23:59", True),
    ("周末回家", "2026-10-10 09:00", False),
    ("下午3点开会", "2026-10-08 15:00", False),  # 今天 15:00 已经过了，指明天
    ("周三下午两点", "2026-10-14 14:00", False),  # 今天周三，那个时间已过，指下周三
    ("三点半见", "2026-10-08 15:30", False),  # 没说时段，按下午理解
    ("十点十五分出发", "2026-10-08 10:15", False),
    ("2026-06-26 22:00 deadline", "2026-06-26 22:00", True),
    ("下个月3号还钱", "2026-11-03 09:00", False),
    ("15号交房租", "2026-10-15 09:00", False),
    ("5号之前交材料", "2026-11-05 23:59", True),  # 本月 5 号已过，指下个月
])
def test_parse(text, expected, deadline):
    p = parse_time(text, NOW)
    assert p is not None
    assert p.dt.strftime("%Y-%m-%d %H:%M") == expected
    assert p.is_deadline == deadline


@pytest.mark.parametrize("text", ["快一点", "第2点建议", "我对芝麻过敏", "天气不错", "坐3号线去公司", "住在2号楼"])
def test_not_time(text):
    assert parse_time(text, NOW) is None


def test_past_period_is_not_reinterpreted_as_future():
    assert parse_time("昨天晚上去的那家店", NOW) is None
