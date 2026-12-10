"""Local notification adapter with sensitive redaction and quiet-hour merging."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Callable

GENERIC = "有一条提醒，请打开 AI 后台秘书查看"

@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    sensitive: bool = False
    count: int = 1

class NotificationSender:
    """Keep delivery local and injectable for desktop, web and tests.

    ``deliver`` is intentionally a callback: the plugin never opens a network
    connection. Quiet notifications are held in memory and flushed as one
    generic notification after quiet hours.
    """
    def __init__(self, deliver: Callable[[Notification], None] | None = None,
                 *, quiet_start: time = time(22, 0), quiet_end: time = time(8, 0)):
        self.deliver = deliver
        self.quiet_start, self.quiet_end = quiet_start, quiet_end
        self._pending: list[Notification] = []

    def in_quiet_hours(self, now: datetime) -> bool:
        current = now.timetz().replace(tzinfo=None)
        if self.quiet_start <= self.quiet_end:
            return self.quiet_start <= current < self.quiet_end
        return current >= self.quiet_start or current < self.quiet_end

    def send(self, body: str, *, sensitive: bool = False, now: datetime | None = None) -> Notification | None:
        if self.deliver is None:
            return None
        item = Notification("AI 后台秘书", GENERIC if sensitive else str(body or "有一条提醒"), sensitive=sensitive)
        if self.in_quiet_hours(now or datetime.now().astimezone()):
            self._pending.append(item)
            return None
        self.deliver(item)
        return item

    def flush(self, *, now: datetime) -> Notification | None:
        if self.deliver is None or not self._pending or self.in_quiet_hours(now):
            return None
        sensitive = any(item.sensitive for item in self._pending)
        count = len(self._pending)
        body = GENERIC if sensitive else f"你有 {count} 条待处理提醒"
        item = Notification("AI 后台秘书", body, sensitive=sensitive, count=count)
        self.deliver(item)
        self._pending.clear()
        return item

    @property
    def pending_count(self) -> int:
        return len(self._pending)
