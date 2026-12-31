"""Offline checks for the router-inbox model, prompt budgets and fallback."""

import json
from pathlib import Path
from subprocess import CompletedProcess

import alwayson
import inbox_review as inbox
from tests.test_inbox_review import InboxFixture


class InboxFastTests(InboxFixture):
    def setUp(self):
        # Exercise the real adapter, stopping at the fixture's subprocess mock.
        adapter = alwayson.review_batch_with_gemini
        super().setUp()
        self.gemini.side_effect = adapter
        self.live = self.replace("alwayson.live_state", return_value="")
        self.board = self.replace("alwayson._read_clip", return_value="")
        self.reviews = self.replace("alwayson.list_pending_reviews", return_value=[])
        self.replace("alwayson.owner_callname", return_value="老大")

    def test_pinned_fast_model_and_bounded_background_keep_full_batch(self):
        noise = "旧" * 10000
        self.live.return_value = "主机已恢复" + noise + "队列正常"
        self.board.side_effect = ["看板摘要" + noise, "决定事项" + noise]
        self.reviews.return_value = [
            {"id": "review-1", "title": "实验分歧", "question": noise, "notes": ["无关复核明细"]},
            {"id": "review-2", "title": "预算复核", "question": "继续吗"},
            {"id": "review-3", "title": None, "question": noise},
            {"id": "review-4", "title": "结论复核", "question": None},
            {"id": "review-5", "title": "其他事项"},
            {"id": "review-6"},
        ]
        batch = "E1 任务报告\n" + "证据" * 5000 + "\nE2 定时提醒"

        def respond(cmd, **kwargs):
            self.assertEqual(cmd[0], alwayson.AGY_TASK)
            for flag, value in (("--name", "router-inbox"), ("--lane", "interactive"),
                                ("--tier", "fast"), ("--model", "gemini-helium-high")):
                self.assertEqual(cmd.count(flag), 1)
                self.assertEqual(cmd[cmd.index(flag) + 1], value)
            self.assertIn("--no-tools", cmd)
            schema = json.loads(Path(cmd[cmd.index("--schema") + 1]).read_text(encoding="utf-8"))
            self.assertCountEqual(schema["required"], ["notify", "urgency", "message", "reason"])
            self.assertEqual(schema["properties"], {
                "notify": {"type": "boolean"},
                "urgency": {"type": "string", "enum": ["low", "normal", "high"]},
                "message": {"type": "string"},
                "reason": {"type": "string"},
            })
            prompt = kwargs["input"]
            self.assertLess(len(prompt) - len(batch), 5000)
            self.assertTrue(prompt.endswith(batch))
            for part in ("称呼老大", "主机已恢复", "队列正常", "看板摘要", "决定事项", "实验分歧",
                         "预算复核", "review-3", "结论复核", "另有 2 项待复核", "非授权", "notify=false",
                         "不展开推理", "≤48字", "≤500字", "Idea", "定时提醒", "纯中文正文", "严禁把 JSON"):
                self.assertIn(part, prompt)
            for excluded in ("无关复核明细", "None", "review-5", "其他事项", "review-6"):
                self.assertNotIn(excluded, prompt)
            return CompletedProcess(cmd, 0, stdout=json.dumps({
                "ok": True, "data": {"notify": False, "message": "不应发送",
                                      "urgency": "low", "reason": "静默" * 100},
            }))

        self.start.side_effect = respond
        result = alwayson.review_batch_with_gemini(batch, "称呼老大" + noise)
        self.assertEqual(result, ("", "low", "静默" * 24))
        self.live.assert_called_once_with("all", fresh=False)
        self.start.assert_called_once()

    def test_live_snapshot_shares_budget_across_middle_scopes(self):
        for scopes, separator, details in (
            (["【GPU】", "【HPC】", "【infra】主机离线", "【workers】", "【research】", "【models】"],
             "\n", "\n• 队列详情" * 100),
            (["算力", "主机离线", "模型"], "\n\n", "\n队列详情" * 200),
            (["算力", "主机离线", "模型"], "\n", "详情" * 900),
        ):
            with self.subTest(scopes=scopes, separator=separator):
                self.live.return_value = separator.join(scope + details for scope in scopes)
                self.assertGreater(len(self.live.return_value), 1800)
                excerpt = alwayson._inbox_live_state()
                self.assertLessEqual(len(excerpt), 1800)
                for scope in scopes:
                    self.assertIn(scope, excerpt)

    def test_verbose_result_is_shortened_without_retry_or_fallback(self):
        self.event("mail:done", "排版完成，等待确认")
        inbox.collect(self.c)
        sid = inbox.next_batch(self.c)
        self.start.return_value.stdout = json.dumps({
            "ok": True, "data": {"notify": True, "message": "长" * 501,
                                  "urgency": "normal", "reason": "原因" * 100},
        })
        self.assertEqual(inbox.review(self.c, sid), "长" * 499 + "…")
        self.start.assert_called_once()
        self.claude.assert_not_called()

    def test_local_character_and_byte_limits(self):
        for raw, expected in ((" 定时提醒 ", "定时提醒"), ("长" * 501, "长" * 499 + "…"),
                              ("📦" * 500, "📦" * 449 + "…")):
            with self.subTest(length=len(raw)):
                self.start.return_value.stdout = json.dumps({
                    "ok": True, "data": {"notify": True, "message": raw,
                                          "urgency": "high", "reason": "到点"},
                })
                result = alwayson.review_batch_with_gemini("E1", "小r")
                self.assertEqual(result, (expected, "high", "到点"))
                self.assertLessEqual(len(result[0].encode()), 1800)

    def test_unwrap_protocol_before_clipping_or_quiet_decision(self):
        nested = json.dumps({"reason": "内部判断", "message": "📦" * 500})
        nested = json.dumps({"urgency": "normal", "message": f"```json\n{nested}\n```"})
        nested = '{"notify":tr…' + json.dumps({"notify": True, "message": nested})
        business_data = '{"message":"不属于通知协议"}'
        for raw, expected in (
            (nested, "📦" * 449 + "…"),
            ({"notify": True, "message": nested}, ""),
            ({"notify": True, "message": '{"notify":false,"message":"不要发"}'}, ""),
            ('```json\n{"notify":true, "message":" 完成。 "}\n```', "完成。"),
            ('{"notify":true,"message":"截断…', ""),
            (business_data, business_data),
        ):
            with self.subTest(expected=expected[:12]):
                self.start.return_value.stdout = json.dumps({
                    "ok": True, "data": {"notify": True, "message": raw, "urgency": "high", "reason": "到点"},
                })
                self.assertEqual(alwayson.review_batch_with_gemini("E1", "小r"), (expected, "high", "到点"))
        self.claude.assert_not_called()

    def test_default_evidence_prioritizes_batch_worker_at_dispatch_boundary(self):
        event = self.event("mail:result", "排版完成")
        self.job("draft", origin="")
        padding = 2399 - len(inbox._dispatch_context(self.c))
        with self.c:
            self.c.execute("update jobs set origin=? where id='draft'", ("x" * padding,))
        self.job("other", worker="ops")
        inbox.collect(self.c)
        prompt, first = inbox._review_input(self.c, inbox.next_batch(self.c))
        self.assertEqual(first, event)
        dispatch = prompt.split("各 worker 最新派单与在跑状态\n")[1].split("\n最近的批报")[0]
        self.assertTrue(dispatch.startswith("paper 最新派单 draft"))
        self.assertNotIn("other", dispatch)
        self.assertTrue(dispatch.endswith("…"))
        self.assertEqual(len(dispatch), 2400)

    def test_busy_history_preserves_dedup_owner_and_relevant_dispatch_on_fallback(self):
        duplicate = "第一阶段结果已经交付"
        self.event("mail:old", duplicate)
        new = "第二阶段" + "完整结果" * 1000 + "需要确认"
        self.event("mail:new", new)
        self.history.return_value = [
            self.message("paper " + duplicate, age=3600),
            self.message("第三阶段先不动", age=3500, role="user"),
            *(self.message("进展" * 400 + f"第{i}条", age=100 - i) for i in range(20)),
        ]
        (self.job("draft") / "prompt.txt").write_text("第二阶段排版")
        for i in range(25):
            (self.job(f"other-{i}", worker="ops") / "prompt.txt").write_text("无关" * 150)
        with self.c:
            self.c.execute("insert into inbox_batch(id,state,message) values('pending','outbox',?)",
                           ("待推开头" + "a" * 1500 + "待推结论",))
        self.model_config()
        self.start.return_value.stdout = "invalid"
        self.claude.return_value = {"stop_reason": "end_turn",
                                    "content": [{"type": "text", "text": "已读"}]}
        inbox.collect(self.c)
        sid = inbox.next_batch(self.c, include_outbox=False)
        self.assertEqual(inbox.review(self.c, sid), "")
        self.claude.assert_called_once()
        prompt = self.claude.call_args.kwargs["prompt"]
        self.assertTrue(self.start.call_args.kwargs["input"].endswith(prompt))
        self.assertNotIn(duplicate, prompt)
        self.assertIn(new, prompt)
        history, rest = prompt.split("各 worker 最新派单与在跑状态\n")
        dispatch, rest = rest.split("最近的批报")
        reports = rest.split("本批事件原文")[0]
        self.assertLessEqual(len(history.split("最近两小时微信对话与主动汇报\n")[1]), 4800)
        self.assertIn("老大：第三阶段先不动", history)
        self.assertIn("第19条", history)
        self.assertLessEqual(len(dispatch.rstrip()), 2400)
        self.assertIn("paper 最新派单 draft", dispatch)
        self.assertIn("第二阶段排版", dispatch)
        self.assertLess(len(reports), 650)
        self.assertIn("[待补推] 待推开头", reports)
        self.assertIn("待推结论", reports)
