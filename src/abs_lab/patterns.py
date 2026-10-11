"""抽取和检索共用的词表：类别名、领域、人物、同义词。"""
from __future__ import annotations

import re

from .textutil import normalize

CATEGORY_LABEL = {
    "i_promised": "答应别人的事", "entrusted": "别人托付的事", "appointment": "约定",
    "todo": "待办", "reminder": "提醒", "allergy": "过敏/禁忌", "diet": "饮食偏好",
    "like": "喜欢", "dislike": "不喜欢", "habit": "习惯", "communication": "沟通偏好",
    "person_date": "重要日子", "note": "备忘", "person_pref": "别人的偏好", "person_info": "人物信息",
}
RECURRENCE_LABEL = {"daily": "每天", "weekdays": "每个工作日", "weekly": "每周", "monthly": "每月", "yearly": "每年"}

# 用户关心的领域。偏好按领域挂钩，「推荐晚餐」时才能想起「芝麻过敏」。
DOMAIN_WORDS = {
    "food": "吃 喝 饭 餐 菜 外卖 晚饭 午饭 早饭 夜宵 零食 食谱 做饭 下馆子 火锅 奶茶 咖啡 美式 拿铁 茶 "
            "饮料 水果 甜品 蛋糕 面包 点餐 餐厅 饭店 过敏 忌口 素食 辣 甜 咸 油 海鲜 坚果 "
            "花生 芝麻 牛奶 鸡蛋 鱼 虾 肉 香菜 葱 蒜 酒 烧烤 芒果",
    "travel": "出行 出差 旅行 旅游 机票 航班 飞机 高铁 火车 动车 酒店 民宿 打车 地铁 开车 "
              "座位 靠窗 靠过道 行程 出发 到达 机场 车站 签证",
    "schedule": "开会 会议 组会 面试 约 见面 日程 安排 截止 deadline ddl 提醒 起床 睡觉 作息 "
                "上班 下班 课 考试 周末",
    "health": "药 吃药 医院 体检 复查 过敏 身体 健康 运动 健身 跑步 休息 熬夜 睡眠 牙",
    "communication": "回复 说话 称呼 语气 简短 啰嗦 消息 微信 电话",
    "shopping": "买 购物 下单 快递 淘宝 京东 超市 衣服 鞋",
    "gift": "礼物 送礼 惊喜 花 鲜花 生日",
    "work": "报告 论文 作业 ppt 代码 项目 简历 材料 文档 汇报 实验 导师 合同 预算",
}
_DOMAIN_INDEX = {d: words.split() for d, words in DOMAIN_WORDS.items()}


def domains_of(text: str) -> list[str]:
    low = text.lower()
    return [d for d, words in _DOMAIN_INDEX.items() if any(w in low for w in words)]


_RELATIONS = sorted([
    "我妈", "我爸", "妈妈", "爸爸", "老妈", "老爸", "老婆", "老公", "女朋友", "男朋友", "女友", "男友", "对象",
    "爷爷", "奶奶", "外公", "外婆", "姥姥", "姥爷", "哥哥", "姐姐", "弟弟", "妹妹", "表哥", "表姐", "表弟", "表妹",
    "堂哥", "堂姐", "堂弟", "堂妹", "舅舅", "舅妈", "姑姑", "姑父", "阿姨", "叔叔", "婶婶", "姨妈", "嫂子", "姐夫",
    "儿子", "女儿", "孩子", "室友", "舍友", "房东", "导师", "老师", "老板", "领导", "上司", "同事", "同学",
    "师兄", "师姐", "师弟", "师妹", "客户", "朋友", "闺蜜", "兄弟", "医生", "邻居", "队友", "组长"], key=len, reverse=True)
_ALIAS = {"我妈": "妈妈", "老妈": "妈妈", "我爸": "爸爸", "老爸": "爸爸", "女友": "女朋友", "男友": "男朋友", "舍友": "室友"}
# 名字：小王 / 老李 / 阿方，或者「王老师」「李总」「张姐」。前面的介词、数字、代词不算名字的一部分。
_EXCL = "一二三四五六七八九十两周月日号天点年的了和跟给对让请找帮同与向叫被把为替我你他她们这那个位要答应诉知问见约送带托等"  # 动词不是名字的一部分：「答应师兄」→ 师兄
_NAME = re.compile(r"(?:小|老|阿)(?![时区家板说是也都实师心组孩朋姐])[一-鿿]"
                   rf"|(?:(?![{_EXCL}])[一-鿿]){{1,2}}(?:老师|总(?![是共部结之体算])|哥|姐|师兄|师姐|教授|经理|主任)")
_NOT_NAME = {"小时", "小区", "小心", "小说", "小组", "老家", "老是", "老实", "阿姨们", "帅哥", "小姐"}


def find_counterpart(text: str) -> str | None:
    """找出事情涉及的另一个人（最先出现的那个）。找不到返回 None，不猜。"""
    text = normalize(text)
    best: tuple[int, str] | None = None
    for word in _RELATIONS:
        idx = text.find(word)
        if idx >= 0 and (best is None or idx < best[0]):
            best = (idx, _ALIAS.get(word, word))
    for m in _NAME.finditer(text):
        if m.group(0) in _NOT_NAME:
            continue
        if best is None or m.start() < best[0]:
            best = (m.start(), m.group(0))
        break
    return best[1] if best else None


def leading_person(text: str) -> str | None:
    """句子以另一个人开头（「我妈不吃辣」「小王喜欢美式」「女朋友对芒果过敏」）时返回这个人。"""
    t = normalize(text)
    candidates = (
        t,
        re.sub(r"^(?:我的|我们的|我们|我家|我)", "", t, count=1),
        re.sub(r"^(?:我们(?:组|班|部门)的|(?:组|班|部门)里的)", "", t, count=1),
    )
    for cand in candidates:
        for word in _RELATIONS:
            if cand.startswith(word):
                return _ALIAS.get(word, word)
        m = _NAME.match(cand)
        if m and m.group(0) not in _NOT_NAME:
            return m.group(0)
        # Full names without a title are safe to recognize when the sentence
        # explicitly introduces the person (「陈默是我本科室友」).  Avoid
        # treating ordinary two-character phrases as names elsewhere.
        m = re.match(r"^([一-鿿]{2,3})(?=是)", cand)
        if m and m.group(1) not in _NOT_NAME:
            return m.group(1)
    return None


# 检索时的同义词扩展（很小的一张表，以后可以用向量检索替换）
SYNONYMS = {"座位": "位置 靠窗 靠过道", "位置": "座位", "费用": "费 钱 交", "安排": "日程 约 开会",
            "不能吃": "过敏 忌口 不吃", "忌口": "不吃 过敏", "电话": "手机 号码", "生日": "出生"}


def expand(query: str) -> str:
    return query + " " + " ".join(v for k, v in SYNONYMS.items() if k in query)
