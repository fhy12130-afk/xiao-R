"""v0.2 抽取：一条消息多件事、别人的偏好、重复、v0.1 保留集里没解决的问题。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.extractor import extract

NOW = datetime(2026, 10, 7, 20, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def cats(text):
    return [(c.kind, c.category, c.counterpart) for c in extract(text, NOW)]


def test_two_facts_in_one_message():
    assert cats("我对花生过敏，我妈不吃辣") == [("preference", "allergy", None), ("fact", "person_pref", "妈妈")]


def test_connector_splits_and_comma_does_not_break_a_sentence():
    assert [c for _, c, _ in cats("我答应小林周五还他书，还有下周一要交实验报告")] == ["i_promised", "todo"]
    assert len(extract("我答应小王周五前，把报告发给他", NOW)) == 1


def test_later_clause_inherits_time():
    meeting, laptop = extract("明天下午3点开会，记得带电脑", NOW)
    assert laptop.category == "todo" and laptop.due == meeting.due


def test_question_part_is_dropped():
    assert cats("我对芒果过敏，你能记住吗？") == [("preference", "allergy", None)]
    assert extract("我上周答应谁什么了", NOW) == []


@pytest.mark.parametrize("text", [
    "谁托我改开题报告来着",
    "下周三有什么安排",
    "我有什么不能吃的",
    "我妈生日是哪天",
    "明天要交什么费用",
])
def test_natural_pull_questions_are_not_saved_as_new_memories(text):
    assert extract(text, NOW) == []


def test_embedded_question_in_delegated_task_is_still_a_commitment():
    c = extract("表姐托我帮她打听一下学校附近有没有合适的房子出租", NOW)[0]
    assert (c.category, c.counterpart) == ("entrusted", "表姐")


@pytest.mark.parametrize("text, category, who", [
    ("我跟张姐说好下周一把合同发给她", "i_promised", "张姐"),   # v0.1 漏了「说好」
    ("后天下午2点要去医院复查", "appointment", None),          # v0.1 当成了待办
    ("我比较喜欢简短的回复", "communication", None),           # v0.1 当成了「喜欢」
    ("女朋友对芒果过敏", "person_pref", "女朋友"),
    ("张姐是我们部门经理", "person_info", "张姐"),
])
def test_categories(text, category, who):
    c = extract(text, NOW)[0]
    assert (c.category, c.counterpart) == (category, who)


def test_health_items_default_sensitive():
    assert extract("后天下午2点要去医院复查", NOW)[0].sensitivity == "sensitive"
    assert extract("女朋友对芒果过敏", NOW)[0].sensitivity == "sensitive"
    assert extract("小王喜欢喝美式", NOW)[0].sensitivity == "normal"


@pytest.mark.parametrize("text, rec, due", [
    ("每天早上8点提醒我吃药", "daily", "10-08 08:00"),
    ("每周三下午3点组会", "weekly", "10-14 15:00"),
    ("每个月15号要还信用卡", "monthly", "10-15 09:00"),
    ("我妈的生日是11月3日", "yearly", "11-03 09:00"),
])
def test_recurring(text, rec, due):
    c = extract(text, NOW)[0]
    assert (c.recurrence, c.due.strftime("%m-%d %H:%M")) == (rec, due)


@pytest.mark.parametrize("text", ["如果下周有空我就去看你", "我上周去了趟医院", "我要不要买这件衣服？",
                                  "我觉得明天会下雨", "我答应小王的事已经做完了", "好的，我知道了"])
def test_not_commitments(text):
    assert extract(text, NOW) == []


def test_habit_keeps_time_and_user_nickname_is_not_a_person():
    assert extract("我每天早上7点起床", NOW)[0].title == "每天早上7点起床"
    assert extract("叫我小方就行", NOW)[0].counterpart is None


@pytest.mark.parametrize("text, who", [("我答应师兄帮他看一下论文", "师兄"), ("记得告诉王老师我请假", "王老师"),
                                       ("周五前要给张姐送材料", "张姐")])
def test_verb_before_title_is_not_part_of_name(text, who):
    # 保留集首跑发现的通用问题：动词被当成名字的一部分（「答应师兄」）
    assert extract(text, NOW)[0].counterpart == who


@pytest.mark.parametrize("text, who", [
    ("我们组的刘姐不吃辣", "刘姐"),
    ("陈默是我本科室友，现在在深圳工作", "陈默"),
    ("赵磊是我女朋友的哥哥，在银行上班", "赵磊"),
])
def test_person_context_recognizes_group_prefix_and_full_names(text, who):
    assert extract(text, NOW)[0].counterpart == who
