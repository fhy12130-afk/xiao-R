"""过去的时间段和重复规则。timeparse.py 只解析将来的一个时间点。

- parse_past：「上周」「昨天」「3天前」→ 一个时间段，用来回答「我上周答应谁什么了」。
- parse_recurrence：「每天」「工作日」「每周三」「每月15号」「每年」→ 重复类型。
- next_occurrence：重复的事情到点后，算下一次。
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .textutil import normalize
from .timeparse import _N, _WEEK, cn_num


def _day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_past(text: str, now: datetime) -> tuple[datetime, datetime] | None:
    """返回 [开始, 结束) 的本地时间段。没有过去的时间表达就返回 None。"""
    t = normalize(text)
    today = _day(now)
    monday = today - timedelta(days=now.weekday())
    if "上上周" in t:
        return monday - timedelta(days=14), monday - timedelta(days=7)
    if (m := re.search(r"上个?(?:周|星期|礼拜)([一二三四五六日天])?", t)):
        if m.group(1):
            d = monday - timedelta(days=7 - _WEEK[m.group(1)])
            return d, d + timedelta(days=1)
        return monday - timedelta(days=7), monday
    if "上个月" in t:
        first = today.replace(day=1)
        return (first - timedelta(days=1)).replace(day=1), first
    for word, back in (("前天", 2), ("昨天", 1), ("昨晚", 1), ("昨日", 1)):
        if word in t:
            d = today - timedelta(days=back)
            return d, d + timedelta(days=1)
    if (m := re.search(rf"({_N})天前", t)):
        d = today - timedelta(days=cn_num(m.group(1)))
        return d, d + timedelta(days=1)
    if "前几天" in t:
        return today - timedelta(days=7), today
    if "刚才" in t or "刚刚" in t:
        return now - timedelta(hours=3), now + timedelta(minutes=1)
    return None


@dataclass
class Recurrence:
    kind: str  # daily / weekdays / weekly / monthly / yearly
    first: datetime | None = None  # 只有 monthly 需要自己算第一次（其他由 timeparse 算）


def parse_recurrence(text: str, now: datetime) -> Recurrence | None:
    t = normalize(text)
    if re.search(r"每天|每日|天天|每晚|每早", t):
        return Recurrence("daily")
    if re.search(r"工作日|周一到周五|星期一到星期五", t):
        return Recurrence("weekdays")
    if re.search(r"每个?(?:周|星期|礼拜)[一二三四五六日天]", t):
        return Recurrence("weekly")
    if (m := re.search(rf"每个?月({_N})[号日]", t)):
        day = cn_num(m.group(1))
        y, mo = now.year, now.month
        if day < now.day or (day == now.day and now.hour >= 9):
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        first = now.replace(year=y, month=mo, day=min(day, calendar.monthrange(y, mo)[1]),
                            hour=9, minute=0, second=0, microsecond=0)
        return Recurrence("monthly", first)
    if re.search(r"每年|生日|纪念日", t):
        return Recurrence("yearly")
    return None


def align(dt: datetime, kind: str) -> datetime:
    """工作日重复的第一次如果落在周末，顺延到周一。"""
    while kind == "weekdays" and dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt


def next_occurrence(dt: datetime, kind: str) -> datetime:
    if kind == "daily":
        return dt + timedelta(days=1)
    if kind == "weekdays":
        return align(dt + timedelta(days=1), kind)
    if kind == "weekly":
        return dt + timedelta(days=7)
    if kind == "monthly":
        y, m = (dt.year + 1, 1) if dt.month == 12 else (dt.year, dt.month + 1)
        return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))
    if kind == "yearly":
        try:
            return dt.replace(year=dt.year + 1)
        except ValueError:  # 2 月 29 日
            return dt.replace(year=dt.year + 1, day=28)
    return dt
