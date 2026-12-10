"""确认卡片的回复：好 / 不用 / 改成：… / 标为敏感 / 标为一般。只对 30 分钟内刚提出的那一批有效。"""
from __future__ import annotations

import re
from datetime import timedelta

from . import render
from .clock import from_iso, to_iso
from .extractor import extract
from .timeparse import parse_time

YES = re.compile(r"^(好|好的|行|可以|记住|记下|确认|是的|对|嗯+|没问题|ok)[!！。.~]*$", re.I)
NO = re.compile(r"^(不用|不要|算了|不记|别记|取消|不必|no)[了!！。.]*$", re.I)
EDIT = re.compile(r"^改(?:成|为)[:：\s]*(.+)$")
SENS = re.compile(r"^标(?:为|成)(敏感|一般)$")
WINDOW = timedelta(minutes=30)


def latest_batch(core) -> list[dict]:
    items = core.memory.pending()
    if not items:
        return []
    newest = max(items, key=lambda m: m["created_at"])
    if from_iso(newest["created_at"]) < core.clock.now() - WINDOW:
        return []
    return [m for m in items if m["source_context_id"] == newest["source_context_id"]]


def resolve(core, text: str) -> str | None:
    t = text.strip()
    if not (YES.match(t) or NO.match(t) or EDIT.match(t) or SENS.match(t)):
        return None
    batch = latest_batch(core)
    if not batch:
        return None
    if YES.match(t):
        notes = []
        for mem in batch:
            mem = core.memory.confirm(mem)
            reminder = core.scheduler.plan(mem)
            notes.append(core.say("confirmed", title=render.title(mem, core.private), handle=str(mem["handle"]),
                                  extra=render.reminder_note(reminder, core.clock)))
        return "\n".join(notes)
    if NO.match(t):
        for mem in batch:
            core.memory.reject(mem)
        return core.say("rejected")
    mem = batch[-1]
    if (m := EDIT.match(t)):
        new = m.group(1).strip()
        fields = {"content": new, "title": (extract(new, core.clock.now()) or [None])[0]}
        fields["title"] = fields["title"].title if fields["title"] else new[:24]
        if mem["kind"] == "commitment":
            when = parse_time(new, core.clock.now())
            fields.update(due_at=to_iso(when.dt) if when else None, due_has_time=int(bool(when and when.has_time)))
        mem = core.memory.update(mem, **fields)
    else:
        mem = core.memory.update(mem, sensitivity="sensitive" if SENS.match(t).group(1) == "敏感" else "normal")
    return "已修改，请再确认一次：\n" + render.card(mem, core.clock, core.private) + "\n" + render.card_hint(1)
