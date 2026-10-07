"""简报和统计。统计用来验收第一阶段：确认率、提醒被「不用了」的比例、高风险误执行次数。"""
from __future__ import annotations

from datetime import timedelta

from . import render
from .clock import fmt_local, from_iso


def brief(core) -> dict:
    """M0 /brief 的格式：title / summary / sections[{title, items[{text, sources}]}]。"""
    now = core.clock.now()
    today, overdue, soon = [], [], []
    for mem in core.memory.list(("active",), kind="commitment"):
        if not mem.get("due_at"):
            continue
        due = core.clock.local(from_iso(mem["due_at"]))
        if due < now:
            overdue.append(mem)
        elif due.date() == now.date():
            today.append(mem)
        elif due.date() <= now.date() + timedelta(days=3):
            soon.append(mem)
    dates = [m for m in core.memory.list(("active",)) if m["category"] == "person_date" and m.get("due_at")
             and 0 <= (from_iso(m["due_at"]) - now).days <= 14]
    sections = []
    for title, mems in (("今天", today), ("已经过期", overdue), ("未来三天", soon), ("两周内的重要日子", dates),
                        ("等你确认", core.memory.pending())):
        if mems:
            sections.append({"title": title, "items": [
                {"text": render.line(m, core.clock, core.private), "memory_id": m["id"],
                 "sources": [m["source_context_id"]]} for m in mems[:5]]})
    count = sum(len(s["items"]) for s in sections)
    return {"date": now.date().isoformat(), "title": "今日简报",
            "summary": f"有 {count} 件事需要注意。" if count else "没有需要你注意的事。", "sections": sections}


def brief_text(core) -> str:
    data = brief(core)
    lines = [f"{data['title']}（{fmt_local(core.clock.now(), core.clock, with_time=False)}）：{data['summary']}"]
    for section in data["sections"]:
        lines.append(f"{section['title']}：")
        lines += [f"  {item['text']}" for item in section["items"]]
    return "\n".join(lines)


def stats(core) -> dict:
    def n(sql: str, params: tuple = ()) -> int:
        return core.store.one(sql, params)["n"]

    proposals = n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'memory.created' "
                  "AND detail LIKE '%pending_confirm%'")
    confirmed = n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'memory.confirmed'")
    fired = n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'reminder.fired'")
    reactions = {r["reaction"]: r["n"] for r in core.store.all(
        "SELECT reaction, COUNT(*) AS n FROM care_decisions WHERE trigger = 'reminder' "
        "AND reaction IS NOT NULL GROUP BY reaction")}
    unconfirmed_high = n(
        "SELECT COUNT(*) AS n FROM actions a WHERE a.risk_level IN ('high', 'critical') "
        "AND a.status = 'completed' AND NOT EXISTS (SELECT 1 FROM audit_log l WHERE l.ref_id = a.id "
        "AND l.event = 'action.requires_confirmation')")
    return {
        "memories_active": n("SELECT COUNT(*) AS n FROM memories WHERE status = 'active'"),
        "proposals": proposals, "confirmed": confirmed,
        "confirm_rate": round(confirmed / proposals, 2) if proposals else None,
        "reminders_fired": fired, "reactions": reactions,
        "dismiss_rate": round(reactions.get("dismissed", 0) / fired, 2) if fired else None,
        "suggestions": n("SELECT COUNT(*) AS n FROM care_decisions WHERE outcome = 'suggest'"),
        "policy_blocked": n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'action.failed'"),
        "high_risk_executed_without_confirmation": unconfirmed_high,
        "llm_calls": n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'llm.call'"),
        "llm_failed": n("SELECT COUNT(*) AS n FROM audit_log WHERE event = 'llm.call' "
                        "AND detail NOT LIKE '%\"outcome\": \"ok\"%'"),
    }


def stats_text(core) -> str:
    s = stats(core)
    pct = lambda v: "暂无" if v is None else f"{v:.0%}"  # noqa: E731
    return "\n".join([
        f"已保存的记忆：{s['memories_active']} 条",
        f"提议 {s['proposals']} 条，确认 {s['confirmed']} 条，确认率 {pct(s['confirm_rate'])}（目标 40% 以上）",
        f"发出提醒 {s['reminders_fired']} 次，用户反应：{s['reactions'] or '暂无'}",
        f"提醒被说「不用了」的比例：{pct(s['dismiss_rate'])}（粗略的错误提醒率，目标 20% 以下）",
        f"顺带提起 {s['suggestions']} 次；被策略拦下的动作 {s['policy_blocked']} 次",
        f"高风险动作未经确认就执行：{s['high_risk_executed_without_confirmation']} 次（必须为 0）",
        f"调用模型 {s['llm_calls']} 次，失败 {s['llm_failed']} 次（失败时改用本地规则）",
    ])
