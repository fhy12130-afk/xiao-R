"""能力（手脚）：都通过 policy.py 调用，自己不判断风险。

v0.1 只有低风险能力：导出 .ics 日历文件、生成消息草稿（不发送）。
以后接 MCP 能力服务器（待办、日历、Home Assistant）时，也挂在这一层。
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from .clock import Clock, from_iso, to_iso
from .storage import Store


def _ics_time(dt) -> str:
    return to_iso(dt).replace("-", "").replace(":", "")


def export_ics(store: Store, clock: Clock, export_dir: Path) -> dict:
    """把有期限的承诺导出成 .ics，可以导入系统日历。敏感记忆不导出。每次写新文件，不覆盖。"""
    rows = store.all("SELECT * FROM memories WHERE status = 'active' AND kind = 'commitment' "
                     "AND due_at IS NOT NULL AND sensitivity = 'normal' ORDER BY due_at")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//abs-lab//v0.1//ZH"]
    for mem in rows:
        due = from_iso(mem["due_at"])
        lines += ["BEGIN:VEVENT", f"UID:{mem['id']}@abs-lab", f"DTSTAMP:{_ics_time(clock.now())}"]
        if mem["due_has_time"]:
            lines += [f"DTSTART:{_ics_time(due - timedelta(minutes=30))}", f"DTEND:{_ics_time(due)}"]
        else:
            day = clock.local(due).strftime("%Y%m%d")
            lines += [f"DTSTART;VALUE=DATE:{day}"]
        summary = mem["title"].replace(",", "\\,").replace(";", "\\;")
        lines += [f"SUMMARY:{summary}", f"DESCRIPTION:#{mem['handle']} 来自 abs-lab", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    export_dir.mkdir(parents=True, exist_ok=True)
    path = export_dir / f"abs-{clock.now():%Y%m%d-%H%M%S}.ics"
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return {"path": str(path), "events": len(rows)}


def draft_message(params: dict) -> dict:
    """只生成草稿给用户自己复制发送。系统不会替用户发出去。"""
    to = params.get("to") or "对方"
    body = params.get("text") or ""
    return {"draft": f"（发给{to}的草稿）{body}", "sent": False}
