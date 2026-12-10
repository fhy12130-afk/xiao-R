"""回答提问：只根据记忆回答，标出依据；没有依据就拒答，不乱猜。"""
from __future__ import annotations

import re

from . import render
from .clock import to_iso
from .patterns import find_counterpart
from .privacy import cloud_ok, shareable_memory
from .retrieval import asked_object, search

# 问的是用户自己的事（答应、约定、过敏、生日……）却没找到记忆时，不交给模型泛泛回答：
# 模型没有依据，容易编出一个看起来像真的答案。
PERSONAL = re.compile(r"我.{0,6}?(?:答应|承诺|说好|约|托|过敏|忌口|喜欢|讨厌|生日|提醒|记得|安排|计划|要交|截止|欠)"
                      r"|我(?:妈|爸|家|的)")
GENERIC_PROMPT = ("你是用户的私人秘书。用户的问题和他的个人记录无关，按常识简短回答（不超过三句话）。"
                  "不要编造任何关于用户本人的事实。")


def answer(core, question: str):
    from .core import Turn
    hits = search(core.memory.list(), question, core.clock)
    obj = asked_object(question)
    if not hits:
        core.store.audit(to_iso(core.clock.now()), "query.no_answer", None)
        known = [m for m in core.memory.list() if m["category"] in ("allergy", "diet")]
        if obj and known and core.private:
            listed = "、".join(f"#{m['handle']} {m['title']}" for m in known)
            return Turn(f"我没有记录过和「{obj}」有关的过敏或忌口。我记得的是：{listed}。不确定的话请以你自己的情况为准。")
        if core.llm and cloud_ok(question, core.share_sensitive) and not PERSONAL.search(question) \
                and not find_counterpart(question):
            reply = core.llm.chat(GENERIC_PROMPT, question)
            if reply:
                return Turn("（这个问题和你的记录无关，以下是一般性的回答）" + reply.strip())
        return Turn(core.say("no_answer"))
    if not core.private:
        hits = [(m, score, why if m["sensitivity"] == "normal" else []) for m, score, why in hits]
    sources = [{"memory_id": m["id"], "handle": m["handle"], "score": s, "why": w,
                "source_context_id": m["source_context_id"]} for m, s, w in hits]
    allow_sensitive = core.share_sensitive_memories
    shareable = [m for m, _, _ in hits if shareable_memory(m, allow_sensitive)]
    text = None
    if core.llm and shareable and cloud_ok(question, core.share_sensitive):
        text = core.llm.answer(question, shareable)
    return Turn(text or offline(core, question, hits, obj), sources=sources)


def offline(core, question: str, hits: list, obj: str | None) -> str:
    top, _, top_why = hits[0]
    if obj and obj in top["content"] and (core.private or top["sensitivity"] == "normal"):
        return f"是的，你说过「{top['content']}」（#{top['handle']}，依据：{'、'.join(top_why) or '词语重合'}）。"
    lines = ["根据你之前告诉我的："]
    for mem, _, why in hits:
        quote = f"原话「{mem['content']}」" if core.private or mem["sensitivity"] == "normal" else ""
        lines.append(f"  {render.line(mem, core.clock, core.private)}（依据：{'、'.join(why) or '词语重合'}）{quote}")
    if re.search(r"谁", question) and not top.get("counterpart"):
        lines.append("不过记录里没有写是谁，这一点我不确定。")
    if re.search(r"几点|什么时候|哪天", question) and not top.get("due_at"):
        lines.append("不过记录里没有写时间，这一点我不确定。")
    return "\n".join(lines)
