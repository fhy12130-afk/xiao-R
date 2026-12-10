"""修改已有记忆：改时间 #3 周六下午3点 / 改内容 #3 … / 标为敏感 #3 / 标为一般 #3 / #3 改成：…"""
from __future__ import annotations

import re

from . import render
from .clock import to_iso
from .extractor import extract
from .timeparse import parse_time

EDIT_CMD = re.compile(r"^(改时间|改日期|改内容|标为敏感|标成敏感|标为一般|标成一般)\s*#(\d+)\s*[:：]?\s*(.*)$")
EDIT_REPLY = re.compile(r"^#(\d+)\s*改(?:成|为)[:：\s]*(.+)$")


def apply_text(core, mem: dict, new: str) -> dict:
    """用新的一句话替换内容；如果是承诺，按新句子重新算时间。"""
    found = extract(new, core.clock.now())
    fields = {"content": new, "title": found[0].title if found else new[:24]}
    if mem["kind"] == "commitment":
        when = parse_time(new, core.clock.now())
        if when:
            fields.update(due_at=to_iso(when.dt), due_has_time=int(when.has_time))
    mem = core.memory.update(mem, **fields)
    if mem["status"] == "active":
        core.scheduler.plan(mem)
    return mem


def run(core, text: str) -> str | None:
    t = text.strip()
    if (m := EDIT_REPLY.match(t)):
        mem = core.memory.get(m.group(1))
        if not mem:
            return f"没有找到 #{m.group(1)}。"
        mem = apply_text(core, mem, m.group(2).strip())
        tail = render.card_hint(1) if mem["status"] == "pending_confirm" else "已保存修改。"
        return "已修改：\n" + render.card(mem, core.clock, core.private) + "\n" + tail
    if not (m := EDIT_CMD.match(t)):
        return None
    verb, mem, rest = m.group(1), core.memory.get(m.group(2)), m.group(3).strip()
    if not mem:
        return f"没有找到 #{m.group(2)}。"
    if verb in ("改时间", "改日期"):
        when = parse_time(rest, core.clock.now())
        if not when:
            return f"没听懂新的时间「{rest}」。可以说「改时间 #{mem['handle']} 周六下午3点」。"
        mem = core.memory.update(mem, due_at=to_iso(when.dt), due_has_time=int(when.has_time))
        reminder = core.scheduler.plan(mem) if mem["status"] == "active" else None
        return f"#{mem['handle']} 的时间改成 {render.due_text(mem, core.clock)}。{render.reminder_note(reminder, core.clock)}"
    if verb == "改内容":
        if not rest:
            return f"请在后面写上新内容，例如「改内容 #{mem['handle']} 周六前把报告发给小王」。"
        mem = apply_text(core, mem, rest)
        return f"#{mem['handle']} 已改成「{render.title(mem, core.private)}」。"
    sensitive = "敏感" in verb
    mem = core.memory.update(mem, sensitivity="sensitive" if sensitive else "normal")
    sensitive = mem["sensitivity"] == "sensitive"
    note = "不再写入 Markdown 文件，默认不发给云端模型，也不会导出到日历。" if sensitive else "会写入 Markdown 镜像。"
    return f"#{mem['handle']} 已标为{'敏感' if sensitive else '一般'}：{note}"
