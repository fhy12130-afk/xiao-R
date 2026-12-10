"""把记忆、提醒变成给人看的文字。确认卡片由程序生成，不交给模型改写，保证存进去的就是看到的。"""
from __future__ import annotations

from .clock import Clock, fmt_local, from_iso
from .privacy import HIDDEN_TITLE
from .patterns import CATEGORY_LABEL, RECURRENCE_LABEL


def due_text(mem: dict, clock: Clock) -> str:
    if not mem.get("due_at"):
        return "没有说期限"
    when = fmt_local(mem["due_at"], clock, with_time=bool(mem.get("due_has_time")))
    if mem.get("recurrence"):
        return f"{RECURRENCE_LABEL[mem['recurrence']]}，下一次 {when}"
    return when


def title(mem: dict, private: bool) -> str:
    return mem["title"] if private or mem["sensitivity"] == "normal" else HIDDEN_TITLE


def card(mem: dict, clock: Clock, private: bool = True) -> str:
    if not private and mem["sensitivity"] == "sensitive":
        return f"  #{mem['handle']} {HIDDEN_TITLE}"
    lines = [f"  #{mem['handle']} {mem['title']}",
             f"    类型：{CATEGORY_LABEL.get(mem['category'], mem['category'])}"]
    if mem.get("counterpart"):
        lines.append(f"    涉及：{mem['counterpart']}")
    if mem["kind"] == "commitment" or mem.get("recurrence"):
        lines.append(f"    时间：{due_text(mem, clock)}")
    sens = "敏感（不写入 Markdown 文件，默认不发给云端模型）" if mem["sensitivity"] == "sensitive" else "一般"
    lines.append(f"    敏感等级：{sens}")
    lines.append(f"    原话：「{mem['content']}」")
    return "\n".join(lines)


def card_hint(count: int) -> str:
    if count > 1:
        return ("回复「好」全部记下，「不用」全部不记；也可以单独处理：「#编号 好」「#编号 不用」「#编号 改成：…」"
                "「标为敏感 #编号」。")
    return "回复「好」记下这条，「不用」就不记，「改成：…」修改内容，「标为敏感 / 标为一般」修改敏感等级。"


def line(mem: dict, clock: Clock, private: bool = True) -> str:
    parts = [f"#{mem['handle']}", f"[{CATEGORY_LABEL.get(mem['category'], mem['category'])}]", title(mem, private)]
    if mem.get("due_at"):
        parts.append(f"· {due_text(mem, clock)}")
        due = from_iso(mem["due_at"])
        if mem["status"] == "active" and mem["kind"] == "commitment" and due < clock.now():
            parts.append("· 已过期")
    if mem["sensitivity"] == "sensitive":
        parts.append("· 敏感")
    if mem["status"] not in ("active", "pending_confirm"):
        parts.append(f"· {({'done': '已完成', 'paused': '已暂停', 'dismissed': '已取消'}).get(mem['status'], mem['status'])}")
    return " ".join(parts)


def reminder_note(reminder: dict | None, clock: Clock) -> str:
    if not reminder:
        return ""
    return f"会在{fmt_local(reminder['fire_at'], clock)}提醒你。"
