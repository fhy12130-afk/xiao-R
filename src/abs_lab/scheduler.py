"""提醒调度：算提醒时间，到点发出提醒并写清楚为什么。

提醒时间规则：
- 「提醒我…」：就在用户说的时间（只说了日期就是当天 9:00）。
- 约定（有具体时间）：提前 30 分钟。重要日子：前一天 9:00。
- 有具体时间的截止：提前 2 小时；只有日期的截止：当天 9:00。
- 没有期限的承诺：3 天后 10:00 问一下进展（安静模式下不问）。
v0.2：重复的事（每天/工作日/每周/每月/每年）发出后自动排下一次；
截止提醒发出后用户一直没回应，第二天 10:00 问一次「完成了吗」（安静模式下不问）；
推迟只影响这一次，不会打乱后面的安排。
"""
from __future__ import annotations

from datetime import timedelta

from .care import record_decision
from .clock import Clock, fmt_local, from_iso, to_iso
from .patterns import RECURRENCE_LABEL
from .storage import Store, new_id
from .timerules import next_occurrence

_NO_OVERDUE = {"reminder", "appointment"}


def explain(mem: dict, clock: Clock) -> str:
    who = mem.get("counterpart") or "别人"
    due = mem.get("due_at")
    when = fmt_local(due, clock, with_time=bool(mem.get("due_has_time"))) if due else ""
    said = f"（你在{fmt_local(mem['created_at'], clock, with_time=False)}说的，#{mem['handle']}）"
    text = {
        "reminder": f"你让我这个时间提醒你：{mem['title']}",
        "i_promised": f"你答应{who}的事，时间是{when}：「{mem['content']}」",
        "entrusted": f"{who}托付给你的事，时间是{when}：「{mem['content']}」",
        "appointment": f"你有个约定在{when}：「{mem['content']}」",
        "person_date": f"明天是{mem['title']}",
    }.get(mem["category"], f"你记下的事，时间是{when}：「{mem['content']}」")
    if not due and mem["kind"] == "commitment":
        text = f"这件事没有说期限，过了三天来问一下进展：「{mem['content']}」"
    if mem.get("recurrence") and mem["category"] != "person_date":
        text = f"{RECURRENCE_LABEL[mem['recurrence']]}的事，这次在{when}：{mem['title']}"
    return text + said


class Scheduler:
    def __init__(self, store: Store, clock: Clock, profile_time_getter=None):
        self.store, self.clock = store, clock
        self.profile_time_getter = profile_time_getter

    def cancel(self, memory_id: str, kinds: tuple[str, ...] = ("due", "followup", "snooze", "overdue")) -> None:
        marks = ",".join("?" * len(kinds))
        self.store.execute(f"UPDATE reminders SET status = 'cancelled' WHERE memory_id = ? "
                           f"AND status = 'scheduled' AND kind IN ({marks})", (memory_id, *kinds))

    def plan(self, mem: dict) -> dict | None:
        self.cancel(mem["id"], ("due", "followup"))
        schedulable = mem["kind"] == "commitment" or mem["category"] == "person_date"
        if mem["status"] != "active" or not schedulable:
            return None
        now = self.clock.now()
        due = from_iso(mem.get("due_at"))
        if due is None:
            fire = (now + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
            return self._insert(mem, "followup", fire, explain(mem, self.clock))
        fire = self._fire_time(mem, self.clock.local(due))
        while fire <= now and mem.get("recurrence"):  # 重复的事：过去的那次跳过，排到下一次
            due = next_occurrence(self.clock.local(due), mem["recurrence"])
            mem = {**mem, "due_at": to_iso(due)}
            self.store.execute("UPDATE memories SET due_at = ? WHERE id = ?", (mem["due_at"], mem["id"]))
            fire = self._fire_time(mem, due)
        if fire <= now:
            fire = now + timedelta(minutes=1)
        return self._insert(mem, "due", fire, explain(mem, self.clock))

    def _fire_time(self, mem: dict, d):
        cat = mem["category"]
        if cat == "reminder":
            fire = d
            if self.profile_time_getter:
                try:
                    earliest = self.profile_time_getter()
                    if earliest:
                        candidate = d.replace(hour=earliest[0], minute=earliest[1], second=0, microsecond=0)
                        if fire < candidate: fire = candidate
                except Exception:
                    pass
            return fire
        if cat == "person_date":
            fire = d.replace(hour=9, minute=0) - timedelta(days=1)
            return self._clamp_time(fire, fire)
        if cat == "appointment" and mem["due_has_time"]:
            fire = d - timedelta(minutes=30)
            return self._clamp_time(fire, d)
        if mem["due_has_time"]:
            fire = d - timedelta(hours=2)
        else:
            fire = d.replace(hour=9, minute=0)
        # A confirmed reminder-timing profile may postpone a reminder, but can
        # never make it earlier than the user's normal schedule.
        if self.profile_time_getter:
            try:
                earliest = self.profile_time_getter()
                if earliest:
                    candidate = d.replace(hour=earliest[0], minute=earliest[1], second=0, microsecond=0)
                    if fire < candidate:
                        fire = candidate
            except Exception:
                pass
        return fire

    def _clamp_time(self, fire, anchor):
        if not self.profile_time_getter:
            return fire
        try:
            earliest = self.profile_time_getter()
            if earliest:
                candidate = anchor.replace(hour=earliest[0], minute=earliest[1], second=0, microsecond=0)
                if fire < candidate: return candidate
        except Exception:
            pass
        return fire

    def close(self, memory_id: str, status: str) -> None:
        """用户对提醒做出反应：已发出的标记为该状态，排着的跟进、推迟、逾期询问取消。"""
        self.store.execute("UPDATE reminders SET status = ? WHERE memory_id = ? AND status = 'fired'",
                           (status, memory_id))
        self.cancel(memory_id, ("followup", "snooze", "overdue"))

    def snooze(self, mem: dict, minutes: int = 60) -> dict:
        self.store.execute("UPDATE reminders SET status = 'snoozed' WHERE memory_id = ? AND status = 'fired'",
                           (mem["id"],))
        self.cancel(mem["id"], ("snooze", "overdue"))
        if not mem.get("recurrence"):
            self.cancel(mem["id"], ("due",))
        fire = self.clock.now() + timedelta(minutes=minutes)
        return self._insert(mem, "snooze", fire, "你让我稍后再提醒：" + explain(mem, self.clock))

    def _insert(self, mem: dict, kind: str, fire, reason: str) -> dict:
        rid = new_id("rem")
        self.store.execute(
            "INSERT INTO reminders(id, memory_id, kind, fire_at, status, reason, created_at) VALUES (?,?,?,?,?,?,?)",
            (rid, mem["id"], kind, to_iso(fire), "scheduled", reason, to_iso(self.clock.now())))
        return self.store.one("SELECT * FROM reminders WHERE id = ?", (rid,))

    def upcoming(self, memory_id: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM reminders WHERE status = 'scheduled'", ()
        if memory_id:
            sql, params = sql + " AND memory_id = ?", (memory_id,)
        return self.store.all(sql + " ORDER BY fire_at", params)

    def tick(self, proactivity: str) -> list[dict]:
        """到点的提醒标记为已发出，并各记一条关心决策。返回本次发出的提醒。"""
        now = to_iso(self.clock.now())
        fired = []
        for rem in self.store.all("SELECT * FROM reminders WHERE status = 'scheduled' AND fire_at <= ? "
                                  "ORDER BY fire_at", (now,)):
            if rem["kind"] in ("followup", "overdue") and proactivity == "quiet":
                continue
            mem = self.store.one("SELECT * FROM memories WHERE id = ?", (rem["memory_id"],))
            if not mem or mem["status"] != "active":
                self.store.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ?", (rem["id"],))
                continue
            self.store.execute("UPDATE reminders SET status = 'fired', fired_at = ? WHERE id = ?", (now, rem["id"]))
            did = record_decision(self.store, self.clock, "reminder", "remind", [mem["id"]], rem["reason"])
            self.store.audit(now, "reminder.fired", rem["id"], memory_id=mem["id"], kind=rem["kind"])
            fired.append({**rem, "status": "fired", "memory": mem, "decision_id": did})
            if mem.get("recurrence") and rem["kind"] == "due":
                nxt = next_occurrence(self.clock.local(from_iso(mem["due_at"])), mem["recurrence"])
                self.store.execute("UPDATE memories SET due_at = ? WHERE id = ?", (to_iso(nxt), mem["id"]))
                self.plan({**mem, "due_at": to_iso(nxt)})
            elif rem["kind"] == "due" and mem["kind"] == "commitment" and mem["category"] not in _NO_OVERDUE:
                ask = (self.clock.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
                self._insert(mem, "overdue", ask, f"昨天提醒过你，还没收到回应，完成了吗？「{mem['content']}」"
                                                  f"（#{mem['handle']}）")
        return fired
