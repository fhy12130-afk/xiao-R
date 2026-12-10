"""抽取：把一条消息拆成分句，每个分句交给 rules.classify 分类，再由 build 算出时间、重复和敏感等级。

- 一条消息可以抽出多件事：「我对花生过敏，我妈不吃辣」→ 两条。
- 逗号两边只有都能单独成立时才拆开，否则当作一句（「我答应小王周五前，把报告发给他」）。
- 同一句里后面的分句没有时间，就沿用前面的时间（「明天下午3点开会，记得带电脑」）。
- 配置了模型时，llm.py 会用模型分类，但时间、重复、敏感仍由这里的 build 计算。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from . import rules
from .patterns import domains_of, find_counterpart, leading_person
from .privacy import is_sensitive_item
from .textutil import normalize
from .timeparse import PAST, ParsedTime, parse_time
from .timerules import align, parse_recurrence

is_question, is_chatter = rules.is_question, rules.is_chatter
_CONNECTOR = re.compile(r"^(?:还有|另外|然后|而且|以及|顺便|再就是)[，,\s]*")
_FILLER = re.compile(r"^(?:记得|别忘了|不要忘了|提醒我|帮我|我得|我要|我|要|得)+|(?:之前|以前|前)(?=把|给|要|交|发|做|还)")


@dataclass
class Candidate:
    kind: str
    category: str
    content: str
    title: str
    domains: list[str]
    sensitivity: str = "normal"
    explicit: bool = False
    counterpart: Optional[str] = None
    direction: Optional[str] = None
    obj: Optional[str] = None
    due: Optional[datetime] = None
    due_has_time: bool = False
    recurrence: Optional[str] = None
    confidence: float = 0.8


_DIRECTION = {"i_promised": "i_promised", "entrusted": "entrusted_to_me", "appointment": "appointment",
              "todo": "self", "reminder": "self"}


def _title(text: str, spans: list[str], category: str, obj: str | None, who: str | None) -> str:
    if category == "allergy" and obj:
        return f"{obj}过敏"
    if category == "person_date":
        return f"{who or ''}的{'生日' if '生日' in text else '纪念日'}"
    out = PAST.sub("", text).strip(" ，,。.!！")
    if category in _DIRECTION:  # 承诺：去掉时间（时间单独显示）和「记得」「提醒我」这类引导词
        for span in spans:
            out = out.replace(span, "")
        out = re.sub(r"^(?:每个?(?:天|日|周|月|年)?|工作日|天天)\s*(?:\d{1,2}[号日])?", "", out.strip())
        for _ in range(2):  # 「前要把作业…」：去掉「前」之后，开头的「要」也要去掉
            out = _FILLER.sub("", out.strip(" ，,。.!！"))
            out = re.sub(r"^(?:前|之前|的)|(?:之前|以前|前)[,，\s]*(?=把|给|交|发|做|还|要)|^[,，]", "", out)
    elif category not in ("person_pref", "person_info"):  # 用户自己的偏好：去掉开头的「我」，保留时间
        out = re.sub(r"^我(?:的|们)?", "", out)
    out = out.strip(" ，,。.!！")
    return (out or text)[:24]


def build(kind: str, category: str, text: str, now: datetime, inherited: ParsedTime | None = None,
          obj: str | None = None, explicit: bool = False, confidence: float = 0.8) -> Candidate:
    when = parse_time(text, now)
    rec = parse_recurrence(text, now) if kind == "commitment" or category == "person_date" else None
    rec_kind = "yearly" if category == "person_date" else (rec.kind if rec else None)
    due, has_time = None, False
    if kind == "commitment" or category == "person_date":
        if rec and rec.kind == "monthly":
            due = rec.first.replace(hour=when.dt.hour, minute=when.dt.minute) if when and when.has_time else rec.first
            has_time = bool(when and when.has_time)
        elif rec_kind in ("daily", "weekdays", "weekly"):
            base = when.dt if when else (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
            due, has_time = align(base, rec_kind), bool(when and when.has_time)
        else:
            src = when or (inherited if kind == "commitment" else None)
            due, has_time = (src.dt, src.has_time) if src else (None, False)
    who = leading_person(text) if category in ("person_pref", "person_info", "person_date") else None
    who = None if kind == "preference" else (who or find_counterpart(text))  # 用户自己的偏好不涉及别人
    doms = set(domains_of(text))
    if category in ("allergy", "person_pref") and re.search(r"过敏|吃|喝|辣|甜|素", text):
        doms |= {"food"} | ({"health"} if "过敏" in text else set())
    if category == "communication":
        doms.add("communication")
    sens = is_sensitive_item(category, text) or (category == "person_pref" and "过敏" in text)
    return Candidate(kind, category, text.strip(), _title(text, when.spans if when else [], category, obj, who),
                     sorted(doms), "sensitive" if sens else "normal", explicit, who, _DIRECTION.get(category), obj,
                     due, has_time, rec_kind, confidence)


def _segments(text: str, now: datetime) -> list[str]:
    """先按句号、问号、「还有」等硬边界切；再看逗号两边能不能各自成立。"""
    out: list[str] = []
    sentences = re.findall(r"[^。！!？?；;\n]+[。！!？?；;]*", text)  # 保留句末标点：「？」决定它是不是提问
    pieces = [p for s in sentences for p in re.split(r"[，,]\s*(?=还有|另外|然后|而且|以及|顺便|再就是)", s)]
    for piece in pieces:
        piece = _CONNECTOR.sub("", piece.strip())
        if not piece:
            continue
        soft = [s.strip() for s in re.split(r"[，,]", piece) if s.strip()]
        ok = [rules.classify(s, _timed(s, now)) is not None for s in soft]
        rest_is_noise = all(is_question(s) or is_chatter(s) for s, good in zip(soft, ok) if not good)
        if len(soft) > 1 and (sum(ok) > 1 or (sum(ok) == 1 and rest_is_noise)):
            out += [s for s, good in zip(soft, ok) if good]  # 「我对花生过敏，你能记住吗？」只留前半句
        else:
            out.append(piece)
    return out


def _timed(seg: str, now: datetime) -> bool:
    rec = parse_recurrence(seg, now)
    return parse_time(seg, now) is not None or (rec is not None and rec.kind != "yearly")


def extract(text: str, now: datetime) -> list[Candidate]:
    raw = (text or "").strip()
    if not raw or is_chatter(raw):
        return []
    out: list[Candidate] = []
    last_when: ParsedTime | None = None
    for seg in _segments(raw, now):
        when = parse_time(seg, now)
        hit = rules.classify(seg, _timed(seg, now) or last_when is not None)
        if hit is None:
            last_when = when or last_when
            continue
        c = build(hit["kind"], hit["category"], hit["body"], now, last_when, hit["obj"], hit["explicit"],
                  hit["confidence"])
        if c.kind == "commitment" and not c.due and hit["category"] in ("reminder", "appointment"):
            continue  # 提醒、约定必须有时间
        out.append(c)
        last_when = when or last_when
    return out


def merge(model: list[Candidate], rule: list[Candidate], *, sensitive_source: bool = False) -> list[Candidate]:
    """以模型的结果为主；规则抽到、但模型没覆盖到的那句话，补上。
    这样模型漏掉「提醒我…」这类明确要求时，不会把用户的话丢掉。"""
    overlap = lambda a, b: a.content in b.content or b.content in a.content  # noqa: E731
    for m in model:  # 模型给的片段可能比整句短（「把数据发给她」丢了「导师让我」），人物、时间从规则那条补上
        r = next((r for r in rule if overlap(m, r)), None)
        if sensitive_source and m.sensitivity == "normal":
            # Model-produced titles and names may come from a sibling clause.
            # Only the local classifier's matching normal span is safe to reuse.
            if (r is None or m.content not in r.content
                    or any(c.sensitivity == "sensitive" and overlap(m, c) for c in rule)):
                m.sensitivity = "sensitive"
            else:
                m.title, m.counterpart, m.obj = r.title, r.counterpart, r.obj
        if r is None:
            continue
        if m.counterpart is None and m.kind != "preference":
            m.counterpart = r.counterpart
        if m.due is None and m.kind == r.kind:
            m.due, m.due_has_time, m.recurrence = r.due, r.due_has_time, r.recurrence
    extra = [r for r in rule if not any(overlap(r, m) for m in model)]
    return model + extra


def describe_kind(text: str) -> str:
    """调试用：python -c 'from abs_lab.extractor import describe_kind; print(describe_kind("…"))'"""
    return "; ".join(f"{c.kind}/{c.category} {c.title} who={c.counterpart} due={c.due} rec={c.recurrence} "
                     f"sens={c.sensitivity}" for c in extract(text, datetime.now().astimezone())) or "(nothing)"


__all__ = ["Candidate", "build", "extract", "is_chatter", "is_question", "normalize"]
