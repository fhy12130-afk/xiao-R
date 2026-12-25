"""Offline stalled router-chat and next-turn recovery with real local history."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import alwayson
import router_core
import session_history


def plan(reply="", tool=None):
    actions = [{"tool": tool, "args_json": "{}"}] if tool else []
    return {"ok": True, "data": {"reply": reply, "actions": actions,
                                 "mode": "act" if tool else "reply", "need_followup": bool(tool)}}


def receipt(command, status="done", code=0):
    return {"name": "run_command", "detail": command, "status": status, "exit_code": code}


class StalledTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sessions = self.root / "sessions"
        identity = self.root / "identity.md"
        identity.write_text("test", encoding="utf-8")
        self.prompts = []
        for change in (
            patch.dict(os.environ, ROUTER_BACKEND="gemini"),
            patch.multiple(router_core, STATE=self.root, ROOT=self.root, SESSION_DIR=self.sessions,
                           CONF=self.root, PERSONA=identity, INSTRUCTIONS=identity),
            patch("router_core.workers", return_value=[]),
            patch("router_core.xc.list_mounted_skills", return_value=[]),
            patch("router_core.stickers.prompt_block", return_value=""),
            patch("alwayson.AGY_LOGS", []),
            patch("alwayson._compact_context_pack", return_value=""),
            patch("memory_index.auto_recall", return_value=""),
            patch("session_history.label_auto"),
            patch("alwayson._workspace_auto_commit"),
            patch("alwayson._workspace_changes", return_value="当前无未提交的变动"),
            patch("alwayson.live_state", return_value="09:58 本地探针，未连接超算"),
            patch("alwayson.subprocess.run", side_effect=self.backend),
            patch("router_core.tool", return_value="本地报告"),
        ):
            change.start()
            self.addCleanup(change.stop)
        self.db = router_core.db()
        self.addCleanup(self.db.close)

    def backend(self, cmd, *, input, **kwargs):
        self.prompts.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(next(self.responses)) + "\n")

    def ask(self, *responses, sid="chat"):
        self.responses = iter(responses)
        return router_core.ask(self.db, sid, "核对之前的操作", "terminal")

    def transcript(self, snapshot):
        path = self.sessions / (snapshot["trace_id"] + ".jsonl")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def stalled(self):
        log = self.root / "chat.ndjson"
        with log.open("w", encoding="utf-8") as stream:
            for i in range(1, 9):
                command = {3: "ssh hpc-me scancel 123", 8: "ssh hpc-me squeue"}.get(i, "pwd")
                call = {"type": "tool_use", "tool_id": str(i), "tool_name": "run_command",
                        "parameters": {"CommandLine": command}}
                stream.write(json.dumps(call) + "\n")
                if i == 8:
                    break
                result = {"type": "tool_result", "tool_id": str(i), "status": "success",
                          "exit_code": 0, "timestamp": "2026-12-26T09:47:00+08:00"}
                if i == 6:
                    result["output"] = {"type": "tool_use", "command": "bogus-command", "text": "x" * 40000}
                stream.write(json.dumps(result) + "\n")
        return {"ok": False, "status": "stalled", "seconds": 408.4,
                "reason": "工具 run_command 运行超过 300s 没有任何返回", "log": str(log),
                "last_tool": "run_command", "had_side_effect_tool": True}

    def test_step_3_write_outside_tail_survives_step_8_stall_over_300s(self):
        unsafe = "先交个实底：目前没有任何超算作业被撤掉或新提交。"
        abort = self.stalled()
        self.assertGreater(abort["seconds"], 300)
        reply = self.ask(abort, plan(unsafe))
        first, retry = self.prompts
        self.assertIn("router-chat", first[0])
        self.assertEqual(first[0][first[0].index("--tool-stall") + 1], "300")
        self.assertIn("--no-tools", retry[0])
        self.assertNotIn("[stalled_turn_side_effects]", first[1])
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertIn(alwayson.stalled_prompt(snapshot), retry[1])
        for phrase in ("[stalled_turn_side_effects]", "状态待核实", "再次发起确认", "实时只读核验",
                       "ssh hpc-me scancel 123", "09:58 本地探针"):
            self.assertIn(phrase, retry[1])
        rows = self.transcript(snapshot)
        steps = [row for row in rows if row["type"] == "router_tool_step"]
        self.assertEqual([r["step"] for r in steps], list(range(1, 9)))
        self.assertFalse(steps[0]["possible_side_effect"])
        self.assertEqual(steps[0]["command_type"], "read")
        write, = snapshot["steps"]
        self.assertEqual(write["step"], 3)
        self.assertEqual(write["command_type"], "write")
        self.assertTrue(write["possible_side_effect"])
        self.assertEqual(write["status"], "done")
        self.assertEqual(write["exit_code"], 0)
        self.assertEqual(write["timestamp"], "2026-12-26T09:47:00+08:00")
        self.assertEqual({k: steps[2][k] for k in write}, write)
        self.assertEqual(steps[7]["status"], "stalled")
        self.assertIsNone(steps[7]["exit_code"])
        self.assertNotIn("bogus-command", str(rows) + retry[1])
        self.assertIn("第3步", reply)
        self.assertIn("状态待核实", reply)
        self.assertNotIn("没有任何", reply)
        self.assertEqual(rows[-1]["message"]["content"], reply)
        self.assertEqual(alwayson.fetch_turns(self.db, "chat")[-1][1], reply)
        router_core.tool.assert_not_called()

    def test_synthesis_after_local_read_cannot_remove_uncertainty(self):
        reply = self.ask(self.stalled(), plan(tool="report"),
                         {"ok": True, "text": "已经核实，未做任何改动。"})
        self.assertEqual(len(self.prompts), 3)
        cmd, prompt = self.prompts[-1]
        self.assertIn("router-chat-synth", cmd)
        self.assertIn("[stalled_turn_side_effects]", prompt)
        self.assertIn("scancel 123", prompt)
        self.assertIn("状态待核实", reply)
        self.assertNotIn("未做任何改动", reply)
        router_core.tool.assert_called_once()

    def test_successful_command_does_not_establish_remote_outcome(self):
        reply = self.ask(self.stalled(), plan("已取消全部作业。"))
        self.assertNotIn("已取消全部", reply)
        self.assertIn("状态待核实", reply)
        cautious = "第3步工具返回成功。远端状态待核实。"
        self.assertEqual(self.ask(plan(cautious)), cautious)

    def test_envelope_retains_earlier_hop_errors_and_redacts_before_persistence(self):
        first = dict(plan(tool="report"), completed_tools=[
            {"name": "run_command", "detail": "ssh hpc-me bkill 42", "status": "DONE", "exit_code": 0},
            {"name": "run_command", "detail": "curl " + "-u u:HiddenFixture", "status": "ERROR", "exit_code": 7},
        ])
        reply = self.ask(first, {"status": "stalled", "active_tool_detail": "run_command wait"},
                         plan("A：撤掉队列中作业，B：先保留，请回复 A。"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        rows = self.transcript(snapshot)
        steps = [r for r in rows if r["type"] == "router_tool_step"]
        self.assertEqual([s["status"] for s in steps], ["done", "error", "done", "stalled"])
        self.assertEqual(steps[1]["exit_code"], 7)
        self.assertEqual(steps[2]["tool"], "report")
        self.assertFalse(steps[2]["possible_side_effect"])
        self.assertNotIn("HiddenFixture", str(rows) + str(self.prompts) + str(snapshot))
        self.assertIn("bkill 42", self.prompts[-1][1])
        self.assertNotIn("回复 A", reply)
        self.assertIn("状态待核实", reply)

    def test_only_matching_session_keeps_pending_effects_until_live_check(self):
        self.ask(self.stalled(), plan("远端状态待核实。"))
        self.assertIsNone(session_history.previous_stall(self.db, "wechat", "chat"))
        self.assertEqual(self.ask(plan("未做任何改动"), sid="other"), "未做任何改动")
        self.assertNotIn("[stalled_turn_side_effects]", self.prompts[-1][1])
        reply = self.ask(plan("没有任何作业被撤掉"))
        self.assertIn("scancel 123", self.prompts[-1][1])
        self.assertIn("状态待核实", reply)
        self.assertNotIn("没有任何", reply)
        verified = "实时队列已核实，没有任何作业被撤掉。"
        reply = self.ask(dict(plan(verified), completed_tools=[receipt("ssh hpc-me squeue")]))
        self.assertNotIn("--no-tools", self.prompts[-1][0])
        self.assertIn("scancel 123", self.prompts[-1][1])
        self.assertEqual(reply, verified)
        self.assertEqual(alwayson.fetch_turns(self.db, "chat")[-1][1], verified)
        self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))
        self.assertEqual(self.ask(plan("未做任何改动")), "未做任何改动")
        self.assertNotIn("[stalled_turn_side_effects]", self.prompts[-1][1])

    def test_native_log_verification_preserves_positive_and_neutral_answers(self):
        log = self.root / "check.ndjson"
        events = [{"type": "tool_use", "tool_id": "check", "tool_name": "run_command",
                   "parameters": {"CommandLine": "ssh hpc-me squeue"}},
                  {"type": "tool_result", "tool_id": "check", "status": "success", "exit_code": 0}]
        log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        for answer in ("已全部撤掉。", "确认取消了全部作业。", "实时队列里还剩 1 个作业。"):
            with self.subTest(answer=answer):
                self.ask(self.stalled(), plan("状态待核实"))
                self.assertEqual(self.ask(dict(plan(answer), log=str(log))), answer)
                self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_only_successful_live_queue_check_can_lift_guard(self):
        check = receipt("ssh hpc-me squeue")
        unsafe = "没有任何作业被撤掉。"
        self.assertNotIn("没有任何", self.ask(self.stalled(), dict(plan(unsafe), completed_tools=[check])))
        self.responses = iter([dict(plan(unsafe), completed_tools=[check])])
        reply = router_core.ask(self.db, "chat", "仅讨论方案与只读查询，核对之前的操作", "terminal")
        self.assertIn("--no-tools", self.prompts[-1][0])
        self.assertIn("状态待核实", reply)
        self.assertNotIn("没有任何", reply)
        for tools in (
            [receipt("squeue")], [receipt("ssh other squeue")], [receipt("ssh hpc-me bjobs")],
            [receipt("ssh hpc-me cat old.log")], [receipt("ssh hpc-me squeue && true")],
            [receipt("ssh hpc-me squeue --help")], [receipt("ssh hpc-me squeue --clusters=other")],
            [dict(check, exit_code=None)], [dict(check, exit_code=1)], [dict(check, status="failed")],
            [dict(check, status="stalled")], [dict(check, status="unknown")], [dict(check, name="read_file")],
            [check, receipt("ssh hpc-me scancel 456")],
        ):
            with self.subTest(tools=tools):
                reply = self.ask(dict(plan(unsafe), completed_tools=tools))
                self.assertNotIn("没有任何", reply)
                self.assertIn("状态待核实", reply)
                self.assertIsNotNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_repeat_confirmation_is_blocked_even_after_verification(self):
        self.ask(self.stalled(), plan("状态待核实"))
        repeat = "请确认是否撤掉作业 123？"
        reply = self.ask(dict(plan(repeat), completed_tools=[receipt("ssh hpc-me squeue")]))
        self.assertNotIn("请确认", reply)
        self.assertIn("第3步", reply)
        self.assertNotIn("状态待核实", reply)

    def test_verified_decisions_about_remaining_jobs_preserve_summary(self):
        for answer in ("已核实队列还剩 2 个作业。要不要撤掉剩余作业？",
                       "实时队列里还剩 1 个作业。请确认是否撤掉？",
                       "作业 123 已取消，请确认是否撤掉剩余作业 456？",
                       "实时队列里还有作业 456。请确认是否撤掉作业 456？"):
            with self.subTest(answer=answer):
                self.ask(self.stalled(), plan("状态待核实"))
                self.assertEqual(self.ask(dict(plan(answer), completed_tools=[receipt("ssh hpc-me squeue")])),
                                 answer)

    def test_uncertainty_and_progress_survive_but_do_not_mask_another_claim(self):
        self.ask(self.stalled(), plan("状态待核实"))
        for phrase in ("尚未重新执行远端核查", "未再次操作", "不确定有没有撤掉", "还没复核是否生效"):
            with self.subTest(phrase=phrase):
                cautious = "第3步返回成功，" + phrase + "。远端状态待核实。"
                self.assertEqual(self.ask(plan(cautious)), cautious)
                reply = self.ask(plan(cautious + "未做任何改动。"))
                self.assertNotIn("未做任何改动", reply)
                self.assertIn("状态待核实", reply)
        for unrelated in ("明天的会议安排在下午三点。", "明天的会议已取消。", "本地文档未做任何改动。",
                          "要不要取消明天的会议？"):
            self.assertEqual(self.ask(plan(unrelated)), unrelated)
        mixed = self.ask(plan("本地文档未做任何改动。没有任何作业被撤掉。"))
        self.assertNotIn("没有任何作业", mixed)
        self.assertIn("状态待核实", mixed)

    def test_pause_marker_and_queue_require_separate_successful_remote_checks(self):
        writes = [receipt("ssh -o BatchMode=yes -o ConnectTimeout=10 hpc-me 'scancel 123'"),
                  receipt("ssh hpc-ops touch /tmp/pause")]
        self.ask({"status": "stalled", "completed_tools": writes}, plan("状态待核实"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertIn("slurm:hpc-me", snapshot["targets"])
        self.assertTrue(any(t.startswith("file:hpc-ops:") for t in snapshot["targets"]))
        self.assertIn("touch /tmp/pause", self.prompts[-1][1])
        queue = receipt('ssh -n -o ConnectTimeout=8 hpc-me "squeue -u $USER -o \'%.10i %.20j\'"')
        marker = receipt("ssh -o BatchMode=yes hpc-ops 'test -f /tmp/pause'")
        answer = "作业已取消，已设置暂停标记。"
        for checks in ([queue], [marker], [queue, receipt("ssh hpc-ops squeue")],
                       [queue, receipt("ssh hpc-me stat /tmp/pause")],
                       [queue, receipt("ssh hpc-ops stat /tmp/other")],
                       [queue, dict(marker, exit_code=1)]):
            with self.subTest(checks=checks):
                reply = self.ask(dict(plan(answer), completed_tools=checks))
                self.assertIn("状态待核实", reply)
                self.assertNotIn("已设置暂停标记", reply)
        self.assertEqual(self.ask(dict(plan(answer), completed_tools=[queue, marker])), answer)
        self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_clipped_commands_use_whole_target_and_require_reliable_pipeline_exit(self):
        prefix = "ssh " + "-o ConnectTimeout=10 " * 10 + "hpc-me "
        self.ask({"status": "stalled", "completed_tools": [receipt(prefix + "scancel 123")]},
                 plan("状态待核实"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertEqual(snapshot["targets"], ["slurm:hpc-me"])
        self.assertEqual(len(snapshot["steps"][0]["command"]), 180)
        answer = "未做任何改动。"
        for suffix in ("squeue | head", "squeue && true", "squeue -u $USER; touch /tmp/x",
                       "'set -o pipefail && squeue | sh'", "squeue $(cat old.log)"):
            with self.subTest(suffix=suffix):
                reply = self.ask(dict(plan(answer), completed_tools=[receipt(prefix + suffix)]))
                self.assertNotIn("未做任何改动", reply)
        check = receipt(prefix + "'set -o pipefail && squeue -u $USER | head -n 20'")
        self.assertEqual(self.ask(dict(plan(answer), completed_tools=[check])), answer)
        self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_unknown_remote_and_overflow_expire_after_bounded_guarded_recoveries(self):
        for writes in ([receipt("for n in 1 2; do ssh hpc-me scancel $n; done")],
                       [receipt(f"ssh host{i} scancel 123") for i in range(25)]):
            with self.subTest(count=len(writes)):
                self.ask({"status": "stalled", "completed_tools": writes}, plan("状态待核实"))
                snapshot = session_history.previous_stall(self.db, "terminal", "chat")
                self.assertEqual(snapshot["targets"], ["?"])
                for _ in range(session_history._UNKNOWN_RECOVERY_TURNS):
                    reply = self.ask(dict(plan("未做任何改动"), completed_tools=[receipt("ssh hpc-me squeue")]))
                    self.assertIn("[stalled_turn_side_effects]", self.prompts[-1][1])
                    self.assertNotIn("未做任何改动", reply)
                    self.assertIn("状态待核实", reply)
                self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))
                self.assertEqual(self.ask(plan("未做任何改动")), "未做任何改动")
                self.assertNotIn("[stalled_turn_side_effects]", self.prompts[-1][1])

    def test_local_paths_mentioning_ssh_or_hpc_do_not_pin_recovery(self):
        writes = [receipt("touch hpc-notes"), receipt("mv ssh.log ssh.old")]
        self.ask({"status": "stalled", "completed_tools": writes}, plan("正在核对"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertEqual(snapshot["targets"], [])
        self.assertIn("状态待核实", self.ask(plan("未做任何改动")))
        self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_stale_recovery_cannot_replace_or_clear_new_stall(self):
        self.ask({"status": "stalled", "completed_tools": [receipt("ssh hpc-ops pause-worker")]},
                 plan("状态待核实"))
        old = session_history.previous_stall(self.db, "terminal", "chat")
        self.ask(self.stalled(), plan("状态待核实"))
        new = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertNotEqual(new["trace_id"], old["trace_id"])
        for verified in (False, True):
            session_history.finish_recovery(self.db, "terminal", "chat", old, verified=verified)
            self.assertEqual(session_history.previous_stall(self.db, "terminal", "chat"), new)

    def test_ttl_bounds_unverified_claude_context_and_legacy_unknowns(self):
        (self.root / "model.json").write_text(json.dumps({"model": "offline", "token": ""}))
        for legacy in (False, True):
            with self.subTest(legacy=legacy), patch("session_history.time") as clock:
                clock.time.return_value = 100
                if legacy:
                    self.db.execute("insert or replace into settings(k,v) values(?,?)", (
                        session_history._stall_key("terminal", "chat"),
                        json.dumps({"status": "stalled", "steps": [], "targets": ["?"]})))
                    self.db.commit()
                else:
                    self.ask(self.stalled(), plan("状态待核实"))
                result = {"content": [{"type": "text", "text": "未做任何改动"}]}
                with patch.dict(os.environ, ROUTER_BACKEND="claude"), \
                        patch("session_history.model_request", return_value=result) as request:
                    self.assertIn("状态待核实", self.ask())
                    self.assertIn("[stalled_turn_side_effects]", request.call_args.args[2]["system"])
                    clock.time.return_value += session_history._STALL_TTL_SECONDS
                    self.assertEqual(self.ask(), "未做任何改动")
                    self.assertNotIn("[stalled_turn_side_effects]", request.call_args.args[2]["system"])
                    self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_exception_after_dispatch_preserves_progress_and_clean_workspace(self):
        self.ask(self.stalled(), plan("状态待核实"))

        def fail_after_dispatch(*args, turn_state, **kwargs):
            turn_state.update(mutated=True, started_jobs=["T123"])
            raise RuntimeError("offline")

        with patch("alwayson.chat_with_gemini", side_effect=fail_after_dispatch):
            reply = self.ask()
        for part in ("收尾时出了异常", "任务 T123 已启动", "当前无未提交的变动", "远端状态待核实"):
            self.assertIn(part, reply)
        self.assertTrue(reply.endswith("[STICKER:baoqian]"))
        self.assertEqual(alwayson.fetch_turns(self.db, "chat")[-1][1], reply)
        self.assertIsNotNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_git_status_does_not_hide_or_trigger_remote_claim(self):
        cautious = "工作区当前无未提交的变动。远端状态待核实。"
        self.assertEqual(self.ask(self.stalled(), plan(cautious)), cautious)
        reply = self.ask(plan(cautious + "未提交任何作业。"))
        self.assertNotIn("未提交任何作业", reply)
        self.assertIn("状态待核实", reply)

    def test_consecutive_stalls_keep_original_write_once(self):
        self.ask(self.stalled(), plan("状态待核实"))
        first = session_history.previous_stall(self.db, "terminal", "chat")
        stalled_check = {"status": "stalled", "last_tool": "run_command",
                         "active_tool_detail": "run_command ssh hpc-me squeue"}
        reply = self.ask(stalled_check, stalled_check)
        second = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertNotEqual(second["trace_id"], first["trace_id"])
        self.assertEqual(second["steps"], first["steps"])
        self.assertIn(alwayson.stalled_prompt(second), self.prompts[-1][1])
        self.assertEqual(self.prompts[-1][1].count("[stalled_turn_side_effects]"), 1)
        self.assertIn("第3步", reply)
        self.assertIn("状态待核实", reply)
        reply = self.ask(plan("未做任何改动。"))
        self.assertIn("scancel 123", self.prompts[-1][1])
        self.assertNotIn("未做任何改动", reply)

    def test_long_trace_keeps_both_ends_and_requires_even_omitted_host(self):
        writes = [receipt(f"ssh hpc-me scancel {i}") for i in range(1, 31)]
        writes[14] = receipt("ssh hpc-other scancel 15")
        self.ask({"status": "stalled", "completed_tools": writes}, plan("状态待核实"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertEqual(snapshot["omitted"], 6)
        self.assertEqual([s["step"] for s in snapshot["steps"]], list(range(1, 13)) + list(range(19, 31)))
        self.assertEqual(len([s for s in self.transcript(snapshot) if s["type"] == "router_tool_step"]), 30)
        self.assertIn("hpc-other", alwayson.stalled_prompt(snapshot))
        check = receipt("ssh hpc-me squeue")
        answer = "作业已全部撤掉。"
        partial = self.ask(dict(plan(answer), completed_tools=[check]))
        self.assertIn("状态待核实", partial)
        self.assertNotIn("已全部撤掉", partial)
        both = [check, receipt("ssh hpc-other squeue")]
        self.assertEqual(self.ask(dict(plan(answer), completed_tools=both)), answer)
        self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_malformed_saved_steps_are_ignored(self):
        for step in (None, "scancel", {}, {"step": 3, "status": "done", "command": []}):
            with self.subTest(step=step):
                self.db.execute("insert or replace into settings(k,v) values(?,?)", (
                    session_history._stall_key("terminal", "chat"),
                    json.dumps({"status": "stalled", "steps": [step]})))
                self.assertIsNone(session_history.previous_stall(self.db, "terminal", "chat"))

    def test_claude_receives_saved_stall_and_guards_reply(self):
        self.ask(self.stalled(), plan("状态待核实"))
        (self.root / "model.json").write_text(json.dumps({"model": "offline", "token": ""}))
        result = {"content": [{"type": "text", "text": "未做任何改动"}]}
        with patch.dict(os.environ, ROUTER_BACKEND="claude"), \
                patch("session_history.model_request", return_value=result) as request:
            reply = self.ask()
        self.assertIn("[stalled_turn_side_effects]", request.call_args.args[2]["system"])
        self.assertIn("scancel 123", request.call_args.args[2]["system"])
        self.assertIn("状态待核实", reply)
        self.assertNotIn("未做任何改动", reply)
        self.assertEqual(alwayson.fetch_turns(self.db, "chat")[-1][1], reply)

    def test_missing_receipts_do_not_establish_a_clean_state(self):
        reply = self.ask({"status": "stalled"}, plan("未执行任何操作。"))
        self.assertIn("状态待核实", reply)
        self.assertNotIn("未执行", reply)

    def test_duplicate_receipt_and_unfinished_call_are_distinct(self):
        abort = self.stalled()
        abort["completed_tools"] = [
            {"name": "run_command", "tool_id": "3", "detail": "ssh hpc-me ...", "status": "DONE"},
        ]
        reply = self.ask(abort, {"status": "timeout"})
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        rows = [r for r in self.transcript(snapshot) if r["type"] == "router_tool_step"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[2]["command"], "ssh hpc-me scancel 123")
        self.assertEqual(rows[2]["exit_code"], 0)
        self.assertEqual(rows[-1]["status"], "stalled")
        self.assertIn("第3步", reply)
        self.assertIn("状态待核实", reply)

    def test_idless_tool_name_receipt_merges_with_logged_call(self):
        log = self.root / "idless.ndjson"
        command = "ssh hpc-me scancel 42"
        log.write_text(json.dumps({"type": "tool_use", "tool_name": "run_command",
                                   "parameters": {"CommandLine": command}}) + "\n", encoding="utf-8")
        completed = {"tool_name": "run_command", "detail": command, "status": "DONE", "exit_code": 0}
        self.ask({"status": "stalled", "log": str(log), "completed_tools": [completed],
                  "active_tool_detail": "run_command ssh hpc-me squeue"}, plan("状态待核实"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        steps = [r for r in self.transcript(snapshot) if r["type"] == "router_tool_step"]
        self.assertEqual([s["status"] for s in steps], ["done", "stalled"])
        self.assertEqual(steps[0]["exit_code"], 0)
        self.assertEqual(len(snapshot["steps"]), 1)

    def test_sparse_envelope_preserves_step_and_unknown_exit_without_audit_file(self):
        abort = {"status": "stalled", "step": 8, "active_tool_detail": "run_command wait",
                 "completed_tools": [{"step": 3, "name": "run_command", "status": "DONE",
                                      "detail": "ssh hpc-me scancel 42"}]}
        with patch("session_history.append", side_effect=OSError("offline")):
            reply = self.ask(abort, plan("未做任何改动"))
        snapshot = session_history.previous_stall(self.db, "terminal", "chat")
        self.assertEqual([s["step"] for s in snapshot["steps"]], [3, 8])
        self.assertIsNone(snapshot["steps"][0]["exit_code"])
        self.assertIn("scancel 42", self.prompts[-1][1])
        self.assertIn("第3步", reply)
        self.assertIn("状态待核实", reply)
