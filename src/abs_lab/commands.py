"""编号命令：完成 #3 / 推迟 #3 2小时 / 不用了 #3 / 删除 #3 / 确认删除 #3 / 暂停 #3 / 恢复 #3 / #3 好 / 撤销。

命令必须带 #，避免把「完成3份作业」误当成命令。
"""
from __future__ import annotations

import re
from datetime import timedelta

from . import edits, render
from .care import record_reaction
from .clock import fmt_local, from_iso, to_iso
from .timerules import next_occurrence

_HANDLE_CMD = re.compile(r"^(完成|做完了|推迟|晚点|稍后|不用了|取消提醒|删除|忘记|忘掉|确认删除|取消删除|暂停|恢复)"
                         r"\s*#(\d+)\s*(.*)$")
_HANDLE_REPLY = re.compile(r"^#(\d+)\s*(好|记住|确认|可以|是的|不用|不要|算了|别记)\s*$")
_DURATION = re.compile(r"(\d+|半)\s*(小时|分钟|天)")


def _learn(core, signal_type: str, value: dict, *, subject_id: str | None = None) -> None:
    learning = getattr(core, "learning", None)
    if not learning:
        return
    try:
        learning.record(signal_type, value, subject_id=subject_id, plugin_id="builtin.chat",
                        ts=to_iso(core.clock.now()))
    except (TypeError, ValueError):
        # Learning is advisory and must never break an ordinary command.
        return


def dispatch(core, text: str) -> str | None:
    t = text.strip()
    if t.startswith("/"):
        from .slash import run_slash
        return run_slash(core, t)
    if t in ("撤销", "撤回"):
        return undo(core)
    if t in ("确认清空所有数据", "取消清空"):
        return clear_all(core, confirm=t.startswith("确认"))
    if (reply := edits.run(core, t)) is not None:
        return reply
    if (m := _HANDLE_REPLY.match(t)):
        return reply_to(core, int(m.group(1)), m.group(2) in ("好", "记住", "确认", "可以", "是的"))
    if not (m := _HANDLE_CMD.match(t)):
        return None
    verb, handle, rest = m.group(1), int(m.group(2)), m.group(3)
    mem = core.memory.get(handle)
    if verb == "取消删除":
        return cancel_delete(core, handle)
    if mem is None:
        return f"没有找到 #{handle}。"
    if verb in ("完成", "做完了"):
        return complete(core, mem)
    if verb in ("推迟", "晚点", "稍后"):
        return snooze(core, mem, rest)
    if verb in ("不用了", "取消提醒"):
        return dismiss(core, mem)
    if verb in ("删除", "忘记", "忘掉"):
        return request_delete(core, mem)
    if verb == "确认删除":
        return confirm_delete(core, mem)
    if verb == "暂停":
        core.scheduler.cancel(mem["id"])
        core.memory.set_status(mem, "paused", "memory.paused")
        return f"已暂停 #{handle}：不会再被想起，也不会提醒。说「恢复 #{handle}」可以恢复。"
    core.memory.set_status(mem, "active", "memory.resumed")
    reminder = core.scheduler.plan(core.memory.get(handle))
    return f"已恢复 #{handle}。{render.reminder_note(reminder, core.clock)}"


def complete(core, mem: dict) -> str:
    """重复的事：完成的是这一次（提醒发出时已经排好下一次；提前完成就跳到下一次）。其他的：标记完成。"""
    record_reaction(core.store, mem["id"], "done")
    _learn(core, "reminder_reaction", {"reaction": "done", "category": mem.get("category", "")}, subject_id=mem["id"])
    core.scheduler.close(mem["id"], "done")
    if mem.get("recurrence") and mem.get("due_at"):
        fired = core.store.one("SELECT 1 AS x FROM reminders WHERE memory_id = ? AND status = 'done'", (mem["id"],))
        if not fired:  # 还没提醒就做完了：这一次跳过
            nxt = next_occurrence(core.clock.local(from_iso(mem["due_at"])), mem["recurrence"])
            mem = core.memory.update(mem, due_at=to_iso(nxt))
        core.scheduler.plan(core.memory.get(mem["id"]))
        return core.say("done", title=render.title(mem, core.private)) + f"下一次：{render.due_text(core.memory.get(mem['id']), core.clock)}。"
    core.scheduler.cancel(mem["id"])
    core.memory.set_status(mem, "done", "memory.done")
    return core.say("done", title=render.title(mem, core.private))


def snooze(core, mem: dict, rest: str) -> str:
    minutes = 60
    if (m := _DURATION.search(rest)):
        n = 0.5 if m.group(1) == "半" else int(m.group(1))
        minutes = int(n * {"小时": 60, "分钟": 1, "天": 1440}[m.group(2)])
    record_reaction(core.store, mem["id"], "snoozed")
    _learn(core, "reminder_reaction", {"reaction": "snooze", "minutes": minutes, "category": mem.get("category", "")}, subject_id=mem["id"])
    reminder = core.scheduler.snooze(mem, minutes)
    return core.say("snoozed", title=render.title(mem, core.private), when=fmt_local(reminder["fire_at"], core.clock))


def dismiss(core, mem: dict) -> str:
    """不用了：这件事不再提醒（重复的事整个停掉，说「恢复 #编号」可以恢复）。"""
    record_reaction(core.store, mem["id"], "dismissed")
    _learn(core, "reminder_reaction", {"reaction": "dismiss", "category": mem.get("category", "")}, subject_id=mem["id"])
    core.scheduler.close(mem["id"], "dismissed")
    core.scheduler.cancel(mem["id"])
    if mem["kind"] == "commitment" or mem.get("recurrence"):
        core.memory.set_status(mem, "dismissed" if mem["kind"] == "commitment" else "paused", "memory.dismissed")
    return core.say("dismissed", title=render.title(mem, core.private)) + (f"说「恢复 #{mem['handle']}」可以恢复。" if mem.get("recurrence") else "")


def request_delete(core, mem: dict) -> str:
    # 动作描述里只写编号，不写正文，删除后不会在动作记录里留下内容
    res = core.policy.request("memory.delete", f"删除记忆 #{mem['handle']}", {"memory_id": mem["id"]})
    return (f"删除是高风险操作，需要确认：会删掉 #{mem['handle']}「{render.title(mem, core.private)}」、它的提醒和 Markdown 文件，"
            f"原话会改成「[已删除]」。确认请回复「确认删除 #{mem['handle']}」，"
            f"不删请回复「取消删除 #{mem['handle']}」。") if res["status"] == "requires_confirmation" else str(res)


def _pending_delete(core, mem_id: str) -> dict | None:
    return next((a for a in core.policy.awaiting()
                 if a["action_type"] == "memory.delete" and a["params"].get("memory_id") == mem_id), None)


def confirm_delete(core, mem: dict) -> str:
    action = _pending_delete(core, mem["id"])
    if not action:
        return f"#{mem['handle']} 没有等待确认的删除请求。先说「删除 #{mem['handle']}」。"
    res = core.policy.confirm(action["id"])
    if res["status"] != "completed":
        return f"删除失败：{res.get('error', {}).get('message', res['status'])}"
    s = res["result"]
    file_note = "Markdown 文件 1 个" if s["vault_file"] else "没有 Markdown 文件（敏感或未确认的记忆本来就不写文件）"
    return (f"已删除 #{mem['handle']}：记忆 1 条、提醒 {s['reminders']} 条、{file_note}，"
            f"相关决策记录 {s['decisions_redacted']} 条已抹掉正文，原话已改成「[已删除]」。")


def cancel_delete(core, handle: int) -> str:
    mem = core.memory.get(handle)
    action = _pending_delete(core, mem["id"]) if mem else None
    if action:
        core.policy.cancel(action["id"])
    if mem:
        core.memory.mirror(mem)  # 如果是在文件夹里删的文件，这里把文件恢复
    return f"好的，#{handle} 不删除。"


def clear_all(core, confirm: bool) -> str:
    """清空全部数据：先用 /清空数据 发起，10 分钟内回复「确认清空所有数据」才执行。"""
    action = next((a for a in core.policy.awaiting() if a["action_type"] == "data.delete_all"), None)
    if not action or from_iso(action["created_at"]) < core.clock.now() - timedelta(minutes=10):
        return "没有等待确认的清空请求。先输入 /清空数据。" if confirm else "好的，不清空。"
    if not confirm:
        core.policy.cancel(action["id"])
        return "好的，不清空。"
    res = core.policy.confirm(action["id"])
    if res["status"] != "completed":
        return f"清空失败：{res.get('error', {}).get('message', res['status'])}"
    c = res["result"]
    return (f"已清空：记忆 {c['memories']} 条、提醒 {c['reminders']} 条、原始记录 {c['context_items']} 条，"
            f"Markdown 文件已删除。审计日志保留（只有编号和动作，没有正文）。")


def undo(core) -> str:
    """撤销刚刚（10 分钟内）由系统写入的记忆。这是撤回系统自己的动作，所以不走删除确认。"""
    row = core.store.one("SELECT * FROM memories WHERE status IN ('active', 'pending_confirm') "
                         "ORDER BY handle DESC LIMIT 1")
    if not row or from_iso(row["created_at"]) < core.clock.now() - timedelta(minutes=10):
        return "没有可以撤销的内容（只能撤销 10 分钟内刚记下的）。更早的记忆请用「删除 #编号」。"
    core.memory.delete(row)
    core.store.audit(to_iso(core.clock.now()), "memory.undone", row["id"])
    return f"已撤销：#{row['handle']}「{render.title(row, core.private)}」已删除，原话已改成「[已删除]」。"


def reply_to(core, handle: int, yes: bool) -> str:
    mem = core.memory.get(handle)
    if not mem or mem["status"] != "pending_confirm":
        return f"#{handle} 不在等待确认。"
    if not yes:
        core.memory.reject(mem)
        return core.say("rejected")
    mem = core.memory.confirm(mem)
    reminder = core.scheduler.plan(mem)
    return core.say("confirmed", title=render.title(mem, core.private), handle=str(mem["handle"]),
                    extra=render.reminder_note(reminder, core.clock))
