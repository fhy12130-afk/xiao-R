"""关心决策：这句话要不要顺带提起一条记忆。结果是 silent / suggest，并且写明原因。

主动程度由用户设定，人格包改不了：
- quiet：只回答被问到的事，只发用户明确要求或确认过的提醒。
  安全相关的约束（过敏、忌口）在用户自己发起相关任务时仍会提，因为这属于回答用户的请求。
- standard（默认）：再加上没有期限的承诺 3 天后跟进、任务中顺带提起相关的人和偏好。
- active：再加上每天早上的简报。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

from .clock import Clock, from_iso, to_iso
from .patterns import domains_of, find_counterpart
from .storage import Store, new_id

PROACTIVITY = ("quiet", "standard", "active")
TASK_INTENT = re.compile(r"帮我|推荐|订|安排|规划|计划|想吃|吃什么|喝什么|点个|点份|点外卖|点餐|买|"
                         r"去哪|怎么去|准备|做饭|做个|选|挑|出发|送什么|请.{1,6}吃")
_SAFETY = {"allergy", "diet"}
_DOMAIN_WORD = {"food": "吃的", "travel": "出行", "schedule": "日程", "health": "健康",
                "shopping": "购物", "work": "工作", "communication": "沟通"}


@dataclass
class Suggestion:
    memory: dict
    reason: str  # 给用户看的「为什么现在提这个」
    kind: str  # safety / commitment / person / preference


def decide(message: str, memories: list[dict], proactivity: str, private_channel: bool,
           exclude_ids: set[str] = frozenset(), now: datetime | None = None
           ) -> tuple[list[Suggestion], list[tuple[dict, str]]]:
    """返回 (要说的, 因敏感而没说的)。最多说两条，安全相关优先。

    v0.2 新增：为别人安排事情时（「帮我妈订个餐厅」），想起这个人的忌口或偏好；
    提到某人且他的生日在两周内，顺带提一句。
    """
    now = now or datetime.now().astimezone()
    msg_domains = set(domains_of(message))
    has_task = bool(TASK_INTENT.search(message))
    who = find_counterpart(message)
    said, suppressed = [], []
    for mem in memories:
        if mem["id"] in exclude_ids or mem["status"] != "active":
            continue
        shared = msg_domains & set(mem.get("domains") or [])
        hit = None
        if mem["category"] == "person_pref" and who and mem.get("counterpart") == who and has_task:
            if "过敏" in mem["content"] or re.search(r"不吃|不能吃|忌口|不喝", mem["content"]):
                hit = Suggestion(mem, f"你在为{who}安排，而你说过「{mem['content']}」", "safety")
            elif proactivity != "quiet":
                hit = Suggestion(mem, f"你在为{who}安排，你说过「{mem['content']}」", "person")
        elif (mem["category"] == "person_date" and who and mem.get("counterpart") == who and proactivity != "quiet"
              and mem.get("due_at") and 0 <= (from_iso(mem["due_at"]) - now).days <= 14):
            hit = Suggestion(mem, f"你提到了{who}，{mem['title']}快到了（{(from_iso(mem['due_at']) - now).days + 1} 天内）",
                             "person")
        elif mem["kind"] == "preference" and has_task and shared:
            topic = _DOMAIN_WORD.get(sorted(shared)[0], "这件事")
            if mem["category"] in _SAFETY:
                hit = Suggestion(mem, f"你在安排{topic}，而你说过「{mem['content']}」", "safety")
            elif proactivity != "quiet":
                hit = Suggestion(mem, f"你在安排{topic}，你说过「{mem['content']}」", "preference")
        elif (mem["kind"] == "commitment" and who and mem.get("counterpart") == who
              and proactivity != "quiet"):
            hit = Suggestion(mem, f"你提到了{who}，和{who}有关的这件事还没完成", "commitment")
        if hit is None:
            continue
        if mem["sensitivity"] == "sensitive" and not private_channel:
            suppressed.append((mem, "敏感记忆，当前通道不是私密的，所以没有说"))
            continue
        said.append(hit)
    said.sort(key=lambda s: {"safety": 0, "commitment": 1, "person": 2, "preference": 3}[s.kind])
    return said[:2], suppressed


def record_decision(store: Store, clock: Clock, trigger: str, outcome: str, memory_ids: list[str],
                    reason: str, context_id: str | None = None) -> str:
    did = new_id("care")
    store.execute(
        "INSERT INTO care_decisions(id, trigger, outcome, memory_ids, reason, context_id, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (did, trigger, outcome, json.dumps(memory_ids), reason, context_id, to_iso(clock.now())))
    return did


def record_reaction(store: Store, memory_id: str, reaction: str) -> None:
    """把用户的反应（完成/推迟/不用了）记到这条记忆最近一次提醒的决策上，以后用来调阈值。"""
    row = store.one("SELECT id FROM care_decisions WHERE memory_ids LIKE ? AND reaction IS NULL "
                    "ORDER BY created_at DESC LIMIT 1", (f'%"{memory_id}"%',))
    if row:
        store.execute("UPDATE care_decisions SET reaction = ? WHERE id = ?", (reaction, row["id"]))
