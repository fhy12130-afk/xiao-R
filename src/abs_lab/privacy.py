"""隐私规则，集中在一处，方便审核。

- is_sensitive_item：哪些记忆默认标为「敏感」。敏感记忆不写 Markdown、默认不发给云端模型、
  非私密通道不显示正文、不导出到日历文件。用户可以在确认卡片上改成「一般」。
- cloud_ok：一句话能不能发给云端模型。这一步在本地、在调用模型之前做。
  v0.1 的问题是：模型抽取时会把原话直接发出去，包括「我对芝麻过敏」。v0.2 先在本地判断，再决定。
"""
from __future__ import annotations

import re

from .textutil import normalize

HEALTH = re.compile(r"过敏|医院|医生|复查|复诊|体检|看病|就诊|挂号|吃药|服药|买药|拿药|药店|药房|处方|"
                    r"手术|住院|检查报告|牙医|看牙|洗牙|口腔|怀孕|孕检|月经|生理期|抑郁|焦虑症|心理咨询|血压|血糖")
SECRET = re.compile(
    r"身份证|证件号|银行卡|卡号|密码|验证码|护照号|社保号|密钥|口令|"
    r"api[ _-]?(?:key|token|秘钥)|password|access[ _-]?token|secret[ _-]?key|"
    r"bearer\s+\S+|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
    r"(?<![a-z0-9])(?:sk-[a-z0-9_-]{6,}|gh[pousr]_[a-z0-9]{12,}|github_pat_[a-z0-9_]{12,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16})|\d{11,}", re.I)


def contains_secret(*values: str | None) -> bool:
    return any(isinstance(value, str) and SECRET.search(value) for value in values)


def memory_has_secret(mem: dict) -> bool:
    return contains_secret(*(mem.get(key) for key in ("content", "title", "obj", "counterpart", "recurrence")))


def shareable_memory(mem: dict, share_sensitive: bool) -> bool:
    return ((share_sensitive or (mem["sensitivity"] == "normal" and mem["category"] != "allergy"))
            and cloud_ok(mem["content"], share_sensitive)
            and not memory_has_secret(mem))


def is_sensitive_item(category: str, text: str) -> bool:
    return category == "allergy" or bool(HEALTH.search(text)) or contains_secret(text)


def cloud_ok(text: str, share_sensitive: bool) -> bool:
    """密码、证件号这类内容永远不发给云端模型；健康、过敏内容只有用户打开开关才发。"""
    if contains_secret(text):
        return False
    return share_sensitive or not HEALTH.search(text)


HIDDEN_TITLE = "敏感内容，已隐藏"
HIDDEN_TEXT = "有一条敏感内容，请到私密通道查看"


def channel_memory(mem: dict, private: bool) -> dict:
    row = dict(mem)
    if not private and row.get("sensitivity") == "sensitive":
        row.update(title=HIDDEN_TITLE, content=None, obj=None, counterpart=None,
                   source_text=None, reason=None, redacted=True)
    return row


def ambiguous_source(source: str, normal: list[str], sensitive: list[str]) -> bool:
    """If both classes occur, each quote must occupy a unique disjoint source span."""
    if not sensitive or not normal:
        return False
    text = normalize(source)

    def span(value):
        value = normalize(value)
        start = text.find(value)
        if not value or start < 0 or text.find(value, start + 1) >= 0:
            return None
        return start, start + len(value)

    hidden = [span(value) for value in sensitive]
    if None in hidden:
        return True
    for value in normal:
        bounds = span(value)
        if bounds is None or any(bounds[0] < end and start < bounds[1] for start, end in hidden):
            return True
    return False
