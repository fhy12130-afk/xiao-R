"""可注入的时钟。测试和 demo 用固定时间，正式运行用真实时间。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


class Clock:
    def __init__(self, tz: str = "Asia/Shanghai", fixed: datetime | None = None):
        self.tz = ZoneInfo(tz)
        self._fixed = fixed.astimezone(self.tz) if fixed else None

    def now(self) -> datetime:
        return self._fixed if self._fixed else datetime.now(self.tz)

    def set(self, dt: datetime) -> None:
        self._fixed = dt.astimezone(self.tz)

    def advance(self, **kwargs: float) -> None:
        self._fixed = self.now() + timedelta(**kwargs)

    def local(self, dt: datetime) -> datetime:
        return dt.astimezone(self.tz)


def to_iso(dt: datetime | None) -> str | None:
    """统一存 UTC，带 Z 后缀（沿用 M0 v0.1 的决定）。"""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fmt_local(dt: datetime | str | None, clock: Clock, with_time: bool = True) -> str:
    """给人看的本地时间，例如「10月9日（周五）18:00」。"""
    if isinstance(dt, str):
        dt = from_iso(dt)
    if dt is None:
        return "无"
    d = clock.local(dt)
    text = f"{d.month}月{d.day}日（周{'一二三四五六日'[d.weekday()]}）"
    return f"{text}{d:%H:%M}" if with_time else text
