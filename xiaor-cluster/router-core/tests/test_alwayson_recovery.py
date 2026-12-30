"""Exercise Gemini recovery with local log fixtures and no real backends."""
import inspect
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import alwayson
import mobile
import router_core

OLD_RECHECK_QUESTION = "你让我先查一眼现状再继续好不好？"


def plan(reply="", *actions):
    return {"ok": True, "data": {
        "mode": "act" if actions else "reply",
        "reply": reply,
        "actions": [{"tool": name, "args_json": json.dumps(args)} for name, args in actions],
        "need_followup": bool(actions) and not reply,
    }}


class GeminiRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "run.ndjson"
        self.log.write_text(
            '{"tool":"old-command"}\n' + "x" * 40000 + "\n"
            '{"type":"tool_result","tool_name":"save_report","status":"success"}\n'
            '{"type":"tool_use","tool_name":"Bash","parameters":'
            '{"CommandLine":"patrol-dubias --token secret-value"}}\n'
            '{"type":"error","reason":"tool stalled after 1200s"}\n',
            encoding="utf-8",
        )
        self.abort = {"ok": False, "status": "stalled", "log": str(self.log)}
        self.tool = Mock(return_value="最近一次巡检已完成")
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("create table confirmed_facts(id integer primary key, source text, quote text)")
        self.events = []
        self.state = {}
        self.text = "核对巡检结果，确认报告已生成"
        for target, kwargs in (
            ("alwayson.AGY_LOGS", {"new": []}),
            ("alwayson.ROUTER_WORKSPACE", {"new": tmp.name}),
            ("alwayson._compact_context_pack", {"return_value": "旧快照"}),
            ("memory_index.auto_recall", {"return_value": ""}),
            ("session_history.append", {}),
            ("session_history.label_auto", {}),
            ("alwayson._workspace_auto_commit", {}),
            ("alwayson.persist_turns_safe", {}),
            ("alwayson.live_state", {"side_effect": self.snapshot}),
            ("alwayson.subprocess.run", {"side_effect": self.run_backend}),
        ):
            change = patch(target, **kwargs)
            change.start()
            self.addCleanup(change.stop)

    def snapshot(self, scope, fresh):
        self.events.append(("snapshot", scope, fresh))
        return "任务 T45 已生成报告"

    def run_backend(self, cmd, *, input, **kwargs):
        self.events.append(("agy", cmd, input))
        item = next(self.responses)
        if isinstance(item, Exception):
            raise item
        output = item if isinstance(item, str) else json.dumps(item)
        return subprocess.CompletedProcess(cmd, 0, stdout=output + "\n", stderr="")

    def invoke(self, *, long=False, origin="wechat", review=None, interject_ctx=None):
        return alwayson.chat_with_gemini(
            self.db, "self-45" if long else "chat", self.text, origin, sysmsg="test",
            messages=[{"role": "user", "content": self.text}], review=review,
            available_tools=[{"name": name} for name in
                             ("patrol_status", "report", "assign", "set_timer", "self_task", "record_fact", "memory_write",
                              "propose_evolve", "phone_decisions", "remember", "revise_memory", "forget_memory")],
            tool_fn=self.tool, workers_list=[], long=long, turn_state=self.state,
            interject_ctx=interject_ctx,
        )

    def chat(self, *responses, **kwargs):
        self.responses = iter(responses)
        reply = self.invoke(**kwargs)
        self.assertEqual(alwayson.subprocess.run.call_count, len(responses))
        alwayson.persist_turns_safe.assert_called_once()
        turns = alwayson.persist_turns_safe.call_args.args[2]
        self.assertEqual([row[1] for row in turns], [self.state.get("text", self.text), reply])
        return reply

    def test_chat_with_gemini_has_no_hardcoded_recheck_question(self):
        self.assertNotIn(OLD_RECHECK_QUESTION, inspect.getsource(alwayson.chat_with_gemini))

    def test_abort_summary_uses_log_tail_and_ignores_commands_in_output(self):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write('{"stdout":"Bash: fake-command", "stderr":"timeout fake-reason"}\n')
            stream.write('{"output":{"tool":"fake-tool"},"result":{"reason":"fake-result"}}\n')
        got = alwayson._agy_abort_summary(self.abort)
        self.assertEqual(got["status"], "stalled")
        self.assertEqual(got["中止原因"], "工具卡住，tool stalled after 1200s")
        self.assertEqual(got["日志中最近成功的工具"], "save_report")
        self.assertIn("Bash", got["最后调用"])
        self.assertIn("patrol-dubias", got["最后调用"])
        self.assertNotIn("secret-value", got["最后调用"])

    def test_abort_summary_ignores_partial_first_line_and_symlinks(self):
        self.log.write_text('{"stdout":"' + "x" * 40000 + ' Bash: fake-command timeout"}\n',
                            encoding="utf-8")
        no_call = {"status": "stalled", "最后调用": "日志未记录具体命令", "中止原因": "工具卡住"}
        self.assertEqual(alwayson._agy_abort_summary(self.abort), no_call)
        self.log.write_text("Bash: private-command\n", encoding="utf-8")
        link = self.log.with_name("link")
        link.symlink_to(self.log)
        self.assertEqual(alwayson._agy_abort_summary(dict(self.abort, log=str(link))), no_call)

    def test_stalled_selftask_refreshes_before_continuing(self):
        done = "已核对巡检记录，报告已生成。"
        reply = self.chat(self.abort, dict(plan(done), log="recovery.log"), long=True)
        self.assertEqual(reply, done)
        first, snapshot, retry = self.events
        self.assertIn("router-selftask", first[1])
        self.assertEqual(snapshot, ("snapshot", "all", True))
        self.assertIn("selftask", retry[1])
        self.assertIn("--no-tools", retry[1])
        self.assertNotIn("--exec-settings", retry[1])
        self.assertEqual(retry[1][retry[1].index("--timeout") + 1], "300")
        self.assertNotIn("-1", retry[1])
        for phrase in ("自动续查 1/1", "只读", "禁止从头重跑", "Bash", "patrol-dubias",
                       "1200s", "任务 T45 已生成报告", "最近一次巡检已完成"):
            self.assertIn(phrase, retry[2])
        for phrase in ("old-command", "secret-value", "全权自主执行", "- assign("):
            self.assertNotIn(phrase, retry[2])
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1], "patrol_status")
        self.assertEqual([row["log"] for row in alwayson.AGY_LOGS], [str(self.log), "recovery.log"])

    def test_timeout_chat_continues_with_read_then_plain_synthesis(self):
        self.tool.return_value = "报告版本 42"
        reply = self.chat(
            {"status": "timeout", "log": str(self.log.parent / "missing"), "error": "超时 300s"},
            plan("", ("report", {"name": "patrol"})),
            {"ok": True, "text": "已查到版本 42。"},
        )
        self.assertEqual(reply, "已查到版本 42。")
        first, snapshot, retry, synthesis = self.events
        self.assertIn("router-chat", first[1])
        self.assertEqual(snapshot, ("snapshot", "all", True))
        self.assertIn("interactive", retry[1])
        self.assertIn("超时 300s", retry[2])
        self.assertIn("--no-tools", retry[1])
        self.assertEqual(self.tool.call_args.args[1:3], ("report", {"name": "patrol"}))
        self.tool.assert_called_once()
        self.assertIn("router-chat-synth", synthesis[1])
        self.assertIn("--no-tools", synthesis[1])
        self.assertIn("报告版本 42", synthesis[2])

    def test_loop_in_ordinary_chat_checks_state_once_without_replaying_bash(self):
        done = "已核查 T45，报告已生成。"
        reply = self.chat(
            {"status": "loop", "last_tool": "Bash", "last_command": "build-report T45",
             "had_side_effect_tool": True},
            plan(done),
        )
        self.assertEqual(reply, done)
        first, snapshot, retry = self.events
        self.assertIn("router-chat", first[1])
        self.assertEqual(snapshot, ("snapshot", "all", True))
        self.assertIn("interactive", retry[1])
        self.assertIn("--no-tools", retry[1])
        self.assertNotIn("--exec-settings", retry[1])
        self.assertEqual(retry[1][retry[1].index("--timeout") + 1], "300")
        for evidence in ("自动续查 1/1", "检测到循环", "Bash build-report T45", "任务 T45 已生成报告"):
            self.assertIn(evidence, retry[2])
        self.tool.assert_not_called()
        self.assertTrue(self.state["mutated"])

    def test_selftask_second_failure_reports_progress_without_asking_to_recheck(self):
        self.tool.side_effect = OSError("unavailable")
        reply = self.chat(self.abort, {"status": "timeout", "error": "核查等待 300s 超时"}, long=True)
        alwayson.live_state.assert_called_once_with("all", fresh=True)
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1], "patrol_status")
        for detail in ("已查明的进度", "save_report", "任务 T45 已生成报告", "巡检记录读取失败",
                       "卡点", "patrol-dubias", "1200s", "核查等待 300s 超时"):
            self.assertIn(detail, reply)
        self.assertNotIn(OLD_RECHECK_QUESTION, reply)
        self.assertNotRegex(reply, r"[?？]|好不好|先查一眼")
        self.assertNotIn("secret-value", reply)
        self.assertTrue(self.state["mutated"])

    def test_ordinary_chat_timeout_then_stall_reports_verified_progress_and_blocker(self):
        reply = self.chat(
            {"status": "timeout", "last_tool": "Bash", "last_command": "build-report T45",
             "error": "等待 300s", "had_side_effect_tool": True},
            {"status": "stalled", "reason": "报告索引未响应"},
        )
        first, snapshot, retry = self.events
        self.assertIn("router-chat", first[1])
        self.assertEqual(snapshot, ("snapshot", "all", True))
        self.assertIn("--no-tools", retry[1])
        self.assertNotIn("--exec-settings", retry[1])
        for detail in ("已查明的进度", "任务 T45 已生成报告", "卡点", "Bash build-report T45",
                       "等待超时", "300s", "工具卡住", "报告索引未响应"):
            self.assertIn(detail, reply)
        self.assertNotRegex(reply, r"[?？]|好不好|先查一眼|已处理完成")
        self.assertTrue(self.state["mutated"])
        self.assertTrue(self.state["gemini_recovery_used"])
        self.tool.assert_not_called()
        self.assertEqual(self.invoke(long=True, origin="self"), reply)
        self.assertEqual(alwayson.subprocess.run.call_count, 2)
        alwayson.persist_turns_safe.assert_called_once()

    def test_stall_rejects_explicit_bash_replay_and_keeps_snapshot_on_failed_patrol(self):
        self.tool.return_value = {"ok": False, "error": "internal details"}
        reply = self.chat(self.abort, plan("已重新执行", ("Bash", {"command": "patrol-dubias"})))
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1], "patrol_status")
        self.assertIn("--no-tools", self.events[-1][1])
        self.assertIn("任务 T45 已生成报告", reply)
        self.assertIn("巡检记录读取失败", reply)
        self.assertIn("未执行", reply)
        self.assertNotIn("internal details", reply)
        self.assertNotIn("已重新执行", reply)

    def test_last_hop_stall_then_timeout_reports_dispatch_and_blocker(self):
        self.tool.side_effect = ["已派工 20261220-184736-abc", "巡检尚未完成"]
        reply = self.chat(
            plan("", ("assign", {"worker": "w", "task": "检查"})),
            self.abort, {"status": "timeout", "error": "核查等待 300s 超时"},
        )
        self.assertEqual([call.args[1] for call in self.tool.call_args_list], ["assign", "patrol_status"])
        self.assertIn("20261220-184736-abc", self.events[-1][2])
        for fact in ("20261220-184736-abc", "巡检尚未完成", "save_report", "patrol-dubias", "1200s", "300s"):
            self.assertIn(fact, reply)
        self.assertNotIn("secret-value", reply)
        self.assertNotIn(OLD_RECHECK_QUESTION, reply)
        self.assertNotIn("好不好", reply)
        self.assertTrue(self.state["mutated"])
        alwayson.live_state.assert_called_once_with("all", fresh=True)

    def test_loop_cannot_replay_timer_even_if_model_claims_success(self):
        timer = ("set_timer", {"when": "+30m", "note": "巡检"})
        self.tool.return_value = {"id": 73, "due_at": "10:30"}
        reply = self.chat(plan("", timer), {"status": "loop"}, plan("又设好了", timer), long=True)
        self.tool.assert_called_once()
        self.assertIn("10:30", reply)
        self.assertIn("循环", reply)
        self.assertIn("未执行", reply)
        self.assertNotIn("又设好了", reply)

    def test_chat_loop_cannot_enqueue_the_same_background_task_twice(self):
        task = ("self_task", {"task": "生成巡检报告"})
        self.tool.return_value = "后台任务 T73 已入队"
        reply = self.chat(plan("", task), {"status": "loop"}, plan("又创建了 T74", task))
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1:3], task)
        self.assertNotIn("- self_task(", self.events[-1][2])
        self.assertIn("后台任务 T73 已入队", reply)
        self.assertIn("检测到循环", reply)
        self.assertIn("未执行", reply)
        self.assertNotIn("T74", reply)
        self.assertNotIn(OLD_RECHECK_QUESTION, reply)

    def test_timeout_rejects_entire_recovery_batch_with_repeated_dispatch(self):
        dispatch = ("assign", {"worker": "w", "task": "检查"})
        self.tool.return_value = "已派工 20261220-184736-abc"
        reply = self.chat(
            plan("", dispatch), {"status": "timeout"},
            plan("已重新派工", ("report", {"name": "patrol"}), dispatch),
        )
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1:3], dispatch)
        self.assertIn("20261220-184736-abc", reply)
        self.assertIn("等待超时", reply)
        self.assertIn("未执行", reply)
        self.assertNotIn("已重新派工", reply)
        self.assertTrue(self.state["mutated"])

    def test_no_router_receipts_never_fall_back_on_recovery_failure(self):
        for failure in ({"status": "stalled"}, {"status": "loop"}, {"status": "timeout"},
                        {"status": "busy"}, "not JSON", OSError("unavailable"), plan()):
            with self.subTest(failure=failure):
                alwayson.subprocess.run.reset_mock()
                alwayson.persist_turns_safe.reset_mock()
                self.state.clear()
                reply = self.chat({"status": "timeout", "last_command": "build-report"}, failure)
                self.assertTrue(self.state["mutated"])
                self.assertIn("任务 T45 已生成报告", reply)
                self.assertIn("build-report", reply)
                self.assertIn("卡点", reply)
                self.assertNotIn("好不好", reply)
                self.assertNotIn("已处理完成", reply)
                self.tool.assert_not_called()

    def test_synthesis_abort_gets_one_recovery_with_both_receipts(self):
        self.tool.side_effect = ["第一份报告", "第二份报告"]
        query = plan("", ("report", {"name": "patrol"}))
        reply = self.chat(query, query, {"status": "loop"}, plan("两份已核对"))
        self.assertEqual(reply, "两份已核对")
        self.assertIn("router-chat-synth", self.events[2][1])
        self.assertIn("第一份报告", self.events[-1][2])
        self.assertIn("第二份报告", self.events[-1][2])
        self.assertEqual(self.tool.call_count, 2)

    def test_failed_summary_of_recovery_results_cannot_restart_recovery(self):
        self.tool.return_value = "已完成 4 项"
        reply = self.chat({"status": "loop"}, plan("", ("report", {})), {"status": "timeout"})
        self.assertIn("已完成 4 项", reply)
        self.assertIn("超时", reply)
        alwayson.live_state.assert_called_once()

    def test_safe_remaining_fact_is_recorded_once(self):
        args = {"subject": "巡检", "quote": "确认报告已生成"}
        self.tool.return_value = "F31"
        reply = self.chat({"status": "timeout"}, plan("已登记报告状态", ("record_fact", args)))
        self.assertEqual(reply, "已登记报告状态")
        self.tool.assert_called_once()
        self.assertEqual(self.tool.call_args.args[1:3], ("record_fact", args))

    def test_fact_already_present_is_not_written_again(self):
        self.db.execute("insert into confirmed_facts values (31,'wechat/chat','确认报告已生成')")
        args = {"subject": "巡检", "quote": "确认报告已生成"}
        reply = self.chat({"status": "loop"}, plan("", ("record_fact", args)),
                          {"ok": True, "text": "已核实 F31，无需重复登记。"})
        self.tool.assert_not_called()
        self.assertIn("F31", self.events[-1][2])
        self.assertIn("F31", reply)

    def test_unverified_fact_is_not_written(self):
        args = {"subject": "巡检", "quote": "未经确认的内容"}
        reply = self.chat({"status": "stalled"}, plan("已登记", ("record_fact", args)))
        self.assertIn("未找到用户确认的原话", reply)
        self.tool.assert_not_called()

    def test_second_failure_with_interjections_cannot_refresh_retry_budget(self):
        ctx = {"max_rounds": 3, "peek": Mock(side_effect=[False, False, True]), "drain": Mock()}
        reply = self.chat({"status": "loop"}, {"status": "timeout"}, interject_ctx=ctx)
        self.assertIn("循环", reply)
        self.assertIn("超时", reply)
        ctx["drain"].assert_not_called()

    def test_preemption_and_merged_interjection_do_not_restart_interrupted_recovery(self):
        ctx = {"max_rounds": 4, "peek": Mock(side_effect=[False, False, True]),
               "drain": Mock(side_effect=["补查 T45", "只看报告"])}
        reply = self.chat({"status": "interrupted"}, {"status": "timeout"},
                          {"status": "interrupted"}, interject_ctx=ctx)
        self.assertEqual([call.args[0] for call in ctx["drain"].call_args_list], ["preempt", "pre_hop"])
        self.assertEqual(self.state["text"], self.text + "\n\n补查 T45\n\n只看报告")
        self.assertIn("只看报告", self.events[-1][2])
        self.assertIn("任务 T45 已生成报告", reply)
        self.assertIn("卡点", reply)
        self.assertIn("等待超时", reply)
        self.assertIn("interrupted", reply)
        self.assertEqual(sum("自动续查 1/1" in event[2] for event in self.events if event[0] == "agy"), 1)
        alwayson.live_state.assert_called_once_with("all", fresh=True)
        self.tool.assert_not_called()

    def test_reentry_during_snapshot_and_after_success_shares_one_attempt_until_next_turn(self):
        observed = []

        def reenter(scope, fresh):
            observed.append((self.state.get("gemini_recovery_used"), self.invoke(long=True, origin="self")))
            return self.snapshot(scope, fresh)

        alwayson.live_state.side_effect = reenter
        reply = self.chat({"status": "timeout"}, plan("已核对 T45"))
        self.assertEqual(reply, "已核对 T45")
        self.assertEqual(observed, [(True, "本轮仍在处理中，未重复执行。")])
        self.assertEqual(self.invoke(origin="terminal"), reply)
        self.assertEqual(alwayson.subprocess.run.call_count, 2)
        alwayson.live_state.assert_called_once_with("all", fresh=True)
        alwayson.persist_turns_safe.assert_called_once()
        alwayson._workspace_auto_commit.assert_called_once()

        # 同一会话收到新一条输入时 router_core 会创建新的 turn_state。
        self.state = {}
        alwayson.live_state.side_effect = self.snapshot
        self.responses = iter([{"status": "stalled"}, plan("本轮也已核对")])
        self.assertEqual(self.invoke(), "本轮也已核对")
        self.assertEqual(alwayson.subprocess.run.call_count, 4)
        self.assertEqual(alwayson.live_state.call_count, 2)
        self.assertEqual(alwayson.persist_turns_safe.call_count, 2)

    def test_force_during_snapshot_stops_patrol_and_reentry_even_if_signal_clears(self):
        signals = iter([True])
        ctx = {"peek": Mock(return_value=False),
               "force_triggered": lambda: alwayson.live_state.called and next(signals, False)}
        reply = self.chat(self.abort, interject_ctx=ctx)
        self.assertIn("打断", reply)
        self.assertTrue(self.state["mutated"])
        self.assertEqual(self.invoke(), reply)
        alwayson.subprocess.run.assert_called_once()
        alwayson.live_state.assert_called_once_with("all", fresh=True)
        alwayson.persist_turns_safe.assert_called_once()
        self.tool.assert_not_called()

    def test_force_interrupt_overrides_successful_recovery_plan_with_pending_write(self):
        args = {"subject": "巡检", "quote": "确认报告已生成"}
        stale = dict(plan("已登记", ("record_fact", args)), status="force_interrupted")
        reply = self.chat({"status": "timeout"}, stale)
        self.assertIn("打断", reply)
        self.assertNotIn("已登记", reply)
        self.assertEqual(self.invoke(), reply)
        self.assertEqual(alwayson.subprocess.run.call_count, 2)
        self.tool.assert_not_called()

    def test_interrupted_synthesis_ignores_stale_success_and_cannot_restart_recovery(self):
        self.tool.return_value = "T45 已完成 4 项"
        reply = self.chat({"status": "loop"}, plan("", ("report", {})),
                          {"status": "interrupted", "ok": True, "text": "全部完成"})
        self.assertNotIn("全部完成", reply)
        self.assertIn("T45 已完成 4 项", reply)
        self.assertIn("卡点", reply)
        self.assertIn("interrupted", reply)
        self.assertEqual(self.invoke(long=True), reply)
        self.assertEqual(alwayson.subprocess.run.call_count, 3)
        alwayson.live_state.assert_called_once()
        self.tool.assert_called_once()

    def test_force_during_fact_check_prevents_write_and_reentry(self):
        queries = []
        self.db.set_trace_callback(queries.append)
        ctx = {"peek": Mock(return_value=False), "force_triggered": lambda: bool(queries)}
        args = {"subject": "巡检", "quote": "确认报告已生成"}
        reply = self.chat({"status": "timeout"}, plan("已登记", ("record_fact", args)), interject_ctx=ctx)
        self.assertIn("confirmed_facts", queries[0])
        self.assertIn("打断", reply)
        self.assertNotIn("已登记", reply)
        self.assertEqual(self.invoke(), reply)
        self.assertEqual(alwayson.subprocess.run.call_count, 2)
        self.tool.assert_not_called()

    def test_check_failure_distinguishes_unknown_progress_from_completion(self):
        alwayson.live_state.side_effect = OSError("missing")
        reply = self.chat({"status": "timeout"}, {"status": "stalled"})
        self.assertIn("实况读取失败", reply)
        self.assertIn("没有收到可确认完成的工具回执", reply)
        self.assertIn("工具卡住", reply)

    def test_review_cannot_write_during_recovery(self):
        reply = self.chat({"status": "timeout"}, plan("已登记", ("record_fact", {})), review={})
        self.assertIn("未执行", reply)
        self.tool.assert_not_called()
        alwayson._workspace_auto_commit.assert_not_called()
        for kind, cmd, _ in self.events:
            if kind == "agy":
                self.assertIn("--no-tools", cmd)

    def test_force_interrupt_ends_recovery(self):
        reply = self.chat({"status": "stalled"}, {"status": "force_interrupted"})
        self.assertIn("打断", reply)
        self.assertTrue(self.state["mutated"])
        self.tool.assert_not_called()

    def test_unrelated_preflight_failure_keeps_existing_fallback(self):
        with self.assertRaisesRegex(RuntimeError, "preflight busy"):
            self.chat({"status": "busy", "preflight": True})
        alwayson.live_state.assert_not_called()
        self.assertFalse(self.state.get("mutated"))
        self.assertFalse(self.state.get("gemini_recovery_used"))
        self.assertFalse(self.state.get("gemini_active"))

    def test_read_only_shell_interrupted_keeps_both_toolsets(self):
        ctx = {"peek": lambda: False, "drain": Mock(return_value="选a")}
        self.chat(
            {"status": "interrupted", "had_side_effect_tool": False},
            plan("已交办", ("assign", {"worker": "demo", "task": "先列清单等确认"})),
            interject_ctx=ctx,
        )
        ctx["drain"].assert_called_once_with("preempt")
        _, cmd, prompt = self.events[-1]
        self.assertIn("--exec-settings", cmd)
        self.assertNotIn("--no-tools", cmd)
        self.assertIn("- assign(", prompt)
        self.assertIn("选a", self.tool.call_args.args[-1])
        self.assertFalse(self.state.get("gemini_recovery_used"))

    def test_native_mutation_interrupted_allows_new_writes_and_rejects_duplicates(self):
        ctx = {"peek": lambda: False, "drain": Mock(return_value="选a")}
        self.chat(
            {"status": "interrupted", "had_side_effect_tool": True,
             "completed_tools": [{"name": "run_command", "detail": "ssh hpc-me bjobs", "status": "DONE"}]},
            plan("", ("assign", {"worker": "demo", "task": "先列清单等确认"}),
                 ("memory_write", {"text": "A"}), ("set_timer", {"note": "A", "when": "+1h"}),
                 ("assign", {"worker": "demo", "task": "重复工单"}),
                 ("set_timer", {"when": "+1h", "note": "A"})),
            plan("已按选项办理"),
            interject_ctx=ctx,
        )
        ctx["drain"].assert_called_once_with("preempt")
        self.assertTrue(self.state["mutated"])
        self.assertFalse(self.state.get("gemini_recovery_used"))
        self.assertEqual([call.args[1] for call in self.tool.call_args_list], ["assign", "memory_write", "set_timer"])
        for _, cmd, prompt in self.events[1:]:
            self.assertIn("--exec-settings", cmd)
            self.assertNotIn("--no-tools", cmd)
            self.assertIn("- assign(", prompt)
            self.assertIn("本轮前序跳已执行过的终端/文件工具记录", prompt)
            self.assertIn("ssh hpc-me bjobs", prompt)
            self.assertIn("选a", prompt)
        self.assertIn("防重保护", self.events[-1][2])
        self.assertIn("相同的 set_timer", self.events[-1][2])
        self.assertIn("已向 demo", self.events[-1][2])

    def test_router_writes_without_native_mutation_only_block_duplicate_across_hops(self):
        ctx = {"peek": lambda: False, "drain": Mock(return_value="另记一条")}
        self.chat(plan("", ("memory_write", {"text": "A"})),
                  {"status": "interrupted"},
                  plan("", ("memory_write", {"text": "A"}), ("memory_write", {"text": "B"})),
                  plan("已记录"), interject_ctx=ctx)
        self.assertIn("--exec-settings", self.events[2][1])
        self.assertEqual([call.args[2]["text"] for call in self.tool.call_args_list], ["A", "B"])
        self.assertIn("相同的 memory_write", self.events[-1][2])

    def test_phone_decision_then_interjected_assign_cannot_dispatch_same_worker_twice(self):
        self.text = "只核对清单，等我确认"
        ctx = {"peek": lambda: False, "drain": Mock(return_value="选a")}
        with patch.object(router_core, "STATE", self.log.parent), \
                patch.object(router_core, "ROOT", self.log.parent), \
                patch.object(router_core, "workers", return_value=["demo"]), \
                patch.object(router_core, "ctl", return_value={"job": "started"}) as start:
            self.db = router_core.db()
            self.addCleanup(self.db.close)
            event = router_core.record_event(self.db, "phone-case", "demo", "先列清单")
            brief = {"items": [{"title": "检查", "facts": "待核对", "advice": "只查", "question": "确认范围"}]}
            with self.db:
                self.db.execute("update events set sent=1,attempt=1 where id=?", (event,))
                self.db.execute("insert into phone_briefs values(?,?)", (event, json.dumps(brief)))
                choice = self.db.execute("insert into phone_choices(event,slot,owner) values(?,1,'demo')", (event,)).lastrowid
                mobile.remember_view(self.db, [choice])
            self.tool = Mock(wraps=router_core.tool)
            part = {"ref": f"P{choice}", "kind": "instruction", "quote": self.text}
            self.chat(plan("", ("phone_decisions", {"parts": [part]})),
                      {"status": "interrupted"},
                      plan("", ("assign", {"worker": "demo", "task": "再派一次"})),
                      plan("已受理"), interject_ctx=ctx)
            start.assert_called_once()
            self.assertEqual(self.db.execute("select origin from jobs").fetchone()[0], f"phone:{choice}")
            self.assertEqual([call.args[1] for call in self.tool.call_args_list], ["phone_decisions"])
            self.assertIn("已向 demo", self.events[-1][2])
            self.assertIsNone(alwayson._ACTIVE_DISPATCHES.get())

    def test_canonical_write_keys_deduplicate_implicit_defaults_and_trim_nested_values(self):
        ctx = {"peek": lambda: False, "drain": Mock(return_value="接着办")}
        self.chat(
            plan("", ("set_timer", {"when": "+1h", "note": "稍后提醒"}),
                 ("memory_write", {"text": "用户已确认"}),
                 ("propose_evolve", {"title": "提案", "modules": ["watch.py"]})),
            {"status": "interrupted"},
            plan("", ("set_timer", {"note": "稍后提醒  ", "kind": "remind", "when": " +1h"}),
                 ("memory_write", {"kind": "daily", "text": " 用户已确认\n"}),
                 ("propose_evolve", {"title": "提案 ", "modules": [" watch.py "], "risk": "low"}),
                 ("set_timer", {"note": "稍后提醒", "kind": "self", "when": "+1h"})),
            plan("已处理"), interject_ctx=ctx,
        )
        self.assertEqual([call.args[1] for call in self.tool.call_args_list],
                         ["set_timer", "memory_write", "propose_evolve", "set_timer"])
        for name in ("set_timer", "memory_write", "propose_evolve"):
            self.assertIn(f"相同的 {name}", self.events[-1][2])
        self.assertNotIn("kind", self.tool.call_args_list[0].args[2])

    def test_background_requires_read_only_checks_in_the_actual_tool_environment(self):
        self.chat(plan("环境阻塞，未派工"), long=True)
        prompt = self.events[0][2]
        for phrase in ("实际执行终端做只读预检", "curl -q --head", "systemctl --user show",
                       "禁止用实际派工试通", "路由发现失败", "回报环境阻塞", "禁止擅自改为自写",
                       "禁止宣称写完测通"):
            self.assertIn(phrase, prompt)

    def test_background_hides_preference_mutations_even_if_advertised(self):
        self.chat(plan("", ("forget_memory", {}), ("revise_memory", {})), plan("无法修改偏好"), long=True)
        self.tool.assert_not_called()
        prompt = self.events[0][2]
        self.assertIn("- remember(", prompt)
        self.assertIn("不能作为用户原话", prompt)
        for name in ("forget_memory", "revise_memory"):
            self.assertNotIn(f"- {name}(", prompt)

    def test_read_only_review_blocks_write_even_if_caller_advertised_it(self):
        self.chat(plan("", ("assign", {"worker": "demo"})), plan("已核查"), review={})
        self.tool.assert_not_called()
        self.assertNotIn("- assign(", self.events[0][2])
        self.assertIn("当前为只读核查，不能执行 assign", self.events[-1][2])

    def test_recovery_includes_sanitized_completed_active_and_workspace_evidence(self):
        abort = {"status": "timeout",
                 "completed_tools": [{"name": "run_command", "detail": "build --token private-fixture", "status": "DONE"},
                                     {"name": "inspect", "detail": "check", "status": "ERROR"}],
                 "active_tool_detail": "run_command deploy --password hidden-fixture"}
        with patch("alwayson._workspace_changes", return_value=" M notes/check.md") as snapshot:
            reply = self.chat(abort, {"status": "timeout"})
        snapshot.assert_called_once()
        for output in (self.events[-1][2], reply):
            for expected in ("DONE", "ERROR", "build", "deploy", "工作区近期变动", "notes/check.md"):
                self.assertIn(expected, output)
            self.assertNotIn("private-fixture", output)
            self.assertNotIn("hidden-fixture", output)
        self.assertIn("严禁把已完成步骤说成没开始", self.events[-1][2])

    def test_recovery_redacts_credentials_in_raw_tool_fields_before_clipping_and_reporting(self):
        commands = ["curl -u user:CurlFixture https://example.invalid",
                    "sshpass -p 'Pass Fixture' ssh demo", "expect -c 'send \"ExpectFixture\"'",
                    "TOKEN=TokenFixture API_KEY=KeyFixture PASSWORD='pass word'ExtraFixture ls",
                    "custom+test://user:UrlFixture@example.invalid", "mysql -p MysqlFixture",
                    json.dumps({"api_key": 'test"JsonFixture value'}), "Bearer abc",
                    "redis-cli -a RedisFixture", "x" * 210 + " sshpass -p " + "TailFixture" * 40]
        abort = {"status": "timeout", "completed_tools": [
            {"name": "bash", "detail": cmd, "status": "DONE"} for cmd in commands
        ], "active_tool_detail": "run_command sshpass -pActiveFixture ssh demo"}
        reply = self.chat(abort, {"status": "timeout"})
        for output in (self.events[-1][2], reply):
            self.assertIn("DONE bash", output)
            self.assertIn("中止时仍在运行", output)
            self.assertNotIn("Fixture", output)
            self.assertNotIn("Bearer abc", output)
        self.assertEqual(alwayson._redact_preserve_format("I expect a response"), "I expect a response")

    def test_interactive_prompt_requires_async_work_verification_and_scoped_dispatch(self):
        self.chat(plan("收到"))
        prompt = self.events[0][2]
        for part in ("45 秒", "首跳", "self_task", "1200s", "任务号", "选a", "保护前提", "排除正在测试的目标 ID",
                     "先查再答", "【摘要已截断】", "先读原文"):
            self.assertIn(part, prompt)
        rules = (Path(alwayson.__file__).parent / "instructions.md").read_text(encoding="utf-8")
        for part in ("45 秒", "首跳", "1200s", "【摘要已截断】", "先查再答"):
            self.assertIn(part, rules)
