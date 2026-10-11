"""单个分句的规则分类：这句话是哪一类记忆？只决定类别和对象，时间、重复、敏感由 extractor.build 统一算。

顺序很重要：别人的偏好要在「我喜欢」之前判断（「我妈喜欢吃辣」不是用户自己喜欢），
「提醒我」要在「我每天」之前判断（「每天早上提醒我吃药」是提醒，不是习惯）。
"""
from __future__ import annotations

import re

from .patterns import find_counterpart, leading_person
from .textutil import normalize

CHATTER = re.compile(r"^(?:好|好的|嗯+|哦+|ok|okay|谢谢|谢了|收到|行|可以|哈+|嘿+|嗨|你好|在吗|晚安|早安|知道了)"
                     r"[!！。.~～]*$", re.I)
# A question does not always end in a question mark in Chinese chat.  In
# particular, ``下周三有什么安排`` and ``谁托我改报告来着`` are common
# pull queries.  Keep the explicit-memory/reminder guards in ``is_question``
# so ``记住我不吃辣吗`` can still be handled as an explicit save request.
# Punctuation is unambiguous.  The other markers are handled by
# ``is_question`` with a little context because words such as 「有没有」 also
# occur inside an entrusted task (「托我打听……有没有」).
QUESTION = re.compile(r"[?？]\s*$|(?:吗|呢|么|来着)\s*[?？。]?\s*$|要不要|该不该")
REMEMBER = re.compile(r"^(?:请|麻烦)?(?:帮我)?(?:记住|记一下|记下|备忘)[:：,，\s]*")
ALLERGY = re.compile(r"对(.{1,10}?)过敏|(.{1,8}?)过敏")
DIET = re.compile(r"(?:不吃|不喝|不能吃|不能喝|不能碰|忌口|戒了|吃素|不碰)(.{0,10})")
LIKE = re.compile(r"(?:比较|更|很|特别|最)?(?:喜欢|爱吃|爱喝|偏好|习惯用)(.{1,16})")
DISLIKE = re.compile(r"(?:不太?喜欢|讨厌|受不了|不爱吃|不爱喝|怕)(.{1,16})")
HABIT = re.compile(r"我.{0,4}?(?:一般|通常|平时|习惯|每天|每周|每晚|每天早上)")
COMM = re.compile(r"(?:叫我|称呼我)(.{1,6})|(?:回复|回答|说话|语气).{0,6}(?:简短|短一点|简洁|直接|正式|随意|啰嗦)|"
                  r"(?:简短|简洁|直接|正式|随意|短一点)的?(?:回复|回答|说话|语气|消息)|别(?:太)?啰嗦")
REMIND = re.compile(r"提醒我|叫我起|喊我|记得提醒")
PROMISE = re.compile(r"我.{0,6}?(?:答应|承诺|保证|说好|讲好|约定好)(?:了|过)?")
ENTRUST = re.compile(r"(?:让|叫|托|拜托|请|麻烦)我|交代|吩咐|嘱咐|帮(?!我)[一-鿿]{1,4}?(?:看|改|做|带|拿|买|写|查|问|交|发)")
APPOINT = re.compile(r"约了|约好|见面|开会|组会|面试|聚餐|(?:和|跟|与|请|约).{1,6}吃饭|来我家|航班|飞机|高铁|火车|"
                     r"看病|复诊|复查|体检|挂号|看牙|洗牙|考试")
TODO = re.compile(r"(?<![主重需只想不还就])要(?![是不么求])|(?:我|你|还|就|必须)得(?![到了很])|需要|必须|记得|别忘了|"
                  r"不要忘了|交|截止|还(?:钱|书|给|他|她|小|老)")
NEGATED = re.compile(r"不想|不去|不用|取消|没空|算了")
TEMPORARY = re.compile(r"今天|今晚|这顿|现在|刚才|了$")
CONDITIONAL = re.compile(r"如果|要是|假如|万一|要不|的话")
DONE = re.compile(r"已经.{0,8}(?:了|完)|做完了|搞定了|发过了|还过了|交过了")
PERSON_PREF = re.compile(r"(?:不吃|不喝|不能吃|忌口|吃素|过敏|喜欢|爱吃|爱喝|讨厌|不喜欢|怕)")
PERSON_INFO = re.compile(r"^[^，,。]{1,8}?(?:是我|是我们|是[一-鿿]{1,6}的|在[一-鿿]{1,8}(?:工作|上班|读书|上学|住))")
BIRTHDAY = re.compile(r"生日|纪念日")


def is_chatter(text: str) -> bool:
    t = normalize(text)
    return bool(CHATTER.match(t)) or len(t) <= 1


WH_OBJECT = re.compile(r"(?:答应|承诺|托|让我|约了).{0,4}?(?:谁|什么|哪)")  # 「我上周答应谁什么了」没有问号也是提问


def is_question(text: str) -> bool:
    t = normalize(text)
    # Embedded questions inside an explicit delegated task are part of the
    # task description, e.g. 「表姐托我打听学校附近有没有房子出租」.
    if re.search(r"(?:托我|让我|交代我|吩咐我|请我|帮我打听|帮我问)", t) and re.search(r"有没有|是否", t):
        return False
    if REMIND.search(t) or REMEMBER.match(t):
        return False
    if QUESTION.search(t) or WH_OBJECT.search(t):
        return True
    marker = re.search(r"(?:什么|啥|谁|哪(?:些|个|天|里|儿)?|多少|几点|怎么|为何|为什么|是否|有没有|是不是)", t)
    if not marker:
        return False
    relation_query = re.search(r"(?:约了|答应|承诺|说好|托|让|交代).{0,12}(?:什么|谁|哪)", t)
    if relation_query:
        return True
    # A named subject is also a normal pull query: 「小周的生日是哪天」.
    # The embedded-task guard above keeps phrases such as 「托我打听……
    # 有没有房子」 from being mistaken for a user question.
    return True


def _obj(raw: str | None) -> str | None:
    if not raw:
        return None
    obj = re.split(r"[，,。.!！、;；]|所以|但是|而且", raw)[0].strip()
    obj = re.sub(r"^(?:我|对)+|(?:就行|就好|吧|哦|啊)$", "", obj)
    return obj or None


def classify(clause: str, has_time: bool) -> dict | None:
    """返回 {kind, category, obj, explicit, confidence, body}；不值得记就返回 None。"""
    norm = normalize(clause)
    if not norm or is_chatter(norm) or is_question(norm):
        return None
    explicit = bool(REMEMBER.match(norm))
    body = REMEMBER.sub("", norm) if explicit else norm
    hit = lambda kind, cat, obj=None, conf=0.8, exp=explicit: {  # noqa: E731
        "kind": kind, "category": cat, "obj": obj, "explicit": exp, "confidence": conf, "body": body}
    other = leading_person(body)
    if other and PERSON_PREF.search(body):
        m = ALLERGY.search(body) or DIET.search(body) or LIKE.search(body) or DISLIKE.search(body)
        return hit("fact", "person_pref", _obj(m.group(m.lastindex or 1)) if m and m.lastindex else None, 0.8)
    if other and BIRTHDAY.search(body) and has_time:
        return hit("fact", "person_date", conf=0.85)
    if other and PERSON_INFO.search(body) and not BIRTHDAY.search(body):
        return hit("fact", "person_info", conf=0.75)
    if (m := ALLERGY.search(body)):
        return hit("preference", "allergy", _obj(m.group(1) or m.group(2)), 0.9)
    if (m := COMM.search(body)) and not REMIND.search(body):
        return hit("preference", "communication", _obj(m.group(1)), 0.8)
    if REMIND.search(body) and has_time:
        return hit("commitment", "reminder", conf=0.95, exp=True)
    if HABIT.search(body):
        return hit("preference", "habit", conf=0.75)
    if (m := DIET.search(body)) and not TEMPORARY.search(body):
        return hit("preference", "diet", _obj(m.group(1)) or ("荤" if "吃素" in body else None), 0.85)
    if (m := DISLIKE.search(body)) and not TEMPORARY.search(body) and body.startswith("我"):
        return hit("preference", "dislike", _obj(m.group(1)), 0.8)
    if (m := LIKE.search(body)) and body.startswith("我") and not re.match(r"[你他她]", m.group(1)):
        return hit("preference", "like", _obj(m.group(1)), 0.8)
    if BIRTHDAY.search(body) and has_time:
        return hit("fact", "person_date", conf=0.85)
    if not (DONE.search(body) or CONDITIONAL.search(body)):
        if PROMISE.search(body):
            return hit("commitment", "i_promised", conf=0.85)
        if ENTRUST.search(body) and find_counterpart(body):
            return hit("commitment", "entrusted", conf=0.8)
        if APPOINT.search(body) and has_time and not NEGATED.search(body):
            return hit("commitment", "appointment", conf=0.8)
        if TODO.search(body) and (has_time or re.search(r"记得|别忘|不要忘", body)):
            return hit("commitment", "todo", conf=0.75)
    if explicit:
        return hit("fact", "note", conf=0.9)
    return None
