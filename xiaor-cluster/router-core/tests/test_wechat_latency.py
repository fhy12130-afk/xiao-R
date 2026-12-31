"""Offline checks for work done before a WeChat reply and while the queue is locked."""
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import alwayson
import router_core as router
import session_history
from tests.test_confirmed_dispatch import plan


class ChatContextTests(unittest.TestCase):
    def test_session_budget_keeps_complete_latest_ids_for_multiple_workers(self):
        def sessions(root, worker, session, cursor):
            return {"sessions": [
                {"session": f"{worker}/{i}/" + "会" * 160, "opening": "标题" * 50}
                for i in range(3)
            ]}

        with patch("alwayson.xc.load_config", return_value={"heavy_workers": {"a": {}, "b": {}, "c": {}}}), \
                patch("alwayson.xc.xiaor_home", return_value=Path("/offline")), \
                patch("worker_history.history", side_effect=sessions) as history:
            hints = alwayson._recent_worker_sessions_hint(["a", "b", "c", "skip"])
        self.assertEqual(history.call_count, 3)
        self.assertLessEqual(len(json.dumps(hints, ensure_ascii=False, separators=(",", ":"))), 1100)
        for worker in ("a", "b", "c"):
            self.assertEqual(hints[worker][0]["session"], worker + "/0/" + "会" * 160)

    def test_shortcuts_only_advertise_available_queries(self):
        guide = alwayson._chat_query_guide({"report", "read_file"})
        self.assertIn("report(name)", guide)
        self.assertIn("read_file(path, start)", guide)
        for name in ("live_state", "worker_sessions", "worker_conversation", "find_text"):
            self.assertNotIn(name, guide)

    def test_long_receipts_share_budget_without_changing_source_data(self):
        content = '开头' + '"\n\\' * 1000 + '结论'
        rows = [
            {"tool": "report", "ok": True, "result": content},
            {"tool": "read_file", "ok": True, "result": {"path": "笔记", "text": "行" * 4000}},
            {"tool": "assign", "ok": False, "job_id": "demo", "result": "未完成"},
        ]
        packed = alwayson._chat_results_json(rows, 1200)
        self.assertLessEqual(len(packed), 1200)
        first, second, last = json.loads(packed)
        self.assertTrue(first["result"].startswith("开头"))
        self.assertTrue(first["result"].endswith("结论"))
        self.assertIn("笔记", second["result"])
        for row in (first, second):
            self.assertIn("已截断", row["result"])
        self.assertEqual(last, rows[2])
        self.assertEqual(rows[0]["result"], content)
        self.assertEqual(json.loads(alwayson._chat_results_json(rows, 18000)), rows)

    def test_oversized_error_only_receipts_keep_cause_and_later_results(self):
        error = "参数无效" + '"\n\\' * 1000 + "缺少路径"
        rows = [
            {"tool": "read_file", "ok": False, "error": error},
            {"tool": "report", "error": {"reason": "看板不可用", "detail": "长" * 3000}},
            {"tool": "list_timers", "ok": True, "result": []},
        ]
        packed = alwayson._chat_results_json(rows, 500)
        self.assertLessEqual(len(packed), 500)
        invalid, failed, last = json.loads(packed)
        self.assertEqual(invalid["tool"], "read_file")
        self.assertIs(invalid["ok"], False)
        self.assertTrue(invalid["error"].startswith("参数无效"))
        self.assertTrue(invalid["error"].endswith("缺少路径"))
        self.assertEqual(failed["tool"], "report")
        self.assertIn("看板不可用", failed["error"])
        self.assertNotIn("ok", failed)
        for row in (invalid, failed):
            self.assertNotIn("result", row)
            self.assertIn("已截断", row["error"])
        self.assertEqual(last, rows[2])
        self.assertEqual(rows[0]["error"], error)

    def test_oversized_metadata_keeps_tool_and_error_without_requiring_status(self):
        metadata = "详情" * 2000
        for receipt in (
            {"tool": "assign", "error": "拒绝派工", "result": None},
            {"tool": "read_file", "ok": False, "error": "读取失败"},
            {"tool": "report", "result": "查无数据"},
            {"tool": "find_text"},
        ):
            with self.subTest(tool=receipt["tool"]):
                row = {**receipt, "metadata": metadata}
                packed = alwayson._chat_results_json([row], 100)
                self.assertLessEqual(len(packed), 100)
                self.assertEqual(json.loads(packed), [receipt])
                self.assertEqual(row["metadata"], metadata)

    def test_long_tool_name_and_error_share_space_with_result(self):
        row = {"tool": "查询" + "名" * 1000 + "工具", "ok": False,
               "error": "拒绝" + "原因" * 1000 + "只读", "result": "未执行"}
        packed = alwayson._chat_results_json([row], 200)
        self.assertLessEqual(len(packed), 200)
        receipt, = json.loads(packed)
        self.assertTrue(receipt["tool"].startswith("查询"))
        self.assertTrue(receipt["tool"].endswith("工具"))
        self.assertTrue(receipt["error"].startswith("拒绝"))
        self.assertTrue(receipt["error"].endswith("只读"))
        self.assertIs(receipt["ok"], False)
        self.assertEqual(receipt["result"], "未执行")

    def test_tight_budget_prioritizes_tool_and_failure_over_large_result(self):
        row = {"tool": "sql", "ok": False, "error": "失败" + "行" * 100, "result": "项" * 500}
        for limit in (32, 42, 64, 128):
            with self.subTest(limit=limit):
                packed = alwayson._chat_results_json([row], limit)
                self.assertLessEqual(len(packed), limit)
                receipt, = json.loads(packed)
                self.assertEqual(receipt["tool"], "sql")
                self.assertTrue(receipt["error"].startswith("失败"))
                if limit >= 42:
                    self.assertIs(receipt["ok"], False)


class WechatFixture(unittest.TestCase):
    def replace(self, change):
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "xiaor.yaml"
        self.replace(patch.dict(os.environ, XIAOR_HOME=str(self.root), XIAOR_CONFIG=str(self.config),
                                ROUTER_BACKEND="gemini", ROUTER_DEFERRED="1"))
        for key in ("ROUTER_GEMINI_MODEL", "ROUTER_GEMINI_FOLLOWUP_MODEL", "ROUTER_GEMINI_LOCK_WAIT",
                    "ROUTER_SELFTASK_MODEL", "ROUTER_SELFTASK_FOLLOWUP_MODEL", "ROUTER_SELFTASK_LOCK_WAIT",
                    "ROUTER_WECHAT_NO_DEBOUNCE"):
            os.environ.pop(key, None)
        self.replace(patch.multiple(router, STATE=self.root, ROOT=self.root, CONF=self.root,
                                    WECHAT_QUEUE=self.root / "queue"))
        self.replace(patch("alwayson.AGY_LOGS", []))
        self.db = router.db()
        self.addCleanup(self.db.close)


class WechatChatTests(WechatFixture):
    def setUp(self):
        super().setUp()
        identity = self.root / "identity.md"
        identity.write_text("测试", encoding="utf-8")
        self.replace(patch.multiple(router, PERSONA=identity, INSTRUCTIONS=identity))
        self.history = self.replace(patch("session_history.recent_wechat", return_value=[]))
        self.live = self.replace(patch("alwayson.live_state", return_value="快照" * 750))
        self.sessions = self.replace(patch("alwayson._recent_worker_sessions_hint", return_value={"w": "会话"}))
        self.daily = self.replace(patch("memory_daily.read_recent", return_value="通用笔记" * 300))
        self.recall = self.replace(patch("memory_index.auto_recall", return_value="相关线索"))
        for change in (
            patch("router_core.workers", return_value=["demo"]),
            patch("router_core.xc.list_mounted_skills", return_value=[]),
            patch("router_core.stickers.prompt_block", return_value=""),
            patch("alwayson._live_worker_pause_line", return_value="已暂停：demo"),
            patch("alwayson.list_pending_reviews", return_value=[]),
            patch("alwayson.person_store.read_profile_for_prompt", return_value="称谓偏好"),
            patch("memory_index.memory_dir", return_value=self.root),
            patch("session_history.append"), patch("session_history.label_auto"),
            patch("alwayson._workspace_auto_commit"),
            patch("alwayson._workspace_changes", return_value=""),
        ):
            self.replace(change)
        self.backend = self.replace(patch("alwayson.subprocess.run"))

    def ask(self, *responses, origin="wechat", text="帮我看一下", **kwargs):
        self.backend.reset_mock()
        self.backend.side_effect = [subprocess.CompletedProcess([], 0, stdout=json.dumps(r)) for r in responses]
        reply = router.ask(self.db, "owner", text, origin, **kwargs)
        self.assertEqual(self.backend.call_count, len(responses))
        self.commands = [c.args[0] for c in self.backend.call_args_list]
        self.prompts = [c.kwargs["input"] for c in self.backend.call_args_list]
        return reply

    def flag(self, name, index=0):
        cmd = self.commands[index]
        return cmd[cmd.index(name) + 1]

    def test_direct_wechat_reply_explains_timeouts_without_a_worker_report(self):
        reply = self.ask(plan("老板，#65 在45秒内无响应超时。#66 在12秒内没收到首字超时。"))
        self.assertIn("线上分组", self.prompts[0])
        self.assertEqual(reply, "老板，#65 在45秒内没收到回复的第一个字，已超时。"
                                "#66 在12秒内没收到回复的第一个字，已超时。")
        self.assertEqual(alwayson.fetch_turns(self.db, "owner")[-1][1], reply)

    def test_direct_wechat_reply_translates_boolean_flags_without_a_worker_report(self):
        reply = self.ask(plan('#65 schedulable=false。#66 "is_active": TRUE。其余正常。'))
        self.assertEqual(reply, "#65 未开启调度。#66 已激活。其余正常。")
        self.assertEqual(alwayson.fetch_turns(self.db, "owner")[-1][1], reply)

    def test_context_providers_accept_legacy_signatures_without_masking_type_errors(self):
        for provider in (lambda c, workers: "旧版上下文", lambda c, workers, tz: "旧版上下文"):
            with patch("alwayson._compact_context_pack", provider):
                self.ask(plan("答复"))
                self.assertIn("旧版上下文", self.prompts[0])

        def old_wechat_provider(c, workers, tz=None, *, wechat=False):
            return "兼容微信上下文" if wechat else ""

        with patch("alwayson._compact_context_pack", old_wechat_provider):
            self.ask(plan("答复"))
            self.assertIn("兼容微信上下文", self.prompts[0])

        provider = Mock(side_effect=TypeError("context unavailable"))
        with patch("alwayson._compact_context_pack", provider), self.assertRaisesRegex(TypeError, "context unavailable"):
            alwayson.chat_with_gemini(self.db, "owner", "问题", "wechat", sysmsg="", messages=[],
                                      available_tools=[], tool_fn=None, workers_list=[])
        provider.assert_called_once()
        self.assertEqual(provider.call_args.kwargs, {"wechat": True, "background": False})

    def test_first_hop_keeps_live_snapshot_sessions_recent_turns_and_query(self):
        self.live.return_value += "超出实况预算"
        question = "本次原文" + "甲" * 6000 + "末尾限定"
        self.history.return_value = [
            {"role": "assistant", "content": "较早内容" * 300},
            {"role": "user", "content": "上个问题" + "乙" * 2700},
            {"role": "assistant", "content": "上个答复" + "丙" * 2700},
            {"role": "user", "content": question},
        ]
        with patch("alwayson.fetch_turns") as fallback, \
                patch("wechat_episodes.load_active_tool_receipts", return_value="刚查过的回执"):
            self.ask(plan("答复"), text=question)
        fallback.assert_not_called()
        self.live.assert_called_once_with("all", fresh=False)
        self.sessions.assert_called_once_with(["demo"])
        self.daily.assert_not_called()
        self.assertIn("上个问题", self.recall.call_args.kwargs["context_hint"])
        prompt, = self.prompts
        self.assertEqual(prompt.count("本次原文"), 1)
        self.assertNotIn("较早内容", prompt)
        self.assertNotIn("超出实况预算", prompt)
        for part in (question, "上个问题", "上个答复", "刚查过的回执", "称谓偏好", "已暂停：demo",
                     "相关线索", "- live_state(", "- worker_sessions(", "快照" * 750, "活跃 worker 最新会话", '"w":"会话"'):
            self.assertIn(part, prompt)
        self.assertEqual(self.flag("--model"), "gemini-4-neon-xhigh")
        self.assertEqual(self.flag("--lock-wait"), "15")

    def test_empty_log_uses_sqlite_and_other_modes_keep_full_context(self):
        alwayson.persist_turns_safe(self.db, "owner", [("assistant", "旧答复")])
        self.ask(plan("好的"))
        self.assertIn("旧答复", self.prompts[0])
        self.ask(plan("收到"), origin="terminal")
        self.assertEqual(self.flag("--model"), "gemini-4-neon-xhigh")
        for part in ("快照", "通用笔记", "活跃 worker 最新会话"):
            self.assertIn(part, self.prompts[0])
        self.ask(plan("完成"), long=True)
        self.assertEqual(self.flag("--model"), "gemini-4-neon-xhigh")
        self.assertEqual(self.flag("--lock-wait"), "1800")
        self.assertEqual(self.flag("--lane"), "selftask")
        self.assertIn("快照", self.prompts[0])

    def test_interactive_shortcuts_cover_terminal_and_read_only_wechat(self):
        self.ask(plan("收到"), origin="terminal")
        terminal, = self.prompts
        self.assertIn("独立只读检查合成一条命令", terminal)
        self.assertIn("agentctl progress", terminal)
        self.assertIn("派工前必须先自行核实", terminal)
        self.ask(plan("收到"), text="仅讨论方案与只读查询，查一下现状")
        readonly, = self.prompts
        self.assertIn("--no-tools", self.commands[0])
        self.assertIn("实况摘要", readonly)
        self.assertIn("现状查询先调 live_state", readonly)
        self.assertNotIn("agentctl progress", readonly)
        self.assertIn("活跃 worker 最新会话", readonly)
        self.assertNotIn("- assign(", readonly)
        for prompt in (terminal, readonly):
            for part in ("一次 actions（最多 6 项）", "不重复读取同一文件", "等回执再做",
                         "report(name)", "worker_conversation(worker, session)", "find_text(dir, text)",
                         "先读原文", "memory_search", "memory_get"):
                self.assertIn(part, prompt)
        self.assertEqual(self.live.call_args_list, [call("all", fresh=False)] * 2)
        self.assertEqual(self.sessions.call_args_list, [call(["demo"])] * 2)

    def test_one_batch_reads_each_file_range_and_search_only_once(self):
        first = ("read_file", {"path": "notes", "start": 1})
        same = ("read_file", {"start": 1, "path": "notes"})
        next_page = ("read_file", {"path": "notes", "start": 301})
        search = ("find_text", {"dir": "docs", "text": "进展"})
        actions = [first, same, next_page, search, search, first]
        with patch("router_core.tool", side_effect=["第一页结果", "第二页结果", "命中结果"]) as tool:
            reply = self.ask(plan("", actions), plan("查完了"), origin="terminal")
        self.assertEqual(reply, "查完了")
        self.assertEqual([c.args[1:3] for c in tool.call_args_list], [first, next_page, search])
        for result in ("第一页结果", "第二页结果", "命中结果"):
            self.assertEqual(self.prompts[1].count(result), 1)
        self.live.assert_called_once_with("all", fresh=False)
        self.sessions.assert_called_once_with(["demo"])

    def test_failed_reads_writes_and_new_hops_require_new_results(self):
        read = ("read_file", {"path": "notes"})
        write = ("mute_monitor", {"host": "demo"})
        first = plan("", [read, read, write, read])
        results = [{"ok": False}, "修改前", "已静音", "修改后", "重新核实"]
        with patch("router_core.tool", side_effect=results) as tool:
            self.ask(first, plan("", [read]), {"ok": True, "text": "完成"})
        self.assertEqual([c.args[1:3] for c in tool.call_args_list], [read, read, write, read, read])
        for text in results[1:]:
            self.assertIn(text, self.prompts[2])

    def test_large_read_does_not_hide_later_errors_or_final_receipts(self):
        first = plan("", [("read_file", {"path": "notes"}), ("report", {"name": "demo"})])
        second = plan("", [("list_timers", {})])
        content = "开头" + "内容\n" * 7000 + "结论"
        results = [{"text": content}, {"ok": False, "error": "看板不可用"}, "暂无提醒"]
        for origin in ("wechat", "terminal"):
            with self.subTest(origin=origin), patch("router_core.tool", side_effect=results), \
                    patch("wechat_episodes.record_turn_tool_receipts") as save:
                reply = self.ask(first, second, {"ok": True, "text": "看板不可用"}, origin=origin)
                self.assertEqual(reply, "看板不可用")
                for index, limit in ((1, 8000), (2, 10000)):
                    self.assertEqual(self.flag("--model", index), "gemini-4-neon-xhigh")
                    packed = self.prompts[index].rstrip().split("\n")[-1]
                    self.assertLessEqual(len(packed), limit)
                    rows = json.loads(packed)
                    for part in ("开头", "结果已截断", "结论"):
                        self.assertIn(part, rows[0]["result"])
                    self.assertEqual(rows[1], {"tool": "report", "ok": False, "result": results[1]})
                self.assertIn("暂无提醒", self.prompts[2])
                self.assertIn("--no-tools", self.commands[2])
                if origin == "wechat":
                    self.assertEqual(save.call_args.args[-1][0]["result"]["text"], content)

    def test_selftask_keeps_full_receipts_and_separate_followup_model(self):
        first = plan("", [("read_file", {"path": "notes"})])
        second = plan("", [("list_timers", {})])
        content = "原文" * 7000
        with patch.dict(os.environ, ROUTER_GEMINI_FOLLOWUP_MODEL="chat"), \
                patch("router_core.tool", side_effect=[content, []]):
            self.ask(first, second, {"ok": True, "text": "已核实"}, long=True)
        for index in (1, 2):
            self.assertEqual(self.flag("--model", index), "gemini-4-neon-xhigh")
            self.assertIn(content, self.prompts[index])

    def test_recovery_reuses_full_evidence_after_compact_followup(self):
        first = plan("", [("read_file", {"path": "notes"})])
        content = "原文" * 7000
        with patch("router_core.tool", return_value=content) as tool:
            self.ask(first, {"status": "timeout"}, plan("已核查"))
        tool.assert_called_once()
        self.assertIn("结果已截断", self.prompts[1])
        self.assertIn(content, self.prompts[2])
        self.assertIn("--no-tools", self.commands[2])

    def test_explicit_model_lock_and_followup_overrides(self):
        with patch.dict(os.environ, ROUTER_GEMINI_MODEL="primary", ROUTER_GEMINI_LOCK_WAIT="31",
                        ROUTER_GEMINI_FOLLOWUP_MODEL="followup"):
            self.ask(plan("收到"), model_override="custom")
            self.assertEqual(self.flag("--model"), "custom")
            read = plan("未核实", [("list_timers", {})])
            self.ask(read, read, {"ok": True, "text": "没有提醒"})
            self.assertEqual([self.flag("--lock-wait", i) for i in range(3)], ["31"] * 3)
            self.assertEqual(self.flag("--model"), "primary")
            self.assertEqual(self.flag("--model", 1), "followup")
            self.assertEqual(self.flag("--model", 2), "followup")
            self.assertEqual(self.flag("--name", 1), "router-chat-hop2")
            self.assertIn('"result":[]', self.prompts[1])

    def test_workbench_tiers_and_independent_selftask_overrides(self):
        with patch.dict(os.environ, ROUTER_FAST_MODEL="fast-demo", ROUTER_SELFTASK_MODEL="task-demo",
                        ROUTER_SELFTASK_FOLLOWUP_MODEL="task-finish", ROUTER_HARDEST_MODEL="gemini-4-carbon-high"):
            for tier, expected in ((None, "gemini-4-neon-xhigh"), ("fast", "fast-demo"),
                                   ("deep", "gemini-4-neon-xhigh"), ("hardest", "gemini-4-carbon-high")):
                self.ask(plan("已核实"), origin="workbench", model_override=tier)
                self.assertEqual(self.flag("--model"), expected)
            self.ask(plan("", [("list_timers", {})]), plan("查完了"), long=True)
            self.assertEqual([self.flag("--model", i) for i in range(2)], ["task-demo", "task-finish"])

    def test_selfrun_uses_start_time_and_rereads_wechat_before_synthesis(self):
        start = 1800000000
        timer = alwayson.add_timer(self.db, "+0m", "核查昨天的批次", kind="selftask")
        alwayson.persist_turns_safe(self.db, "wechat-owner", [("user", "开始前的旧交代", start - 1)])
        alwayson.persist_turns_safe(self.db, "other", [("user", "其他会话的话", start + 1)])
        requests = []
        read = plan("", [("list_timers", {})])
        with patch("time.time", return_value=start) as clock:
            def backend(cmd, *, input, **kwargs):
                requests.append((cmd, input))
                clock.return_value += 25
                if len(requests) == 1:
                    rows = [("user", "我已经选好了，按原计划处理", start)]
                elif len(requests) == 2:
                    rows = [("assistant", "已经处理过了", start + 25), ("user", "我睡了，明早再喊", start + 30)]
                else:
                    return subprocess.CompletedProcess([], 0, stdout=json.dumps({"ok": True, "text": "完成"}))
                alwayson.persist_turns_safe(self.db, "wechat-owner", rows)
                return subprocess.CompletedProcess([], 0, stdout=json.dumps(read))

            self.backend.side_effect = backend
            with patch("alwayson.queue_or_push", return_value="sent"), patch("builtins.print"):
                self.assertEqual(router.run_selfrun(self.db, timer["id"]), "done")
        first, follow, summary = [prompt for _, prompt in requests]
        self.assertNotIn("任务执行期间老大在微信的新增交代", first)
        self.assertNotIn("明早再喊", first)
        self.assertNotIn("我睡了", follow)
        for prompt in (follow, summary):
            self.assertIn("收尾必对齐", prompt)
            self.assertIn("用户：我已经选好了，按原计划处理", prompt)
            self.assertNotIn("开始前的旧交代", prompt)
            self.assertNotIn("其他会话的话", prompt)
        self.assertIn("小r：已经处理过了", summary)
        self.assertIn("用户：我睡了，明早再喊", summary)
        self.assertIn("router-chat-synth", requests[-1][0])
        self.assertEqual(alwayson.fetch_turns(self.db, f"self-{timer['id']}")[0][2], start)
        self.assertIsNone(router._TURN_RECEIVED_TS.get())

    def test_task_wechat_update_limits_and_unavailable_history(self):
        alwayson.persist_turns_safe(self.db, "wechat-owner",
                                    [("user", f"第{i}次交代" + "原话" * 900 + f"结尾{i}", 10) for i in range(8)])
        updates = alwayson._task_wechat_updates(self.db, 10)
        self.assertLessEqual(len(updates), 1500)
        self.assertEqual(updates.count("用户："), 6)
        self.assertNotIn("第1次交代", updates)
        self.assertLess(updates.index("第2次交代"), updates.index("第7次交代"))
        self.assertIn("结尾7", updates)
        self.assertEqual(alwayson._task_wechat_updates(self.db, 11), "")
        self.assertEqual(alwayson._task_wechat_updates(None, 10), "")

    def test_delivered_notice_reaches_prompt_before_gateway_log_without_duplicates(self):
        stamp = 1800000000
        notice = "1. 归档服务异常，请留意。"
        session_history.record_proactive_turn(self.db, notice, now=stamp)
        session_history.record_proactive_turn(self.db, notice, now=stamp + 1)
        session_history.record_proactive_turn(self.db, "未送达的提醒", now=stamp + 2, delivered=False)
        self.assertEqual(len(alwayson.fetch_turns(self.db, "wechat-owner")), 2)
        self.backend.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(plan("查过了")))
        for logged in (False, True):
            history = [{"role": "assistant", "content": "上一篇", "_ts": stamp - 5}]
            if logged:
                history.append({"role": "assistant", "content": notice, "_ts": stamp, "_proactive": True})
            self.history.return_value = history + [{"role": "user", "content": "1处理一下"}]
            with patch("time.time", return_value=stamp + 6):
                router.ask(self.db, "wechat-owner", "1处理一下", "wechat")
            prompt = self.backend.call_args.kwargs["input"]
            self.assertEqual(prompt.count(notice), 1)
            self.assertNotIn("未送达的提醒", prompt)

    def test_silent_timer_has_no_receipt_in_history_or_wechat_delivery(self):
        request = plan("  [SILENT] \n", [("set_timer", {"kind": "self", "when": "+20m", "note": "复查"})])
        self.assertEqual(self.ask(request), "[SILENT]")
        timer, = alwayson.list_timers(self.db)
        self.assertEqual(timer["kind"], "self")
        self.assertEqual(alwayson.fetch_turns(self.db, "owner")[-1][1], "[SILENT]")
        legacy = "[SILENT]\n\n已定好了回头复查（明早）"
        item = {"id": "silent", "status": "ok", "reply": legacy}
        (router.WECHAT_QUEUE / "done").mkdir(parents=True)
        with patch("alwayson._push_wechat") as push, patch("router_core.wechat_log"), \
                patch("router_core.ask", return_value=legacy) as ask, patch("builtins.print"):
            self.assertTrue(router._deliver_wechat_reply(router.WECHAT_QUEUE / "silent.json", item))
            self.assertEqual(item["reply"], "[SILENT]")
            self.assertEqual(alwayson.queue_or_push(self.db, legacy), "silent")
            self.assertEqual(router.run_selfrun(self.db, timer["id"]), "done")
            self.assertEqual(ask.call_args.kwargs["model_override"], "gemini-helium-high")
            push.assert_not_called()

    def test_wechat_selfrun_and_resumed_confirmation_keep_full_context(self):
        self.backend.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(plan("完成")))
        router.ask(self.db, "self-check", "检查", "wechat")
        payload = {"origin": "wechat", "sid": "owner", "turn_id": 0,
                   "choice": "A", "offer": "选哪项？A：继续 B：暂缓"}
        router._resume_confirmation(self.db, 1, payload)
        self.commands = [c.args[0] for c in self.backend.call_args_list]
        self.assertEqual(len(self.commands), 2)
        for i, request in enumerate(self.backend.call_args_list):
            self.assertEqual(self.flag("--model", i), "gemini-4-neon-xhigh")
            self.assertEqual(self.flag("--lock-wait", i), "1800")
            prompt = request.kwargs["input"]
            self.assertIn("快照", prompt)
            self.assertIn("通用笔记", prompt)
            self.assertIn("活跃 worker 最新会话", prompt)
        self.assertIn("--no-tools", self.commands[1])

    def test_initial_lock_contention_falls_back_before_execution(self):
        config = {"model": "offline", "token": "offline-" + self.root.name}
        (self.root / "model.json").write_text(json.dumps(config), encoding="utf-8")
        answer = {"content": [{"type": "text", "text": "备用答复"}]}
        for status in ("busy", "timeout"):
            with self.subTest(status=status), patch("session_history.model_request", return_value=answer) as fallback, \
                    patch("router_core.tool") as tool, patch("sys.stderr"):
                failure = {"ok": False, "preflight": True, "status": status, "error": "lock wait expired"}
                self.assertEqual(self.ask(failure, text="问候"), "备用答复")
                self.assertEqual(self.flag("--lock-wait"), "15")
                fallback.assert_called_once()
                self.assertEqual(fallback.call_args.kwargs["prompt"], "问候")
                tool.assert_not_called()
                self.live.assert_called_with("all", fresh=False)
                self.assertEqual(alwayson.fetch_turns(self.db, "owner")[-1][:2], ("assistant", "备用答复"))

    def test_execution_evidence_prevents_fallback_even_on_first_timeout(self):
        failure = {"ok": False, "status": "timeout", "preflight": True, "active_tool_detail": "写入中"}
        with patch("session_history.model_request") as fallback:
            reply = self.ask(failure, plan("正在核对"))
        fallback.assert_not_called()
        self.assertEqual(reply, "正在核对")
        self.assertIn("--no-tools", self.commands[1])
        self.assertEqual(self.flag("--lock-wait", 1), "90")

    def test_lock_timeout_after_write_uses_read_only_recovery_without_replay(self):
        first = plan("", [("set_timer", {"when": "+1h", "note": "读书"})])
        first["data"]["need_followup"] = True
        failure = {"ok": False, "preflight": True, "status": "timeout", "error": "lock wait expired"}
        with patch("session_history.model_request") as fallback:
            reply = self.ask(first, failure, plan("已核对提醒"), text="一小时后提醒我读书")
        fallback.assert_not_called()
        self.assertEqual(reply, "已核对提醒")
        self.assertEqual(len(alwayson.list_timers(self.db)), 1)
        self.assertEqual([self.flag("--lock-wait", i) for i in range(3)], ["15", "90", "90"])
        self.assertIn("--no-tools", self.commands[2])
        self.assertIn("自动续查", self.prompts[2])

    def test_timer_receipt_finishes_in_one_call_and_is_saved(self):
        reply = self.ask(plan("", [("set_timer", {"when": "+1h", "note": "读书"})]), text="一小时后提醒我读书")
        timer, = alwayson.list_timers(self.db)
        self.assertIn(f"T{timer['id']}", reply)
        self.assertIn(timer["due_at"], reply)
        self.assertNotIn("{", reply)
        self.assertEqual(alwayson.fetch_turns(self.db, "owner")[-1][:2], ("assistant", reply))

    def test_dispatch_receipts_require_all_actions_to_be_acknowledged(self):
        job = "20261226-123456-demo"
        actions = [("assign", {"worker": "demo", "task": "检查报告"}),
                   ("self_task", {"task": "整理记录"})]
        with patch("router_core._running_jobs", return_value=[]), \
                patch("router_core.ctl", return_value={"job": job}) as launch, \
                patch("alwayson.owner_callname", return_value="主人"):
            reply = self.ask(plan("", actions), text="请检查报告并整理记录")
        launch.assert_called_once()
        self.assertIn(job, reply)
        timer, = alwayson.list_timers(self.db)
        self.assertIn(f"T{timer['id']}", reply)
        with patch("router_core.tool", side_effect=["已静音主机 demo 的上下线提醒。", {"ok": False}]):
            partial = plan("", [("mute_monitor", {"host": "demo"}), ("self_task", {"task": "检查"})])
            self.assertEqual(self.ask(partial, plan("静音成功，检查失败")), "静音成功，检查失败")

    def test_final_write_receipts_can_skip_synthesis_but_reads_cannot(self):
        first = plan("", [("mute_monitor", {"host": "demo"})])
        first["data"]["need_followup"] = True
        second = plan("", [("mute_monitor", {"host": "other"})])
        reply = self.ask(first, second)
        self.assertIn("已静音主机 demo", reply)
        self.assertIn("已静音主机 other", reply)
        self.assertEqual(self.flag("--name", 1), "router-chat-hop2")
        read = plan("", [("list_timers", {})])
        reply = self.ask(read, read, {"ok": True, "text": "没有提醒"})
        self.assertEqual(reply, "没有提醒")
        self.assertEqual(self.flag("--name", 2), "router-chat-synth")
        self.assertEqual([self.flag("--lock-wait", i) for i in range(3)], ["15", "90", "90"])
        self.assertIn("--no-tools", self.commands[2])

    def test_error_and_interjection_do_not_send_a_premature_receipt(self):
        self.assertEqual(self.ask(plan("", [("set_timer", {})]), plan("缺少时间")), "缺少时间")
        ctx = {"peek": Mock(side_effect=[False, False, True, False, False]),
               "drain": Mock(return_value="还有别的任务吗")}
        token = router._WECHAT_INTERJECT_CTX.set(ctx)
        try:
            reply = self.ask(plan("", [("mute_monitor", {"host": "demo"})]), plan("已静音，没有别的任务"),
                             model_override="gemini-helium-high")
        finally:
            router._WECHAT_INTERJECT_CTX.reset(token)
        ctx["drain"].assert_called_once_with("pre_send")
        self.assertEqual(self.flag("--model"), "gemini-helium-high")
        self.assertEqual(self.flag("--model", 1), "gemini-4-neon-xhigh")
        self.assertEqual(self.flag("--lock-wait", 1), "90")
        self.assertIn("还有别的任务吗", self.prompts[1])
        self.assertIn("已静音主机 demo", self.prompts[1])
        self.assertEqual(reply, "已静音，没有别的任务")

    def run_concurrent_turn(self, during_chat, first_plan=None, during_followup=None, followup_plan=None):
        self.first = "直接干吧，然后在2点前不计入额度限制"
        self.offer = "T143 完工，代码审查项要做哪些？"
        self.question = "T142 完工，老大看什么时候想继续推进 Mac 伴随端和 v1.2，喊我一声就行。"
        self.second = "开工自动做吧"
        self.log = [{"role": "assistant", "content": self.offer, "_proactive": True},
                    {"role": "user", "content": self.first}]
        self.history.side_effect = lambda: list(self.log)
        self.prompts = []
        self.commands = []
        self.background = router.db()
        self.addCleanup(self.background.close)
        self.send = self.replace(patch("alwayson._push_wechat"))
        self.replace(patch("router_core.wechat_log"))
        self.replace(patch("router_core._heartbeat"))
        self.replace(patch.dict(os.environ, ROUTER_WECHAT_NO_DEBOUNCE="1"))

        def run(cmd, **kwargs):
            if cmd[0] == "systemd-run":
                return subprocess.CompletedProcess(cmd, 0)
            self.commands.append(cmd)
            self.prompts.append(kwargs["input"])
            if len(self.prompts) == 1:
                during_chat()
                result = first_plan or plan("只处理了审查项")
            else:
                if len(self.prompts) == 2 and during_followup:
                    during_followup()
                result = followup_plan or plan("已逐项核对两路任务")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(result))

        self.backend.side_effect = run
        router.enqueue_wechat(self.first)
        router.run_wechat_queue(self.db)
        self.assertFalse(list((router.WECHAT_QUEUE / "pending").glob("*.json")))
        done, = (router.WECHAT_QUEUE / "done").glob("*.json")
        return json.loads(done.read_text(encoding="utf-8"))

    def complete_selftask(self, body, delivery="sent"):
        timer = alwayson.add_timer(self.background, "+0m", "检查进度", kind="selftask")
        with patch("router_core.ask", return_value=body), patch("builtins.print"), \
                patch("alwayson.queue_or_push", return_value=delivery):
            router.run_selfrun(self.background, timer["id"])

    def test_selftask_question_and_approval_during_chat_refresh_the_same_turn(self):
        def during_chat():
            self.complete_selftask(self.question)
            self.log.extend([
                {"role": "assistant", "content": "T142 测试已通过", "_proactive": True},
                {"role": "assistant", "content": self.question, "_proactive": True},
                {"role": "user", "content": self.second},
            ])
            router.enqueue_wechat(self.second)

        done = self.run_concurrent_turn(during_chat)
        self.assertEqual([self.flag("--name", i) for i in range(len(self.commands))],
                         ["router-chat", "router-chat-hop2"])
        self.assertEqual(self.history.call_count, 2)
        first, second = self.prompts
        self.assertNotIn(self.question, first)
        self.assertNotIn(self.second, first)
        self.assertIn("多路待开工询问", second)
        parts = [self.offer, self.first, "T142 测试已通过", self.question, self.second]
        self.assertEqual([second.count(part) for part in parts], [1] * len(parts))
        offsets = [second.index(part) for part in parts]
        self.assertEqual(offsets, sorted(offsets))
        events = self.db.execute("select seq,kind from wechat_chat_events order by seq")
        self.assertEqual([tuple(row) for row in events], [(1, "inbound"), (2, "question"), (3, "inbound")])
        self.assertEqual(done["raw_texts"], [self.first, self.second])
        self.assertEqual(done["interject_count"], 1)
        turns = alwayson.fetch_turns(self.db, "wechat-owner")
        self.assertEqual(turns[0][:2], ("user", self.first + "\n\n" + self.second))
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_question_alone_refreshes_once_even_before_gateway_logs_delivery(self):
        self.config.write_text("channels:\n  wechat_interject_enabled: false\n", encoding="utf-8")
        done = self.run_concurrent_turn(lambda: self.complete_selftask(self.question))
        first, second = self.prompts
        self.assertNotIn(self.question, first)
        self.assertIn(self.question, second)
        self.assertIn("后台回执本身不是授权", second)
        self.assertEqual(self.flag("--name", 1), "router-chat-hop2")
        self.assertEqual(done["text"], self.first)
        self.assertEqual(alwayson.fetch_turns(self.db, "wechat-owner")[0][:2], ("user", self.first))
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_approval_arriving_in_followup_keeps_the_question_once(self):
        def during_followup():
            self.log.append({"role": "assistant", "content": self.question, "_proactive": True,
                             "_ts": "2026-12-27T12:18:50+08:00"})
            router.enqueue_wechat(self.second)

        self.run_concurrent_turn(lambda: self.complete_selftask(self.question), during_followup=during_followup)
        first, followup, final = self.prompts
        self.assertNotIn(self.question, first)
        self.assertIn(self.question, followup)
        self.assertNotIn(self.second, followup)
        self.assertEqual(final.count(self.question), 1)
        self.assertEqual(final.count(self.second), 1)
        self.assertLess(final.index(self.question), final.index(self.second))
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_inbound_alone_refreshes_history_on_preemption(self):
        def during_chat():
            self.log.append({"role": "assistant", "content": "并发回执", "_proactive": True})
            router.enqueue_wechat(self.second)

        self.run_concurrent_turn(during_chat, {"status": "interrupted"})
        first, second = self.prompts
        self.assertNotIn("并发回执", first)
        self.assertIn("并发回执", second)
        self.assertIn(self.second, second)
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_ordinary_or_undelivered_selftask_does_not_restart_chat(self):
        def during_chat():
            self.complete_selftask("测试完成。")
            self.complete_selftask("是否开工？", delivery="queued")
            self.complete_selftask("[SILENT]")

        self.run_concurrent_turn(during_chat)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.history.call_count, 1)
        self.send.assert_called_once_with("只处理了审查项")

    def test_retry_only_announces_a_selftask_question_after_delivery(self):
        marks = []

        def during_chat():
            timer = alwayson.add_timer(self.background, "+0m", "准备下一步", kind="selftask")
            with patch("router_core.ask", return_value=self.question), patch("builtins.print"), \
                    patch("alwayson._quiet_now", return_value=True):
                router.run_selfrun(self.background, timer["id"])
            marks.append(alwayson.wechat_watermark(self.db))
            with patch("alwayson._quiet_now", return_value=False), \
                    patch("alwayson._wechat_window_blocked", return_value=False), \
                    patch("alwayson._wechat_context_token_info", return_value=(1, 0)), \
                    patch("alwayson._clear_wechat_window_block"):
                alwayson.flush_pending(self.background)
            marks.append(alwayson.wechat_watermark(self.db))

        self.run_concurrent_turn(during_chat)
        self.assertEqual(marks, [1, 2])
        self.assertEqual(len(self.prompts), 2)
        self.assertIn(self.question, self.prompts[1])
        self.assertEqual(self.send.call_args_list, [call(self.question), call("已逐项核对两路任务")])

    def test_approval_before_question_stays_before_it_and_stale_plan_is_skipped(self):
        def during_chat():
            router.enqueue_wechat(self.second)
            self.complete_selftask(self.question)

        stale = plan("准备派工", [("self_task", {"task": "旧计划"})])
        with patch("router_core.tool") as tool:
            self.run_concurrent_turn(during_chat, stale)
        tool.assert_not_called()
        self.assertEqual(len(self.prompts), 2)
        self.assertLess(self.prompts[1].index(self.second), self.prompts[1].index(self.question))
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_immediate_event_uses_the_same_cleaned_text_as_the_gateway(self):
        def during_chat():
            timer = alwayson.add_timer(self.background, "+0m", "检查进度", kind="selftask")
            formatted = "E42 demo 原文「历史回执」\n" + self.question
            with patch("router_core.ask", return_value="完成"), patch("builtins.print"), \
                    patch("router_core.memory.development_report_prompt", return_value="按约定汇报"), \
                    patch("router_core._development_report", return_value=formatted), \
                    patch("alwayson._quiet_now", return_value=False), \
                    patch("alwayson._wechat_window_blocked", return_value=False), \
                    patch("alwayson._wechat_context_token_info", return_value=(1, 0)), \
                    patch("alwayson._clear_wechat_window_block"):
                router.run_selfrun(self.background, timer["id"])
            self.log.append({"role": "assistant", "content": self.question, "_proactive": True})

        self.run_concurrent_turn(during_chat)
        self.assertEqual(self.send.call_args_list, [call(self.question), call("已逐项核对两路任务")])
        body, = self.db.execute("select body from wechat_chat_events where kind='question'").fetchone()
        self.assertEqual(body, self.question)
        self.assertEqual(self.prompts[1].count(self.question), 1)
        self.assertNotIn("E42 demo 原文", self.prompts[1])

    def test_gateway_reminders_keep_their_place_around_claimed_approvals(self):
        def during_chat():
            self.complete_selftask(self.question)
            router.enqueue_wechat(self.second)
            router.enqueue_wechat("先做手机端")
            self.log.extend([
                {"role": "assistant", "content": self.question, "_proactive": True},
                {"role": "user", "content": self.second},
                {"role": "assistant", "content": "新的收件箱提醒", "_proactive": True},
                {"role": "user", "content": "先做手机端"},
                {"role": "assistant", "content": "会议即将开始", "_proactive": True},
                {"role": "user", "content": "未领取的指令"},
            ])

        self.run_concurrent_turn(during_chat)
        _, prompt = self.prompts
        parts = [self.question, self.second, "新的收件箱提醒", "先做手机端", "会议即将开始"]
        offsets = [prompt.index(part) for part in parts]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual([prompt.count(part) for part in parts], [1] * len(parts))
        self.assertNotIn("未领取的指令", prompt)

    def test_reminder_timestamp_orders_it_when_inbound_log_is_late(self):
        self.history.return_value = [
            {"role": "assistant", "content": "之前的提醒", "_ts": "1970-01-01T00:00:09Z"},
            {"role": "assistant", "content": "之后的提醒", "_ts": "1970-01-01T00:00:11Z"},
        ]
        updates = session_history.wechat_turn_updates([], [], [(1, "开工", 10)])
        self.assertEqual([m["content"] for m in updates], ["之前的提醒", "开工", "之后的提醒"])

    def test_unindexed_approval_stays_before_a_later_question_and_identical_approval(self):
        self.history.return_value = [
            {"role": "user", "content": "开工"},
            {"role": "assistant", "content": "日程提醒", "_proactive": True},
            {"role": "assistant", "content": "手机端也开工吗？", "_proactive": True},
            {"role": "user", "content": "开工"},
        ]
        updates = session_history.wechat_turn_updates(
            [], [(2, "question", "手机端也开工吗？")], [(None, "开工"), (3, "开工")])
        self.assertEqual([(m["role"], m["content"]) for m in updates], [
            ("user", "开工"), ("assistant", "日程提醒"),
            ("assistant", "手机端也开工吗？"), ("user", "开工"),
        ])

    def test_preemption_with_empty_drain_and_question_syncs_the_next_baseline(self):
        drain = Mock(return_value="")

        def during_chat():
            self.complete_selftask(self.question)
            router._touch_wechat_signal(".interject", "boundary")
            ctx = router._WECHAT_INTERJECT_CTX.get()
            ctx["drain"] = drain
            self.sync = ctx["sync_baseline"] = Mock(wraps=ctx["sync_baseline"])

        self.run_concurrent_turn(during_chat, {"status": "interrupted"})
        drain.assert_called_once_with("preempt")
        self.sync.assert_called_once_with()
        self.assertEqual(self.flag("--interrupt-baseline", 1), "boundary")
        self.assertIn(self.question, self.prompts[1])
        self.send.assert_called_once_with("已逐项核对两路任务")

    def test_native_write_warning_survives_ordered_updates(self):
        first = {"status": "interrupted", "had_side_effect_tool": True,
                 "completed_tools": [{"name": "write_file", "detail": "已写入测试笔记"}]}
        self.run_concurrent_turn(lambda: router.enqueue_wechat(self.second), first)
        _, prompt = self.prompts
        self.assertIn("已写入测试笔记", prompt)
        self.assertIn("已生效的修改严禁重复执行", prompt)
        self.assertIn("可正常调用 Router 工具或执行新的只读/补充命令", prompt)
        self.assertEqual(prompt.count(self.second), 1)

    def test_claude_fallback_after_refresh_keeps_each_instruction_once(self):
        def during_chat():
            self.complete_selftask(self.question)
            router.enqueue_wechat(self.second)

        config = {"model": "offline", "token": "offline-" + self.root.name}
        (self.root / "model.json").write_text(json.dumps(config), encoding="utf-8")
        answer = {"content": [{"type": "text", "text": "备用答复"}]}
        busy = {"status": "busy", "ok": False, "preflight": True}
        with patch("session_history.model_request", return_value=answer) as fallback, patch("sys.stderr"):
            self.run_concurrent_turn(during_chat, followup_plan=busy)
        fallback.assert_called_once()
        prompt = fallback.call_args.kwargs["prompt"]
        self.assertIn(alwayson.CODEX_RULE, fallback.call_args.args[2]["system"])
        self.assertEqual(fallback.call_args.args[2]["messages"][-1], {"role": "user", "content": prompt})
        for part in (self.first, self.question, self.second):
            self.assertEqual(prompt.count(part), 1)
        self.assertLess(prompt.index(self.first), prompt.index(self.question))
        self.assertLess(prompt.index(self.question), prompt.index(self.second))
        self.assertEqual(alwayson.fetch_turns(self.db, "wechat-owner")[0][:2],
                         ("user", self.first + "\n\n" + self.second))
        self.send.assert_called_once_with("备用答复")

    def test_failed_event_insert_still_drains_pending_file_in_fifo_order(self):
        def during_chat():
            self.complete_selftask(self.question)
            with patch("alwayson.record_wechat_event", side_effect=sqlite3.OperationalError("offline")):
                router.enqueue_wechat(self.second)
            pending, = (router.WECHAT_QUEUE / "pending").glob("*.json")
            self.unindexed = json.loads(pending.read_text(encoding="utf-8"))
            router.enqueue_wechat("补充一句")

        done = self.run_concurrent_turn(during_chat)
        self.assertIsNone(self.unindexed.get("event_seq"))
        self.assertEqual(self.unindexed["text"], self.second)
        self.assertEqual(done["raw_texts"], [self.first, self.second, "补充一句"])
        _, prompt = self.prompts
        self.assertEqual(prompt.count(self.second), 1)
        self.assertLess(prompt.index(self.question), prompt.index(self.second))
        self.assertLess(prompt.index(self.second), prompt.index("补充一句"))
        self.send.assert_called_once_with("已逐项核对两路任务")


class WechatQueueTests(WechatFixture):
    def setUp(self):
        super().setUp()
        self.pending = router.WECHAT_QUEUE / "pending"
        self.pending.mkdir(parents=True)
        self.now = 100.0
        self.replace(patch("router_core.wechat_log"))

    def enqueue(self, key, text, age=0):
        data = {"id": key, "text": text, "received": self.now - age}
        (self.pending / (key + ".json")).write_text(json.dumps(data), encoding="utf-8")

    def collect(self, **kwargs):
        def advance(delta):
            self.now += delta
        _, items, waited = router._collect_wechat_batch(
            self.db, now_fn=lambda: self.now, sleep_fn=advance, **kwargs)
        return [item["text"] for item in items], waited

    def test_text_media_and_interjection_windows(self):
        self.enqueue("1", "[微信收到图片] photo")
        self.assertEqual(self.collect()[1], 15.0)
        self.enqueue("2", "看一下")
        self.assertEqual(self.collect(), (["[微信收到图片] photo", "看一下"], 8.0))
        # Simulate the runner claiming the previous batch before a new interjection.
        for path in self.pending.glob("*.json"):
            path.unlink()
        self.enqueue("3", "补充")
        cfg = router.wechat_coalesce_config()
        self.assertEqual(self.collect(debounce_override=cfg["interject_debounce"])[1], 4.0)

    def test_shared_config_defaults_and_partial_override(self):
        self.config.write_text("channels:\n  wechat_interject_enabled: false\n", encoding="utf-8")
        channels = router.xc.load_config()["channels"]
        cfg = router.wechat_coalesce_config()
        self.assertFalse(cfg["interject_enabled"])
        for field, key, value in (("debounce", "wechat_debounce_seconds", 8.0),
                                  ("media_debounce", "wechat_media_debounce_seconds", 15.0),
                                  ("max_wait", "wechat_debounce_max_wait_seconds", 40.0),
                                  ("interject_debounce", "wechat_interject_debounce_seconds", 4.0)):
            self.assertEqual(channels[key], value)
            self.assertEqual(cfg[field], value)

    def test_bad_yaml_and_read_failure_use_startup_config_then_reload(self):
        self.enqueue("1", "正文")
        self.config.write_text("channels:\n  wechat_debounce_seconds: 2\n", encoding="utf-8")
        with patch.object(router, "CFG", router.xc.load_config()):
            self.config.write_text('{"channels": [', encoding="utf-8")
            self.assertEqual(self.collect(), (["正文"], 2.0))
            self.enqueue("2", "补充")
            with patch.object(router.xc, "load_config", side_effect=OSError("read failed")):
                self.assertEqual(self.collect(), (["正文", "补充"], 2.0))
            self.config.write_text("channels:\n  wechat_coalesce: false\n", encoding="utf-8")
            self.assertEqual(self.collect(), (["正文"], 0.0))

    def test_invalid_channel_values_cannot_stall_queue(self):
        invalid = {"wechat_debounce_seconds": "inf", "wechat_media_debounce_seconds": "nan",
                   "wechat_interject_max_rounds": float("inf")}
        for channels in (["invalid"], invalid):
            with self.subTest(channels=channels), patch.object(router.xc, "load_config", return_value={"channels": channels}):
                cfg = router.wechat_coalesce_config()
                self.assertEqual((cfg["debounce"], cfg["media_debounce"], cfg["interject_max_rounds"]), (8.0, 15.0, 3))
                self.enqueue("1", "正文")
                self.assertEqual(self.collect(), (["正文"], 8.0))

    def test_backlog_and_full_batch_do_not_restart_wait(self):
        self.enqueue("01", "之前", age=41)
        self.enqueue("02", "刚到")
        self.assertEqual(self.collect(), (["之前", "刚到"], 0.0))
        for i in range(router.WECHAT_MAX_BATCH_ITEMS):
            self.enqueue(f"{i + 1:02}", "新消息")
        texts, waited = self.collect()
        self.assertEqual(len(texts), router.WECHAT_MAX_BATCH_ITEMS)
        self.assertEqual(waited, 0.0)

    def test_new_fragment_extends_quiet_window_only_to_first_arrival_cap(self):
        self.enqueue("1", "开头", age=38)
        self.enqueue("2", "继续")

        def advance(delta):
            self.now += delta
            if self.now == 101:
                self.enqueue("3", "结尾")

        _, items, waited = router._collect_wechat_batch(self.db, now_fn=lambda: self.now, sleep_fn=advance)
        self.assertEqual([item["text"] for item in items], ["开头", "继续", "结尾"])
        self.assertEqual(waited, 2.0)

    def test_explicit_legacy_settings_and_disable_switches(self):
        channels = {"wechat_debounce_seconds": 8, "wechat_media_debounce_seconds": 15,
                    "wechat_debounce_max_wait_seconds": 40, "wechat_interject_debounce_seconds": 4}
        self.config.write_text(json.dumps({"channels": channels}), encoding="utf-8")
        cfg = router.wechat_coalesce_config()
        self.assertEqual((cfg["debounce"], cfg["media_debounce"], cfg["max_wait"],
                          cfg["interject_debounce"]), (8, 15, 40, 4))
        self.enqueue("1", "第一条")
        self.enqueue("2", "第二条")
        with patch.dict(os.environ, ROUTER_WECHAT_NO_DEBOUNCE="1"):
            self.assertEqual(self.collect(), (["第一条", "第二条"], 0.0))
        self.config.write_text("channels:\n  wechat_coalesce: false\n", encoding="utf-8")
        self.assertEqual(self.collect(), (["第一条"], 0.0))

    def test_control_boundary_and_fifo_retry_without_replay(self):
        self.enqueue("1", "第一条")
        self.enqueue("2", "/ping")
        self.assertEqual(self.collect(), (["第一条"], 0.0))
        with patch("router_core._heartbeat"), \
                patch("router_core.handle", side_effect=["答复", "在线"]) as handle, \
                patch("alwayson._push_wechat", side_effect=[OSError("offline"), None, None]) as send:
            router.run_wechat_queue(self.db)
            send.assert_called_once_with("答复")
            router.run_wechat_queue(self.db)
        self.assertEqual([c.args[2] for c in handle.call_args_list], ["第一条", "/ping"])
        self.assertEqual(send.call_args_list, [call("答复"), call("答复"), call("在线")])
        self.assertEqual(len(list((router.WECHAT_QUEUE / "done").glob("*.json"))), 2)
