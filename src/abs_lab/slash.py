"""斜杠命令。"""
from __future__ import annotations

from . import datatools, insights, persona, render
from .clock import fmt_local, to_iso

HELP = """可以直接说：
  「我答应小王周五前把报告发给他」「我对芝麻过敏，我妈不吃辣」「每周三下午3点组会」
  「我答应过小王什么？」「我上周答应谁什么了？」（从记忆里找答案，并标出依据）
查看：/记忆  /待确认  /提醒  /人物  /搜索 关键词  /简报  /统计
修改：改时间 #3 周六下午3点 · 改内容 #3 … · 标为敏感 #3 · 标为一般 #3 · #3 改成：…
提醒：完成 #3 · 推迟 #3 2小时 · 不用了 #3 · 暂停 #3 · 恢复 #3
删除：删除 #3 · 撤销（10 分钟内）· /清空数据
数据：/导出数据（JSON）· /导出日历（.ics）· /同步（读回 Obsidian 里的修改）
设置：/主动程度 安静|标准|积极 · /人格 butler|concise|nagging · /私密通道 开|关 · /云端敏感 开|关
其他：/草稿 对象 内容 · /发送 对象 内容（第一阶段禁用，会改成草稿）"""

_LEVEL = {"安静": "quiet", "标准": "standard", "积极": "active",
          "quiet": "quiet", "standard": "standard", "active": "active"}
_LEVEL_CN = {"quiet": "安静", "standard": "标准", "active": "积极"}
_ONOFF = {"开": "true", "关": "false", "on": "true", "off": "false"}


def _set(core, key: str, value: str) -> None:
    core.store.set_setting(key, value)
    core.store.audit(to_iso(core.clock.now()), "settings.changed", None, key=key, value=value)


def run_slash(core, t: str) -> str:
    cmd, _, arg = t[1:].partition(" ")
    arg = arg.strip()
    lines = lambda mems: "\n".join(render.line(m, core.clock, core.private) for m in mems)  # noqa: E731
    if cmd in ("帮助", "help"):
        return HELP
    if cmd in ("记忆", "memories"):
        return lines(core.memory.list(("active", "paused"))) or "还没有记忆。"
    if cmd in ("待确认", "pending"):
        mems = core.memory.pending()
        return ("\n".join(render.card(m, core.clock, core.private) for m in mems) + "\n" + render.card_hint(len(mems))
                if mems else "没有等待确认的内容。")
    if cmd in ("提醒", "reminders"):
        out = []
        for r in core.scheduler.upcoming():
            mem = core.memory.get(r["memory_id"])
            if mem:
                out.append(f"{fmt_local(r['fire_at'], core.clock)} · {render.line(mem, core.clock, core.private)}")
        return "\n".join(out) or "没有待发的提醒。"
    if cmd in ("搜索", "search", "找"):
        if not arg:
            return "用法：/搜索 关键词"
        return lines(datatools.search(core, arg)) or f"没有找到和「{arg}」有关的记忆。"
    if cmd in ("人物", "people"):
        groups = datatools.people(core)
        if not core.private:
            groups = [{**g, "memories": [m for m in g["memories"] if m["sensitivity"] == "normal"]}
                      for g in groups]
        return "\n".join(f"{g['name']}：" + "；".join(f"#{m['handle']} {m['title']}" for m in g["memories"])
                         for g in groups if g["memories"]) or "还没有记下和别人有关的事。"
    if cmd in ("简报", "brief"):
        return insights.brief_text(core)
    if cmd in ("统计", "stats"):
        return insights.stats_text(core)
    if cmd in ("主动程度", "proactivity"):
        if arg not in _LEVEL:
            return f"当前主动程度：{_LEVEL_CN[core.proactivity]}。可选：安静 / 标准 / 积极。"
        _set(core, "proactivity", _LEVEL[arg])
        return f"主动程度改成「{_LEVEL_CN[_LEVEL[arg]]}」。这个设置只有你能改，人格包改不了。"
    if cmd in ("人格", "persona"):
        names = persona.available()
        if arg not in names:
            return f"当前人格：{core.persona['display_name']}。可选：{'、'.join(names)}。"
        persona.load(arg)  # 先校验，不合格的人格包不会被启用
        _set(core, "persona", arg)
        return core.say("greeting")
    if cmd in ("私密通道", "private"):
        if arg not in _ONOFF:
            return f"当前通道{'是' if core.private else '不是'}私密的。群聊或别人能看到的屏幕请设为「关」。"
        _set(core, "channel_private", _ONOFF[arg])
        return "已设置。非私密通道里不会显示敏感记忆的内容。" if arg in ("关", "off") else "已设置为私密通道。"
    if cmd in ("云端敏感", "share_sensitive"):
        if arg not in _ONOFF:
            return f"敏感内容{'会' if core.share_sensitive else '不会'}发给云端模型。"
        _set(core, "llm_share_sensitive", _ONOFF[arg])
        return ("已打开：健康、过敏相关的内容会发给你配置的云端模型。密码、证件号仍然不会发。"
                if arg in ("开", "on") else "已关闭：健康、过敏相关的内容只在本地处理。")
    if cmd in ("导出数据", "export_data"):
        res = core.policy.request("data.export", "导出全部数据（JSON）")
        r = res.get("result", {})
        return (f"已导出 {r['memories']} 条记忆到 {r['path']}。这个文件包含敏感内容，请妥善保管。"
                if res["status"] == "completed" else f"没有导出：{res.get('error', {}).get('message', res['status'])}")
    if cmd in ("清空数据", "clear"):
        core.policy.request("data.delete_all", "清空全部数据")
        return ("这会删除全部记忆、提醒、原始记录和 Markdown 文件，不能恢复。建议先 /导出数据。"
                "确定要清空，请在 10 分钟内回复「确认清空所有数据」；不清空请回复「取消清空」。")
    if cmd in ("同步", "sync"):
        notes = core.sync_vault()
        return "\n".join(notes) or f"Markdown 文件夹（{core.settings.vault_dir}）里没有新的修改。"
    if cmd in ("导出日历", "export"):
        res = core.policy.request("calendar.export_ics", "把有期限的承诺导出到 .ics 文件")
        if res["status"] == "completed":
            r = res["result"]
            return f"已导出 {r['events']} 个日程到 {r['path']}，可以导入系统日历。敏感记忆不会导出。"
        return f"没有导出：{res.get('error', {}).get('message', res['status'])}"
    if cmd in ("草稿", "draft", "发送", "send"):
        to, _, body = arg.partition(" ")
        note = ""
        if cmd in ("发送", "send"):
            res = core.policy.request("message.send", f"发送消息给{to or '对方'}", {"to": to})
            note = res["error"]["message"] + "我只生成草稿，请你自己复制发送：\n"
        draft = core.policy.request("message.draft", f"给{to or '对方'}的消息草稿", {"to": to, "text": body})
        return note + draft["result"]["draft"]
    return f"不认识的命令：/{cmd}。输入 /帮助 查看。"
