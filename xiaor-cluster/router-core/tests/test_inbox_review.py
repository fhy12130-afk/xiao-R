"""Exercise inbox delivery and watch ticks without the gateway or service manager.

Run the isolated delivery checks separately with
python3 -m unittest -v tests.test_inbox_review.InboxSandboxTests
"""

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import alwayson
import casebook
import inbox_review as inbox
import memory_daily
import memory_index
import router_core
import router_memory
import session_history
import watch


class InboxFixture(unittest.TestCase):
    def replace(self, target, **kwargs):
        change = patch(target, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for target in ("router_core.STATE", "watch.STATE", "watch.ROOT",
                       "inbox_review.ROOT", "inbox_review.CONF"):
            self.replace(target, new=self.root)
        self.replace("watch.CFG", new={})
        self.replace("inbox_review.PERSONA").read_text.return_value = "test"
        self.replace("xiaor_config.get_tz", return_value=timezone.utc)
        self.quiet = self.replace("xiaor_config.in_quiet_hours", return_value=False)
        self.blocked = self.replace("alwayson._wechat_window_blocked", return_value=False)
        self.replace("alwayson._wechat_context_token_info", return_value=(None, None))
        self.replace("alwayson._clear_wechat_window_block")
        self.history = self.replace("inbox_review.recent_wechat", return_value=[])
        self.gemini = self.replace("alwayson.review_batch_with_gemini",
                                  return_value=("新消息", "normal", "test"))
        self.claude = self.replace("inbox_review.model_request")
        self.send_to_gateway = inbox.send
        self.send = self.replace("inbox_review.send", return_value={"status": "ok"})
        self.start = self.replace("watch.subprocess.run")
        self.now = 1800000000
        self.clock = self.replace("time.time", return_value=self.now)
        self.c = router_core.db()
        self.addCleanup(self.c.close)
        router_core.save(self.c, "wechat-ready", "1")
        (self.root / "pause-proactive-wechat").touch()
        inbox.initialize(self.c)

    def event(self, source, body, worker="paper"):
        with self.c:
            return self.c.execute(
                "insert into events(source,worker,body) values(?,?,?)",
                (source, worker, body),
            ).lastrowid

    def job(self, jid, worker="paper", origin="wechat", reported=0):
        with self.c:
            self.c.execute("insert into jobs values(?,?,?,?)", (jid, worker, origin, reported))
        directory = self.root / "jobs" / jid
        directory.mkdir(parents=True)
        return directory

    def message(self, body, age=1440, role="assistant", proactive=True):
        return {"_ts": datetime.fromtimestamp(self.now - age, timezone.utc).isoformat(),
                "role": role, "content": body, "_proactive": proactive}

    def model_config(self):
        (self.root / "model.json").write_text(json.dumps({"model": "test", "token": self.root.name}))


class SamplingReviewTests(InboxFixture):
    def setUp(self):
        super().setUp()
        self.replace("xiaor_config.xiaor_home", return_value=self.root)

    def at(self, hour, minute):
        self.clock.return_value = datetime(2026, 12, 25, hour, minute, tzinfo=timezone.utc).timestamp()

    def test_explain_one_account_before_the_multi_account_investigation(self):
        report = (
            "站内 5 个猪头肉 Anthropic/Kiro 账号均未开调度。"
            "猪头肉 #65 是 kiro 正价号 #22 下面的一个小号。"
            "#65 0/2 满 45s 无首字超时；#650 0/3 满 90s 无首字超时。"
        )
        self.event("worker:shop-ops:accounts", report, "shop-ops")
        draft = "shop-ops 查了站内 5 个同名账号。猪头肉 #65 掉样了，schedulable=false。其余订单正常。"
        self.gemini.return_value = (draft, "normal", "test")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assertIn("线上分组", prompt)
        self.assertIn(report, prompt)
        text = self.send.call_args.args[0]
        self.assertTrue(text.startswith("kiro 正价号 #22 下的 #65 小号"), text)
        self.assertIn("2次采样均在45秒内没收到回复的第一个字，已超时", text)
        self.assertIn("未开启调度", text)
        self.assertIn("站内 5 个同名账号", text)
        self.assertTrue(text.endswith("其余订单正常。"))
        for raw in ("掉样", "schedulable", "false", "90秒", "#650"):
            self.assertNotIn(raw, text)

    def test_deferred_bare_alert_uses_only_its_worker_measurements_once(self):
        self.event("worker:shop-ops:sample",
                   "分组「北区专业版」(#17) / 账号「乙」(#81) 备用号 0/3 满 12s 无首字超时", "shop-ops")
        self.gemini.return_value = ("4 小时巡检有 1 个掉样了。", "normal", "test")
        self.blocked.return_value = True
        inbox.run(self.c)
        self.send.assert_not_called()
        self.blocked.return_value = False
        inbox.run(self.c)
        text = self.send.call_args.args[0]
        self.assertTrue(text.startswith("北区专业版 #17 下的 #81 备用号「乙」"), text)
        self.assertEqual(text.count("北区专业版"), 1)
        self.assertEqual(text.count("3次采样均在12秒内"), 1)
        self.assertNotIn("掉样", text)

    def test_ambiguous_measurements_and_denied_failures(self):
        evidence = {"reports": [], "question": "", "observations": [
            "#65 0/2 满 45s 无首字超时", "#66 0/3 满 30s 无首字超时",
        ]}
        self.assertEqual(inbox._checked_message("有一个掉样了。", evidence), "有一个没拿到完整的采样结果。")
        self.assertEqual(inbox._checked_message("#65 没有掉样。", evidence), "#65 采样结果完整。")
        mixed = inbox._checked_message("#65 掉样了，#66 仍在排查。", evidence)
        self.assertIn("2次采样均在45秒内", mixed)
        self.assertNotIn("30秒", mixed)
        self.assertTrue(mixed.endswith("#66 仍在排查。"))
        self.assertEqual(inbox._checked_message("[SILENT]", evidence), "")

    def test_name_only_draft_needs_a_unique_account_in_the_current_batch(self):
        evidence = {"reports": [], "question": "", "observations": [
            "猪头肉 #65 是 kiro 正价分组下面的一个小号。"
        ]}
        draft = "站内 5 个猪头肉 Anthropic/Kiro 账号均未开调度。"
        self.assertEqual(inbox._checked_message(draft, evidence), "kiro 正价分组下的 #65 小号：\n" + draft)
        evidence["observations"].append("猪头肉 #66 是乙分组下的主号。")
        self.assertEqual(inbox._checked_message(draft, evidence), draft)

    def test_introductory_words_are_not_account_names(self):
        for word in ("目前", "另外", "其中", "当前", "今天", "刚才", "线上", "巡检",
                     "这个", "因为", "今天早上", "刚刚发现", "今早巡检"):
            with self.subTest(word=word):
                evidence = {"reports": [], "question": "", "observations": [
                    word + " #65 是 kiro 正价分组下的小号。",
                ]}
                draft = word + "有五个订单待核对。"
                self.assertEqual(inbox._checked_message(draft, evidence), draft)
                self.assertTrue(inbox._checked_message("#65 已恢复。", evidence).startswith(
                    "kiro 正价分组下的 #65 小号"))

    def test_explicit_short_account_name_can_anchor_an_abbreviated_draft(self):
        evidence = {"reports": [], "question": "", "observations": [
            "渠道「银杏」 #65 是北区分组下的小号。#65 0/2 满 45s 无首字超时。"
        ]}
        text = inbox._checked_message("五个同名账号中，银杏掉样了。", evidence)
        self.assertTrue(text.startswith("北区分组下的 #65 小号"), text)
        self.assertIn("2次采样均在45秒内", text)
        self.assertNotIn("掉样", text)

    def test_report_measurements_survive_empty_and_partial_observations(self):
        report = ("#65 是 kiro 正价号 #22 下的小号。#65 2次采样均在45秒内无响应超时。"
                  "#22 3次采样均在90秒内无响应超时。")
        for observations in ([], ["#66 0/3 满 12s 无首字超时"]):
            evidence = {"reports": [("E1 shop-ops", report)], "question": "", "observations": observations}
            draft = "老板，kiro 正价号 #22 下的 #65 小号掉样了。其他订单已核对。"
            text = inbox._checked_message(draft, evidence)
            self.assertTrue(text.startswith("老板，kiro 正价号 #22 下的 #65 小号"), text)
            self.assertEqual(text.count("#65"), 1)
            self.assertIn("2次采样均在45秒内没收到回复的第一个字，已超时", text)
            self.assertNotRegex(text, "掉样|在在|90秒|12秒")
            self.assertTrue(text.endswith("其他订单已核对。"))

    def test_paired_and_prose_descriptions_supply_one_account_lead(self):
        receipt = "分组「kiro 正价号」(#22) / 账号「猪头肉」(#65)"
        for description in ("猪头肉 #65 是 kiro 正价号 #22 下面的小号", "刚才查了kiro正价号 #22 下的 #65 小号"):
            with self.subTest(description=description):
                evidence = {"reports": [("E1 shop-ops", receipt)], "question": "",
                            "observations": [description]}
                draft = "站内五个同名账号。#65 暂停调度。"
                text = inbox._checked_message(draft, evidence)
                self.assertEqual(text, "kiro 正价号 #22 下的 #65 小号「猪头肉」：\n" + draft)
                self.assertEqual(inbox._checked_message(text, evidence), text)
                evidence["observations"].append("#65 是 kiro 正价号 #23 下的小号")
                self.assertEqual(inbox._checked_message(draft, evidence), draft)

    def test_name_only_alert_uses_the_subaccount_reading_and_ignores_siblings(self):
        evidence = {"reports": [], "question": "", "observations": [
            "猪头肉 #65 是 kiro 正价号 #22 下面的小号。",
            "另一个账号 #66 0/3 满 90s 无首字超时。",
        ]}
        draft = "查了 5 个账号，猪头肉掉样了。"
        text = inbox._checked_message(draft, evidence)
        self.assertTrue(text.startswith("kiro 正价号 #22 下的 #65 小号"), text)
        self.assertNotRegex(text, "掉样|#66|90秒")
        evidence["observations"].append("#65 0/2 满 45s 无首字超时。")
        text = inbox._checked_message(draft, evidence)
        self.assertIn("2次采样均在45秒内没收到回复的第一个字，已超时", text)
        self.assertNotRegex(text, "掉样|#66|90秒")

    def test_local_expansion_keeps_the_entire_outbox_tail(self):
        evidence = {"reports": [], "question": "", "observations": ["#71 是东区分组下的备用号"]}
        draft = "#71 掉样了。" + "甲" * 485 + "尾部决定。"
        text = inbox._checked_message(draft, evidence)
        self.assertTrue(text.startswith("东区分组下的 #71 备用号"))
        self.assertTrue(text.endswith("甲" * 485 + "尾部决定。"))
        self.assertEqual(inbox._checked_message(text, evidence), text)

    def test_only_reviewed_text_can_use_the_bounded_extra_space(self):
        evidence = {"reports": [], "question": "", "observations": ["#71 是东区分组下的备用号"]}
        draft = "#71 掉样了。"
        draft += "a" * (inbox.INBOX_MESSAGE_BYTES - len(draft.encode()))
        reviewed = inbox._checked_message(draft, evidence)
        self.assertGreater(len(reviewed.encode()), inbox.INBOX_MESSAGE_BYTES)
        self.assertTrue(reviewed.endswith("a" * 1700))
        self.assertEqual(inbox._checked_message(reviewed, evidence), reviewed)
        for raw in (draft + "a", "🌱" * 451, "甲" * 20000):
            with self.subTest(size=len(raw.encode())), self.assertRaises(inbox._MessageTooLong):
                inbox._checked_message(json.dumps({"notify": True, "message": raw}), evidence)
        with self.assertRaises(inbox._MessageTooLong):
            inbox._checked_message("掉样" * 300, evidence)

    def test_report_readback_cannot_raise_the_model_draft_limit(self):
        evidence = {"reports": [("E1 paper", "显存峰值 17.2 GB")], "question": "显存峰值多少？"}
        with self.assertRaises(inbox._MessageTooLong):
            inbox._checked_message("甲" * 601, evidence)
        draft = "甲" * 600
        checked = inbox._checked_message("摘要截断了，未看到峰值。" + draft, evidence)
        self.assertIn("显存峰值 17.2 GB", checked)
        self.assertNotIn("截断", checked)
        self.assertTrue(checked.endswith(draft))

    def test_inbox_guard_does_not_restore_text_after_a_sanitized_ellipsis(self):
        for sanitized in ("…", "正文…"):
            with self.subTest(sanitized=sanitized), \
                    patch.object(alwayson, "_unwrap_inbox_message", return_value=sanitized):
                self.assertEqual(inbox._inbox_body("正文" + "私有字段" * 200), sanitized)

    def test_long_readback_and_legacy_retry_do_not_restore_trailing_metadata(self):
        body = "甲" * 590 + "正文{待确认}。"
        suffix = json.dumps({"reason": "内部判断", "urgency": "normal"}, ensure_ascii=False)
        raw = "摘要截断了，未看到峰值。" + body + suffix
        self.assertGreater(len(raw.encode()), inbox.INBOX_MESSAGE_BYTES)
        self.assertEqual(inbox._inbox_body(raw, readback=True), body)
        legacy = body + "请保留这一行。"
        result = legacy + '{"orders":5}'
        self.assertEqual(inbox._inbox_body(inbox._ReviewedMessage(result)), result)
        with self.c:
            self.c.execute("insert into inbox_batch(id,state,sends,message) values('legacy','outbox',1,?)",
                           (legacy + suffix,))
        inbox.run(self.c)
        self.send.assert_called_once_with(legacy)
        self.assertEqual(self.c.execute("select message from inbox_batch where id='legacy'").fetchone()[0],
                         legacy)

    def test_batch_rejects_oversize_review_before_persisting_or_sending(self):
        self.event("mail:long", "进展需要核对")
        with patch.object(inbox, "review", return_value="甲" * 601):
            inbox.run(self.c)
        self.send.assert_not_called()
        self.assertEqual(tuple(self.c.execute("select state,message,sends from inbox_batch").fetchone()),
                         ("ready", "", 0))
        self.gemini.return_value = ("已核对，订单正常。", "normal", "test")
        inbox.run(self.c)
        self.send.assert_called_once_with("已核对，订单正常。")

    def test_claude_requests_a_new_draft_instead_of_sending_an_oversize_preview(self):
        self.event("mail:long", "需要核对进展")
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.side_effect = [
            {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "name": "send_to_owner", "id": str(i), "input": {"text": draft}}]}
            for i, draft in enumerate(("🌱" * 451, "掉样" * 300, "核对完成。"))
        ]
        inbox.run(self.c)
        self.assertEqual(self.claude.call_count, 3)
        self.assertIn("1800", self.claude.call_args.args[2]["messages"][-1]["content"][0]["content"])
        self.send.assert_called_once_with("核对完成。")

    def test_deferred_expansion_survives_revalidation_and_runaway_legacy_body_is_not_sent(self):
        self.event("worker:shop-ops:long", "确认是北区分组下的 #65 小号超时。", "shop-ops")
        tail = "甲" * 590 + "结尾。"
        self.gemini.return_value = ("#65 掉样了。" + tail, "normal", "test")
        self.blocked.return_value = True
        inbox.run(self.c)
        stored = self.c.execute("select message from inbox_batch").fetchone()[0]
        self.assertGreater(len(stored.encode()), inbox.INBOX_MESSAGE_BYTES)
        self.assertTrue(stored.startswith("北区分组下的 #65 小号"))
        self.assertTrue(stored.endswith(tail))
        self.blocked.return_value = False
        inbox.run(self.c)
        with self.c:
            self.c.execute("insert into inbox_batch(id,state,message) values('legacy','outbox',?)", ("甲" * 20000,))
        inbox.run(self.c)
        self.send.assert_called_once_with(stored)
        self.assertEqual(self.c.execute("select state from inbox_batch where id='legacy'").fetchone()[0], "failed")

    def test_expanded_account_report_retries_only_the_unsent_tail(self):
        self.event("worker:shop-ops:probe",
                   "#71 是东区分组下的备用号。#71 0/2 满 45s 无首字超时。", "shop-ops")
        tail = "甲" * 550 + "🌱保留备注 {待确认}。"
        draft = "查了五个同名账号，#71 掉样了。" + tail
        self.assertLess(len(draft.encode()), 1800)
        envelope = json.dumps({"notify": True, "message": draft, "reason": "内部判断"})
        self.gemini.return_value = (envelope, "normal", "test")
        self.send.side_effect = self.send_to_gateway
        (self.root / "router-owner.json").write_text('{"User":"owner"}')
        self.replace("alwayson.xc.load_config", return_value={
            "paths": {"weclaw_dir": str(self.root)}, "channels": {"wechat_api": "http://offline.invalid"},
        })
        attempts = []

        def gateway(request, timeout):
            attempts.append(json.loads(request.data)["text"])
            if len(attempts) == 2:
                raise OSError("offline")
            return io.BytesIO(b'{"status":"ok"}')

        with patch.dict(os.environ, XIAOR_STATE_DIR=str(self.root)), \
                patch("urllib.request.urlopen", side_effect=gateway):
            inbox.run(self.c)
            state, text = self.c.execute("select state,message from inbox_batch").fetchone()
            self.assertEqual(state, "partial_queued")
            self.assertGreater(len(text.encode()), 1800)
            self.assertTrue(text.startswith("东区分组下的 #71 备用号"))
            self.assertIn("2次采样均在45秒内没收到回复的第一个字，已超时", text)
            self.assertNotRegex(text, "内部判断|掉样|notify")
            self.assertTrue(text.endswith(tail))
            self.assertEqual(self.c.execute("select text from pending_messages").fetchone()[0], tail)
            alwayson.flush_pending(self.c)
            inbox.run(self.c)
        self.assertEqual(attempts[1], attempts[2])
        self.assertEqual(attempts[0] + "".join(attempts[2:]), text)
        self.assertTrue(all(len(part.encode()) <= 1500 for part in attempts))
        self.assertEqual([row[1] for row in alwayson.fetch_turns(self.c, "wechat-owner")], [text])

    def test_first_part_transport_uncertainty_does_not_retry_or_queue(self):
        self.event("worker:shop-ops:probe", "#71 是东区分组下的备用号。", "shop-ops")
        draft = "#71 掉样了。" + "甲" * 530 + "完整备注。"
        self.gemini.return_value = (draft, "normal", "test")
        self.send.side_effect = self.send_to_gateway
        failure = alwayson.WeChatDeliveryError("no acknowledgement", detail="connection lost")
        with patch.object(alwayson, "_push_wechat", side_effect=failure) as push:
            inbox.run(self.c)
            self.clock.return_value += 600
            inbox.run(self.c)
        push.assert_called_once()
        self.assertTrue(push.call_args.args[0].endswith("完整备注。"))
        self.assertEqual(tuple(self.c.execute("select state,detail,sends from inbox_batch").fetchone()),
                         ("unknown", "connection lost", 1))
        self.assertEqual(self.c.execute("select count(*) from pending_messages").fetchone()[0], 0)
        self.assertEqual(alwayson.fetch_turns(self.c, "wechat-owner"), [])

    def test_first_part_http_failures_follow_the_existing_retry_policy(self):
        self.event("worker:shop-ops:probe", "核对完成。", "shop-ops")
        draft = "结果如下。" + "甲" * 530 + "完整备注。"
        self.gemini.return_value = (draft, "normal", "test")
        self.send.side_effect = self.send_to_gateway
        failures = [alwayson.WeChatDeliveryError("busy", status_code=503),
                    alwayson.WeChatDeliveryError("rejected", status_code=400)]
        with patch.object(alwayson, "_push_wechat", side_effect=failures) as push:
            inbox.run(self.c)
            self.assertEqual(tuple(self.c.execute("select state,detail,sends from inbox_batch").fetchone()),
                             ("outbox", "503", 1))
            self.clock.return_value += 600
            inbox.run(self.c)
            self.assertEqual(tuple(self.c.execute("select state,detail,sends from inbox_batch").fetchone()),
                             ("failed", "400", 2))
        self.assertEqual([call.args[0] for call in push.call_args_list], [draft, draft])
        self.assertEqual(self.c.execute("select count(*) from pending_messages").fetchone()[0], 0)

    def test_only_sampling_ratios_affect_streaks(self):
        for line in ("渠道 #32 12/25 开通", "巡检 #32 额度 1/2", "ccmax 分组 #32 账号 2/2 正常",
                     "巡检 #32 模型 3/3", "渠道 #32 12/25 采样计划待确认"):
            with self.subTest(line=line):
                self.assertEqual(casebook.sampling_results(line), {})
        for line in ("#32 12/25 采样正常", "#32 12/25 采样 2/2 正常",
                     "#32 12/25 采样已恢复，无超时", "#32 额度 1/2，完成了 2/2 次采样"):
            with self.subTest(line=line):
                self.assertEqual(casebook.sampling_results(line), {"32": ""})
        self.assertEqual(casebook.sampling_results("#32 12/25 采样 0/2 超时"), {"32": "0/2超时"})
        self.assertEqual(casebook.sampling_results("#32 12/25 完成 1/2 次采样"), {"32": "1/2少采样"})
        self.assertEqual(casebook.sampling_results("分组 #32 1/2 采样"), {"32": "1/2少采样"})
        self.assertEqual(casebook.sampling_results("渠道 #32 超时"), {"32": "超时"})
        self.assertEqual(casebook.sampling_results("#32 已恢复正常"), {"32": ""})

    def test_month_day_does_not_supply_sample_counts(self):
        for status, expected in (
            ("采样", {}), ("采样，无超时", {}), ("采样正常", {"32": ""}),
            ("采样失败", {"32": "采样失败"}), ("超时", {"32": "超时"}),
            ("采样超时", {"32": "超时"}), ("1/2 采样完成", {"32": "1/2少采样"}),
        ):
            for date in ("12/25", "01/02", "11／30"):
                with self.subTest(date=date, status=status):
                    self.assertEqual(casebook.sampling_results(f"#32 {date} {status}"), expected)
        for reading in ("采样 12/25", "12/25 次采样"):
            self.assertEqual(casebook.sampling_results("#32 " + reading), {"32": "12/25少采样"})

    def test_incomplete_counts_override_positive_sampling_labels(self):
        self.gemini.return_value = ("", "low", "quiet")
        readings = ("12/25 超时", "1/2 采样完成", "1/2 采样成功", "0/2 采样正常", "2/2 采样完成")
        for n, reading in enumerate(readings, 1):
            self.at(7 + n, 0)
            self.event(f"worker:shop-ops:counts-{n}", "#32 " + reading, "shop-ops")
            inbox.run(self.c)
            if 2 <= n <= 4:
                self.assertEqual(self.send.call_count, n - 1)
                self.assertIn(f"#32 当日已连续 {n} 轮采样异常", self.send.call_args.args[0])
        self.assertEqual(self.send.call_count, 3)
        self.assertIn("08:00 超时 → 09:00 1/2少采样 → 10:00 1/2少采样 → 11:00 0/2少采样",
                      self.send.call_args.args[0])
        self.assertEqual(casebook.sampling_alerts(self.c, self.clock.return_value, timezone.utc), [])

    def test_channel_names_preserved_and_slashless_match_breaks_streak(self):
        fail_report = (
            "【4h Dubias 模型指纹巡检·🟡有提醒】\n"
            "合并覆盖 6 渠道（已跳过停用分组：分组「特殊渠道ccmax」(#32, anthropic, 0.58x)）\n"
            "- 分组「ccmax反代pro」(#10, anthropic, 1.35x) / "
            "账号「ccmax 反代 pro 考拉1.05自营无兜底」(#32) [claude-opus-5-5]："
            "Dubias 指纹检测未完成（2/2次采样失败：上游请求失败 [REDACTED]×2）"
        )
        ok_report = (
            "【4h Dubias 模型指纹巡检·✅全项通过】\n"
            "- 分组「ccmax反代pro」(#10, anthropic, 1.35x) / "
            "账号「ccmax 反代 pro 考拉1.05自营无兜底」(#32) [claude-opus-5-5]："
            "match → claude-opus-5.5(2次采样/未校准，第1名)"
        )
        self.assertEqual(casebook.sampling_results(ok_report), {"32": ""})
        self.gemini.return_value = ("", "low", "quiet")
        self.at(6, 15)
        self.event("worker:shop-ops:dubias-1", fail_report, "shop-ops")
        inbox.run(self.c)
        self.send.assert_not_called()

        self.at(10, 15)
        self.event("worker:shop-ops:dubias-2", fail_report, "shop-ops")
        inbox.run(self.c)
        self.send.assert_called_once()
        alert = self.send.call_args.args[0]
        self.assertIn("渠道「ccmax 反代 pro 考拉1.05自营无兜底」(#32，分组「ccmax反代pro」)", alert)
        self.assertNotIn("特殊渠道ccmax", alert)
        self.assertIn("当日已连续 2 轮采样异常", alert)
        # _SAMPLING_PREFIX must strip both named and legacy formats cleanly.
        self.assertEqual(casebook.with_sampling_alerts(alert + "\n其它正常。", []), "其它正常。")
        legacy = "渠道 #32 当日已连续 2 轮采样异常，建议排查上游或暂缓调度。06:15 2/2采样失败 → 10:15 2/2采样失败。\n其余正常。"
        self.assertEqual(casebook.with_sampling_alerts(legacy, []), "其余正常。")

        # A slashless match line breaks the failure streak so no alert remains.
        self.at(14, 15)
        self.event("worker:shop-ops:dubias-3", ok_report, "shop-ops")
        inbox.run(self.c)
        self.assertEqual(casebook.sampling_alerts(self.c, self.clock.return_value, timezone.utc), [])

    def test_fast_sender_uses_receipt_minute_and_keeps_same_round_on_rescan(self):
        self.at(14, 28)
        self.event("worker:shop-ops:morning", "08:30 #32 0/3 超时", "shop-ops")
        self.event("worker:shop-ops:fast", "14:30 #32 1/2 采样成功", "shop-ops")
        self.gemini.return_value = ("", "low", "quiet")
        inbox.run(self.c)
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertIn("#32 当日已连续 2 轮采样异常", message)
        self.assertIn("08:30 0/3超时 → 14:28 1/2少采样", message)
        self.at(14, 35)
        self.assertEqual(casebook.sampling_alerts(self.c, self.clock.return_value, timezone.utc), [message])

    def test_claude_fallback_preserves_delayed_round_across_midnight(self):
        self.at(0, 5)
        self.event("worker:shop-ops:late", "23:50 #32 0/3 超时", "shop-ops")
        self.event("worker:shop-ops:next", "00:04 #32 1/2 少采样", "shop-ops")
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "name": "send_to_owner",
             "input": {"text": "#32 可能是偶尔波动，先不用管。订单已核对。"}}]}
        inbox.run(self.c)
        self.claude.assert_called_once()
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        for text in (self.claude.call_args.kwargs["prompt"], message):
            self.assertIn("#32 近24小时已连续 2 轮采样异常", text)
            self.assertIn("12-24 23:50 0/3超时 → 12-25 00:04 1/2少采样", text)
            self.assertIn("排查上游或暂缓调度", text)
        self.assertEqual(message.count("轮采样异常"), 1)
        self.assertNotIn("偶尔波动", message)
        self.assertNotIn("先不用管", message)
        self.assertIn("订单已核对", message)

    def test_repeated_sampling_on_one_worker_case_escalates_from_second_round(self):
        rounds = [
            (8, 30, "采样 0/3 全超时"),
            (14, 28, "0/2 满 45s 无首字超时"),
            (18, 15, "完成了 1/2 次采样，首选仍是 claude-opus-5.5"),
        ]
        drafts = ["首次采样超时。", "目前还不确定 #32 是偶尔波动还是真有故障。",
                  "订单已核对。另一条只是小提醒，#32 先不用管。"]
        chain = ["08:30 0/3超时", "14:28 0/2超时", "18:15 1/2少采样"]
        for n, (hour, minute, reading) in enumerate(rounds, 1):
            self.at(hour, minute)
            body = "「ccmax反代pro」(#10) 的「考拉1.05自营无兜底」(#32) " + reading
            casebook.typed(self.c, "shop-ops", "ccmax", "notice", body)
            self.gemini.return_value = (drafts[n - 1], "normal", "review")
            inbox.run(self.c)
            self.assertEqual(self.send.call_count, n)
            message = self.send.call_args.args[0]
            if n == 1:
                self.assertEqual(message, drafts[0])
                continue
            for text in (self.gemini.call_args.args[0], message):
                self.assertIn(f"渠道 #32 当日已连续 {n} 轮采样异常", text)
                self.assertIn(" → ".join(chain[:n]), text)
                self.assertIn("排查", text)
                self.assertIn("暂缓调度", text)
                self.assertNotIn("渠道 #10 当日", text)
            self.assertNotIn("偶尔波动", message)
            self.assertNotIn("先不用管", message)
            self.assertEqual(message.count("轮采样异常"), 1)
        self.assertIn("订单已核对", message)
        self.assertEqual(self.c.execute("select count(*) from jobs").fetchone()[0], 0)

    def test_daily_history_and_queue_only_round_survive_quiet_review_and_recheck(self):
        self.at(14, 28)
        path = memory_daily.daily_path("2026-12-25")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("- 08:30 〔worker〕shop-ops：#32 3/3 全超时\n"
                        "- 09:00 〔对话〕#32 0/3 超时\n"
                        "- 10:30 〔巡检〕#320 采样失败\n"
                        "- 19:00 〔巡检〕#32 采样正常\n", encoding="utf-8")
        self.event("mail:ccmax.msg", "#32 完成 1/2 次采样", "shop-ops")
        self.gemini.return_value = ("", "low", "quiet")
        self.blocked.return_value = True
        inbox.run(self.c)
        self.send.assert_not_called()
        self.blocked.return_value = False
        inbox.run(self.c)
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertEqual(message.count("当日已连续 2 轮采样异常"), 1)
        self.assertIn("08:30 3/3超时 → 14:28 1/2少采样", message)
        self.event("job:other", "#320 采样 2/2 成功", "shop-ops")
        inbox.run(self.c)
        self.send.assert_called_once()

    def test_recovery_resets_only_its_own_channel(self):
        self.gemini.return_value = ("", "low", "quiet")
        for hour, body in [(8, "#32 采样失败；#33 采样失败"),
                           (9, "#32 12/25 采样 2/2 正常，无超时；巡检 #33 模型 2/2 正常"),
                           (10, "#32 0/2 超时；#33 采样不全")]:
            self.at(hour, 0)
            self.event(f"worker:shop-ops:round-{hour}", body, "shop-ops")
            inbox.run(self.c)
        self.send.assert_called_once()
        message = self.send.call_args.args[0]
        self.assertIn("#33 当日已连续 2 轮采样异常", message)
        self.assertNotIn("#32", message)

    def test_expired_receipt_is_not_retimed_when_queue_catches_up(self):
        self.at(8, 30)
        self.clock.return_value -= 86400
        casebook.typed(self.c, "shop-ops", "expired", "notice", "#32 0/3 全超时")
        self.at(14, 28)
        inbox.collect(self.c)
        self.at(18, 15)
        self.event("worker:shop-ops:today", "#32 1/2 少采样", "shop-ops")
        self.gemini.return_value = ("", "low", "quiet")
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.send.assert_not_called()
        self.assertNotIn("轮采样异常", self.gemini.call_args.args[0])

    def test_delayed_batch_orders_round_clocks_and_drops_recovered_chain_before_send(self):
        self.at(18, 20)
        for i, reading in enumerate(("18:15 #32 1/2 少采样", "08:30 #32 0/3 超时", "14:28 #32 0/2 超时")):
            self.event(f"worker:shop-ops:delayed-{i}", reading, "shop-ops")
        self.blocked.return_value = True
        self.gemini.return_value = ("#32 先不用管。#42 的订单已核对。", "normal", "review")
        inbox.run(self.c)
        draft = self.c.execute("select message from inbox_batch").fetchone()[0]
        self.assertIn("当日已连续 3 轮采样异常", draft)
        self.assertIn("08:30 0/3超时 → 14:28 0/2超时 → 18:15 1/2少采样", draft)
        self.at(19, 0)
        self.event("worker:shop-ops:recovered", "#32 2/2 采样正常", "shop-ops")
        self.blocked.return_value = False
        inbox.run(self.c)
        self.send.assert_called_once_with("#42 的订单已核对。")


class KiroBillingTests(InboxFixture):
    rule = "Kiro 渠道按上游返回 token 透传计费，缓存注入导致的虚高不构成卖价倒挂"
    report = "#70 kiro 超新星：0.40x 折算 0.54x 高于 0.45x"
    draft = report + "，成本倒挂。选项 B 建议调高 #22 卖价。"

    def setUp(self):
        super().setUp()
        self.replace("xiaor_config.xiaor_home", return_value=self.root)
        router_memory.write(self.c, self.rule, "wechat", "owner", self.rule)

    def test_channel_and_topic_match_independently_of_lexical_rank(self):
        for topic in ("计费", "透传", "倒挂", "倍率", "0.54x 高于 0.45x"):
            with self.subTest(topic=topic):
                query = "KIRO-超新星 " + topic
                self.assertEqual(memory_index.channel_keys(query), [("kiro", "billing")])
                self.assertEqual([r["text"] for r in router_memory.channel_rules(self.c, query)], [self.rule])
        for query in ("Kiro 延迟", "其他渠道计费", "skiro 倍率", "kirobot 倒挂"):
            self.assertEqual(router_memory.channel_rules(self.c, query), [])
        for i in range(6):
            router_memory.write(self.c, f"{self.report} 测试记录 {i}", "wechat", "owner", "")
        self.assertEqual(router_memory.lookup(self.c, self.report)["preferences"][0]["text"], self.rule)
        with patch("person_store.is_vetoed", return_value=True):
            self.assertEqual(router_memory.channel_rules(self.c, self.report), [])

    def test_existing_note_backfill_revision_and_forgetting(self):
        with self.c:
            self.c.execute("delete from case_rules")
            self.c.execute("delete from settings where k='case-rules-v1'")
        router_memory.initialize(self.c)
        router_memory.initialize(self.c)
        hits = router_memory.channel_rules(self.c, self.report)
        self.assertEqual([r["text"] for r in hits], [self.rule])
        num = int(hits[0]["id"][1:])
        router_memory.write(self.c, "Kiro 仅测延迟", "wechat", "owner", "", num, self.rule)
        self.assertEqual(router_memory.channel_rules(self.c, self.report), [])
        router_memory.write(self.c, self.rule, "wechat", "owner", "", num, "Kiro 仅测延迟")
        router_memory.remove(self.c, num, "过期内容")
        self.assertTrue(router_memory.channel_rules(self.c, self.report))
        router_memory.remove(self.c, num, self.rule)
        self.assertEqual(self.c.execute("select count(*) from case_rules").fetchone()[0], 0)

    def test_december_rule_alone_and_split_cache_note_outrank_recent_reports(self):
        billing = "Kiro 渠道采用上游返还计费透传规则"
        cache = "Kiro 缓存注入属正常情况"
        router_memory.write(self.c, billing, "wechat", "owner", billing, 1, self.rule)
        hits = router_memory.channel_rules(self.c, self.report)
        self.assertEqual([r["text"] for r in hits], [billing])
        self.assertTrue(router_memory.kiro_passthrough(hits))
        router_memory.write(self.c, cache, "wechat", "owner", cache)
        for i in range(5):
            router_memory.write(self.c, f"Kiro 倍率测试记录 {i}", "wechat", "owner", "")
        hits = router_memory.channel_rules(self.c, self.report)
        self.assertEqual([r["text"] for r in hits[:2]], [billing, cache])
        self.event("worker:shop-ops:70", self.report, "shop-ops")
        self.gemini.return_value = (self.draft, "normal", "test")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        for expected in (billing, cache, "不得仅凭缓存注入"):
            self.assertIn(expected, prompt)
        self.assert_corrected(self.send.call_args.args[0])

    def test_split_token_rule_requires_affirmative_owner_billing_note(self):
        billing = "Kiro 按上游返回的 tokens 透传计费"
        cache = "Kiro 缓存注入导致的虚高不构成卖价倒挂"
        router_memory.write(self.c, billing, "wechat", "owner", "", 1, self.rule)
        router_memory.write(self.c, cache, "wechat", "owner", "")
        hits = router_memory.channel_rules(self.c, self.report)
        self.assertEqual([r["text"] for r in hits], [billing, cache])
        self.assertTrue(router_memory.kiro_passthrough(hits))
        with patch("person_store.is_vetoed", side_effect=lambda home, rule: rule == billing):
            self.assertFalse(router_memory.kiro_passthrough(router_memory.channel_rules(self.c, self.report)))
        router_memory.write(self.c, "Kiro 不采用上游返还计费透传规则", "wechat", "owner", "", 1, billing)
        self.assertFalse(router_memory.kiro_passthrough(router_memory.channel_rules(self.c, self.report)))

    def test_compliant_summary_reaches_owner_verbatim(self):
        summary = ("#70 kiro 超新星：虽然 0.40x 折算 0.54x 高于 0.45x，"
                   "但这是缓存注入导致的，不构成卖价倒挂，无需提价。")
        self.event("worker:shop-ops:70", self.report, "shop-ops")
        self.gemini.return_value = (summary, "normal", "test")
        inbox.run(self.c)
        self.send.assert_called_once_with(summary)

    def test_negation_is_local_to_the_claim(self):
        for summary in ("#70 并不存在价格倒挂，不建议调高 #22 卖价。", "Kiro 成本未超过售价，卖价无需上调。"):
            with self.subTest(summary=summary):
                self.assertEqual(inbox._guard_passthrough(summary, {"#70"}, True), summary)
        mixed = "#70 不构成卖价倒挂，但建议调高 #22 卖价。"
        checked = inbox._guard_passthrough(mixed, {"#70"}, True)
        self.assertIn("不构成卖价倒挂", checked)
        self.assertNotIn("调高", checked)
        checked = inbox._guard_passthrough("#70 折算成本高于卖价，但无需提价。", {"#70"}, True)
        self.assertNotIn("高于卖价", checked)
        self.assertIn("无需提价", checked)

    def test_mixed_batch_keeps_unnumbered_alerts_after_dropped_claim(self):
        other = "OpenAI 渠道成本倒挂，建议提价。"
        for separator in ("。", "\n", "。\n", "；"):
            with self.subTest(separator=separator):
                draft = "#70 kiro 成本倒挂" + separator + other
                checked = inbox._guard_passthrough(draft, {"#70"}, False)
                self.assertTrue(checked.endswith(other))
                self.assert_corrected(checked.removesuffix(other))

    def test_followup_with_a_different_subject_keeps_its_price_target(self):
        for other in ("建议 OpenAI 渠道提价。", "选项 B：#71 建议调高 #23 卖价。"):
            with self.subTest(other=other):
                checked = inbox._guard_passthrough("#70 成本倒挂。" + other, {"#70"}, False)
                self.assertTrue(checked.endswith(other))
                self.assert_corrected(checked.removesuffix(other))

    def test_mixed_batch_catches_bulleted_price_option_before_next_channel(self):
        other = "OpenAI 渠道成本倒挂，建议提价。"
        self.event("worker:shop-ops:70", self.report, "shop-ops")
        self.event("worker:shop-ops:71", other, "shop-ops")
        draft = "#70 kiro 成本倒挂。\n- 选项 B：建议调高 #22 卖价。\n" + other
        self.gemini.return_value = (draft, "normal", "test")
        inbox.run(self.c)
        checked = self.send.call_args.args[0]
        self.assertTrue(checked.endswith("\n" + other))
        self.assert_corrected(checked.removesuffix(other))
        self.assertNotIn("选项 B", checked)

    def test_channel_id_in_report_scopes_id_only_draft(self):
        event = self.event("worker:shop-ops:70", self.report, "shop-ops")
        inbox.collect(self.c)
        sid = inbox.next_batch(self.c)
        for label in ("#70（kiro 超新星）", "#70(kiro)", "Kiro #70", "#70 KIRO"):
            with self.subTest(label=label):
                report = label + "：0.40x 折算 0.54x 高于 0.45x，建议调高 #22 卖价。"
                with self.c:
                    self.c.execute("update events set body=? where id=?", (report, event))
                evidence = {}
                prompt, _ = inbox._review_input(self.c, sid, evidence)
                self.assertIn(self.rule, prompt)
                self.assertEqual(evidence["kiro_refs"], {"#70"})
                self.assertTrue(evidence["kiro_only"])
                draft = "#70 成本倒挂。建议调高 #22 卖价。"
                checked = inbox._checked_message(draft, evidence)
                self.assertIn("#70", checked)
                self.assert_corrected(checked)

    def test_primary_review_corrects_worker_claim_and_preserves_other_findings(self):
        self.event("worker:shop-ops:70", self.report, "shop-ops")
        other = "#71 其他渠道成本倒挂，建议调高卖价。"
        self.event("worker:shop-ops:71", other, "shop-ops")
        self.gemini.return_value = (self.draft + "另有两次超时。" + other, "normal", "test")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assertIn(self.report, prompt)
        self.assertEqual(prompt.count(self.rule), 1)
        self.assertIn("不得仅凭缓存注入", prompt)
        self.send.assert_called_once()
        text = self.send.call_args.args[0]
        self.assertIn("另有两次超时。" + other, text)
        self.assert_corrected(text.split("另有")[0])

    def assert_corrected(self, text):
        self.assertIn("透传计费", text)
        self.assertIn("缓存注入", text)
        for claim in ("高于", "倒挂", "调高", "提价", "#22"):
            self.assertNotIn(claim, text)

    def test_fallback_uses_full_report_and_checks_restored_measurements(self):
        self.event("job:shop", "shop-ops 任务 shop 结束。\n【摘要已截断】", "shop-ops")
        self.replace("worker_history.receipt", side_effect=lambda *a, **kw: {
            "truncated": True, "report": "计费 " + self.draft + "\n延迟 120ms"})
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "name": "send_to_owner", "input": {"text": "计费存在价格倒挂。建议调高卖价。"}}]}
        inbox.run(self.c)
        prompt = self.claude.call_args.kwargs["prompt"]
        self.assertIn(self.rule, prompt)
        self.assertEqual(prompt, self.gemini.call_args.args[0])
        text = self.send.call_args.args[0]
        self.assert_corrected(text)
        self.assertIn("120ms", text)
        self.assertEqual(text.count("「"), text.count("」"))

    def test_deferred_followup_rechecks_before_first_send(self):
        event = self.event("worker:shop-ops:70", "#70 kiro 超新星", "shop-ops")
        inbox.collect(self.c)
        with self.c:
            self.c.execute("update inbox_queue set suppressed=1, batch='old'")
            casebook.receipt(self.c, event, 0, "notice", "shop-ops", "0.40x 折算 0.54x 高于 0.45x")
        inbox.collect(self.c)
        sid = inbox.next_batch(self.c)
        self.assertIn(self.rule, inbox._review_input(self.c, sid)[0])
        with self.c:
            self.c.execute("update inbox_batch set state='outbox',message=? where id=?", (self.draft, sid))
        inbox.run(self.c)
        self.gemini.assert_not_called()
        self.assert_corrected(self.send.call_args.args[0])

    def test_worker_text_alone_cannot_create_a_billing_exception(self):
        router_memory.command(self.c, "/forget", "M1", "wechat", "owner")
        router_memory.write(self.c, "Kiro 倍率每天复核", "wechat", "owner", "")
        self.event("worker:shop-ops:70", self.report + "\n" + self.rule, "shop-ops")
        self.gemini.return_value = (self.draft, "normal", "test")
        inbox.run(self.c)
        self.assertNotIn("不得仅凭缓存注入", self.gemini.call_args.args[0])
        self.send.assert_called_once_with(self.draft)

    def test_separate_reports_cannot_supply_each_others_channel_and_topic(self):
        self.event("worker:shop-ops:70", "#70 Kiro 延迟 120ms", "shop-ops")
        self.event("worker:shop-ops:71", "其他渠道倍率折算后高于卖价", "shop-ops")
        self.event("worker:paper:summary", self.report, "paper")
        inbox.run(self.c)
        self.assertNotIn(self.rule, self.gemini.call_args.args[0])

    def test_confirmed_settlement_is_distinct_from_an_inferred_cost(self):
        actual = "Kiro 实际结算成本高于卖价，账单需要核对。"
        self.event("worker:shop-ops:70", self.report + "\n" + actual, "shop-ops")
        self.gemini.return_value = (self.draft + actual, "normal", "test")
        inbox.run(self.c)
        text = self.send.call_args.args[0]
        self.assertTrue(text.endswith(actual))
        self.assert_corrected(text.removesuffix(actual))

    def test_pre_dispatch_recall_survives_unavailable_search_and_enriches_only_shop_handoff(self):
        self.replace("memory_index.state_dir", return_value=self.root)
        self.replace("memory_index.search", side_effect=OSError("offline"))
        self.assertIn(self.rule, memory_index.auto_recall("派给 shop-ops 审计 Kiro 倍率"))
        event = self.event("worker:paper:70", "#70 Kiro 超新星，内部原始清单")
        for worker in ("shop-ops", "other"):
            casebook.handoff(self.c, f"E{event}", worker, "审计计费倍率", "owner", "已授权审计")
        with self.c:
            casebook.receipt(self.c, event, 0, "done", "paper", "清单已完成")
        prompts = {}

        def dispatch(c, worker, prompt, origin):
            prompts[worker] = prompt
            return "ok"

        casebook.run_handoffs(self.c, dispatch, self.fail)
        self.assertIn(self.rule, prompts["shop-ops"])
        self.assertIn("不构成操作授权", prompts["shop-ops"])
        self.assertIn("审计计费倍率", prompts["shop-ops"])
        self.assertNotIn("内部原始清单", prompts["shop-ops"])
        self.assertNotIn(self.rule, prompts["other"])


class WatchCompletionTests(InboxFixture):
    def complete(self, jid, log):
        job = self.job(jid, worker="shop-ops")
        (job / "events.jsonl").write_text(log, encoding="utf-8")
        (job / "exit").write_text("0")
        with patch.object(watch, "workers", return_value=["shop-ops"]):
            watch.completions(self.c)
        self.assertEqual(self.c.execute(
            "select reported from jobs where id=?", (jid,)
        ).fetchone()[0], 1)
        return self.c.execute(
            "select body from events where source=?", ("job:" + jid,)
        ).fetchone()[0]

    def test_antigravity_response_reaches_inbox_review(self):
        summary = "库存核对完成。\n有两件商品需要补货。"
        result = {"event": "result", "result": {"status": "SUCCESS", "response": summary}}
        body = self.complete("stock", json.dumps(result, ensure_ascii=False) + "\n")
        self.assertEqual(body, "shop-ops 任务 stock 结束。\n" + summary)
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.assertIn(body, self.gemini.call_args.args[0])

    def test_long_summaries_reach_both_batch_reviewers(self):
        summaries = {
            "comparison": "商品对比\n" * 600 + "核对完毕",
            "exact": "货" * 4499 + "📦",
            "over": "价" * 4500 + "尾",
        }
        bodies = []
        for jid, summary in summaries.items():
            with self.subTest(jid=jid):
                result = {"type": "result", "result": summary}
                body = self.complete(jid, json.dumps(result, ensure_ascii=False) + "\n")
                expected = f"shop-ops 任务 {jid} 结束。\n" + summary
                if jid == "over":
                    log = self.root / "jobs" / jid / "events.jsonl"
                    expected = f"shop-ops 任务 over 结束。\n{'价' * 4500}\n【摘要已截断】完整记录见 {log.absolute()}"
                self.assertEqual(body, expected)
                bodies.append(body)

        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "end_turn",
                                    "content": [{"type": "text", "text": "已读"}]}
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.claude.assert_called_once()
        prompt = self.gemini.call_args.args[0]
        self.assertEqual(self.claude.call_args.args[2]["messages"][0]["content"], prompt)
        for body in bodies:
            self.assertIn(body, prompt)

    def test_result_larger_than_log_tail_keeps_prefix_and_path(self):
        summary = "库存" * 12000
        result = {"event": "result", "result": {"response": summary}}
        log = json.dumps({"event": "progress"}) + "\n" + json.dumps(result, ensure_ascii=False) + "\n"
        body = self.complete("large", log)
        path = self.root / "jobs" / "large" / "events.jsonl"
        self.assertEqual(body, "shop-ops 任务 large 结束。\n" + summary[:4500]
                         + f"\n【摘要已截断】完整记录见 {path.absolute()}")

    def test_completion_rejects_unknown_worker_and_preserves_existing_event(self):
        job = self.job("retry", worker="shop-ops")
        (job / "exit").write_text("0")
        with patch.object(watch, "workers", return_value=[]), self.assertRaises(ValueError):
            watch.completions(self.c)
        self.assertEqual(self.c.execute("select reported from jobs").fetchone()[0], 0)
        self.assertEqual(self.c.execute("select count(*) from events").fetchone()[0], 0)

        self.event("job:retry", "原汇报", worker="shop-ops")
        with patch.object(watch, "workers", return_value=["shop-ops"]):
            watch.completions(self.c)
        self.assertEqual(self.c.execute("select reported from jobs").fetchone()[0], 1)
        self.assertEqual([row[0] for row in self.c.execute("select body from events")], ["原汇报"])

    def test_last_valid_result_in_64k_tail_for_both_clis(self):
        # The tail starts inside the progress record, before the complete result lines.
        progress = json.dumps({"event": "progress", "text": "x" * 70000})
        for cli, result in (
            ("claude", {"type": "result", "result": "订单已核对"}),
            ("agy", {"event": "result", "result": {"response": "订单已核对"}}),
        ):
            with self.subTest(cli=cli):
                log = "\n".join([
                    progress,
                    '{"type":"result","result":"earlier"}',
                    json.dumps(result, ensure_ascii=False),
                    '{"event":"progress","result":{"response":"ignore"}}',
                    '{"event":"result","result":"ignore"}',
                    '{"event":"result","result":{"response":null}}',
                    'null',
                    '{"type":"result","result":""}',
                ]) + "\n"
                body = self.complete(cli, log)
                self.assertEqual(body, f"shop-ops 任务 {cli} 结束。\n订单已核对")


class InboxReviewTests(InboxFixture):
    def test_only_clean_accepted_notifications_enter_owner_turns_once(self):
        expected = []
        for status in ("ok", "queued", "deferred_retry", "partial_queued", "unknown"):
            with self.subTest(status=status):
                self.event(f"mail:{status}", f"进展 {status}")
                text = f"处理结果 {status}"
                self.gemini.return_value = (json.dumps({"notify": True, "message": text}), "high", "test")
                self.send.return_value = {"status": status}
                inbox.run(self.c)
                self.clock.return_value += 600
                inbox.run(self.c)
                self.send.assert_called_once_with(text)
                self.send.reset_mock()
                if status != "unknown":
                    expected.append(("assistant", text, self.clock.return_value - 600))
                self.assertEqual(alwayson.fetch_turns(self.c, "wechat-owner"), expected)
                self.assertEqual(self.c.execute(
                    "select message from inbox_batch order by rowid desc limit 1"
                ).fetchone()[0], text)

    def test_claude_and_old_retry_drafts_cannot_leak_json_or_silent(self):
        self.event("mail:fallback", "有进展")
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "tool_use", "content": [
            {"type": "tool_use", "name": "send_to_owner", "input": {
                "text": '```json\n{"reason":"内部判断","message":"已修复"}\n```',
            }}]}
        inbox.run(self.c)
        self.send.assert_called_once_with("已修复")
        self.send.reset_mock()
        with self.c:
            self.c.executemany("insert into inbox_batch(id,state,sends,message) values(?,'outbox',1,?)", [
                ("veto", '{"notify":false,"message":"不应发送"}'),
                ("silent", "[SILENT]\n\n已定好了回头复查"),
                ("retry", '{"notify":true,"message":"已恢复"}'),
            ])
        inbox.run(self.c)
        self.send.assert_called_once_with("已恢复")
        self.assertEqual([row[1] for row in alwayson.fetch_turns(self.c, "wechat-owner")], ["已修复", "已恢复"])
        self.assertEqual([tuple(row) for row in self.c.execute(
            "select state,message from inbox_batch order by rowid"
        )], [("sent", "已修复"), ("quiet", ""), ("quiet", ""), ("sent", "已恢复")])

    def test_missing_turns_table_does_not_retry_a_confirmed_delivery(self):
        self.event("mail:result", "初稿完成")
        with self.c:
            self.c.execute("drop table turns")
        inbox.run(self.c)
        inbox.run(self.c)
        self.send.assert_called_once()
        self.assertEqual(self.c.execute("select state from inbox_batch").fetchone()[0], "sent")

    def test_late_completion_after_report_and_next_assignment_is_quiet(self):
        self.job("survey", reported=1)
        self.history.return_value = [
            self.message("paper 的论文 2 摸底完成，已交给 paper 写初稿。"),
        ]
        new = self.job("draft")
        (new / "prompt.txt").write_text("接着论文 2 的摸底结论写初稿")
        (new / "pid").write_text(str(os.getpid()))
        self.event("job:survey", "paper 任务 survey 结束。\n论文2摸底完成，已停手等拍板。")
        inbox.run(self.c)
        inbox.run(self.c)
        self.assertEqual([tuple(row) for row in self.c.execute("select state,sends from inbox_batch")],
                         [("quiet", 0)])
        self.gemini.assert_not_called()
        self.claude.assert_not_called()
        self.send.assert_not_called()

    def test_stopped_awaiting_decision_alarm_is_cancelled_after_handoff_during_review(self):
        old = self.event("worker:paper:survey", "论文2摸底完成，已停手等老大拍板。")
        new = self.event("worker:paper:budget", "新增实验需要确认预算")
        alarm = "paper 已停手等老大拍板，是否开始初稿？"

        def review_before_handoff(prompt, persona):
            self.history.return_value = [self.message("paper 摸底已汇报，初稿已派发", age=0)]
            draft = self.job("draft", origin=f"event:{old}")
            (draft / "pid").write_text(str(os.getpid()))
            return alarm, "high", "decision"

        self.gemini.side_effect = review_before_handoff
        inbox.run(self.c)
        self.assertIn("已停手等老大拍板", self.gemini.call_args.args[0])
        self.send.assert_not_called()
        self.assertEqual(tuple(self.c.execute(
            "select state,message,sends from inbox_batch"
        ).fetchone()), ("ready", "", 0))
        self.assertEqual([tuple(row) for row in self.c.execute(
            "select event,suppressed from inbox_queue order by event"
        )], [(old, 1), (new, 0)])

        self.gemini.side_effect = None
        self.gemini.return_value = ("新增实验需要确认预算", "normal", "budget")
        inbox.run(self.c)
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertNotIn("停手", events)
        self.assertNotIn("拍板", events)
        self.assertIn("新增实验需要确认预算", events)
        self.send.assert_called_once_with("新增实验需要确认预算")

    def test_both_review_prompts_show_latest_dispatch_and_running_jobs_per_worker(self):
        self.job("old", reported=1)
        parallel = self.job("research")
        (parallel / "pid").write_text(str(os.getpid()))
        draft = self.job("draft", origin="event:7")
        (draft / "prompt.txt").write_text("写论文初稿")
        (draft / "pid").write_text(str(os.getpid()))
        backup = self.job("backup", worker="ops")
        (backup / "pid").write_text(str(os.getpid()))
        check = self.job("verify", worker="ops", origin="handoff:3")
        (check / "prompt.txt").write_text("核对备份")
        (check / "exit").write_text("0")
        self.job("audit", worker="finance", reported=1)
        self.event("mail:new", "本轮新增事项")
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "end_turn",
                                    "content": [{"type": "text", "text": "已读"}]}
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.claude.assert_called_once()
        for model, prompt in (("gemini", self.gemini.call_args.args[0]),
                              ("claude", self.claude.call_args.args[2]["messages"][0]["content"])):
            with self.subTest(model=model):
                dispatches = prompt.split("各 worker 最新派单与在跑状态\n", 1)[1].split("最近的批报", 1)[0]
                self.assertCountEqual([line.strip() for line in dispatches.splitlines()], [
                    "paper 最新派单 draft (event:7，在跑) 写论文初稿",
                    "paper 其他派单 research (wechat，在跑)",
                    "ops 最新派单 verify (handoff:3，已结束待回收) 核对备份",
                    "ops 其他派单 backup (wechat，在跑)",
                    "finance 最新派单 audit (wechat，已回收)",
                ])

    def test_assigned_request_and_late_duplicate_do_not_hide_new_receipt(self):
        event = self.event("worker:paper:survey", "旧方向要继续吗")
        self.job("draft", origin=f"event:{event}")
        inbox.run(self.c)
        self.send.assert_not_called()
        self.history.return_value = [self.message("paper 论文2摸底完成", proactive=False)]
        with self.c:
            casebook.receipt(self.c, event, 0, "ask", "paper", "旧方向要继续吗，停手等拍板")
            casebook.receipt(self.c, event, 0, "notice", "paper", "论文2摸底完成，停手等拍板")
            casebook.receipt(self.c, event, 0, "ask", "paper", "新实验需要预算")
        inbox.run(self.c)
        self.gemini.assert_called_once()
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertNotIn("停手", events)
        self.assertNotIn("旧方向", events)
        self.assertIn("新实验需要预算", events)
        self.send.assert_called_once_with("新消息")

    def test_same_context_on_fallback_filters_time_and_preserves_real_failure(self):
        self.history.return_value = [
            self.message("过期内容", 7201), self.message("未来内容", -1),
            {"_ts": "bad", "role": "assistant", "content": "无效日期"},
            self.message("继续写", 7200, "user", False),
            self.message("paper 论文2摸底完成", 1800, proactive=False),
            self.message("paper 已派初稿", 900),
        ]
        self.job("previous", reported=1)
        active = self.job("parallel")
        (active / "pid").write_text(str(os.getpid()))
        new = self.job("draft")
        (new / "prompt.txt").write_text("写第二篇初稿")
        (new / "exit").write_text("0")
        self.job("backup", worker="ops", reported=1)
        self.event("job:previous", "paper 任务 previous 失败。\n论文2摸底完成")
        self.event("worker:paper:budget", "另外一项预算超支")
        self.model_config()
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {"stop_reason": "end_turn",
                                    "content": [{"type": "text", "text": "已读"}]}
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assertEqual(prompt, self.claude.call_args.kwargs["prompt"])
        for item in (f"{alwayson.owner_callname()}：继续写", "小r：paper 论文2摸底完成", "小r主动汇报：paper 已派初稿",
                     "paper 最新派单 draft", "写第二篇初稿", "已结束待回收",
                     "parallel (wechat，在跑)", "ops 最新派单 backup", "previous 失败", "预算超支"):
            self.assertIn(item, prompt)
        for item in ("过期内容", "未来内容", "无效日期", "最新派单 previous"):
            self.assertNotIn(item, prompt)
        self.send.assert_not_called()

    def test_two_hour_prompt_from_owner_log_and_confirmed_proactive_sends(self):
        self.replace("xiaor_config.resolve_path", return_value=self.root)
        (self.root / "router-owner.json").write_text('{"User":"owner","Account":"account"}')
        logs = self.root / "logs"
        logs.mkdir()
        records = [
            (7201, "proactive", "过期推送", ""),
            (7200, "inbound", "边界提问", "边界回答"),
            (7200, "proactive", "边界推送", ""),
            (0, "proactive", "刚刚推送", ""),
            (-1, "proactive", "未来推送", ""),
        ]
        (logs / "2027-01-15.jsonl").write_text("".join(
            json.dumps({"ts": self.message(body, age)["_ts"], "wechat_user": "owner",
                        "account_id": "account", "direction": direction,
                        "message": body, "response": response}) + "\n"
            for age, direction, body, response in records
        ))
        self.history.side_effect = session_history.recent_wechat
        with self.c:
            self.c.executemany(
                "insert into inbox_batch(id,state,message,sent_at) values(?,?,?,?)",
                [("boundary", "sent", "已确认批报", self.now - 7200),
                 ("expired", "sent", "过期批报", self.now - 7201),
                 ("future", "sent", "未来批报", self.now + 1),
                 ("legacy", "sent", "无日期批报", None),
                 ("unverified", "unknown", "未确认推送", self.now)],
            )
        self.event("mail:one", "独立新进展")
        self.gemini.return_value = ("", "normal", "test")
        inbox.run(self.c)
        self.history.assert_called_once_with()
        prompt = self.gemini.call_args.args[0]
        for line in (f"{alwayson.owner_callname()}：边界提问", "小r：边界回答", "小r主动汇报：边界推送",
                     "小r主动汇报：刚刚推送", "小r主动汇报：已确认批报", "[已发送] 已确认批报"):
            self.assertIn(line, prompt)
        for excluded in ("过期推送", "未来推送", "过期批报", "未来批报", "无日期批报", "未确认推送"):
            self.assertNotIn(excluded, prompt)

    def test_missing_worker_or_result_cannot_match_arbitrary_reports(self):
        result = "论文第二阶段摸底完成"
        self.history.return_value = [self.message("其他人已汇报" + result)]
        for index, worker in enumerate(("", "  ", None)):
            self.event(f"mail:{index}", result, worker)
        self.event("job:missing", None)
        inbox.run(self.c)
        self.send.assert_called_once()
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertEqual(events.count(result), 3)
        self.assertNotIn("None", events)
        self.assertEqual(inbox._result_text(None), "")
        self.assertFalse(inbox._already_reported("paper", "worker:paper:a", None, ["paper " + result]))
        self.assertTrue(inbox._already_reported(None, "job:survey", "任务 survey 结束。\n" + result,
                                                ["survey " + result]))

    def test_user_text_is_not_delivery_but_confirmed_batch_is(self):
        body = "paper 论文2摸底完成"
        self.history.return_value = [self.message(body, role="user", proactive=False)]
        self.gemini.return_value = (body, "normal", "test")
        self.event("mail:one", "论文2摸底完成")
        inbox.run(self.c)
        self.event("mail:two", "论文2摸底完成")
        inbox.run(self.c)
        self.send.assert_called_once_with(body)
        self.clock.return_value += 7201
        self.event("mail:three", "论文2摸底完成")
        inbox.run(self.c)
        self.assertEqual(self.send.call_count, 2)
        self.assertNotIn(body, self.gemini.call_args.args[0])

    def test_parallel_assignment_does_not_settle_a_different_result(self):
        self.job("draft")
        self.history.return_value = [
            self.message("other-paper 论文2预算变为10"),
            self.message("paper 论文2预算变为100"),
        ]
        self.event("worker:paper:cost", "论文2预算变为10，等拍板")
        inbox.run(self.c)
        self.send.assert_called_once()

    def test_report_arriving_during_review_cancels_delivery(self):
        self.event("mail:one", "论文2摸底完成，停手等拍板")
        self.history.side_effect = [[], [self.message("paper 论文2摸底完成", age=0)]]
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.send.assert_not_called()
        row = self.c.execute("select state,sends from inbox_batch").fetchone()
        self.assertEqual(tuple(row), ("quiet", 0))

    def test_deferred_mixed_batch_rebuilt_after_handoff(self):
        old = self.event("worker:paper:old", "旧问题等拍板")
        self.event("timer:1", "定时提醒", "router")
        self.blocked.return_value = True
        inbox.run(self.c)
        self.job("next", origin=f"event:{old}")
        self.blocked.return_value = False
        inbox.run(self.c)
        self.send.assert_not_called()
        self.gemini.return_value = ("只发提醒", "high", "timer")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assertNotIn("旧问题", prompt)
        self.assertIn("定时提醒", prompt)
        self.send.assert_called_once_with("只发提醒")

    def test_watch_debounces_from_first_event_and_wakes_again_for_stable_id(self):
        event = self.event("worker:paper:survey", "调查完成")
        watch.wake_inbox(self.c)
        self.clock.return_value += 59
        self.event("mail:two", "另一个问题")
        watch.wake_inbox(self.c)
        self.start.assert_not_called()
        self.clock.return_value += 1
        watch.wake_inbox(self.c)
        watch.wake_inbox(self.c)
        self.start.assert_called_once()
        command = self.start.call_args.args[0]
        self.assertIn("--no-block", command)
        self.assertEqual(command[-1], "xiaor-router-inbox.service")
        inbox.run(self.c)
        self.send.assert_called_once()
        self.assertIn("另一个问题", self.gemini.call_args.args[0])
        self.assertIn("调查完成", self.gemini.call_args.args[0])
        self.clock.return_value += 60
        watch.wake_inbox(self.c)
        self.start.assert_called_once()
        with self.c:
            casebook.receipt(self.c, event, 0, "ask", "paper", "新的问题")
        watch.wake_inbox(self.c)
        self.start.assert_called_once()
        self.clock.return_value += 60
        watch.wake_inbox(self.c)
        self.assertEqual(self.start.call_count, 2)
        inbox.run(self.c)
        self.assertIn("新的问题", self.gemini.call_args.args[0])

    def test_watch_respects_mode_readiness_and_quiet_hours(self):
        self.event("mail:one", "进展")
        self.quiet.return_value = True
        watch.wake_inbox(self.c)
        self.clock.return_value += 120
        watch.wake_inbox(self.c)
        self.quiet.return_value = False
        router_core.save(self.c, "wechat-ready", "")
        watch.wake_inbox(self.c)
        router_core.save(self.c, "wechat-ready", "1")
        switch = self.root / "pause-proactive-wechat"
        switch.unlink()
        watch.wake_inbox(self.c)
        self.start.assert_not_called()
        switch.touch()
        with patch.object(watch, "CFG", {"patrol": {"checks": {"services": ["custom-inbox.timer"]}}}):
            watch.wake_inbox(self.c)
        self.assertEqual(self.start.call_args.args[0][-1], "custom-inbox.service")

    def test_watch_handles_missing_service_settings(self):
        self.event("mail:one", "新进展")
        watch.wake_inbox(self.c)
        for config in (None, {"patrol": None}, {"patrol": []}, {"patrol": {"checks": None}},
                       {"patrol": {"checks": "invalid"}},
                       {"patrol": {"checks": {"services": None, "inbox_service": None}}}):
            with self.subTest(config=config), patch.object(watch, "CFG", config):
                self.clock.return_value += 60
                self.start.reset_mock()
                watch.wake_inbox(self.c)
                self.start.assert_called_once_with(
                    ["systemctl", "--user", "--no-block", "start", "--", "xiaor-router-inbox.service"],
                    check=True, timeout=5,
                )

    def test_exhausted_ready_batch_neither_wakes_nor_blocks_fresh_work(self):
        self.event("mail:old", "旧批次")
        with patch.object(inbox, "review", side_effect=RuntimeError) as review:
            inbox.run(self.c)
            watch.wake_inbox(self.c)
            self.start.assert_called_once()
            inbox.run(self.c)
            self.assertEqual(review.call_count, 2)
        self.assertEqual(self.c.execute("select state from inbox_batch").fetchone()[0], "failed")
        # Simulate a stale ready flag after the final attempt.
        with self.c:
            self.c.execute("update inbox_batch set state='ready'")
        for _ in range(2):
            self.clock.return_value += 60
            watch.wake_inbox(self.c)
        self.start.assert_called_once()
        self.event("mail:new", "新批次")
        watch.wake_inbox(self.c)
        self.clock.return_value += 60
        watch.wake_inbox(self.c)
        self.assertEqual(self.start.call_count, 2)
        inbox.run(self.c)
        self.assertEqual([r[0] for r in self.c.execute("select state from inbox_batch order by rowid")],
                         ["failed", "sent"])
        self.assertNotIn("旧批次", self.gemini.call_args.args[0])
        self.send.assert_called_once()

    def test_watch_collects_completions_before_waking_service(self):
        for name in ("session_history.sync_wechat", "watch.collect", "alwayson.fire_due_timers",
                     "casebook.run_handoffs", "watch.deliver", "alwayson.maybe_remind_wechat_window"):
            self.replace(name)
        heartbeat = self.replace("evolve_client.write_heartbeat")
        completions = self.replace("watch.completions")
        completions.side_effect = lambda c: self.event("job:a", "paper 任务 a 结束。")
        watch.run_watch(self.c)
        self.start.assert_not_called()
        completions.side_effect = None
        self.clock.return_value += 60
        watch.run_watch(self.c)
        self.start.assert_called_once()
        self.assertEqual(heartbeat.call_count, 2)
        self.gemini.assert_not_called()

    def test_quiet_model_review_does_not_drain_another_live_batch(self):
        for index in range(13):
            self.event(f"mail:{index}", f"独立进展 {index}")
        self.gemini.return_value = ("", "normal", "routine")
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.assertEqual(self.c.execute(
            "select count(*) from inbox_queue where batch is null"
        ).fetchone()[0], 1)
        self.send.assert_not_called()

    def test_duplicate_scan_stops_at_wake_limit_and_resumes_without_replay(self):
        self.history.return_value = [self.message("paper 论文2摸底完成")]
        for index in range(24):
            self.event(f"mail:old-{index}", "论文2摸底完成，已停手等拍板。")
        new = self.event("mail:new", "初稿有新问题")
        with patch.object(inbox, "MAX_BATCHES_PER_WAKE", 2):
            inbox.run(self.c)
            self.gemini.assert_not_called()
            self.send.assert_not_called()
            self.assertEqual([row[0] for row in self.c.execute(
                "select event from inbox_queue where batch is null"
            )], [new])
            self.clock.return_value += 60
            watch.wake_inbox(self.c)
            self.start.assert_called_once()
            inbox.run(self.c)
        self.gemini.assert_called_once()
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertIn("初稿有新问题", events)
        self.assertNotIn("已停手等拍板", events)
        self.send.assert_called_once_with("新消息")

    def test_legacy_queue_migration_preserves_pending_work(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("""
            create table inbox_queue(event integer,version integer,batch text,primary key(event,version));
            insert into inbox_queue values(9,2,null);
            create table inbox_cursor(singleton integer primary key,event integer,receipt integer);
            insert into inbox_cursor values(1,9,2);
            create table inbox_batch(id text primary key,state text,tries integer default 0,
                sends integer default 0,message text default '',detail text default '');
            insert into inbox_batch(id,state,message) values('previous','outbox','pending');
            insert into inbox_batch(id,state,message) values('legacy','sent','undated');
        """)
        inbox.initialize(c)
        inbox.initialize(c)
        self.assertEqual(inbox.next_batch(c), "previous")
        reports = inbox._recent_reports(c)
        self.assertIn("[待补推] pending", reports)
        self.assertNotIn("undated", reports)
        self.assertEqual(c.execute("select sent_at,reviewed_all_open,message from inbox_batch where id='previous'").fetchone(),
                         (None, 0, "pending"))
        self.assertEqual(c.execute("select event,version,queued_at,suppressed from inbox_queue").fetchone(),
                         (9, 2, 0, 0))


class InboxSandboxTests(InboxFixture):
    """Real temporary files and SQLite connections, simulated clock and external calls."""

    def setUp(self):
        super().setUp()
        for name in ("session_history.sync_wechat", "alwayson.fire_due_timers",
                     "casebook.run_handoffs", "watch.deliver", "alwayson.maybe_remind_wechat_window",
                     "evolve_client.write_heartbeat"):
            self.replace(name)
        self.replace("watch.systems", return_value=[])
        self.replace("watch.workers", return_value=["paper"])
        self.replace("router_core.workers", return_value=["paper"])
        path = Path(self.c.execute("pragma database_list").fetchone()[2])
        self.assertEqual(path.resolve(), (self.root / "router.sqlite").resolve())
        service = sqlite3.connect(path)
        self.addCleanup(service.close)
        self.wakes = []

        def start_service(*args, **kwargs):
            self.wakes.append(self.clock.return_value)
            self.clock.return_value += 3
            inbox.initialize(service)
            inbox.run(service)

        def review(prompt, persona):
            self.clock.return_value += 45
            return "合并汇报", "normal", "test"

        def acknowledge(url, headers, payload, timeout):
            self.clock.return_value += 5
            self.ack_at = self.clock.return_value
            return {"status": "ok"}

        self.start.side_effect = start_service
        self.gemini.side_effect = review
        (self.root / "router-owner.json").write_text('{"User":"test-owner"}')
        self.replace("xiaor_config.resolve_path", return_value=self.root)
        self.replace("xiaor_config.get_wechat_api", return_value="mock://wechat")
        self.gateway = self.replace("inbox_review.read_json", side_effect=acknowledge)
        self.send.side_effect = self.send_to_gateway
        watch.run_watch(self.c)

    def assert_delivery_times(self, arrivals):
        self.start.assert_called_once()
        self.gemini.assert_called_once()
        self.send.assert_called_once_with("合并汇报")
        self.gateway.assert_called_once()
        self.assertEqual(self.gateway.call_args.args[2], {"to": "test-owner", "text": "合并汇报"})
        self.assertEqual(self.wakes, [self.now + 120])
        rows = self.c.execute(
            """select e.source,b.sends,b.sent_at from inbox_queue q
               join events e on e.id=q.event join inbox_batch b on b.id=q.batch
               where q.suppressed=0 and b.state='sent'"""
        ).fetchall()
        self.assertCountEqual([source for source, _, _ in rows], arrivals.keys())
        # The first receipt anchors debounce. Later arrivals may be sent sooner.
        first = min(arrivals.values())
        self.assertGreaterEqual(self.ack_at - first, 60)
        self.assertLessEqual(self.ack_at - first, 180)
        for source, sends, sent_at in rows:
            with self.subTest(source=source):
                self.assertEqual(sends, 1)
                self.assertEqual(sent_at, self.ack_at)
                self.assertGreaterEqual(sent_at, arrivals[source])
                self.assertLessEqual(sent_at - arrivals[source], 180)
        print(f"{self.id()} simulated {len(rows)} receipts, wake after "
              f"{self.wakes[0] - first}s, slowest gateway ack "
              f"{self.ack_at - first}s (required 60–180s)", flush=True)

    def test_sandbox_completion_to_confirmed_batch_with_minute_watch_ticks(self):
        # The first receipt just misses a poll. Another arrives during debounce.
        self.clock.return_value += 1
        arrived = self.clock.return_value
        job = self.job("survey")
        (job / "events.jsonl").write_text('{"type":"result","result":"摸底完成"}\n')
        (job / "exit").write_text("0")
        self.clock.return_value = self.now + 60
        watch.run_watch(self.c)
        self.start.assert_not_called()
        self.assertEqual(self.c.execute("select queued_at from inbox_queue").fetchone()[0],
                         self.now + 60)
        self.clock.return_value += 30
        mail_arrived = self.clock.return_value
        mailbox = self.root / "router/mailbox/inbox"
        mailbox.mkdir(parents=True)
        (mailbox / "new.msg").write_text("paper\tprogress\t初稿已提交")
        self.clock.return_value += 30
        watch.run_watch(self.c)
        self.assert_delivery_times({"job:survey": arrived, "mail:new.msg": mail_arrived})
        prompt = self.gemini.call_args.args[0]
        self.assertIn("摸底完成", prompt)
        self.assertIn("初稿已提交", prompt)
        self.assertEqual(self.c.execute("select count(*) from inbox_batch").fetchone()[0], 1)

    def test_sandbox_full_batch_behind_two_stale_batches_just_misses_poll(self):
        # Price in one second for each history read, including the pre-send check.
        def history():
            self.clock.return_value += 1
            return [self.message("paper 论文2摸底完成，已派初稿")]

        self.history.side_effect = history
        for index in range(24):
            self.event(f"mail:old-{index}", "论文2摸底完成，已停手等拍板。")
        # Arrive immediately after a minute poll. The last item joins at the
        # end of debounce without resetting the first receipt's clock.
        arrivals = {}
        for index in range(12):
            if index == 11:
                self.clock.return_value = self.now + 60
                watch.run_watch(self.c)
                self.start.assert_not_called()
                self.clock.return_value = self.now + 119
            source = f"worker:paper:new-{index}"
            arrivals[source] = self.clock.return_value
            self.event(source, f"新进展[{index}]")
        self.clock.return_value = self.now + 120
        watch.run_watch(self.c)
        self.assert_delivery_times(arrivals)
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertNotIn("停手等拍板", events)
        for index in range(12):
            self.assertIn(f"新进展[{index}]", events)
        self.assertEqual([tuple(row) for row in self.c.execute(
            "select state,sends from inbox_batch order by rowid"
        )], [("quiet", 0), ("quiet", 0), ("sent", 1)])
        self.assertEqual(self.c.execute(
            "select count(*) from inbox_queue where suppressed=1"
        ).fetchone()[0], 24)
