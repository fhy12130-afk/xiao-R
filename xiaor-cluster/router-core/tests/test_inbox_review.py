"""Exercise inbox delivery and watch ticks without the gateway or service manager.

Run the isolated delivery checks separately with
python3 -m unittest -v tests.test_inbox_review.InboxSandboxTests
"""

from datetime import datetime, timezone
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
import router_core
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

        (self.root / "model.json").write_text('{"token":"test","model":"test"}')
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
        (self.root / "model.json").write_text('{"token":"test","model":"test"}')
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
        (self.root / "model.json").write_text('{"token":"test","model":"test"}')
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
