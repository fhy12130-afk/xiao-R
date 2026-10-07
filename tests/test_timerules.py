from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.timeparse import parse_time
from abs_lab.timerules import next_occurrence, parse_past, parse_recurrence

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 10, 7, 20, 0, tzinfo=TZ)  # 周三


@pytest.mark.parametrize("text, start, end", [
    ("我上周答应谁什么了", "09-28", "10-05"),
    ("昨天说的事", "10-06", "10-07"),
    ("前天", "10-05", "10-06"),
    ("上周三开的会", "09-30", "10-01"),
    ("上个月", "09-01", "10-01"),
    ("3天前", "10-04", "10-05"),
])
def test_past_ranges(text, start, end):
    s, e = parse_past(text, NOW)
    assert (s.strftime("%m-%d"), e.strftime("%m-%d")) == (start, end)


def test_past_words_do_not_become_future_dates():
    assert parse_time("上周三开的会", NOW) is None
    assert parse_time("我昨天答应小王周五交报告", NOW).dt.strftime("%m-%d") == "10-09"
    assert parse_time("上午10点开会", NOW).dt.strftime("%m-%d %H:%M") == "10-08 10:00"  # 「上午」不是「上周」


@pytest.mark.parametrize("text, kind", [("每天早上8点提醒我吃药", "daily"), ("工作日早上9点打卡", "weekdays"),
                                        ("每周三下午3点组会", "weekly"), ("每个月15号还信用卡", "monthly"),
                                        ("我妈生日是11月3日", "yearly"), ("周五交报告", None)])
def test_recurrence(text, kind):
    rec = parse_recurrence(text, NOW)
    assert (rec.kind if rec else None) == kind


def test_monthly_first_occurrence_and_clamping():
    assert parse_recurrence("每个月15号还信用卡", NOW).first.strftime("%Y-%m-%d") == "2026-10-15"
    assert parse_recurrence("每月5号交房租", NOW).first.strftime("%Y-%m-%d") == "2026-11-05"
    assert next_occurrence(datetime(2026, 1, 31, 9, tzinfo=TZ), "monthly").strftime("%m-%d") == "02-28"


def test_weekdays_skip_weekend():
    friday = datetime(2026, 10, 9, 9, tzinfo=TZ)
    assert next_occurrence(friday, "weekdays").strftime("%a %m-%d") == "Mon 10-12"
