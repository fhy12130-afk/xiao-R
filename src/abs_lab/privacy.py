"""隐私规则，集中在一处，方便审核。

- is_sensitive_item：哪些记忆默认标为「敏感」。敏感记忆不写 Markdown、默认不发给云端模型、
  非私密通道不显示正文、不导出到日历文件。用户可以在确认卡片上改成「一般」。
- cloud_ok：一句话能不能发给云端模型。这一步在本地、在调用模型之前做。
  v0.1 的问题是：模型抽取时会把原话直接发出去，包括「我对芝麻过敏」。v0.2 先在本地判断，再决定。
"""
from __future__ import annotations

import re

HEALTH = re.compile(r"过敏|医院|医生|复查|复诊|体检|看病|就诊|挂号|吃药|服药|买药|拿药|药店|药房|处方|"
                    r"手术|住院|检查报告|牙医|看牙|洗牙|口腔|怀孕|孕检|月经|生理期|抑郁|焦虑症|心理咨询|血压|血糖")
SECRET = re.compile(r"身份证|银行卡|卡号|密码|验证码|护照号|社保号|\d{11,}")


def is_sensitive_item(category: str, text: str) -> bool:
    return category == "allergy" or bool(HEALTH.search(text))


def cloud_ok(text: str, share_sensitive: bool) -> bool:
    """密码、证件号这类内容永远不发给云端模型；健康、过敏内容只有用户打开开关才发。"""
    if SECRET.search(text):
        return False
    return share_sensitive or not HEALTH.search(text)
