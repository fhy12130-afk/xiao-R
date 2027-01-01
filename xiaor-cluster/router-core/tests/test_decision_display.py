"""Offline coverage for pending reviews, verified WeChat cards and briefing input."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import alwayson
import decision_review
import mobile
import patrol
import router_core


RECONFIRM = {
    "original_decision": "22:31 选 B，含 49280 续算",
    "completed_items": ["归档", "迁移", "校验"],
    "remaining_item": "49280 续算",
    "new_risk": "新发现检查点已损坏",
}


class DecisionDisplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        reviews = patch.object(alwayson, "REVIEW_DIR", str(self.root))
        reviews.start()
        self.addCleanup(reviews.stop)
        state = patch.dict(os.environ, XIAOR_STATE_DIR=str(self.root))
        state.start()
        self.addCleanup(state.stop)

    def review(self, name, title, question, request=None, **details):
        path = self.root / name
        path.mkdir()
        req = {"gate": 1, "title": title, "question": question, "proposed_answer": "A", **(request or {})}
        decision = {"status": "pending_user", "claude": {"answer": "B"},
                    "notes": ["建议选 A"], **details}
        for filename, data in (("req.json", req), ("decision.json", decision)):
            (path / filename).write_text(json.dumps(data), encoding="utf-8")

    def test_open_topics_get_distinct_labels_even_for_identical_titles(self):
        self.review("one", "超算", "选 A/B/C，节点 A100")
        self.review("two", "小店", "选 A 还是选 B？")
        self.review("three", "超算", "方案 A/B/C/D")
        self.review("zero", "已结束", "选 A", status="answered")
        text = alwayson.format_reviews_text()
        self.assertIn("超算A/超算B/超算C，节点 A100", text)
        self.assertIn("选 小店A 还是选 小店B", text)
        self.assertIn("超算·2A/超算·2B/超算·2C/超算·2D", text)
        for topic in ("超算", "超算·2", "小店"):
            self.assertIn("建议选 " + topic + "A", text)
            self.assertIn("Codex：" + topic + "A", text)
            self.assertIn("Claude：-/" + topic + "B", text)
        self.assertNotRegex(text, r"(?:选|方案|/)\s*[A-D]\b")
        self.assertNotIn("已结束", text)

    def test_single_open_topic_keeps_its_menu_and_full_conditions(self):
        question = "A：继续\nB：暂缓\n" + "完整条件" * 500 + "保留原始数据。"
        self.review("one", "超算", question)
        self.review("two", "小店", "选 A/B", status="approved")
        self.assertIn(question, alwayson.format_reviews_text())
        self.assertEqual(alwayson.list_pending_reviews()[0]["question"], question)

    def test_shared_title_start_keeps_full_titles_and_long_menu_conditions(self):
        conditions = "只读核验，保留所有备份。" * 300 + "不得覆盖原件。"
        self.review("one", "超算作业（东区）", "A：续算；B：暂停\n" + conditions)
        self.review("two", "超算作业（西区）", "选项A/B")
        text = alwayson.format_reviews_text()
        self.assertIn("超算作业（东区）\n超算作业A：续算；超算作业B：暂停\n" + conditions, text)
        self.assertIn("超算作业（西区）\n选项超算作业·2A/超算作业·2B", text)
        self.assertNotIn("【简报格式】", text)

    def test_menu_separators_and_technical_identifiers(self):
        text = "Idea 28a、P5-Pilot3、A100 和 GPU/X 均保留。方案 A / B / C\nA：继续、B：暂停、C：退出"
        self.assertEqual(alwayson.label_options(text, "超算"),
                         "Idea 28a、P5-Pilot3、A100 和 GPU/X 均保留。方案 超算A / 超算B / 超算C\n"
                         "超算A：继续、超算B：暂停、超算C：退出")

    def test_inline_menus_are_labelled_in_full(self):
        for question, expected in (
                ("选项A/B", "选项超算A/超算B"),
                ("选 A/C", "选 超算A/超算C"),
                ("方案 B/C", "方案 超算B/超算C"),
                ("选择 b ／ d / f", "选择 超算B ／ 超算D / 超算F"),
                ("选项 C、D", "选项 超算C、超算D"),
                ("继续按刚才的A/B/C/D", "继续按刚才的超算A/超算B/超算C/超算D"),
                ("选项A：续算；选项B：停机", "选项超算A：续算；选项超算B：停机"),
                ("A：续算；**B**：停机", "超算A：续算；**超算B**：停机"),
                ("A（续算），B（停机）", "超算A（续算），超算B（停机）"),
                ("选 a／b，推荐 b", "选 超算A／超算B，推荐 超算B")):
            with self.subTest(question=question):
                self.assertEqual(alwayson.label_options(question, "超算"), expected)
                self.assertEqual(alwayson.label_options(expected, "超算"), expected)

    def test_technical_prose_is_preserved_in_reviews_and_verified_cards(self):
        facts = ("磁盘 I/O 异常，状态 N/A，路径 /a/b/c 和 /A/B/C\n"
                 "a.py 引用 GPU/X\nI will check it.\nI ...\n建议 I/O 复测\n"
                 "建议 O(n) 算法，时间 (s)，参数 k: 5, p: 0.9，坐标 x、y，参见 J. Smith\n"
                 "a: 5，方案 I/O 检查，状态 N/A")
        self.review("one", "超算", facts + "\n选项A/B",
                    request={"proposed_conclusion": facts}, notes=[facts],
                    claude={"answer": "B", "summary": facts}, gemini={"reason": facts})
        self.review("two", "小店", "继续按刚才的A/B")
        first, second = alwayson.list_pending_reviews()
        self.assertTrue(first["question"].endswith(facts + "\n选项超算A/超算B"))
        self.assertEqual(first["codex"], "超算A：" + facts)
        self.assertEqual(first["notes"], [facts])
        self.assertEqual(first["claude"]["summary"], facts)
        self.assertEqual(first["gemini"]["reason"], facts)
        self.assertEqual(second["question"], "继续按刚才的小店A/小店B")
        card = decision_review._review_card({"title": "超算"}, {
            "context": facts, "stakes": "A（停机），B（续算）",
            "advice": "选 A", "question": "选项A/B",
        }, "超算")
        self.assertEqual(card["facts"], facts)
        self.assertEqual(card["stakes"], "超算A（停机），超算B（续算）")
        self.assertEqual(card["question"], "选项超算A/超算B")

    def test_empty_reconfirmation_defaults_do_not_hide_normal_decisions(self):
        empty = dict(original_decision="  ", completed_items=[None, ""], remaining_item=None, new_risk="")
        self.review("one", "超算", "选 A/B", request=empty, new_risk=None, completed_items=[])
        with redirect_stderr(io.StringIO()) as warnings:
            review, = alwayson.list_pending_reviews()
        self.assertEqual(warnings.getvalue(), "")
        self.assertEqual(review["question"], "选 A/B")
        self.assertTrue(set(alwayson.RECONFIRM_FIELDS).isdisjoint(review))
        result = {"context": "备份可用", "stakes": "占用机时", "advice": "选 A", "question": "选 A/B"}
        for old, current in ((empty, {}), ({}, empty), (empty, {"new_risk": None})):
            card = decision_review._review_card(dict(old, title="超算"), dict(result, **current))
            self.assertEqual(card["facts"], result["context"])
            self.assertEqual(card["question"], result["question"])
        with self.assertRaises(ValueError):
            decision_review._review_card(dict(RECONFIRM, title="超算"), dict(result, **empty))

    def test_verbose_review_evidence_is_bounded_only_in_model_context(self):
        long_text = "详细依据" * 500 + "保留尾部条件"
        self.review("one", "超算", "选 A/C", request={"proposed_conclusion": long_text},
                    claude={"summary": long_text}, gemini={"reason": long_text}, notes=[long_text])
        self.review("two", "小店", "方案 B/C")
        db = self.review_db()
        with patch.object(alwayson, "_live_worker_pause_line", return_value=""), \
                patch.object(alwayson, "_recent_worker_sessions_hint", return_value={}), \
                patch.object(alwayson, "live_state", return_value=""), \
                patch.object(alwayson.person_store, "read_profile_for_prompt", return_value=""):
            pack = alwayson._compact_context_pack(db, [], wechat=True)
        self.assertIn("选 超算A/超算C", pack)
        self.assertIn("方案 小店B/小店C", pack)
        self.assertNotIn("详细依据" * 40, pack)
        self.assertEqual(alwayson.format_reviews_text().count(long_text), 4)

    def evening_prompt(self, reviews):
        snap = {"slot": "23:00", "now_str": "2026-12-29 23:00", "pending_reviews": reviews,
                "workers": [], "usage_24h": {"markdown": ""}, "recent_patrol": []}
        return patrol._briefing_prompt(snap, "", [], "", 1500)

    def test_evening_briefing_opens_with_decision_and_completed_work(self):
        self.review("one", "超算", "选 A 暂停，或选 B 从备份续算？", **RECONFIRM)
        reviews = alwayson.list_pending_reviews()
        question = reviews[0]["question"]
        for text in (question, alwayson.format_reviews_text()):
            first, rest = text.split("\n\n", 1)
            self.assertIn("你之前已拍板「22:31 选 B，含 49280 续算」", first)
            self.assertIn("已办妥：归档、迁移、校验", first)
            self.assertNotIn("选 A", first)
            self.assertLess(rest.index("仅剩「49280 续算」"), rest.index(RECONFIRM["new_risk"]))
            self.assertLess(rest.index(RECONFIRM["new_risk"]), rest.index("选 A 暂停"))
            self.assertIn("选 B 从备份续算", rest)
        prompt = self.evening_prompt(reviews)
        self.assertIn("睡前简报", prompt)
        self.assertIn(json.dumps(question, ensure_ascii=False), prompt)
        self.assertEqual(question, alwayson.decision_recap(RECONFIRM) + "选 A 暂停，或选 B 从备份续算？")
        self.assertNotIn(alwayson.DECISION_RULES, prompt)
        self.assertNotIn("【简报格式】", alwayson.format_reviews_text())

    def test_evening_briefing_keeps_scoped_labels_and_request_evidence(self):
        self.review("one", "超算", "选项A：停机；选项B：续算", request=RECONFIRM,
                    original_decision=None, completed_items=[], remaining_item="  ", new_risk="")
        self.review("two", "小店", "继续按刚才的A/B")
        reviews = alwayson.list_pending_reviews()
        self.assertEqual({k: reviews[0][k] for k in RECONFIRM}, RECONFIRM)
        prompt = self.evening_prompt(reviews)
        self.assertNotIn(alwayson.DECISION_RULES, prompt)
        self.assertNotIn("【简报格式】", json.dumps(reviews, ensure_ascii=False))
        self.assertLess(prompt.index(RECONFIRM["original_decision"]), prompt.index("归档、迁移、校验"))
        self.assertLess(prompt.index("归档、迁移、校验"), prompt.index("仅剩「49280 续算」"))
        self.assertLess(prompt.index(RECONFIRM["new_risk"]), prompt.index("超算A：停机"))
        self.assertIn("超算B：续算", prompt)
        self.assertIn("小店A/小店B", prompt)
        self.assertNotIn("【简报格式】", alwayson.format_reviews_text())

    def test_briefing_excerpt_budget_is_for_decision_data(self):
        question = "选 A/C，" + "核" * 380
        self.review("one", "超算", question)
        self.review("two", "小店", "方案 B/C")
        reviews = alwayson.list_pending_reviews()
        self.assertEqual(reviews[0]["question"], "选 超算A/超算C，" + "核" * 380)
        self.assertIn("方案 小店B/小店C", self.evening_prompt(reviews))

    def test_incomplete_pending_review_is_held_without_hiding_other_reviews(self):
        self.review("bad", "超算", "选 A 停机或 B 续算", new_risk="检查点损坏")
        self.review("good", "小店", "选 A 开店或 B 休息")
        with redirect_stderr(io.StringIO()) as warnings:
            reviews = alwayson.list_pending_reviews()
        self.assertIn("bad 二次确认资料不完整", warnings.getvalue())
        self.assertEqual([item["id"] for item in reviews], ["good"])
        self.assertEqual(reviews[0]["question"], "选 A 开店或 B 休息")
        self.assertNotIn("停机", self.evening_prompt(reviews))

    def test_ambiguous_bare_replies_are_not_collapsed(self):
        for text in ("选超算A/超算B，还是小店A/小店B？", "选 A/B，另一个议题选 A/B",
                     "超算\nA：续算\nB：停机\n小店选 A/B",
                     "A：续算\nB：停机。小店选 A/选 B",
                     "A：续算；B：停机。小店方案 B/C",
                     "A：续算\nB：停机。小店继续按刚才的 A/B",
                     "小店选 A/C\n超算\nA：续算\nB：停机",
                     "超算\nA 续算\nB 停机\n小店\na 开店\nb 休息",
                     "超算\nA：续算\nB：停机\n小店\nA 开店\nB 休息"):
            history = [{"role": "assistant", "content": text}]
            self.assertEqual(alwayson.confirmed_option(history, "a/a"), "")
            self.assertIsNone(decision_review.resolve_option(history, "a", 1))
        for text in ("选A还是B？", "A：继续\nB：暂停\n回复 A/B", "A 继续\nB 暂停"):
            history = [{"role": "assistant", "content": text}]
            self.assertEqual(alwayson.confirmed_option(history, "a/a"), "a")
        offer = [{"role": "assistant", "content": "A：继续\nB：暂停\n回复 A/B"}]
        self.assertEqual(decision_review.resolve_option(offer, "b", 1)["resolved_option_quote"], "B：暂停")

    def review_db(self):
        with patch.object(router_core, "STATE", self.root):
            db = router_core.db()
        self.addCleanup(db.close)
        return db

    def add_event(self, db, name):
        event = db.execute("insert into events(source,worker,body) values(?, 'worker', '核实')",
                           (name,)).lastrowid
        return db.execute("insert into phone_choices(event,slot,owner) values(?,1,'worker')",
                          (event,)).lastrowid

    def test_one_topic_in_each_store_requires_distinct_labels_in_both(self):
        db = self.review_db()
        with db:
            choice = self.add_event(db, "one")
        item = {"title": "超算", "facts": "待核查", "question": "继续吗？"}
        result = {"verdict": "send", "source": "看板", "quote": "当前备份可用",
                  "context": "备份可用", "stakes": "A：暂停；B：续算",
                  "advice": "选 A", "question": "选 A/B"}
        with patch.object(decision_review, "sources", return_value={"看板": result["quote"]}), \
                patch.object(mobile, "structured", return_value=result):
            self.assertEqual(decision_review.verify_choice(db, choice, item)["question"], "选 A/B")
            self.review("one", "超算", "选 A/B")
            card = decision_review.verify_choice(db, choice, item)
            self.assertEqual(card["question"], f"选 超算·P{choice}A/超算·P{choice}B")
        self.assertEqual(alwayson.list_pending_reviews()[0]["question"], "选 超算A/超算B")
        with db:
            db.execute("update events set status='answered'")
        self.assertEqual(alwayson.list_pending_reviews()[0]["question"], "选 A/B")
        with db:
            db.execute("update events set status='open'")
            db.execute("update phone_choices set state='answered'")
        self.assertEqual(alwayson.list_pending_reviews()[0]["question"], "选 A/B")

    def test_cached_card_is_relabelled_when_another_event_opens(self):
        db = self.review_db()
        first_id = self.add_event(db, "one")
        item = {"title": "超算", "facts": "待核查", "question": "继续吗？"}
        result = {"verdict": "send", "source": "看板", "quote": RECONFIRM["new_risk"],
                  "context": "备份可用", "stakes": "A：暂停；B：从备份续算",
                  "advice": "选 A", "question": "选 A/选 B？", **RECONFIRM}
        with patch.object(decision_review, "sources", return_value={"看板": result["quote"]}), \
                patch.object(mobile, "structured", return_value=result):
            single = decision_review.verify_choice(db, first_id, item)
            self.assertEqual(single["question"], "选 A/选 B？")
            second_id = self.add_event(db, "two")
            cards = [decision_review.verify_choice(db, i, item) for i in (first_id, second_id)]
        text = mobile.format_brief({"items": cards, "notice": ""})
        for number in (first_id, second_id):
            topic = f"超算·P{number}"
            self.assertIn(f"{topic}A：暂停；{topic}B：从备份续算", text)
            self.assertIn(f"选 {topic}A/选 {topic}B", text)
        self.assertIn(RECONFIRM["original_decision"], text)
        self.assertLess(text.index("归档、迁移、校验"), text.index("仅剩"))
        self.assertLess(text.index(RECONFIRM["new_risk"]), text.index("A：暂停"))
        self.assertNotIn("选 A", text)

    def test_incomplete_reconfirmation_cannot_be_sent_as_a_fresh_menu(self):
        with self.assertRaises(ValueError):
            decision_review._review_card({"title": "超算"}, dict(RECONFIRM, completed_items=[]), "")

    def test_incomplete_verified_card_does_not_interrupt_the_batch(self):
        db = self.review_db()
        choices = [self.add_event(db, name) for name in ("one", "two")]
        item = {"title": "超算", "facts": "待核查", "question": "继续吗？"}
        result = {"verdict": "send", "source": "看板", "quote": RECONFIRM["new_risk"],
                  "context": "备份可用", "stakes": "A：暂停；B：续算",
                  "advice": "选 A", "question": "选项A/B", **RECONFIRM}
        with patch.object(decision_review, "sources", return_value={"看板": result["quote"]}), \
                patch.object(mobile, "structured", side_effect=[dict(result, completed_items=[]), result]):
            held, valid = [decision_review.verify_choice(db, choice, item) for choice in choices]
        self.assertIsNone(held)
        self.assertIn("已办妥：归档、迁移、校验", valid["facts"])
        topic = f"超算·P{choices[1]}"
        self.assertEqual(valid["question"], f"选项{topic}A/{topic}B")
