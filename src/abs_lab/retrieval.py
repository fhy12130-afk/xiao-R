"""检索：词面重合（IDF 加权，带少量同义词）+ 领域 + 人物 + 时间（将来或过去），再加相对阈值。

目标是「中文能用、不该答的时候能拒答」。向量检索以后可以替换这里的打分，接口不变：
输入记忆列表和问题，输出 [(记忆, 分数, 依据)]。
拒答规则：
- 只有「类型/领域相符」不算答案，必须有内容依据（词语重合、同一个人、同一时间）。
- 问的是某个时间（明天、上周），就只算那个时间的事；「上周答应的」按说出这件事的时间算。
- 问「我对海鲜过敏吗」而记录里只有花生：不算答案。
"""
from __future__ import annotations

import math
import re

from .clock import Clock, from_iso
from .patterns import domains_of, expand, find_counterpart
from .textutil import tokenize
from .timeparse import parse_time
from .timerules import parse_past

_QUERY_NOISE = re.compile(r"什么时候|什么|上次|之前|以前|哪些|有没有|是不是|怎么|多少|几点|来着|"
                          r"记得|还记得|一下|请问|你知道|告诉我|[吗呢吧么?？。，,！!]")
_LIST = re.compile(r"有什么|有哪些|哪些|都有|列出|所有")
_INTENT = {
    "i_promised": re.compile(r"答应|承诺|保证|说好"),
    "entrusted": re.compile(r"托|拜托|让我|交代|托付|找我帮"),
    "appointment": re.compile(r"约|见面|开会|会议|面试|的会|复查|体检"),
    "allergy": re.compile(r"过敏|不能吃|忌口"),
    "diet": re.compile(r"忌口|不吃|不能吃|吃素|不喝"),
    "dislike": re.compile(r"不喜欢|讨厌|不爱"),
    "like": re.compile(r"(?<!不)喜欢|爱吃|爱喝"),
    "reminder": re.compile(r"提醒"),
    "person_date": re.compile(r"生日|纪念日"),
}
_PREF = {"allergy", "diet", "dislike", "like"}
_ASKED = re.compile(
    r"对(.{1,8}?)过敏|(.{1,6}?)过敏(?:吗|么|呢)?|"
    r"能(?:吃|喝)(.{1,6}?)(?:吗|么|呢)|(?:喜欢|吃|喝)(.{1,6}?)(?:吗|么|呢)"
)
_ASKED_STOP = {"什么", "啥", "哪些", "哪个", "东西", "我", "他", "她"}
_WHERE_QUERY = re.compile(r"哪家店|哪家餐厅|什么地方|在哪里|哪儿|哪里|哪个地方")
_WHO_QUERY = re.compile(r"谁陪|谁和|谁跟|跟谁|和谁|谁一起|谁请")


def asked_object(query: str) -> str | None:
    """「我对海鲜过敏吗」→ 海鲜。

    Chinese users often phrase yes/no questions as ``是不是……？`` or omit
    ``吗`` entirely.  Requiring either a question mark or a yes/no suffix
    avoids treating a plain statement (``我对海鲜过敏``) as a query.
    """
    m = _ASKED.search(query)
    if not m:
        return None
    yes_no = re.search(r"(?:吗|么|呢)\s*[?？。！!]?\s*$", query)
    is_question = bool(re.search(r"(?:是不是|是否)\s*", query) and re.search(r"[?？]\s*$", query))
    if not yes_no and not is_question:
        return None
    obj = next((g for g in m.groups() if g), "").strip(" ，,？?。")
    # The permissive ``……过敏`` alternative can start at ``是不是`` when
    # the query is phrased as ``我是不是对海鲜过敏``.  Normalize that form
    # back to the object after the explicit 「对」 marker.
    obj = re.sub(r"^(?:是不是|是否)", "", obj)
    if "对" in obj:
        obj = obj.rsplit("对", 1)[-1]
    obj = re.sub(r"^(?:我|你|对)+", "", obj)
    return None if not obj or obj in _ASKED_STOP else obj


def _doc(mem: dict) -> str:
    return " ".join(str(mem.get(k) or "") for k in ("title", "content", "obj", "counterpart"))


def search(memories: list[dict], query: str, clock: Clock, top_k: int = 5,
           min_score: float = 0.3, relative: float = 0.5) -> list[tuple[dict, float, list[str]]]:
    if not memories:
        return []
    now = clock.now()
    q_tokens = set(tokenize(_QUERY_NOISE.sub(" ", expand(query))))
    docs = [set(tokenize(_doc(m))) for m in memories]
    df: dict[str, int] = {}
    for tokens in docs:
        for t in tokens:
            df[t] = df.get(t, 0) + 1
    idf = {t: math.log(1 + len(memories) / df.get(t, 0.5)) for t in q_tokens}
    q_weight = sum(idf.values()) or 1.0
    q_who, q_domains = find_counterpart(query), set(domains_of(query))
    q_time, q_past = parse_time(query, now), parse_past(query, now)
    intents = {cat for cat, rx in _INTENT.items() if rx.search(query)}
    if q_who and intents & _PREF:
        intents.add("person_pref")  # 「我妈有什么忌口」问的是别人的偏好
    list_query, obj = bool(_LIST.search(query)), asked_object(query)
    where_query, who_query = bool(_WHERE_QUERY.search(query)), bool(_WHO_QUERY.search(query))

    scored = []
    for mem, tokens in zip(memories, docs):
        why: list[str] = []
        lexical = sum(idf[t] for t in q_tokens & tokens) / q_weight
        score = 0.6 * lexical
        if lexical > 0.2:
            why.append("词语重合")
        who_hit = bool(q_who and mem.get("counterpart") == q_who)
        if q_who:
            if who_hit:
                score += 0.5
                why.append(f"同一个人：{q_who}")
            elif q_who not in _doc(mem):
                score -= 0.6  # 问的是别人，这条记忆说的不是他
        if mem["category"] in intents:
            score += 0.3
            why.append("类型相符")
        if q_domains & set(mem.get("domains") or []):
            score += 0.2
            why.append("领域相符")
        due, said = from_iso(mem.get("due_at")), from_iso(mem.get("created_at"))
        time_hit = bool(q_time and due and clock.local(due).date() == q_time.dt.date())
        if q_past:
            time_hit = any(d and q_past[0] <= clock.local(d) < q_past[1] for d in (said, due))
        if time_hit:
            score += 0.6
            why.append("时间相符")
        content = lexical > 0.15 or time_hit or who_hit
        if (q_time or q_past) and not (time_hit or who_hit):
            content = False
        if q_past and not time_hit:
            content = False  # 「上周答应谁」：不是上周说的就不算
        if intents and mem["category"] not in intents and lexical < 0.5:
            content = False  # 问「小周的生日」，小周的其他事不算答案
        if obj and mem["category"] in _PREF | {"person_pref"} and obj not in _doc(mem):
            content = False  # 问海鲜，记录里只有花生
        # A matching person/time/category is not enough to answer a missing
        # field.  For example, an appointment with 大鹏 does not tell us the
        # restaurant, and a hospital appointment does not tell us who joined.
        # Reject these instead of returning a misleading partial answer.
        if where_query and not re.search(r"店|餐厅|饭店|地点|地址|在[^，。！？?]{1,12}(?:吃|见|开)", _doc(mem)):
            content = False
        if who_query and not mem.get("counterpart"):
            content = False
        if list_query and mem["category"] in intents and not (q_who and not who_hit):
            content = True  # 「我有什么不能吃的」：列出这一类的全部
        if content:
            scored.append((mem, round(score, 3), why))

    scored.sort(key=lambda x: x[1], reverse=True)
    top = scored[0][1] if scored else 0
    return [s for s in scored if s[1] >= min_score and s[1] >= relative * top][:top_k]
