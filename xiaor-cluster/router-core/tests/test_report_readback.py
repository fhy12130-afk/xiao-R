"""Exercise local receipt recovery with both reviewers and the synchronous router."""
import contextvars
import json
import os
import subprocess
from unittest.mock import patch

import alwayson
import casebook
import inbox_review as inbox
import router_core
import worker_history

from tests.test_alwayson_recovery import plan
from tests.test_inbox_review import InboxFixture

QUESTION = "Token 计费准不准？"
DRAFT = "Token 计费实测明细因摘要截断暂未看到，先不下结论。建议再派工补测。"
DETAIL = "## Token 计费\n账单 327 个 Token，实测 327 个，一致。\n最长延迟 166s。"


class ReportReadbackTests(InboxFixture):
    def setUp(self):
        super().setUp()
        self.replace("router_core.ROOT", new=self.root)
        self.history.return_value = [self.message(QUESTION, role="user")]
        self.path = self.job("probe", reported=1) / "events.jsonl"

    def assert_details(self, text):
        self.assertIn("Token 计费", text)
        self.assertIn("账单 327", text)
        self.assertIn("166s", text)
        for forbidden in ("因摘要截断暂未看到", "补测", "重测", "PrivateFixture", "工具输出"):
            self.assertNotIn(forbidden, text)

    def ask_gemini(self, question, *responses):
        sessions = self.root / "sessions"
        identity = self.root / "identity.md"
        identity.write_text("test")
        self.start.side_effect = [subprocess.CompletedProcess([], 0, stdout=json.dumps(response))
                                  for response in responses]
        with patch.dict(os.environ, ROUTER_BACKEND="gemini"), \
                patch.multiple(router_core, SESSION_DIR=sessions, CONF=self.root,
                               PERSONA=identity, INSTRUCTIONS=identity), \
                patch("router_core.workers", return_value=[]), \
                patch("router_core.stickers.prompt_block", return_value=""), \
                patch("router_core.xc.list_mounted_skills", return_value=[]), \
                patch("alwayson._compact_context_pack", return_value=""), \
                patch("memory_index.auto_recall", return_value=""), \
                patch("session_history.label_auto"), \
                patch("alwayson._workspace_auto_commit"), \
                patch("router_core.guard_report_reply", wraps=router_core.guard_report_reply) as guard:
            reply = router_core.ask(self.c, "readback", question, "terminal")
        guard.assert_called_once()
        self.assertEqual(self.start.call_count, len(responses))
        transcript, = sessions.glob("*.jsonl")
        last = json.loads(transcript.read_text().splitlines()[-1])
        self.assertEqual(last["message"]["role"], "assistant")
        self.assertEqual(last["message"]["content"], reply)
        self.assertEqual(alwayson.fetch_turns(self.c, "readback")[-1][1], reply)
        self.assertEqual(alwayson.guard_stalled_reply(DRAFT, None), DRAFT)
        return reply

    def test_explicit_truncation_read_before_review_and_guarded_before_send(self):
        preview = {"summary": "测完了", "truncated": True, "report_path": str(self.path)}
        self.event("worker:paper:probe-result", json.dumps(preview, ensure_ascii=False))
        report = "测完了\n" + DETAIL + "\ncurl " + "-u user:PrivateFixture"
        self.path.write_text(json.dumps({"event": "result", "result": {"response": report}}))
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assert_details(prompt)
        index = next(line for line in prompt.splitlines() if line.startswith("回执索引 "))
        meta = json.loads(index.removeprefix("回执索引 "))
        self.assertIs(meta["truncated"], True)
        self.assertEqual(meta["report_path"], str(self.path.resolve()))
        self.assertIn({"line": 2, "title": "Token 计费"}, meta["sections"])
        self.send.assert_called_once()
        self.assert_details(self.send.call_args.args[0])
        self.assertEqual(self.c.execute("select message from inbox_batch").fetchone()[0],
                         self.send.call_args.args[0])

    def test_combined_question_reads_worker_and_raw_patrol_log_before_final_draft(self):
        preview = {"summary": "测完了", "truncated": True, "report_path": str(self.path)}
        event = self.event("worker:paper:probe-result", json.dumps(preview))
        self.path.write_text(json.dumps({"type": "result", "result": "测完了\n" + DETAIL}))
        alert = {"level": "error", "id": "probe-65", "summary": "接口探测失败"}
        (self.root / "patrol_history.jsonl").write_text(json.dumps(alert))
        logs = self.root / "router/logs"
        logs.mkdir(parents=True)
        (logs / "patrol.log").write_text("probe-65 请求 45s 超时\nprobe-650 请求 90s 超时\n")
        with patch.dict(os.environ, XIAOR_HOME=str(self.root), XIAOR_STATE_DIR=str(self.root)):
            reply = self.ask_gemini(f"E{event} {QUESTION} probe-65 为什么报错？",
                                    plan("", ("patrol_status", {})), plan(DRAFT + "告警原因不明。"))
        self.assert_details(self.start.call_args_list[0].kwargs["input"])
        self.assertIn("45s 超时", self.start.call_args.kwargs["input"])
        self.assert_details(reply)
        self.assertIn("45s 超时", reply)
        self.assertNotIn("90s", reply)
        self.assertNotIn("原因不明", reply)

    def test_followup_uses_prior_reference_but_current_dimension_for_long_report(self):
        event = self.event("job:probe", "测完了")
        self.path.write_text(json.dumps({"type": "result", "result": "GPU 占用 85%\n" + "尾" * 9000}))
        alwayson.persist_turns_safe(self.c, "readback", [("assistant", f"E{event} 测完了。")])
        reply = self.ask_gemini("GPU 明细呢？", plan("已核实。"))
        self.assertIn("GPU 占用 85%", self.start.call_args.kwargs["input"])
        self.assertIn("GPU 占用 85%", reply)

    def test_gemini_adapter_is_scoped_and_forwards_guard_arguments(self):
        def guard(reply, snapshot, extra, *, generated=True, option):
            return reply, snapshot, extra, generated, option

        def chat(nested=False):
            if nested:
                return alwayson.guard_stalled_reply("draft", None, 3, option="inner")
            inner = router_core._chat_with_report_check(str.upper, nested=True)
            self.assertEqual(inner, ("DRAFT", None, 3, True, "inner"))
            current = alwayson.guard_stalled_reply
            self.assertEqual(current("DRAFT", None, 4, option="outer"), ("draft", None, 4, True, "outer"))
            self.assertEqual(current("DRAFT", None, 4, generated=False, option="blocked")[0], "DRAFT")
            self.assertEqual(contextvars.Context().run(current, "DRAFT", None, 4, option="other")[0], "DRAFT")
            raise RuntimeError("offline")

        with patch.object(alwayson, "guard_stalled_reply", guard), patch.object(alwayson, "chat_with_gemini", chat):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                router_core._chat_with_report_check(str.lower)
            self.assertIs(alwayson.guard_stalled_reply, guard)

    def test_semicolon_split_deferrals_leave_factual_progress(self):
        for sep in ("；", ";"):
            with self.subTest(sep=sep):
                draft = f"已交付。摘要截断了{sep}目前未看到明细。建议再派工{sep}补测{sep}昨晚重测通过。"
                self.assertEqual(worker_history.strip_report_deferrals(draft), "已交付。昨晚重测通过。")

    def test_unmarked_incomplete_receipt_reaches_fallback_and_fills_missing_measurements(self):
        self.event("job:probe", "paper 任务 probe 结束。\n测完了")
        self.path.write_text(json.dumps({"type": "result", "result": "测完了\n" + DETAIL}))
        (self.root / "model.json").write_text(json.dumps({"model": "offline", "token": "local" + "-only"}))
        self.gemini.side_effect = RuntimeError("offline")
        self.claude.return_value = {
            "stop_reason": "tool_use", "content": [
                {"type": "tool_use", "name": "send_to_owner", "input": {"text": "paper 已测完。"}}
            ],
        }
        inbox.run(self.c)
        self.assert_details(self.gemini.call_args.args[0])
        self.assert_details(self.claude.call_args.kwargs["prompt"])
        self.assert_details(self.send.call_args.args[0])

    def test_watch_marker_and_codex_final_message_reach_router_before_answer(self):
        original = self.event("worker:paper:request", "请测一下计费")
        with self.c:
            self.c.execute("update jobs set origin=? where id='probe'", (f"event:{original}",))
        event = self.event("job:probe", f"paper 任务 probe 结束。\n摘要\n【摘要已截断】完整记录见 {self.path}")
        rows = [
            {"type": "item.completed", "item": {"type": "command_execution", "text": "工具输出"}},
            {"type": "item.completed", "item": {"type": "agent_message",
                                                "text": "摘要\n" + DETAIL + "\n" + "附录" * 5000}},
            {"type": "turn.completed"},
        ]
        self.path.write_text("\n".join(map(json.dumps, rows)))
        ref = f"E{event}"
        case = router_core.tool(self.c, "case_history", {"ref": ref}, "terminal", user_text=QUESTION)
        self.assert_details(case["reports"][0]["report"])
        reply = self.ask_gemini(f"查事件 #{original}，{QUESTION}", plan("", ("case_history", {"ref": ref})),
                                plan("摘要截断了。目前未看到详细数据。建议再派工补测。其余正常。"))
        self.assert_details(self.start.call_args_list[0].kwargs["input"])
        self.assertIn('"report_path"', self.start.call_args_list[1].kwargs["input"])
        self.assert_details(reply)
        self.assertIn("其余正常。", reply)
        self.assertNotIn("截断", reply)
        self.assertNotIn("未看到", reply)
        self.assertEqual(reply.count("账单 327"), 1)
        self.assertEqual(reply.count("166s"), 1)

    def test_only_explicit_events_and_current_exact_id_for_retired_workers(self):
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        event = self.event("job:probe", "旧摘要")
        with patch("router_core._event_reports") as read:
            for text in (f"查 #{event}", f"工单#{event} 明细", "#1 #4 #10 #109", f"KEY-E{event}"):
                self.assertEqual(router_core._referenced_reports(self.c, text), [])
            read.assert_not_called()
        for text in (f"事件#{event}", f"事件 #{event}", f"E{event}"):
            self.assertTrue(router_core._referenced_reports(self.c, text))
        for worker in ("overseer", "research-a", "train-submit", "obsidian-setup"):
            with self.c:
                self.c.execute("update events set worker=? where id=?", (worker, event))
            for question in ("耗时多少？", f"事件 #{event}", f"E{event}0"):
                self.assertEqual(router_core._referenced_reports(self.c, f"E{event}", question=question), [])
            self.assertFalse(router_core._referenced_reports(self.c, f"事件#{event}"))
            with patch("router_core.worker_receipt", return_value={"report_path": "old", "report": DETAIL}):
                reports = router_core._referenced_reports(self.c, f"E{event}", question=f"查E{event}明细")
                self.assertEqual(reports[0][0], f"E{event} {worker}")

    def test_case_insensitive_dimension_and_repeated_guard(self):
        reports = [("E1", "GPU 占用 85%"), ("paper", "GPU 占用 85%")]
        text = router_core.guard_report_reply("已完成。", reports, "GPU 多少？")
        self.assertEqual(text.count("GPU 占用 85%"), 1)
        self.assertEqual(router_core.guard_report_reply(text, reports, "GPU 多少？"), text)
        answered = "GPU 为 85%。"
        self.assertEqual(router_core.guard_report_reply(answered, reports, "gpu 多少？"), answered)

    def test_router_explains_worker_measurements_before_saving_reply(self):
        report = "#91 是南区分组下的主号。#91 0/2 满 37s 无首字超时。"
        with patch.object(router_core, "_referenced_reports", return_value=[("shop-ops", report)]):
            reply = self.ask_gemini("巡检怎么了？", plan("#91 掉样了。其余都正常。"))
        self.assertTrue(reply.startswith("南区分组下的 #91 主号"), reply)
        self.assertIn("2次采样均在37秒内没收到回复的第一个字，已超时", reply)
        self.assertNotIn("掉样", reply)
        self.assertTrue(reply.endswith("其余都正常。"))

    def test_claude_guard_preserves_completed_work_and_removes_split_deferrals(self):
        event = self.event("job:probe", "paper 任务 probe 结束。\n测完了")
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        (self.root / "model.json").write_text(json.dumps({"model": "offline", "token": "local" + "-only"}))
        progress = "补测已完成。建议保留重测结果。"
        draft = progress + "摘要截断了。\n目前未看到明细。建议再派工。补测一次。"
        result = {"content": [{"type": "text", "text": draft}]}
        with patch.dict(os.environ, ROUTER_BACKEND="claude"), \
                patch("router_core.CONF", self.root), \
                patch("router_core.stickers.prompt_block", return_value=""), \
                patch("router_core.xc.list_mounted_skills", return_value=[]), \
                patch("session_history.model_request", return_value=result) as request:
            reply = router_core.ask(self.c, "claude", f"E{event} {QUESTION}", "terminal")
        self.assert_details(request.call_args.kwargs["prompt"])
        self.assertIn(progress, reply)
        self.assertIn("账单 327", reply)
        self.assertIn("166s", reply)
        for phrase in ("截断", "未看到", "建议再派工", "补测一次"):
            self.assertNotIn(phrase, reply)
        self.assertEqual(alwayson.fetch_turns(self.c, "claude")[-1][1], reply)

    def test_patrol_tool_history_is_context_for_healthy_status(self):
        history = [{"id": "past", "level": "error", "diagnosis": "45s 超时"},
                   {"id": "recent", "level": "info", "summary": "健康"}]
        healthy = "目前巡检正常，没有报错或超时。"
        with patch("patrol._recent_history", return_value=history), patch("patrol._load_state", return_value={}):
            reply = self.ask_gemini("目前巡检有告警吗？", plan("", ("patrol_status", {})), plan(healthy))
        self.assertIn("45s 超时", self.start.call_args.kwargs["input"])
        self.assertEqual(reply, healthy)

    def test_patrol_tool_recovers_only_requested_diagnosis(self):
        history = [{"id": "probe-65", "level": "error", "diagnosis": "45s 超时"},
                   {"id": "probe-650", "level": "warn", "diagnosis": "92s 超时"}]
        with patch("patrol._recent_history", return_value=history), patch("patrol._load_state", return_value={}):
            reply = self.ask_gemini("probe-65 为什么报错？", plan("", ("patrol_status", {})),
                                    plan("原因不明。建议重测。"))
        self.assertIn("45s 超时", reply)
        for phrase in ("92s", "原因不明", "重测"):
            self.assertNotIn(phrase, reply)

    def test_stable_followup_uses_its_note_for_dedup_and_review(self):
        event = self.event("worker:paper:probe", "初次请求")
        self.gemini.return_value = ("", "normal", "quiet")
        inbox.run(self.c)
        self.gemini.reset_mock()
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        old = "论文第二阶段摸底完成"
        self.history.return_value = [self.message("paper " + old)]
        with self.c:
            casebook.receipt(self.c, event, 0, "notice", "paper", old)
            casebook.receipt(self.c, event, 0, "notice", "paper", "终稿已经交付")
        with patch("worker_history._job_result", wraps=worker_history._job_result) as read:
            inbox.run(self.c)
        read.assert_not_called()
        events = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertNotIn(old, events)
        self.assertNotIn("账单 327", events)
        self.assertIn("终稿已经交付", events)
        self.assertIn('"truncated": false', events)

    def test_complete_receipt_does_not_force_quotes_on_routine_summary(self):
        self.event("job:probe", "paper 任务 probe 结束。\n" + DETAIL)
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        self.history.return_value = []
        summary = "paper 已完成本次核对。"
        self.gemini.return_value = (summary, "normal", "offline")
        inbox.run(self.c)
        self.assertIn('"truncated": false', self.gemini.call_args.args[0])
        self.send.assert_called_once_with(summary)

    def test_followup_with_explicit_report_still_recovers_details(self):
        event = self.event("worker:paper:probe", "开始测量")
        self.gemini.return_value = ("", "normal", "quiet")
        inbox.run(self.c)
        self.path.write_text(json.dumps({"type": "result", "result": "旧任务耗时 98s"}))
        path = self.job("new", reported=1) / "events.jsonl"
        path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        note = json.dumps({"summary": "完成", "truncated": True, "report_path": str(path)})
        with self.c:
            casebook.receipt(self.c, event, 0, "done", "paper", note)
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        for text in (self.gemini.call_args.args[0], self.send.call_args.args[0]):
            self.assert_details(text)
            self.assertNotIn("98s", text)

    def test_job_followup_prefers_its_own_report_before_review(self):
        event = self.event("job:probe", "原任务已完成")
        self.gemini.return_value = ("", "normal", "quiet")
        inbox.run(self.c)
        self.path.write_text(json.dumps({"type": "result", "result": "旧任务耗时 98s"}))
        path = self.job("later", reported=1) / "events.jsonl"
        path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        note = json.dumps({"truncated": True, "summary": "新测量", "report_path": str(path)})
        with self.c:
            casebook.receipt(self.c, event, 0, "done", "paper", note)
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        self.send.assert_called_once()
        for text in (self.gemini.call_args.args[0], self.send.call_args.args[0]):
            self.assert_details(text)
            self.assertNotIn("98s", text)

    def test_invalid_job_followup_never_falls_back_to_original_or_other_worker(self):
        self.path.write_text(json.dumps({"type": "result", "result": "旧任务耗时 98s"}))
        other = self.job("other", worker="shop") / "events.jsonl"
        other.write_text(json.dumps({"type": "result", "result": DETAIL}))
        for hint in (str(other), "jobs/../jobs/probe/events.jsonl", "jobs/absent/events.jsonl"):
            with self.subTest(hint=hint):
                note = "新测量\n【摘要已截断】完整记录见 " + hint
                record = worker_history.receipt(self.c, self.root, "paper", "job:probe", note, followup=True)
                self.assertTrue(record["truncated"])
                self.assertFalse(record["report"])
                self.assertFalse(record["report_path"])

    def test_mail_followup_requires_nonempty_prefix_without_truncation_marker(self):
        path = self.root / "router/mailbox/inbox/measurement.msg"
        path.parent.mkdir(parents=True)
        path.write_text("paper\tnotice\t测完了\n" + DETAIL)
        for note in ("", " \n", "【摘要已截断】", "其他任务", '{"truncated":true}'):
            with self.subTest(note=note):
                record = worker_history.receipt(self.c, self.root, "paper", "mail:measurement.msg",
                                                note, followup=True)
                self.assertFalse(record["report"])
                self.assertFalse(record["report_path"])
        event = self.event("mail:measurement.msg", "初次通知")
        with self.c:
            casebook.receipt(self.c, event, 0, "notice", "paper", "测完了\n【摘要已截断】")
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        self.assert_details(self.gemini.call_args.args[0])
        self.assert_details(self.send.call_args.args[0])

    def test_archive_limit_skips_scan_without_guessing_from_a_partial_match(self):
        archive = self.root / "workers/paper/ctx/claude/projects/example/thread.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_text(json.dumps({"type": "assistant", "message": {"content": "报告\n" + DETAIL}}))
        note = f"报告\n【摘要已截断】完整记录见 {archive}"
        size = archive.stat().st_size
        with patch.object(worker_history, "_MAX_ARCHIVE_BYTES", size - 1), \
                patch.object(worker_history, "messages") as scan:
            record = worker_history.receipt(self.c, self.root, "paper", "job:probe", note, followup=True)
            scan.assert_not_called()
            self.assertFalse(record["report"])
        with patch.object(worker_history, "_MAX_ARCHIVE_BYTES", size):
            record = worker_history.receipt(self.c, self.root, "paper", "job:probe", note, followup=True)
            self.assert_details(record["report"])

    def test_split_archive_message_has_section_index_and_recovers_hidden_section(self):
        archive = self.root / "workers/paper/ctx/claude/projects/example/thread.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_text(json.dumps({"type": "assistant", "message": {"content": DETAIL + "\n" + "尾" * 6000}}))
        result = router_core.tool(self.c, "worker_conversation",
                                  {"worker": "paper", "session": "claude/thread"}, "terminal", user_text=QUESTION)
        self.assertEqual(len(result["messages"]), 5)
        self.assertNotIn("计费", "".join(item["text"] for item in result["messages"]))
        report, = result["reports"]
        self.assertTrue(report["truncated"])
        self.assertEqual(report["report_path"], str(archive))
        self.assertEqual(report["sections"][0]["title"], "Token 计费")
        self.assert_details(report["report"])

    def test_inbox_archive_hint_matches_assistant_prefix_not_last_or_user_message(self):
        archive = self.root / "workers/paper/ctx/codex/sessions/2026/thread.jsonl"
        archive.parent.mkdir(parents=True)
        turns = [("user", "本轮报告 用户原话"), ("assistant", "本轮报告\n" + DETAIL),
                 ("assistant", "其他任务 91s")]
        archive.write_text("\n".join(json.dumps({
            "type": "response_item", "payload": {"type": "message", "role": role, "content": text},
        }) for role, text in turns))
        self.event("worker:paper:summary", json.dumps({
            "truncated": True, "summary": "本轮报告", "report_path": str(archive),
        }))
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        for text in (self.gemini.call_args.args[0], self.send.call_args.args[0]):
            self.assert_details(text)
            self.assertNotIn("其他任务 91s", text)
            self.assertNotIn("本轮报告 用户原话", text)

    def test_deferred_draft_checked_again_when_local_result_arrives(self):
        self.event("job:probe", f"paper 任务 probe 结束。\n摘要\n【摘要已截断】完整记录见 {self.path}")
        self.blocked.return_value = True
        self.gemini.return_value = (DRAFT, "normal", "offline")
        inbox.run(self.c)
        self.send.assert_not_called()
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        self.blocked.return_value = False
        inbox.run(self.c)
        self.gemini.assert_called_once()
        self.assert_details(self.send.call_args.args[0])

    def test_mail_preview_dedup_does_not_hide_new_measurements(self):
        mailbox = self.root / "router/mailbox/inbox"
        mailbox.mkdir(parents=True)
        preview = "论文评估完成，五例数据均已回收。"
        (mailbox / "evaluation.msg").write_text("paper\tnotice\t" + preview + "\n## 显存峰值\n17.2 GB")
        self.history.return_value = [self.message("paper " + preview), self.message("显存峰值多少？", role="user")]
        self.event("mail:evaluation.msg", preview)
        self.gemini.return_value = ("表格被截断，暂未看到峰值。" + "前" * 590, "normal", "offline")
        inbox.run(self.c)
        self.assertIn("17.2 GB", self.gemini.call_args.args[0])
        text = self.send.call_args.args[0]
        self.assertIn("显存峰值", text)
        self.assertIn("17.2 GB", text)
        self.assertNotIn("截断", text)
        self.assertLessEqual(len(text.encode()), 1800)
        self.assertIn("paper", text)
        self.assertTrue(text.endswith("前" * 590))
        self.assertEqual(self.c.execute("select message from inbox_batch").fetchone()[0], text)

    def test_symlink_root_accepts_both_prefixes_but_rejects_linked_children_and_traversal(self):
        data = self.root / "data"
        root = self.root / "alias"
        job = data / "jobs/probe/events.jsonl"
        job.parent.mkdir(parents=True)
        job.write_text(json.dumps({"type": "result", "result": DETAIL}))
        archive = data / "workers/paper/ctx/codex/sessions/2026/thread.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_text(json.dumps({"type": "assistant", "message": {"content": DETAIL}}))
        root.symlink_to(data, target_is_directory=True)

        def read(hint, worker="paper"):
            note = f"## Token 计费\n【摘要已截断】完整记录见 {hint}"
            return worker_history.receipt(self.c, root, worker, f"worker:{worker}:summary", note)

        for path in (job, archive):
            relative = path.relative_to(data)
            for hint in (relative, root / relative, path.resolve()):
                with self.subTest(hint=hint):
                    record = read(hint)
                    self.assertEqual(record["report"], DETAIL)
                    self.assertEqual(record["report_path"], str(path.resolve()))
                with self.subTest(hint=hint, worker="shop"):
                    record = read(hint, worker="shop")
                    self.assertFalse(record["report"])
                    self.assertFalse(record["report_path"])

        sessions = root / "workers/paper/ctx/codex/sessions"
        (sessions / "linked").symlink_to(archive.parent, target_is_directory=True)
        (sessions / "linked.jsonl").symlink_to(archive)
        for hint in (sessions / "linked/thread.jsonl", sessions / "linked.jsonl",
                     sessions / "2026/../2026/thread.jsonl"):
            with self.subTest(hint=hint):
                record = read(hint)
                self.assertFalse(record["report"])
                self.assertFalse(record["report_path"])

    def test_no_cross_worker_or_symlink_read_and_no_stale_turn(self):
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        marker = f"【摘要已截断】完整记录见 {self.path}"
        self.assertFalse(worker_history.receipt(self.c, self.root, "other", "worker:other:key", marker)["report"])
        with self.path.open("a") as stream:
            stream.write('\n{"type":"turn.started"}\n')
        self.assertFalse(worker_history.receipt(self.c, self.root, "paper", "job:probe", marker)["report"])
        external = self.root / "unrelated"
        external.write_text(json.dumps({"type": "result", "result": DETAIL}))
        self.path.unlink()
        self.path.symlink_to(external)
        self.event("job:probe", marker)
        self.gemini.return_value = ("", "normal", "quiet")
        inbox.run(self.c)
        self.assertNotIn("账单 327", self.gemini.call_args.args[0])
        self.send.assert_not_called()

    def test_shop_ops_hash_ids_do_not_match_old_events_while_explicit_e_id_still_works(self):
        self.path.write_text(json.dumps({"type": "result", "result": DETAIL}))
        path103 = self.job("probe103", reported=1) / "events.jsonl"
        path103.write_text(json.dumps({"type": "result", "result": DETAIL}))
        with self.c:
            # Force event IDs 10 and 103 to exist as historical closed events with distinct sources.
            self.c.execute(
                "insert or replace into events(id,source,worker,body,status) values(?,?,?,?,?)",
                (10, "job:probe", "paper", "旧事件10摘要", "closed"),
            )
            self.c.execute(
                "insert or replace into events(id,source,worker,body,status) values(?,?,?,?,?)",
                (103, "job:probe103", "paper", "旧事件103摘要", "closed"),
            )

        shop_msg = (
            "帮我让 shop-ops 查一下分组「ccmax反代pro」(#10, anthropic, 1.35x) "
            "和账号「测试账号」(#103) 以及渠道 #108、#65 的计费和延迟。"
        )
        self.assertEqual(router_core._referenced_reports(self.c, shop_msg), [])
        self.assertEqual(router_core._referenced_reports(self.c, "让 shop-ops 查 #103 的计费"), [])

        # Follow-up question after an assistant reply citing shop-ops #10/#103 must not inject E10/E103.
        alwayson.persist_turns_safe(
            self.c,
            "readback",
            [("assistant", "已派 shop-ops 排查分组「ccmax反代pro」(#10) 下账号「foo」(#103) 的计费。")],
        )
        reply = self.ask_gemini("计费准不准？", plan("还在查，出结果我告诉你。"))
        self.assertNotIn("E10", reply)
        self.assertNotIn("E103", reply)
        self.assertNotIn("账单 327", reply)

        # Explicit E10 alongside shop-ops (#103) matches only E10.
        mixed = "对照 E10 的数据，再看分组「ccmax反代pro」(#10) / 账号「foo」(#103) 计费。"
        matched = router_core._referenced_reports(self.c, mixed)
        labels = [label for label, _ in matched]
        self.assertEqual(labels, ["E10 paper"])
