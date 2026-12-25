"""离线检查两个 CLI 的工具事件、恢复摘要及进程组清理。"""

import fcntl
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "xiaor-cluster/control-plane/agy-task"
AGY = runpy.run_path(str(SCRIPT))


class ToolClassificationTests(unittest.TestCase):
    def test_readonly_segments(self):
        classify = AGY["_is_readonly_tool_call"]
        self.assertTrue(classify("read_file", {}))
        for cmd in (
            "ls -lah && cat report | head -4 || tail report; wc -l report",
            "stat f; file f; du -sh .; df -h; free; uptime; date +%F; pwd; whoami; id",
            "ps -ef | grep agy | egrep foo | fgrep bar; pgrep agy",
            "rg 'one|two' .; echo hi; printf '%s' 'a;b'",
            "find . -name '*.py' -type f",
            "git -C /tmp status --short; git --no-pager log -2; git diff; git show",
            "git rev-parse HEAD; git ls-files; git ls-tree HEAD",
            "systemctl --user status demo; systemctl is-active demo; systemctl list-timers",
            "systemctl list-units; systemctl show demo; journalctl --user -u demo -n 20",
            "agentctl status; agentctl overview; ~/opt/bin/agentctl progress --json",
            "agentctl transcript demo id; agentctl workers; agentctl alerts list; agentctl heartbeat",
            "world-state --show; agy-task --status; agy-task --quota; audit-codex --status",
            'sqlite3 -readonly db.sqlite "SELECT count(*) FROM jobs WHERE id > 1;"',
            "sqlite3 db.sqlite 'select * from jobs limit 10' | head",
        ):
            with self.subTest(command=cmd):
                self.assertTrue(classify("run_command", {"parameters": {"CommandLine": cmd}}))
        for tool, field in (("bash", "command"), ("execute_command", "cmd")):
            self.assertTrue(classify(tool, {"parameters": {field: "echo hi"}}))

    def test_any_unknown_or_write_segment_is_unsafe(self):
        classify = AGY["_is_readonly_tool_call"]
        for cmd in (
            None, "", 42, ["ls"], "./cat file", "ls ; unknown", "cat > out", "echo hi >> out",
            "echo hi | tee log", "ls && touch f", "cat $(rm file)", "echo `mv f g`",
            "ls\ncp a b", "echo 'unterminated", "echo x & rm y", "echo x | sudo ls",
            "echo ok || kill 3", "squeue; sbatch job", "bsub job", "scancel 1",
            "date -s now", "file -C -m magic", "rg --pre run pattern", "find . -delete",
            "find . -exec rm {} +", "find . -execdir cmd", "find . -ok cmd", "find . -fprint out",
            "git commit", "git worktree list", "git reset --hard", "git diff --output=file",
            "git -c alias.foo=bar status", "git show --ext-diff", "journalctl --rotate",
            "journalctl --vacuum-time=1d", "systemctl --user restart demo", "agentctl send foo",
            "agentctl heartbeat --write", "agentctl alerts ack --all", "agy-task --clear-cooldown",
            "sed -i s/a/b/g x", "perl -i script", "curl -X POST example", "curl --data body example",
            "python3 -c pass", "sqlite3 file 'delete from jobs'", "sqlite3 db 'select 1; drop table t'",
            'sqlite3 db "select writefile(\'x\',\'y\')"', "sqlite3 db '.shell touch a'",
            "sqlite3 db 'select load_extension(name)'", "echo x | sqlite3 db",
        ):
            with self.subTest(command=cmd):
                self.assertFalse(classify("run_command", {"parameters": {"command": cmd}}))
        self.assertFalse(classify("run_command", {}))
        self.assertFalse(classify("other", {"parameters": {"command": "ls"}}))

    def test_only_matching_step_can_inherit_readonly_and_summaries_are_bounded(self):
        trace = AGY["_ToolTrace"](5)
        for idx in range(15):
            trace.record("run_command", {"cmd": f"ls {idx}"}, "ACTIVE", idx)
            trace.record("run_command", None, "DONE", idx)
        self.assertFalse(trace.has_side_effect_tool)
        done = trace.summary()["completed_tools"]
        self.assertEqual(len(done), 12)
        self.assertEqual(done[0]["detail"], "ls 3")
        self.assertEqual(done[-1]["detail"], "ls 14")
        trace.record("run_command", {"cmd": "ls"}, "ACTIVE", 15)
        trace.record("run_command", None, "DONE", 16)
        self.assertTrue(trace.has_side_effect_tool)

    def test_explicit_new_command_overrides_readonly_step(self):
        trace = AGY["_ToolTrace"](5)
        trace.record("run_command", {"cmd": "ls"}, "ACTIVE", 0)
        trace.record("run_command", {"cmd": "echo hi > x"}, "DONE", 0)
        self.assertTrue(trace.has_side_effect_tool)

    def test_globs_only_allowed_inside_quotes(self):
        classify = AGY["_is_readonly_tool_call"]
        for cmd in ("find . *", "find . ?delete", "find . [-]exec", "cat 'file'*", "ls a | grep [a-z]"):
            with self.subTest(cmd=cmd):
                self.assertFalse(classify("bash", {"parameters": {"command": cmd}}))
        for cmd in ("find . -name '*'", 'ls "file[0-9]?"', "rg '[a-z]*' ."):
            with self.subTest(cmd=cmd):
                self.assertTrue(classify("bash", {"parameters": {"command": cmd}}))

    def test_anonymous_or_mismatched_terminal_frames_cannot_inherit(self):
        for state in ("DONE", "ERROR"):
            for index, name in ((None, "bash"), (0, "run_command"), (0, None)):
                with self.subTest(state=state, index=index, name=name):
                    trace = AGY["_ToolTrace"](5, opencode=True)
                    trace.record("bash", {"command": "ls"}, "ACTIVE", index)
                    if index is None:
                        self.assertFalse(trace.readonly_steps)
                    trace.record(name, {}, state, index)
                    self.assertTrue(trace.has_side_effect_tool)

    def test_completed_and_active_details_redacted_before_clipping(self):
        for cmd in (
            "sshpass -p 'hidden value' ssh machine",
            "sudo /usr/bin/sshpass -phidden ssh machine",
            "expect -c 'spawn ssh machine\nsend \"hidden\"'",
            "PASSWORD='hidden value' API_KEY=hidden TOKEN=hidden command",
            'export TOKEN="line\nhidden"hidden PASSWORD=test"hidden" API_KEY=abc\\ hidden',
            "curl -u user:hidden example.invalid",
            "redis-cli -a hidden ping",
            "mysql -phidden",
            "mysql -p hidden",
            "cat custom+scheme://user:hidden@host/path",
            json.dumps({"api_key": 'test"hidden value'}),
            "deploy --token " + "hidden" * 50,
        ):
            with self.subTest(cmd=cmd):
                trace = AGY["_ToolTrace"](5)
                trace.record("run_command", {"CommandLine": cmd}, "ACTIVE", 0)
                trace.record("run_command", None, "DONE", 0)
                trace.record("bash", {"command": cmd}, "ACTIVE", 1)
                summary = trace.summary()
                self.assertNotIn("hidden", json.dumps(summary))
                self.assertIn("REDACTED", summary["completed_tools"][0]["detail"])
                self.assertIn("REDACTED", summary["active_tool_detail"])


def agy_event(index, state, command=None):
    step = {"step_type": "tool", "state": state, "step_index": index, "tool_name": "run_command"}
    if command is not None:
        step["tool_info"] = {"parameters": {"CommandLine": command}}
    return {"event": "step_update", "step_update": step}


class ToolStreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "opt/bin").mkdir(parents=True)

    def invoke(self, events, *, opencode=False, before="", after="", args=(), prompt="offline"):
        exe = self.home / "opt/bin" / ("opencode" if opencode else "agy")
        exe.write_text(
            "#!/usr/bin/env python3\nimport fcntl, os, signal, time\nfrom pathlib import Path\n"
            + before + "\n"
            + "\n".join(f"print({json.dumps(event)!r}, flush=True)" for event in events)
            + "\n" + after,
            encoding="utf-8",
        )
        exe.chmod(0o755)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--lane", "interactive", "--model", "gemini-test",
             "--cwd", str(self.home), "--exec-settings", "offline.json", *args],
            env={**os.environ, "HOME": str(self.home), "XIAOR_HOME": str(self.home),
                 "AGY_QUOTA_GUARD_DISABLE": "1", "AGY_TASK_LOCK_ENABLED": "0",
                 "OPENCODE_DISABLE": "0", "AGY_TASK_MAX_5H_INTERACTIVE": "0" if opencode else "20"},
            input=prompt, capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertTrue(proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    def test_readonly_active_survives_missing_done_and_error_params_then_interrupt(self):
        response = self.invoke(
            [agy_event(0, "ACTIVE", "agentctl progress"), agy_event(1, "ACTIVE", "cat missing"),
             agy_event(1, "ERROR"), agy_event(0, "DONE")],
            after='Path("interrupt").touch()\nPath("interrupt").write_text("new")\ntime.sleep(8)',
            args=("--interrupt-file", str(self.home / "interrupt"), "--timeout", "5"),
        )
        self.assertFalse(response["had_side_effect_tool"])
        self.assertEqual(response["status"], "interrupted")
        self.assertEqual(response["completed_tools"], [
            {"name": "run_command", "status": "ERROR", "detail": "cat missing"},
            {"name": "run_command", "status": "DONE", "detail": "agentctl progress"},
        ])
        self.assertFalse(response["active_tool_detail"])

    def test_interrupt_drains_newly_arrived_stdout_before_deciding(self):
        for stop in ("", "loop", "force_interrupted"):
            with self.subTest(stop=stop):
                self.check_interrupt_drain(stop)

    def check_interrupt_drain(self, stop):
        watch = AGY["_watch_cli"]
        trace = AGY["_ToolTrace"](5)
        args = SimpleNamespace(interrupt_file="i", interrupt_baseline="",
                               force_interrupt_file="f", force_interrupt_baseline="",
                               tool_stall=0, idle_timeout=0)
        read, write = os.pipe()
        err_read, err_write = os.pipe()
        os.close(err_write)
        os.write(write, b"ready\n")
        signals = {"f": "", "i": ""}

        def read_signal(path):
            # 在首次 select/read 之后、判定插话之前注入写操作，复现缓冲区竞态。
            if path == "i" and not signals["i"]:
                signals["i"] = "new"
                os.write(write, b"queued\n")
                os.close(write)
            return signals[path]

        def handle_line(line):
            if line == "queued":
                if stop == "loop":
                    return "loop", "stop"
                if stop == "force_interrupted":
                    signals["f"] = "new"
                else:
                    trace.record("run_command", {"command": "touch f"}, "ACTIVE", 0)
                    trace.record("run_command", None, "DONE", 0)

        proc = SimpleNamespace(stdout=os.fdopen(read, "rb"), stderr=os.fdopen(err_read, "rb"),
                               poll=lambda: 0)
        with patch.dict(watch.__globals__, _read_signal=read_signal, _kill_proc=lambda _: None):
            status, _ = watch(proc, args, time.time(), 2, handle_line, [], trace)
        self.assertEqual(status, stop)
        if not stop:
            self.assertTrue(trace.has_side_effect_tool)
            self.assertEqual(trace.summary()["completed_tools"][0]["detail"], "touch f")
        self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_unknown_and_write_are_preserved_on_success(self):
        for cmd in (None, "echo hi > f", "unknown-command", "python3 job.py"):
            with self.subTest(cmd=cmd):
                response = self.invoke(
                    [agy_event(0, "ACTIVE", cmd), agy_event(0, "DONE"),
                     {"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}]
                )
                self.assertTrue(response["ok"])
                self.assertTrue(response["had_side_effect_tool"])

    def test_no_tools_uses_sandbox_and_preserves_router_action_output(self):
        schema = self.home / "schema.json"
        schema.write_text('{"type":"object"}', encoding="utf-8")
        action = {"actions": [{"tool": "set_timer", "args_json": "{}"}]}
        result = self.invoke(
            [{"event": "result", "result": {"status": "SUCCESS", "structured_output": action}}],
            before="""import sys
assert "--sandbox" in sys.argv
assert "Router actions" in Path(os.environ["AGY_PROMPT_FILE"]).read_text()""",
            args=("--no-tools", "--schema", str(schema)),
        )
        self.assertEqual(result["data"], action)
        self.assertFalse(result["had_side_effect_tool"])

    def test_timeout_kills_term_resistant_descendant_after_leader_exit(self):
        response = self.invoke(
            [agy_event(0, "ACTIVE", "ls"), agy_event(0, "DONE"),
             agy_event(1, "ACTIVE", "deploy --token hidden-value " + "x" * 200)],
            before="""if os.fork():
    os._exit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
lock = open("running", "w")
fcntl.flock(lock, fcntl.LOCK_EX)""",
            after="time.sleep(9)",
            args=("--timeout", "1"),
        )
        self.assertEqual(response["status"], "timeout")
        self.assertTrue(response["had_side_effect_tool"])
        self.assertEqual(response["completed_tools"][0]["detail"], "ls")
        self.assertIn("deploy", response["active_tool_detail"])
        self.assertNotIn("hidden-value", response["active_tool_detail"])
        self.assertLessEqual(len(response["active_tool_detail"]), len("run_command ") + 140)
        self.assert_descendant_stopped()

    def test_unlimited_timeout_preserves_result_and_terminates_pipe_holder(self):
        started = time.monotonic()
        response = self.invoke(
            [{"event": "result", "result": {"status": "SUCCESS", "response": "done"}}],
            after="""lock = open("running", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
if os.fork():
    os._exit(0)
time.sleep(8)""",
            args=("--timeout", "-1"),
        )
        self.assertEqual(response["text"], "done")
        self.assertTrue(response["ok"])
        self.assertLess(time.monotonic() - started, 4)
        self.assert_descendant_stopped()

    def assert_descendant_stopped(self):
        # 孙进程不退出就会继续持有锁。等待信号送达，无需依赖平台回收孤儿进程的时序。
        with (self.home / "running").open() as lock:
            deadline = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.fail("descendant still holds the file lock after abort")
                    time.sleep(0.02)

    def test_opencode_stall_while_stdin_unread(self):
        def event(idx, state, cmd=None):
            data = {"status": state}
            if cmd:
                data["input"] = {"command": cmd}
            return {"type": "tool_use", "part": {"tool": "bash", "callID": str(idx), "state": data}}

        response = self.invoke(
            [event(0, "running", "echo hi"), event(0, "completed"), event(1, "running", "tail -f log")],
            opencode=True, prompt="x" * 250000, after="time.sleep(8)",
            args=("--tool-stall", "1", "--timeout", "6"),
        )
        self.assertFalse(response["had_side_effect_tool"])
        self.assertEqual(response["status"], "stalled")
        self.assertIn("tail -f log", response["active_tool_detail"])
        self.assertEqual(response["completed_tools"], [{"name": "bash", "status": "DONE", "detail": "echo hi"}])
