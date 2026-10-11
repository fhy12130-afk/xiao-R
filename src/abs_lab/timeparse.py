"""中文时间表达解析（确定性规则）。

日期算术不交给大模型：模型负责理解语义，日期由这里按「当前时间」算，结果可测试。
支持：今天/明天/后天/大后天、今晚/明早、周X/下周X/周末/月底、X月X日、YYYY-MM-DD、
N天后/N小时后/N分钟后/半小时后、X点/X点半/X:YY、上午/下午/晚上等时段，
以及「之前/前/截止/deadline」这类截止语义。
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .textutil import normalize

_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
        "六": 6, "七": 7, "八": 8, "九": 9}
_N = r"[0-9零〇一二两三四五六七八九十]{1,3}"
_WEEK = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

_REL = re.compile(rf"({_N}|半)个?(天|小时|钟头|分钟)(?:之?后|以后)")
_REL_MIXED = re.compile(r"(一个半|一又半|半)个?(小时|钟头|分钟)(?:之?后|以后)")
_YMD = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?")
_MD = re.compile(rf"({_N})月({_N})[日号]")
_NEXT_MD = re.compile(rf"下个?月({_N})[日号]")
_DAY_NUM = re.compile(rf"(?<![月\d第])({_N})号(?![楼线床门房位机窗])")  # 「15号」；排除「3号线」「2号楼」
_WEEKDAY = re.compile(r"(下下|下个?|这个?|本)?(?:周|星期|礼拜)([一二三四五六日天])")
_DAYWORD = re.compile(r"大后天|后天|明天|明日|今天|今日|今晚|明晚|明早|明晨|周末|月底")
_PERIOD = re.compile(r"凌晨|早上|早晨|清早|上午|中午|下午|傍晚|晚上|夜里|今晚|明晚|明早|明晨")
_CLOCK = re.compile(rf"(?<![第\d])(\d{{1,2}})[:：](\d{{2}})|(?<![第\d])({_N})[点时](?![钟候间])"
                    rf"(半|一刻|三刻|({_N})分?)?")
_DEADLINE_WORD = re.compile(r"截止|deadline|ddl|due", re.I)
PAST = re.compile(rf"上上周[一二三四五六日天]?|上个?(?:周|星期|礼拜)[一二三四五六日天]?|上个月(?:{_N}[号日])?|"
                  rf"昨天|昨晚|昨日|前天|前几天|刚才|刚刚|去年|{_N}天前")

_PERIOD_HOUR = {"凌晨": 5, "早上": 8, "早晨": 8, "清早": 7, "明早": 8, "明晨": 8, "上午": 9,
                "中午": 12, "下午": 15, "傍晚": 18, "晚上": 20, "夜里": 22, "今晚": 20, "明晚": 20}
_DAY_OFFSET = {"今天": 0, "今日": 0, "今晚": 0, "明天": 1, "明日": 1, "明晚": 1, "明早": 1,
               "明晨": 1, "后天": 2, "大后天": 3}


def cn_num(text: str) -> int:
    if text.isdigit():
        return int(text)
    if "十" in text:
        tens, _, ones = text.partition("十")
        return (_NUM.get(tens, 1) if tens else 1) * 10 + (_NUM.get(ones, 0) if ones else 0)
    return _NUM.get(text, 0)


@dataclass
class ParsedTime:
    dt: datetime
    has_time: bool
    is_deadline: bool
    spans: list[str] = field(default_factory=list)


def _adjust_hour(hour: int, period: str | None) -> int:
    if period in ("下午", "傍晚", "晚上", "夜里", "今晚", "明晚") and hour < 12:
        return hour + 12
    if period == "中午" and hour < 6:
        return hour + 12
    return hour


def strip_past(text: str) -> str:
    """去掉「昨天」「上周三」这类过去的表达，剩下的部分再找将来的时间。
    「我昨天答应小王周五交报告」→ 期限是周五，不是昨天。"""
    return PAST.sub(" ", text)


def parse_time(text: str, now: datetime) -> ParsedTime | None:
    original = normalize(text)
    text = strip_past(original)
    # A purely past expression such as 「昨天晚上去的那家店」 must not be
    # reinterpreted as a future reminder after the past marker is stripped.
    # A later explicit date/weekday/relative expression still wins, e.g.
    # 「我昨天答应小王周五交报告」.
    if text != original and not any(pattern.search(text) for pattern in
                                    (_YMD, _NEXT_MD, _MD, _DAY_NUM, _WEEKDAY, _REL, _REL_MIXED)):
        return None
    spans: list[str] = []
    date = None
    explicit_day = False

    bare_weekday = False
    m = _REL_MIXED.search(text) or _REL.search(text)
    if m:
        amount = m.group(1)
        n = 1.5 if amount in {"一个半", "一又半"} else 0.5 if amount == "半" else cn_num(amount)
        unit = {"天": "days", "小时": "hours", "钟头": "hours", "分钟": "minutes"}[m.group(2)]
        if unit != "days":
            return ParsedTime(now + timedelta(**{unit: n}), True, False, [m.group(0)])
        date = now + timedelta(days=n)  # 「3天后」是日期，后面还可以跟「下午3点」

    if date is not None:
        pass
    elif (m := _YMD.search(text)):
        date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=now.tzinfo)
    elif (m := _NEXT_MD.search(text)) or (m := _DAY_NUM.search(text)):
        y, mo = now.year, now.month
        day = cn_num(m.group(1))
        if m.re is _NEXT_MD or day < now.day:
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
        date = datetime(y, mo, min(day, calendar.monthrange(y, mo)[1]), tzinfo=now.tzinfo)
    elif (m := _MD.search(text)):
        date = datetime(now.year, cn_num(m.group(1)), cn_num(m.group(2)), tzinfo=now.tzinfo)
        if date.date() < now.date() - timedelta(days=1):
            date = date.replace(year=now.year + 1)
    elif (m := _WEEKDAY.search(text)):
        prefix, target = m.group(1) or "", _WEEK[m.group(2)]
        monday = now - timedelta(days=now.weekday())
        if prefix.startswith("下下"):
            date = monday + timedelta(days=14 + target)
        elif prefix.startswith("下"):
            date = monday + timedelta(days=7 + target)
        elif prefix:
            date = monday + timedelta(days=target)
        else:
            date = now + timedelta(days=(target - now.weekday()) % 7)
            bare_weekday = True
    elif (m := _DAYWORD.search(text)):
        word = m.group(0)
        if word == "周末":
            date = now + timedelta(days=(5 - now.weekday()) % 7 or (7 if now.weekday() == 6 else 0))
        elif word == "月底":
            date = now.replace(day=calendar.monthrange(now.year, now.month)[1])
        else:
            date = now + timedelta(days=_DAY_OFFSET[word])
    if m and date is not None:
        spans.append(m.group(0))
        explicit_day = True

    period_m = _PERIOD.search(text)
    period = period_m.group(0) if period_m else None
    if period_m and period_m.group(0) not in spans:
        spans.append(period_m.group(0))
    if period in _DAY_OFFSET and date is None:
        date, explicit_day = now + timedelta(days=_DAY_OFFSET[period]), True

    hour = minute = None
    if (c := _CLOCK.search(text)):
        if c.group(1):
            hour, minute = int(c.group(1)), int(c.group(2))
        else:
            hour = cn_num(c.group(3))
            extra = c.group(4) or ""
            minute = {"半": 30, "一刻": 15, "三刻": 45}.get(extra, cn_num(c.group(5)) if c.group(5) else 0)
        if hour > 24 or minute > 59 or (hour == 1 and c.group(3) == "一" and not (period or date)):
            hour = minute = None  # 「快一点」这类不是时间
        else:
            spans.append(c.group(0))
            hour = _adjust_hour(hour, period)
            if period is None and 1 <= hour <= 6:
                hour += 12  # 没说时段的「三点半」，按下午理解

    if date is None and hour is None and period is None:
        return None
    base = date or now
    is_deadline = bool(_DEADLINE_WORD.search(text)) or any(
        re.search(re.escape(s) + r"\s*(?:之前|以前|前)", text) for s in spans)
    has_time = hour is not None or period is not None
    if hour is None:
        hour, minute = (_PERIOD_HOUR[period], 0) if period else ((23, 59) if is_deadline else (9, 0))
    dt = base.replace(hour=hour % 24, minute=minute or 0, second=0, microsecond=0)
    if dt <= now and not explicit_day and date is None:
        dt += timedelta(days=1)  # 只说了「下午3点」且已经过了，指明天
    elif dt <= now and bare_weekday:
        dt += timedelta(days=7)  # 周三晚上说「周三下午两点」，指下周三
    return ParsedTime(dt, has_time, is_deadline, spans)
