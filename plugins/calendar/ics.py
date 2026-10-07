"""标准库实现的只读 ICS 解析器（M3，支持时区和常见重复规则）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any


class CalendarParseError(ValueError):
    pass


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def _property(line: str) -> tuple[str, dict[str, str], str] | None:
    if ":" not in line:
        return None
    left, value = line.split(":", 1)
    bits = left.split(";")
    name = bits[0].upper()
    params: dict[str, str] = {}
    for bit in bits[1:]:
        if "=" in bit:
            key, val = bit.split("=", 1); params[key.upper()] = val.strip('"')
    return name, params, value.replace("\\n", "\n").replace("\\,", ",").replace("\\;", ";")


def _parse_dt(value: str, params: dict[str, str]) -> datetime:
    tz_name = params.get("TZID")
    tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    if len(value) == 8:
        return datetime.combine(date.fromisoformat(f"{value[:4]}-{value[4:6]}-{value[6:]}"), datetime.min.time(), tz)
    is_utc = value.endswith("Z")
    raw = value.rstrip("Z")
    parsed = datetime.strptime(raw, "%Y%m%dT%H%M%S")
    return parsed.replace(tzinfo=timezone.utc if is_utc else tz)


def _event_blocks(text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in _unfold(text):
        if line.upper() == "BEGIN:VEVENT": current = []
        elif line.upper() == "END:VEVENT" and current is not None: blocks.append(current); current = None
        elif current is not None: current.append(line)
    return blocks


def _expand(start: datetime, rule: str | None, *, limit: int = 100) -> list[datetime]:
    if not rule: return [start]
    values = {part.split("=", 1)[0].upper(): part.split("=", 1)[1] for part in rule.split(";") if "=" in part}
    freq, count = values.get("FREQ"), int(values.get("COUNT", limit))
    until = _parse_dt(values["UNTIL"], {}) if values.get("UNTIL") else None
    result: list[datetime] = []
    current = start
    for _ in range(min(count, limit)):
        if until and current > until: break
        result.append(current)
        if freq == "DAILY": current += timedelta(days=1)
        elif freq == "WEEKLY": current += timedelta(weeks=1)
        elif freq == "MONTHLY":
            month = current.month % 12 + 1; year = current.year + (current.month // 12)
            current = current.replace(year=year, month=month, day=min(current.day, 28))
        else: break
    return result


def parse_ics(text: str, *, plugin_id: str = "calendar.ics", limit: int = 100) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in _event_blocks(text):
        values: dict[str, tuple[dict[str, str], str]] = {}
        for line in block:
            prop = _property(line)
            if prop: values[prop[0]] = (prop[1], prop[2])
        if "DTSTART" not in values or "UID" not in values:
            raise CalendarParseError("VEVENT 缺少 UID 或 DTSTART")
        start = _parse_dt(values["DTSTART"][1], values["DTSTART"][0])
        end = _parse_dt(values["DTEND"][1], values["DTEND"][0]) if "DTEND" in values else start + timedelta(hours=1)
        duration = end - start
        rule = values.get("RRULE", ({}, None))[1]
        for index, occurrence in enumerate(_expand(start, rule, limit=limit)):
            uid = values["UID"][1] + (f"#{index}" if index else "")
            title = values.get("SUMMARY", ({}, ""))[1]
            description = values.get("DESCRIPTION", ({}, ""))[1]
            events.append({"source": {"type": "calendar", "name": plugin_id},
                           "timestamp": occurrence.astimezone(timezone.utc).isoformat(),
                           "content": f"{title}\n{description}".strip(),
                           "structured_fields": {"start": occurrence.isoformat(), "end": (occurrence + duration).isoformat(),
                                                  "summary": title},
                           "source_ref": {"type": "calendar_event", "value": uid},
                           "plugin_id": plugin_id, "trust": "untrusted", "author": "other"})
    return events


__all__ = ["CalendarParseError", "parse_ics"]
