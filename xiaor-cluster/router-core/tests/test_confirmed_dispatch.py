"""Offline WeChat confirmations, including the watch -> selfrun boundary."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import alwayson
import decision_review
import router_core
import router_memory
import session_history
import watch


OFFER = "选哪一项？\nA：派 shop-ops 排查超新星，记笔记，20 分钟后提醒。\nB：暂缓。"
SID = "wechat-owner"
OPTIONS = (
    "A：继续 P5-Pilot3。\n  只做离线验证，不提交。",
    "B：先暂停，保留现有结果。",
    "C：关闭项目。",
)
MENU = "论文 5 选哪项？\n" + "\n".join(OPTIONS) + "\n老大点头或回个字母我就去办。"
ACTIONS = [
    ("assign", {"worker": "shop-ops", "task": "排查超新星"}),
    ("memory_write", {"text": "已安排超新星排查"}),
    ("set_timer", {"when": "+20m", "note": "跟进超新星"}),
]


def plan(reply, actions=()):
    return {"ok": True, "data": {
        "mode": "act" if actions else "reply", "reply": reply, "need_followup": False,
        "actions": [{"tool": name, "args_json": json.dumps(args)} for name, args in actions],
    }}


class ConfirmedDispatchTests(unittest.TestCase):
    def replace(self, target, **kwargs):
        change = patch(target, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        identity = self.root / "identity.md"
        identity.write_text("test", encoding="utf-8")
        for name in ("STATE", "ROOT", "CONF"):
            self.replace("router_core." + name, new=self.root)
        for name in ("PERSONA", "INSTRUCTIONS"):
            self.replace("router_core." + name, new=identity)
        env = patch.dict(os.environ, ROUTER_BACKEND="gemini")
        env.start()
        self.addCleanup(env.stop)
        self.replace("watch.STATE", new=self.root)
        self.replace("router_core.workers", return_value=["shop-ops"])
        self.replace("router_core.xc.list_mounted_skills", return_value=[])
        self.replace("router_core.stickers.prompt_block", return_value="")
        self.replace("alwayson._compact_context_pack", return_value="")
        self.replace("alwayson._workspace_auto_commit")
        self.replace("alwayson._workspace_changes", return_value="")
        self.replace("alwayson.live_state", return_value="本地实况")
        self.replace("alwayson.flush_pending")
        self.replace("alwayson.AGY_LOGS", new=[])
        self.replace("memory_index.auto_recall", return_value="")
        self.replace("session_history.append")
        self.replace("session_history.label_auto")
        self.history = self.replace("session_history.recent_wechat", return_value=[])
        self.launch = self.replace("router_core.ctl", return_value={"job": "20261226-100000-test"})
        self.note = self.replace("memory_daily.memory_write", return_value={"ok": True})
        self.push = self.replace("alwayson.queue_or_push")
        self.replace("evolve_client.record_failure")
        self.replace("session_history.model_request", side_effect=OSError("offline"))
        self.prompts = []
        self.responses = []
        self.replace("alwayson.subprocess.run", side_effect=self.backend)
        self.db = router_core.db()
        self.addCleanup(self.db.close)

    def backend(self, cmd, *, input, **kwargs):
        self.prompts.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(self.responses.pop(0)))

    def offer(self):
        alwayson.persist_turns_safe(self.db, SID, [("assistant", OFFER)])

    def send(self, parts, *responses, ctx=None):
        self.responses.extend(responses)
        token = router_core._WECHAT_BATCH_PARTS.set(parts)
        steer = router_core._WECHAT_INTERJECT_CTX.set(ctx)
        try:
            return router_core._handle_message(
                self.db, SID, router_core._merge_wechat_texts(parts), "wechat")
        finally:
            router_core._WECHAT_INTERJECT_CTX.reset(steer)
            router_core._WECHAT_BATCH_PARTS.reset(token)

    def assert_executed_once(self):
        self.launch.assert_called_once_with("start", "shop-ops", "--initiator", "weclaw", prompt="排查超新星")
        self.note.assert_called_once_with("已安排超新星排查", kind="daily", origin="wechat",
                                          sid=SID, user_text="a")
        (kind, note, interval), = self.db.execute(
            "select kind,note,due_at-created_at from router_timers where status='open'")
        self.assertEqual((kind, note), ("remind", "跟进超新星"))
        self.assertAlmostEqual(interval, 1200, delta=1)
        self.assertEqual(alwayson.fetch_turns(self.db, SID, 2)[0][:2], ("user", "a"))

    def test_two_logged_fragments_become_one_writable_choice(self):
        self.history.return_value = [{"role": "assistant", "content": OFFER},
                                     {"role": "user", "content": "a"}, {"role": "user", "content": "a"}]
        reply = self.send(["a", "a"], plan("已派工", ACTIONS))
        self.assertIn("20261226-100000-test", reply)
        self.assertNotIn("当前模式不允许", reply)
        (cmd, prompt), = self.prompts
        self.assertNotIn("--no-tools", cmd)
        self.assertIn("=== 用户本次消息 ===\na\n", prompt)
        self.assertNotIn("a\n\na", prompt)
        for name, _ in ACTIONS:
            self.assertIn(f"- {name}(", prompt)
        self.assert_executed_once()

    def test_router_prompt_scopes_concurrent_and_reopened_decisions(self):
        self.send(["晚间还有哪些事需要我决定？"], plan("没有待决事项。"))
        prompt = self.prompts[0][1]
        for rule in ("此前和异步通知", "超算A/超算B", "小店A/小店B",
                     "首段先回溯用户原决定和已办妥的子项", "只对该项给出改判选项"):
            self.assertIn(rule, prompt)

    def test_short_answers_automatically_record_the_exact_option_and_turn(self):
        for count, (reply, index) in enumerate(
                [("a", 0), ("A", 0), ("选A", 0), ("选 a", 0), ("b", 1), ("C", 2)], 1):
            with self.subTest(reply=reply):
                alwayson.persist_turns_safe(self.db, SID, [("assistant", MENU)])
                turn_id = self.db.execute("select max(id) from turns where sid=?", (SID,)).fetchone()[0]
                self.send([reply], plan("收到。"))
                rows = self.db.execute("select id,quote from confirmed_facts order by id").fetchall()
                self.assertEqual(len(rows), count)
                fact_id, quote = rows[-1]
                self.assertEqual(json.loads(quote), {
                    "user_reply": reply, "resolved_option_quote": OPTIONS[index], "turn_id": turn_id,
                })
                decision = router_memory.decisions(self.db, OPTIONS[index])[0]
                self.assertEqual(decision["id"], f"F{fact_id}")
                self.assertEqual(decision["reply"], reply)
                self.assertEqual(decision["turn_id"], turn_id)
                self.assertEqual(decision["text"], OPTIONS[index] + " → " + reply)
                note = (self.root / "confirmed-facts" / f"F{fact_id}.md").read_text(encoding="utf-8")
                self.assertIn("用户原话：" + reply + "\n", note)
                self.assertIn("所选方案原文：" + OPTIONS[index], note)
        self.launch.assert_not_called()

    def test_ask_uses_raw_reply_for_fact_tools_even_if_choice_is_expanded(self):
        for number, (reply, choice, fragment) in enumerate([
                ("a", OPTIONS[0], "离线验证"), ("A", OPTIONS[0], "继续"), ("选A", "", "选")], 1):
            with self.subTest(reply=reply):
                alwayson.persist_turns_safe(self.db, SID, [("assistant", MENU)])
                actions = [
                    ("record_fact", {"subject": "论文", "quote": reply}),
                    ("record_fact", {"subject": "论文", "quote": fragment}),
                    ("record_fact", {"subject": "论文", "quote": None}),
                    ("phone_decisions", {"parts": [{"ref": "P1", "kind": "fact", "quote": fragment}]}),
                ]
                with patch("alwayson.confirmed_option", return_value=choice), \
                        patch("mobile.phone_decisions") as apply_decision, \
                        patch("wechat_episodes.record_turn_tool_receipts") as receipts:
                    self.send([reply], plan("", actions), plan("已登记选择。"))
                apply_decision.assert_not_called()
                receipts.assert_called_once()
                duplicate, partial, malformed, phone = receipts.call_args.args[-1]
                self.assertTrue(duplicate["ok"])
                self.assertEqual(duplicate["result"], f"F{number}")
                for rejected in (partial, malformed, phone):
                    self.assertFalse(rejected["ok"])
                    self.assertIn("ValueError", rejected["result"])
                self.assertIn("单独的选项回复", partial["result"])
                self.assertIn("选项回复不能作为待办", phone["result"])
                self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], number)
                self.assertEqual(router_memory.decisions(self.db, "")[0]["reply"], reply)
                self.assertEqual(router_memory.facts(self.db, ""), [])

    def test_fact_tools_can_quote_a_real_followup_but_not_expanded_option_text(self):
        alwayson.persist_turns_safe(self.db, SID, [("assistant", MENU)])
        followup = "报告已经提交"
        ctx = {"max_rounds": 1, "peek": lambda: True, "drain": Mock(return_value=followup)}
        actions = [("record_fact", {"subject": "论文", "quote": quote}) for quote in ("离线验证", followup)]
        with patch("alwayson.confirmed_option", side_effect=lambda history, text: OPTIONS[0] if text == "a" else ""):
            self.send(["a"], plan("", actions), plan("收到。"), ctx=ctx)
        ctx["drain"].assert_called_once_with("pre_hop")
        fact, = router_memory.facts(self.db, "")
        self.assertEqual(fact["text"], "论文 · " + followup)
        decision, = router_memory.decisions(self.db, "")
        self.assertEqual(decision["reply"], "a")

    def test_phone_decisions_validates_all_parts_before_applying_any(self):
        instruction = {"ref": "P1", "kind": "instruction", "quote": "选A"}
        with patch("mobile.phone_decisions") as apply_decision:
            for invalid in (None, {}, "fact", dict(instruction, kind=[]),
                            dict(instruction, kind="fact", quote=1), dict(instruction, ref=None),
                            dict(instruction, kind="fact", quote="选")):
                with self.subTest(part=invalid), self.assertRaises(ValueError):
                    router_core.tool(self.db, "phone_decisions", {"parts": [instruction, invalid]},
                                     "wechat", SID, "选A")
            apply_decision.assert_not_called()
            router_core.tool(self.db, "phone_decisions", {"parts": [instruction]}, "wechat", SID, "选A")
            apply_decision.assert_called_once_with(self.db, "选A", [instruction])

    def test_missing_or_non_text_offer_cannot_supply_evidence(self):
        for content in (None, [MENU], {}, 1, ""):
            last = {"role": "assistant", "_ts": "2026-12-26T22:11:00+08:00"}
            if content is not None:
                last["content"] = content
            with self.subTest(content=content):
                self.assertIsNone(router_core._record_option_reply(
                    self.db, SID, "wechat", [last], "a", wechat_log=True))
                self.assertIsNone(decision_review.resolve_option([last], "a", 1))

    def test_logged_offer_after_input_deduplication_can_only_be_answered_once(self):
        self.offer()  # The SQLite fallback contains a different menu.
        for reply in ("选A", "选A", "b"):
            self.history.return_value = [
                {"role": "assistant", "content": MENU, "_ts": "2026-12-26T22:11:00+08:00"},
                {"role": "user", "content": reply},
            ]
            self.send([reply], plan("收到。"))
        (quote,), = self.db.execute("select quote from confirmed_facts")
        evidence = json.loads(quote)
        self.assertEqual(evidence["user_reply"], "选A")
        self.assertEqual(evidence["resolved_option_quote"], OPTIONS[0])
        self.assertIn("2026-12-26T22:11:00+08:00", evidence["turn_id"])

    def test_undated_weclaw_offers_use_context_to_identify_replays(self):
        def record(topic, reply):
            history = [{"role": "user", "content": topic}, {"role": "assistant", "content": MENU}]
            return router_core._record_option_reply(self.db, SID, "wechat", history, reply, wechat_log=True)

        first = record("第一轮", "选A")
        self.assertIsNotNone(first)
        self.assertEqual(record("第一轮", "选A"), first)
        self.assertIsNone(record("第一轮", "b"))
        self.assertIsNotNone(record("第二轮", "b"))
        rows = self.db.execute("select quote from confirmed_facts order by id")
        a, b = [json.loads(row[0]) for row in rows]
        self.assertNotEqual(a["turn_id"], b["turn_id"])
        self.assertEqual((a["user_reply"], a["resolved_option_quote"]), ("选A", OPTIONS[0]))
        self.assertEqual((b["user_reply"], b["resolved_option_quote"]), ("b", OPTIONS[1]))

    def test_isolated_letter_cannot_be_recorded_even_by_a_fact_tool_call(self):
        alwayson.persist_turns_safe(self.db, "another-session", [("assistant", MENU)])
        self.send(["a"], plan("请说一下对应哪组选项。"))
        with self.assertRaises(ValueError):
            router_core.tool(self.db, "record_fact", {"subject": "论文", "quote": "a"},
                             "wechat", SID, "a")
        with patch("mobile.phone_decisions") as apply_decision:
            with self.assertRaises(ValueError):
                router_core.tool(self.db, "phone_decisions",
                                 {"parts": [{"ref": "P1", "kind": "fact", "quote": "a"}]},
                                 "wechat", SID, "a")
            apply_decision.assert_not_called()
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 0)
        self.assertEqual(router_memory.decisions(self.db, ""), [])

    def test_direct_tool_short_confirmations_require_the_latest_menu_and_keep_its_conditions(self):
        numbered = "1、核实工位状态，先不重启。\n2、检查磁盘余量。"
        for n, (menu, reply, selected) in enumerate([
                (MENU, "a", OPTIONS[0]), (MENU, "选a", OPTIONS[0]), (MENU, "执行a吧", OPTIONS[0]),
                (numbered, "1处理一下", numbered.splitlines()[0]), (numbered, "都执行", numbered),
                ("1、看进度；2、核对结果。", "2处理一下", "2、核对结果。")], 1):
            with self.subTest(reply=reply):
                alwayson.persist_turns_safe(self.db, SID, [("assistant", menu)])
                turn_id = self.db.execute("select max(id) from turns").fetchone()[0]
                args = {"subject": "已完成全部作业", "quote": reply}
                result = router_core.tool(self.db, "record_fact", args, "wechat", SID, reply)
                self.assertEqual(result, f"F{n}")
                self.assertEqual(router_memory.record_fact(self.db, "重试", reply, "wechat/" + SID), result)
                decision = router_memory.decisions(self.db, "")[0]
                self.assertEqual(decision["turn_id"], turn_id)
                self.assertEqual(decision["text"], selected + " → " + reply)
                self.assertEqual(router_memory.facts(self.db, ""), [])
                with self.assertRaises(ValueError):
                    router_core.tool(self.db, "record_fact", dict(args, quote="b"), "wechat", SID, "b")

    def test_log_confirmation_is_shared_by_fact_and_memory_without_falling_back_to_stale_sql(self):
        self.offer()
        option = "A：以后只发一次日报。"
        menu = {"role": "assistant", "content": option + "\nB：照旧。", "_ts": "2026-12-26T21:00:00+08:00"}
        actions = [("record_fact", {"subject": "日报", "quote": "执行a吧"}),
                   ("remember", {"rule": "以后只发一次日报", "quote": "执行a吧"})]
        for proactive in (True, False):
            self.history.return_value = [dict(menu, _proactive=proactive)]
            with patch("wechat_episodes.record_turn_tool_receipts") as receipts:
                self.send(["执行a吧"], plan("", actions), plan("收到。"))
            fact, preference = receipts.call_args.args[-1]
            self.assertEqual((fact["ok"], preference["ok"]), (not proactive, not proactive))
        self.assertEqual(fact["result"], "F1")
        (proof,), = self.db.execute("select quote from memory_notes")
        self.assertEqual(json.loads(proof)["resolved_option_quote"], option)
        self.assertEqual(json.loads(proof)["user_reply"], "执行a吧")
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 1)

    def test_unresolved_or_negated_short_replies_do_not_authorize_fact_or_preference(self):
        for menu, text, quote in [
                ("已处理完毕。", "执行a吧", "执行a吧"),
                ("已处理完毕。", "都执行", "都执行"),
                (MENU + "\n本轮已关闭", "都执行", "都执行"),
                (MENU, "1处理一下", "1处理一下"),
                ("1、继续\n3、停止", "1处理一下", "1处理一下"),
                (MENU, "a", "继续"), (MENU, "不要选a", "选a"), (MENU, "不要都执行", "都执行")]:
            alwayson.persist_turns_safe(self.db, SID, [("assistant", menu)])
            for action in ("record_fact", "remember"):
                with self.subTest(action=action, text=text), self.assertRaises(ValueError):
                    router_core.tool(self.db, action, {"subject": "测试", "rule": "测试", "quote": quote},
                                     "wechat", SID, text)
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from memory_notes").fetchone()[0], 0)

    def test_direct_tools_do_not_treat_sent_or_pending_proactive_notices_as_open_menus(self):
        for delivered, menu in [(True, MENU), (False, OFFER)]:
            session_history.record_proactive_turn(self.db, menu, delivered=delivered)
            for action in ("record_fact", "remember"):
                with self.subTest(action=action, delivered=delivered), self.assertRaises(ValueError):
                    router_core.tool(self.db, action, {"subject": "测试", "rule": "测试", "quote": "a"},
                                     "wechat", SID, "a")
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 0)
        self.assertEqual(self.db.execute("select count(*) from memory_notes").fetchone()[0], 0)

    def test_group_reports_equations_and_names_are_not_menus(self):
        for body in ("A 组已完成。\nB 组还在跑。", "检查完毕。A 组已完成。B 组还在跑。",
                     "检查完毕；A 组已完成; B 组还在跑。", "a = 1\nb = 2",
                     "A. Smith 和 B. Jones 都在跑。"):
            for reply in ("a", "b"):
                with self.subTest(body=body, reply=reply):
                    alwayson.persist_turns_safe(self.db, SID, [("assistant", body)])
                    self.send([reply], plan("收到。"))
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 0)

    def test_spaced_scheme_labels_are_included_in_full_in_the_ledger(self):
        for style in ("方案 {}：", "**方案 {}**：", "方案 {} "):
            options = [style.format("A") + "继续", style.format("B") + "暂停"]
            history = [{"role": "assistant", "content": "\n".join(options)}]
            for reply, expected in zip(("选A", "b"), options):
                with self.subTest(style=style, reply=reply):
                    turn_id = style + reply
                    self.assertIsNotNone(router_memory.record_option_confirmation(
                        self.db, history, reply, "wechat/" + SID, turn_id))
                    quote = self.db.execute("select quote from confirmed_facts order by id desc limit 1").fetchone()[0]
                    self.assertEqual(json.loads(quote), {
                        "user_reply": reply, "resolved_option_quote": expected, "turn_id": turn_id,
                    })

    def test_references_inside_multiline_options_never_create_a_third_choice(self):
        for turn_id, reference in enumerate(("节点 C: 日志", "附录 C. 日志", "节点 C、其他组"), 1):
            with self.subTest(reference=reference):
                second = "B：先查" + reference + "，不要派工。"
                history = [{"role": "assistant", "content": "A：直接跑。\n" + second}]
                self.assertIsNone(decision_review.resolve_option(history, "c", turn_id))
                self.assertIsNotNone(router_memory.record_option_confirmation(
                    self.db, history, "b", "wechat/" + SID, turn_id))
                quote = self.db.execute("select quote from confirmed_facts order by id desc limit 1").fetchone()[0]
                self.assertEqual(json.loads(quote)["resolved_option_quote"], second)

    def test_previous_decisions_in_the_introduction_do_not_close_a_new_menu(self):
        for intro in ("已确定前提，接下来选哪项？", "上次已选 A，这次选哪项？", "已取消旧任务，请选新方案。"):
            with self.subTest(intro=intro):
                history = [{"role": "assistant", "content": intro + "\n" + MENU}]
                self.assertEqual(decision_review.resolve_option(history, "a", 9), {
                    "user_reply": "a", "resolved_option_quote": OPTIONS[0], "turn_id": 9,
                })

    def test_option_prose_and_english_continuations_are_preserved(self):
        for first, rest in (
                ("A：继续。A 组还在跑。", "\nB：暂停。\nC：关闭。"),
                ("A、比较 A、B 两组结果。", "\nB、暂停。"),
                ("A、继续。 A、B 两组都复核。", " B、暂停。"),
                ("A、继续", " B、暂停"),
                ("A. Run\n  a small pilot.\n  A second pass.\n  I will check.", "\nB. Wait."),
                ("方案A 继续；", "方案B 暂停。"),
                ("方案 A 继续", " 方案 B 暂停。"),
                ("A：继续。", "B：暂停。C：关闭。")):
            with self.subTest(first=first):
                history = [{"role": "assistant", "content": first + rest}]
                self.assertEqual(decision_review.resolve_option(history, "选A", 9), {
                    "user_reply": "选A", "resolved_option_quote": first, "turn_id": 9,
                })

    def test_only_the_last_open_menu_is_evidence(self):
        offer = {"role": "assistant", "content": MENU}
        for history in ([], [dict(offer, role="user")], [dict(offer, _proactive=True)],
                        [dict(offer, state="answered")],
                        [offer, {"role": "user", "content": "取消"}],
                        [offer, {"role": "assistant", "content": "处理完毕"}],
                        [dict(offer, content=MENU + "\n本轮已关闭")],
                        [dict(offer, content=MENU + "\n已确定。")],
                        [dict(offer, content="本轮已确定方案 A。\n" + MENU)],
                        [dict(offer, content=MENU + "\n已选 A")],
                        [dict(offer, content=MENU + "（已选 B）")],
                        [dict(offer, content="A：只有一个选项")],
                        [dict(offer, content="A：继续\nB：暂停\nA：重来")]):
            with self.subTest(history=history):
                self.assertIsNone(router_memory.record_option_confirmation(
                    self.db, history, "a", "wechat/" + SID, 1))
        for raw in ("d", "a/b", "不要选A", "a 吗？", "a\n\n取消"):
            self.assertIsNone(decision_review.resolve_option([offer], raw, 1))
        self.assertEqual(self.db.execute("select count(*) from confirmed_facts").fetchone()[0], 0)

    def test_option_evidence_preserves_long_conditions_without_relaxing_fact_limits(self):
        option = "A. 先核查" + "详细条件" * 160 + "，不要派工。"
        history = [{"role": "assistant", "content": option + "\nB. 暂停"}]
        fact = router_memory.record_option_confirmation(self.db, history, "a", "terminal/test", 9)
        self.assertEqual(fact, "F1")
        (quote,), = self.db.execute("select quote from confirmed_facts")
        self.assertEqual(json.loads(quote)["resolved_option_quote"], option)
        with self.assertRaises(ValueError):
            router_memory.record_fact(self.db, "普通事实", option, "terminal/test")
        self.assertEqual(router_memory.record_fact(self.db, "论文", "已经核查", "terminal/test"), "F2")
        self.assertEqual(len(router_memory.decisions(self.db, "")), 1)
        self.assertEqual(router_memory.facts(self.db, "详细条件"), [])
        fact, = router_memory.facts(self.db, "")
        self.assertEqual((fact["id"], fact["text"]), ("F2", "论文 · 已经核查"))

    def test_previous_stall_then_offer_and_double_confirmation(self):
        self.send(["核查进展"], {"status": "stalled"}, plan(OFFER))
        self.assertIsNotNone(session_history.previous_stall(self.db, "wechat", SID))
        self.assertIn("--no-tools", self.prompts[-1][0])
        self.send(["a", "a"], plan("已派工", ACTIONS))
        cmd, prompt = self.prompts[-1]
        self.assertNotIn("--no-tools", cmd)
        self.assertIn("[stalled_turn_side_effects]", prompt)
        self.assertIn("主人已选择 A", prompt)
        self.assert_executed_once()

    def test_duplicate_between_planning_and_action_keeps_plan(self):
        self.offer()
        ctx = {"peek": Mock(side_effect=[False, True, False]), "drain": Mock(return_value="A")}
        self.send(["a"], plan("已派工", ACTIONS), ctx=ctx)
        ctx["drain"].assert_called_once_with("pre_action")
        self.assertEqual(len(self.prompts), 1)
        self.assert_executed_once()

    def test_preempted_duplicate_b_preserves_selected_option(self):
        self.offer()
        ctx = {"peek": lambda: False, "drain": Mock(return_value="b"), "sync_baseline": Mock()}
        self.send(["b"], {"status": "interrupted"}, plan("暂缓"), ctx=ctx)
        ctx["drain"].assert_called_once_with("preempt")
        ctx["sync_baseline"].assert_called_once_with()
        cmd, prompt = self.prompts[-1]
        self.assertIn("主人已选择 B", prompt)
        self.assertNotIn("--no-tools", cmd)
        self.assertNotIn("插话补充的新消息", prompt)
        self.launch.assert_not_called()
        self.assertEqual(alwayson.fetch_turns(self.db, SID, 2)[0][:2], ("user", "b"))

    def test_synthesis_preemption_syncs_baseline_after_merged_receipt(self):
        self.offer()
        ctx = {"peek": lambda: False, "drain": Mock(return_value="A"), "sync_baseline": Mock()}
        read = plan("", [("list_timers", {})])
        reply = self.send(["a"], read, read, {"status": "interrupted"},
                          {"ok": True, "text": "查询完成"}, ctx=ctx)
        self.assertIn("查询完成", reply)
        ctx["drain"].assert_called_once_with("preempt_synth")
        ctx["sync_baseline"].assert_called_once_with()
        self.launch.assert_not_called()

    def test_only_pending_unambiguous_choices_are_merged(self):
        offer = {"role": "assistant", "content": OFFER}
        self.assertEqual(alwayson.confirmed_option([offer], "a/a"), "a")
        for raw in ("a\n\nb", "a\n\n取消", "a1", "a/"):
            self.assertFalse(alwayson.confirmed_option([offer], raw))
        for history in ([], [dict(offer, role="user")], [dict(offer, _proactive=True)],
                        [offer, {"role": "assistant", "content": "处理完毕"}]):
            self.assertFalse(alwayson.confirmed_option(history, "a\n\na"))

    def test_fallback_keeps_router_writes_and_one_confirmation(self):
        self.offer()
        os.environ["ROUTER_BACKEND"] = "claude"
        cfg = {"model": "offline", "token": "".join(["test", "-only"])}
        (self.root / "model.json").write_text(json.dumps(cfg), encoding="utf-8")
        calls = [{"type": "tool_use", "id": name, "name": name, "input": args}
                 for name, args in ACTIONS]
        with patch("session_history.model_request", side_effect=[
            {"content": calls}, {"content": [{"type": "text", "text": "已处理"}]},
        ]) as request:
            self.send(["a", "a"])
        body = request.call_args_list[0].args[2]
        self.assertIn("主人已选择 A", body["system"])
        self.assertNotIn("只读/工具受限兜底模式", body["system"])
        self.assert_executed_once()

    def test_fallback_defers_after_reads_and_blocked_calls_but_never_after_a_write(self):
        os.environ["ROUTER_BACKEND"] = "claude"
        cfg = {"model": "offline", "token": "".join(["test", "-only"])}
        (self.root / "model.json").write_text(json.dumps(cfg), encoding="utf-8")
        for name, args in [("list_timers", {}), ("unavailable", {}), ACTIONS[0]]:
            with self.subTest(tool=name):
                self.offer()
                call = {"type": "tool_use", "id": name, "name": name, "input": args}
                with patch("session_history.model_request", side_effect=[
                    {"content": [call]}, {"content": [{"type": "text", "text": "当前模式不允许该工具"}]},
                ]):
                    reply = self.send(["a", "a"])
                if name == "assign":
                    self.launch.assert_called_once()
                    self.assertEqual(alwayson.list_timers(self.db), [])
                else:
                    self.assertIn("已保存选项 A", reply)
                    timer, = alwayson.list_timers(self.db)
                    self.assertTrue(alwayson.cancel_timer(self.db, timer["id"]))

    def test_gateway_outage_queues_choice_and_cancellation_stops_replay(self):
        self.offer()
        self.send(["a", "a"], {"ok": False, "status": "busy"})
        timer, = alwayson.list_timers(self.db)
        self.assertEqual(timer["kind"], "confirmation")
        self.assertTrue(alwayson.cancel_timer(self.db, timer["id"]))
        self.tick().assert_not_called()
        self.assertEqual(router_core.run_selfrun(self.db, timer["id"]), "skipped")
        self.launch.assert_not_called()

    def test_temporary_read_only_tools_defer_even_without_a_model_action(self):
        self.offer()
        readonly = [tool for tool in router_core.TOOLS if tool["name"] in alwayson._READ_ONLY_TOOLS]
        with patch.object(router_core, "TOOLS", readonly):
            reply = self.send(["a", "a"], plan("当前模式不允许该工具"))
        self.assertIn("已保存选项 A", reply)
        self.assertIn("--no-tools", self.prompts[-1][0])
        self.assertEqual([t["kind"] for t in alwayson.list_timers(self.db)], ["confirmation"])
        self.launch.assert_not_called()

    def tick(self, error=None):
        with patch("alwayson.xc.resolve_path", return_value=self.root), \
                patch("alwayson.subprocess.run", side_effect=error) as start:
            watch.fire_timers(self.db)
        return start

    def defer(self):
        self.offer()
        self.send(["a", "a"], plan("当前模式不允许该工具"))
        timer, = alwayson.list_timers(self.db)
        self.assertEqual(timer["kind"], "confirmation")
        return timer["id"]

    def timer_state(self, tid):
        return self.db.execute("select status,due_at,created_at from router_timers where id=?", (tid,)).fetchone()

    def make_due(self, tid):
        with self.db:
            self.db.execute("update router_timers set due_at=0 where id=?", (tid,))

    def test_recovery_queues_once_and_watch_resumes_after_restart(self):
        self.offer()
        reply = self.send(["a", "a"], {"status": "stalled"}, plan("草稿", ACTIONS))
        self.assertIn("已保存选项 A", reply)
        self.launch.assert_not_called()
        self.note.assert_not_called()
        self.assertIn("--no-tools", self.prompts[-1][0])
        self.db.close()
        self.db = router_core.db()
        self.addCleanup(self.db.close)
        (tid, body), = self.db.execute("select id,note from router_timers where status='open'")
        cursor = self.db.execute("select id from turns where sid=? and text=?", (SID, OFFER)).fetchone()[0]
        self.assertEqual(json.loads(body), dict(choice="a", offer=OFFER, sid=SID, origin="wechat", turn_id=cursor))
        router_core.save(self.db, "wechat-target", "other")
        self.tick().assert_not_called()
        router_core.save(self.db, "wechat-target", "router")
        start = self.tick()
        self.assertEqual(start.call_args.args[0][-2:], ["selfrun", str(tid)])
        self.tick().assert_not_called()
        self.responses.append(plan("已派工", ACTIONS))
        with patch("builtins.print"):
            self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
            self.assertEqual(router_core.run_selfrun(self.db, tid), "skipped")
        self.assertIn("派 shop-ops 排查超新星", self.prompts[-1][1])
        self.assertIn("--no-tools", self.prompts[-1][0])
        self.assertNotIn("- create_worker(", self.prompts[-1][1])
        self.push.assert_called_once()
        self.assert_executed_once()
        with self.db:
            self.db.execute("update router_timers set due_at=? where kind='remind'", (int(time.time()) - 1,))
        with patch("watch.record_event") as event:
            self.tick()
            self.tick()
            event.assert_called_once()
            self.assertIn("跟进超新星", event.call_args.args[-1])

    def test_another_restricted_attempt_keeps_same_timer_and_honors_correction(self):
        self.offer()
        self.send(["a", "a"], plan("当前模式不允许该工具，稍后再派"))
        timer, = alwayson.list_timers(self.db)
        tid = timer["id"]
        self.tick().assert_called_once()
        self.responses.extend([{"status": "timeout"}, plan("仍在核查")])
        self.assertEqual(router_core.run_selfrun(self.db, tid), "deferred")
        self.assertEqual([t["id"] for t in alwayson.list_timers(self.db)], [tid])
        self.push.assert_not_called()
        with self.db:
            self.db.execute("update router_timers set due_at=0 where id=?", (tid,))
        self.tick().assert_called_once()
        alwayson.persist_turns_safe(self.db, SID, [("user", "取消，不要派工")])
        with patch("builtins.print"):
            router_core.run_selfrun(self.db, tid)
        self.launch.assert_not_called()
        self.note.assert_not_called()
        self.assertIn("已停止", self.push.call_args.args[1])

    def test_any_intervening_user_change_stops_replay_even_before_a_later_duplicate(self):
        for change in ("取消，不要派工", "b", "先不用了", "等一下别派", "已手动安排 shop-ops", "先查其他事"):
            with self.subTest(change=change):
                tid = self.defer()
                self.tick().assert_called_once()
                alwayson.persist_turns_safe(self.db, SID, [
                    ("user", "A"), ("user", change), ("assistant", "收到"), ("user", "a"),
                ])
                prompts = len(self.prompts)
                with patch("builtins.print"):
                    self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
                self.assertEqual(len(self.prompts), prompts)
                self.assertIn("已停止", self.push.call_args.args[1])
                self.tick().assert_not_called()
        self.launch.assert_not_called()
        self.note.assert_not_called()

    def test_manual_redispatch_and_followup_cannot_be_replayed(self):
        tid = self.defer()
        self.send(["请直接派 shop-ops 排查超新星"], plan("已派工", ACTIONS[:1]))
        self.send(["还有进展吗"], plan("等待中"))
        self.tick().assert_called_once()
        with patch("builtins.print"):
            self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
        self.assertIn("已停止", self.push.call_args.args[1])
        self.launch.assert_called_once()
        self.assertEqual(len(self.prompts), 3)

    def test_commands_bypassing_turn_history_stop_pending_and_launched_confirmations(self):
        with patch("router_core.evolve_client.handle_owner_command", return_value=None):
            tid = self.defer()
            self.assertIn(f"T{tid}", self.send(["/打断"]))
            self.assertEqual(self.timer_state(tid)["status"], "cancelled")
            tid = self.defer()
            self.tick().assert_called_once()
            reply = self.send(["/worker shop-ops 排查超新星"])
            self.assertIn(f"T{tid}", reply)
            self.assertEqual(self.timer_state(tid)["status"], "cancelled")
            self.assertEqual(router_core.run_selfrun(self.db, tid), "skipped")
        self.launch.assert_called_once()
        self.note.assert_not_called()

    def test_new_pending_message_after_launch_blocks_replay_until_processed(self):
        tid = self.defer()
        self.tick().assert_called_once()
        pending = self.root / "wechat-queue" / "pending" / "reply.json"
        pending.parent.mkdir(parents=True)
        pending.write_text("{}", encoding="utf-8")
        self.assertEqual(router_core.run_selfrun(self.db, tid), "deferred")
        self.make_due(tid)
        self.tick().assert_not_called()
        alwayson.persist_turns_safe(self.db, SID, [("user", "先不用了")])
        pending.unlink()
        self.tick().assert_called_once()
        self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
        self.assertIn("已停止", self.push.call_args.args[1])
        self.assertEqual(len(self.prompts), 1)
        self.launch.assert_not_called()

    def test_correction_during_planning_prevents_first_write(self):
        tid = self.defer()
        self.tick().assert_called_once()
        self.responses.append(plan("已派工", ACTIONS))

        def interrupted_plan(*args, **kwargs):
            alwayson.persist_turns_safe(self.db, SID, [("user", "等一下别派"), ("user", "a")])
            return self.backend(*args, **kwargs)

        with patch("alwayson.subprocess.run", side_effect=interrupted_plan):
            self.assertEqual(router_core.run_selfrun(self.db, tid), "deferred")
        self.make_due(tid)
        self.tick().assert_called_once()
        self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
        self.assertIn("已停止", self.push.call_args.args[1])
        self.launch.assert_not_called()
        self.note.assert_not_called()
        self.assertEqual(alwayson.list_timers(self.db), [])

    def test_pause_over_two_hours_refreshes_launch_time_and_preserves_original_expiry(self):
        tid = self.defer()
        old = int(time.time()) - 3 * 3600
        with self.db:
            self.db.execute("update router_timers set created_at=?,due_at=? where id=?", (old, old, tid))
        router_core.save(self.db, "wechat-target", "other")
        self.tick().assert_not_called()
        router_core.save(self.db, "wechat-target", "router")
        alwayson.persist_turns_safe(self.db, SID, [("user", "A / A")])
        alwayson.persist_turns_safe(self.db, "elsewhere", [("user", "取消")])
        alwayson.defer_confirmation(self.db, SID, "wechat", OFFER, "A")
        self.assertEqual([t["id"] for t in alwayson.list_timers(self.db)], [tid])
        now = int(time.time())
        self.tick().assert_called_once()
        self.tick().assert_not_called()
        status, due_at, created_at = self.timer_state(tid)
        self.assertEqual((status, created_at), ("running", old))
        self.assertGreaterEqual(due_at, now)
        self.responses.append(plan("已派工", ACTIONS))
        with patch("builtins.print"):
            self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
        self.assert_executed_once()

    def test_repeated_restrictions_consume_retry_budget_and_notify_once(self):
        tid = self.defer()
        key = f"selfrun-retry:{tid}"
        with patch.object(router_core, "SELFRUN_MAX_RETRIES", 2), patch("builtins.print"):
            for attempt in (1, 2):
                self.tick().assert_called_once()
                self.responses.extend([{"status": "timeout"}, plan("仍在核查")])
                now = int(time.time())
                self.assertEqual(router_core.run_selfrun(self.db, tid), "deferred")
                self.assertEqual(router_core.setting(self.db, key), str(attempt))
                self.assertGreaterEqual(self.timer_state(tid)["due_at"], now + 180 * attempt)
                self.tick().assert_not_called()
                self.push.assert_not_called()
                self.make_due(tid)
            self.tick().assert_called_once()
            self.responses.append(plan("当前模式不允许该工具"))
            self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
            self.assertEqual(router_core.run_selfrun(self.db, tid), "skipped")
        self.assertEqual(self.timer_state(tid)["status"], "failed")
        self.assertEqual(router_core.setting(self.db, key), "")
        self.tick().assert_not_called()
        self.push.assert_called_once()
        self.assertIn("重试上限", self.push.call_args.args[1])
        self.launch.assert_not_called()

    def test_launch_failures_back_off_and_stop_even_if_notification_fails(self):
        tid = self.defer()
        self.push.side_effect = OSError("offline")
        now = int(time.time())
        with patch.object(alwayson, "SELFRUN_MAX_RETRIES", 1), patch("builtins.print"):
            self.tick(OSError("unavailable")).assert_called_once()
            self.assertGreaterEqual(self.timer_state(tid)["due_at"], now + 180)
            self.assertEqual(router_core.setting(self.db, f"selfrun-retry:{tid}"), "1")
            self.tick().assert_not_called()
            self.make_due(tid)
            self.tick(subprocess.TimeoutExpired("launch", 20)).assert_called_once()
        self.assertEqual(self.timer_state(tid)["status"], "failed")
        self.assertEqual(router_core.setting(self.db, f"selfrun-retry:{tid}"), "")
        self.tick().assert_not_called()
        self.push.assert_called_once()
        (message,), = self.db.execute("select text from pending_messages where status='pending'")
        self.assertIn("重试上限", message)
        self.assertNotIn(OFFER, message)

    def test_launch_and_model_failures_share_budget(self):
        tid = self.defer()
        with patch.object(router_core, "SELFRUN_MAX_RETRIES", 1), patch("builtins.print"):
            self.tick(OSError("offline")).assert_called_once()
            self.make_due(tid)
            self.tick().assert_called_once()
            self.responses.append({"status": "busy"})
            self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
        self.assertIn("重试上限", self.push.call_args.args[1])
        self.tick().assert_not_called()
        self.launch.assert_not_called()

    def test_expiration_while_paused_after_launch_and_before_next_retry(self):
        for phase in ("paused", "launched", "retry"):
            with self.subTest(phase=phase), patch("builtins.print"):
                tid = self.defer()
                if phase == "paused":
                    router_core.save(self.db, "wechat-target", "other")
                else:
                    self.tick().assert_called_once()
                created = int(time.time()) - alwayson.CONFIRMATION_TTL + (60 if phase == "retry" else -1)
                with self.db:
                    self.db.execute("update router_timers set created_at=? where id=?", (created, tid))
                prompts = len(self.prompts)
                if phase == "paused":
                    self.tick().assert_not_called()
                    router_core.save(self.db, "wechat-target", "router")
                else:
                    if phase == "retry":
                        self.responses.append(plan("当前模式不允许该工具"))
                    self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
                self.assertEqual(len(self.prompts), prompts + int(phase == "retry"))
                self.assertEqual(self.timer_state(tid)["status"], "failed")
                self.tick().assert_not_called()
                self.push.assert_called_once()
                self.assertIn("期", self.push.call_args.args[1])
                self.push.reset_mock()
        self.launch.assert_not_called()

    def test_malformed_confirmation_cannot_block_other_timers_or_stick_in_execution(self):
        tid = self.defer()
        with self.db:
            self.db.execute("update router_timers set note='{',due_at=0 where id=?", (tid,))
        alwayson.add_timer(self.db, "+0m", "正常提醒")
        with patch("watch.record_event") as event, patch("builtins.print"):
            self.tick().assert_not_called()
            event.assert_called_once()
            self.assertIn("正常提醒", event.call_args.args[-1])
        self.assertEqual(self.timer_state(tid)["status"], "failed")
        for malformed in ("{", "null", "[]", "{}"):
            with self.subTest(note=malformed), patch("builtins.print"):
                tid = self.defer()
                self.tick().assert_called_once()
                with self.db:
                    self.db.execute("update router_timers set note=? where id=?", (malformed, tid))
                self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
                self.assertEqual(self.timer_state(tid)["status"], "failed")
        self.launch.assert_not_called()
        self.push.assert_not_called()

    def test_explicit_review_and_plan_never_authorize_future_writes(self):
        for text, review in (("a\n\na", []), ("仅讨论方案与只读查询，禁止执行或派工。\na", None)):
            self.offer()
            self.responses.extend([plan("草稿", ACTIONS), plan("已核查")])
            router_core.ask(self.db, SID, text, "wechat", review=review)
            self.assertIn("--no-tools", self.prompts[-1][0])
            self.assertNotIn("- assign(", self.prompts[-1][1])
        self.assertEqual(alwayson.list_timers(self.db), [])
        self.launch.assert_not_called()
        self.note.assert_not_called()

    def test_uncertain_writes_and_force_stop_are_never_replayed(self):
        for result in ({"status": "stalled", "had_side_effect_tool": True},
                       {"status": "stalled", "last_tool": "write_file"}, {"status": "force_interrupted"}):
            self.offer()
            replies = [] if result["status"] == "force_interrupted" else [plan("已核查")]
            self.send(["a", "a"], result, *replies)
            self.assertEqual(alwayson.list_timers(self.db), [])
