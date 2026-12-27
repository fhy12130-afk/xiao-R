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
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "xiaor-cluster/control-plane/agy-task"


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(("AGY_", "CODEX_TASK_"))}


def offline_env(home):
    return {
        **clean_env(), "HOME": str(home), "XIAOR_HOME": str(home),
        "AGY_TASK_STATE": str(home / ".local/state/agy-task"),
        "CODEX_TASK_STATE": str(home / ".local/state/codex-task"),
    }


with patch.dict(os.environ, clean_env(), clear=True):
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
            "world-state --show; agy-task --status; agy-task --status --cached-only; agy-task --quota; audit-codex --status",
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

    def invoke(self, events, *, opencode=False, max_5h=20, before="", after="", args=(), prompt="offline"):
        if opencode:
            usage = self.home / ".local/state/agy-task/usage.jsonl"
            usage.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            usage.write_text(json.dumps({"ts": time.time(), "lane": "interactive", "status": "ok"}) + "\n")
            usage.chmod(0o600)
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
            env={**offline_env(self.home),
                 "AGY_QUOTA_GUARD_DISABLE": "1", "AGY_TASK_LOCK_ENABLED": "0",
                 "OPENCODE_DISABLE": "0", "AGY_TASK_MAX_5H_INTERACTIVE": "1" if opencode else str(max_5h)},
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
            status, _ = watch(proc, args, time.monotonic() + 2, 2, handle_line, [], trace)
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

    def test_zero_env_allows_interactive_without_fallback(self):
        response = self.invoke([{"event": "result", "result": {"status": "SUCCESS", "response": "primary"}}], max_5h=0)
        self.assertEqual(response["text"], "primary")
        records = (self.home / ".local/state/agy-task/usage.jsonl").read_text().splitlines()
        self.assertEqual(len(records), 1)
        self.assertNotEqual(json.loads(records[0]).get("engine"), "opencode")

    def test_auth_expired_hints_require_auth_check(self):
        check = AGY["_is_quota_or_auth_error"]
        for hint in ("provider.auth", "sign-in expired", "sign in with google", "run /connect",
                     "re-authenticate", "authentication failed", "login expired"):
            with self.subTest(hint=hint):
                self.assertTrue(check(None, "", hint.upper(), include_auth=True))
                self.assertFalse(check(None, hint))
        self.assertTrue(check({"type": "provider.auth"}, "", include_auth=True))

    def test_local_quota_file_errors_do_not_start_shared_cooldown(self):
        check = AGY["_is_quota_or_auth_error"]
        for text in ("quota", "failed to read quota.json", "invalid quota cache"):
            with self.subTest(text=text):
                self.assertFalse(check(None, text, include_auth=True))
                self.assertFalse(check(None, "", text, include_auth=True))
        for text in ("quota exceeded", "quota reached", "quota limit", "quota exhausted",
                     "out of quota", "insufficient quota", "HTTP 401", "status=403", "HTTP 429"):
            with self.subTest(text=text):
                self.assertTrue(check(None, text.upper(), include_auth=True))
        result = self.invoke([{"event": "result", "result": {
            "status": "ERROR", "error": "failed to read quota.json",
        }}])
        self.assertEqual(result["status"], "error")
        self.assertFalse((self.home / ".local/state/agy-task/cooldown.json").exists())

    def test_opencode_expired_auth_suppresses_repeat_fallback_but_429_uses_reset(self):
        expired = {"type": "provider.auth",
                   "message": "Your Google AI Ultra plan sign-in expired. Run /connect to sign in with Google again"}
        cooldown = self.home / ".local/state/agy-task/opencode-cooldown.json"
        for event, duration in (
            (expired, 21600),
            ({"type": "error", "error": expired}, 21600),
            ({"type": "error", "error": {"message": "sign-in expired. Resets in 3m"}}, 21600),
            ({"type": "error", "error": {"code": 429, "message": "Resets in 3m"}}, 210),
        ):
            with self.subTest(event=event):
                started = time.time()
                result = self.invoke([event], opencode=True)
                self.assertEqual((result["engine"], result["status"]), ("opencode", "cooldown"))
                record = json.loads(cooldown.read_text())
                self.assertGreaterEqual(record["until"], started + duration)
                self.assertLessEqual(record["until"], time.time() + duration)
                retry = self.invoke([], opencode=True, before='Path("retried").touch()')
                self.assertEqual(retry["status"], "rate_limited")
                self.assertFalse((self.home / "retried").exists())
                cooldown.unlink()

    def test_opencode_cooldown_keeps_strongest_error_across_events_and_stderr(self):
        expired = {"type": "provider.auth", "message": "sign-in expired API_KEY=hidden"}
        limited = {"type": "error", "error": {"code": 429, "message": "Resets in 3m"}}
        ordinary = {"type": "error", "error": "ordinary failure"}
        cooldown = self.home / ".local/state/agy-task/opencode-cooldown.json"
        for events, after, duration, marker in (
            ([expired, ordinary], "", 21600, "provider.auth"),
            ([limited, ordinary], "", 210, "Resets in 3m"),
            ([limited, {"type": "error", "error": expired}, limited], "", 21600, "provider.auth"),
            ([{"type": "step_finish", "error": expired}, ordinary], "", 21600, "provider.auth"),
            ([{"type": "step_finish", "part": {"error": expired}}, ordinary], "", 21600, "provider.auth"),
            ([{"type": "session.error", "properties": {"error": expired}}, ordinary], "", 21600, "provider.auth"),
            ([limited, ordinary], 'os.write(2, b"login expired API_KEY=hidden")', 21600, "login expired"),
        ):
            with self.subTest(events=events, after=after):
                start = time.time()
                result = self.invoke(events, opencode=True, after=after)
                self.assertEqual(result["status"], "cooldown")
                record = json.loads(cooldown.read_text())
                self.assertGreaterEqual(record["until"], start + duration)
                self.assertLessEqual(record["until"], time.time() + duration)
                self.assertIn(marker, record["reason"])
                self.assertNotIn("hidden", str(record) + str(result))
                cooldown.unlink()
        result = self.invoke([{"type": "text", "part": {"text": "Explain provider.auth and quota exceeded"}}],
                             opencode=True)
        self.assertTrue(result["ok"])
        self.assertFalse(cooldown.exists())

    def test_opencode_expired_auth_survives_timeout_and_force_interrupt(self):
        state = self.home / ".local/state/agy-task"
        for status, events, before, after, args in (
            ("timeout", [{"type": "provider.auth"}, {"type": "error", "error": "other"}],
             "", "", ("--timeout", "1")),
            ("force_interrupted", [], 'os.write(2, b"sign-in expired")',
             'Path("stop").write_text("new")', ("--force-interrupt-file", str(self.home / "stop"))),
        ):
            with self.subTest(status=status):
                started = time.time()
                result = self.invoke(events, opencode=True, before=before, after=after + "\ntime.sleep(8)", args=args)
                self.assertEqual(result["status"], status)
                self.assertEqual(json.loads((state / "usage.jsonl").read_text().splitlines()[-1])["status"], status)
                cooldown = state / "opencode-cooldown.json"
                self.assertGreaterEqual(json.loads(cooldown.read_text())["until"], started + 21600)
                cooldown.unlink()

    def test_opencode_cooldown_reads_buffered_errors_on_loop_abort(self):
        trigger = {"type": "tool_use", "part": {"tool": "read", "state": {"status": "running"}}}
        payload = (json.dumps(trigger) + '\n{"type":"provider.auth"}\n').encode()
        for events, before in (
            ([], f"os.write(1, {payload!r})"),
            ([trigger], 'signal.signal(signal.SIGTERM, lambda *_: (os.write(2, b"sign-in expired"), os._exit(0)))'),
        ):
            with self.subTest(before=before):
                started = time.time()
                result = self.invoke(events, opencode=True, before=before, after="time.sleep(8)",
                                     args=("--max-repeat", "1"))
                self.assertEqual(result["status"], "loop")
                cooldown = self.home / ".local/state/agy-task/opencode-cooldown.json"
                self.assertGreaterEqual(json.loads(cooldown.read_text())["until"], started + 21600)
                cooldown.unlink()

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


class GuardIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.state = self.home / ".local/state/agy-task"
        self.state.mkdir(mode=0o700, parents=True)
        self.config = self.home / "router/tunables/agy-task.json"
        self.config.parent.mkdir(mode=0o700, parents=True)
        self.exe = self.home / "opt/bin/agy"
        self.exe.parent.mkdir(parents=True)
        self.exe.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n(Path.home() / 'called').touch()\n"
            "print('{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"ok\"}}')\n"
        )
        self.exe.chmod(0o755)
        self.env = {**offline_env(self.home), "OPENCODE_DISABLE": "1"}

    def run_task(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env, cwd=self.home,
                              input="offline", capture_output=True, text=True, timeout=5, check=False)

    def enable_fallback(self):
        self.env.update(OPENCODE_DISABLE="0", AGY_QUOTA_GUARD_DISABLE="1")
        path = self.state / "cooldown.json"
        path.write_text(json.dumps({"until": time.time() + 3600}))
        path.chmod(0o600)

    def status(self):
        proc = self.run_task("--status", "--cached-only")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.home / "called").exists())
        return json.loads(proc.stdout)

    def test_cached_only_never_probes_when_missing_stale_or_corrupt(self):
        self.assertIsNone(self.status()["cache_age_sec"])
        path = self.state / "quota.json"
        path.write_text("broken")
        path.chmod(0o600)
        self.assertIsNone(self.status()["cache_age_sec"])
        cached = {"checked_ts": time.time() - 12345, "gemini_weekly_fraction": .005}
        path.write_text(json.dumps(cached))
        stats = self.status()
        self.assertGreaterEqual(stats["cache_age_sec"], 12345)
        self.assertTrue(stats["quota"]["quota_guard_active"])
        self.assertEqual(stats["quota"]["gemini_weekly_pct"], .5)
        self.assertEqual(json.loads(path.read_text()), cached)
        self.assertNotEqual(self.run_task("--cached-only", "--quota").returncode, 0)
        self.assertFalse((self.home / "called").exists())

    def test_expired_batch_queue_never_starts_or_charges_either_model(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_BATCH_PACING_SEC="10", OPENCODE_DISABLE="0")
        fallback = self.exe.with_name("opencode")
        fallback.write_bytes(self.exe.read_bytes())
        fallback.chmod(0o755)
        stamp = self.state / ".last-batch-ts"
        previous = str(time.time())
        stamp.write_text(previous)
        stamp.chmod(0o600)
        proc = self.run_task("--timeout", "1")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["preflight"])
        self.assertFalse(result["had_side_effect_tool"])
        self.assertEqual(result["status"], "timeout")
        self.assertNotIn("engine", result)
        self.assertFalse((self.home / "called").exists())
        self.assertEqual(stamp.read_text(), previous)
        self.assertEqual(self.status()["aggregate_24h"], 0)
        self.assertEqual(self.status()["inflight_by_lane"]["batch"], 0)

    def test_interrupt_before_and_during_opencode_preparation_skips_launch(self):
        self.enable_fallback()
        fallback = self.exe.with_name("opencode")
        fallback.write_bytes(self.exe.read_bytes())
        fallback.chmod(0o755)
        for hook in ("opencode_available", "_start_log"):
            signal_path = self.home / hook
            argv = [str(SCRIPT), "--interrupt-file", str(signal_path), "--exec-settings", "offline.json"]
            with self.subTest(hook=hook), patch.dict(os.environ, self.env, clear=True), \
                    patch.object(sys, "argv", argv), patch.object(sys, "stdin", StringIO("offline")), \
                    patch.object(sys, "stdout", StringIO()) as output:
                main = runpy.run_path(str(SCRIPT))["main"]
                original = main.__globals__[hook]

                def interject(*args, original=original, signal_path=signal_path, **kwargs):
                    result = original(*args, **kwargs)
                    signal_path.write_text("new")
                    return result

                with patch.dict(main.__globals__, {hook: interject}):
                    self.assertEqual(main(), 1)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], "interrupted")
                self.assertTrue(result["preflight"])
                self.assertFalse(result["had_side_effect_tool"])
                if hook == "opencode_available":
                    self.assertNotIn("log", result)
                self.assertFalse((self.home / "called").exists())
                self.assertFalse((self.state / "usage.jsonl").read_text())
                self.assertFalse((self.state / ".last-batch-ts").exists())

    def test_batch_queue_reduces_actual_execution_budget(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_BATCH_PACING_SEC="1.5")
        stamp = self.state / ".last-batch-ts"
        self.exe.write_text(
            "#!/usr/bin/env python3\nimport time\nfrom pathlib import Path\n"
            "(Path.home() / 'called').touch()\ntime.sleep(2.3)\n"
            "print('{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"late\"}}')\n"
        )
        stamp.write_text(str(time.time()))
        stamp.chmod(0o600)
        proc = self.run_task("--timeout", "3")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertTrue((self.home / "called").exists())
        self.assertEqual(json.loads(proc.stdout)["status"], "timeout")
        record = json.loads((self.state / "usage.jsonl").read_text())
        self.assertEqual(record["status"], "timeout")
        self.assertLess(record["seconds"], 2.3)
        self.assertEqual(json.loads((self.state / "inflight.json").read_text()), {})

    def test_total_deadline_caps_optional_execution_lock_wait(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_TASK_LOCK_ENABLED="1")
        path = self.state / ".lock"
        path.touch(mode=0o600)
        with path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = self.run_task("--timeout", "1", "--lock-wait", "15")
            result = json.loads(proc.stdout)
            self.assertEqual(result["status"], "timeout")
            self.assertTrue(result["preflight"])
            self.assertFalse((self.home / "called").exists())
            self.assertFalse((self.state / ".last-batch-ts").exists())

    def test_tunables_status_execution_and_rejection_are_consistent(self):
        self.env.update(AGY_TASK_MAX_5H_INTERACTIVE="private-invalid", AGY_TASK_MAX_DAY="121",
                        AGY_QUOTA_GUARD_DISABLE="1", AGY_TASK_LOG_KEEP_DAYS="bad")
        self.config.write_text(json.dumps({"version": 1, "agy_task": {
            "interactive_max_5h": 1, "batch_pacing_sec": 12, "xiaor_bg_max_day": 201,
        }}))
        (self.state / "usage.jsonl").write_text(json.dumps({
            "ts": time.time(), "lane": "interactive", "status": "ok",
        }) + "\n")
        self.config.chmod(0o600)
        (self.state / "usage.jsonl").chmod(0o600)
        stats = self.status()
        self.assertEqual(stats["tunables"]["state"], "loaded")
        self.assertEqual(stats["interactive_max_5h"], 1)
        self.assertEqual(stats["max_day"], 121)
        self.assertEqual(stats["batch_pacing_sec"], 12)
        self.assertFalse(stats["execution_lock_enabled"])
        self.assertEqual(stats["aggregate_max_5h"], 0)
        self.assertEqual(stats["aggregate_max_day"], 121 + 240 + 90 + 201)
        self.assertEqual(stats["aggregate_5h"], 1)
        self.assertEqual(stats["tunables"]["sources"]["max_day"], "env")
        self.assertEqual(stats["tunables"]["sources"]["interactive_max_5h"], "json")
        self.assertTrue(stats["tunables"]["warnings"])
        self.assertNotIn("private-invalid", json.dumps(stats))
        self.config.write_text("broken-sensitive")
        self.assertEqual(self.status()["tunables"]["state"], "degraded")
        proc = self.run_task("--lane", "interactive")
        self.assertEqual(json.loads(proc.stdout)["status"], "rate_limited")
        self.assertIn("warning", proc.stderr)
        self.assertNotIn("broken-sensitive", proc.stdout + proc.stderr)
        self.assertNotIn("private-invalid", proc.stdout + proc.stderr)
        self.assertFalse((self.home / "called").exists())

    def test_output_protection_and_normal_workspace(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_ALLOW_TEST_PACING="1", AGY_BATCH_PACING_SEC="0")
        original_exe = self.exe.read_bytes()
        link = self.home / "redirect"
        link.symlink_to(self.config.parent, target_is_directory=True)
        leaf = self.home / "link"
        leaf.symlink_to(self.home / "anywhere")
        for path in (self.exe, self.config, self.home / "router/agy-router-settings.json",
                     self.state / "inflight.json", self.home / ".local/state/codex-task/cooldown.json",
                     link / "extra", leaf):
            for flag in ("--out", "--raw-log"):
                with self.subTest(flag=flag, path=path):
                    result = self.run_task(flag, str(path))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)["status"], "ok")
                    self.assertIn("warning: " + flag, result.stderr)
                    self.assertNotIn(str(path), result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(self.exe.read_bytes(), original_exe)
                    self.assertEqual(json.loads((self.state / "inflight.json").read_text()), {})
                    self.assertTrue(link.is_symlink() and leaf.is_symlink())
                    for denied in (self.config, self.home / "router/agy-router-settings.json",
                                   self.home / ".local/state/codex-task/cooldown.json",
                                   self.config.parent / "extra", self.home / "anywhere"):
                        self.assertFalse(denied.exists())
        out = self.home / "workspace/result.json"
        log = self.home / "workspace/trace.txt"
        result = self.run_task("--out", str(out), "--raw-log", str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(out.read_text()), json.loads(result.stdout))
        self.assertIn("SUCCESS", log.read_text())

    def test_optional_output_failures_do_not_mask_results_or_cooldowns(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_ALLOW_TEST_PACING="1", AGY_BATCH_PACING_SEC="0")
        bad = self.home / "private-unwritable-value"
        bad.write_text("unchanged")
        unsafe = self.home / "private-symlink-value"
        unsafe.symlink_to(bad)
        for opencode in (False, True):
            if opencode:
                self.enable_fallback()
            exe = self.exe.with_name("opencode") if opencode else self.exe
            cooldown = self.state / ("opencode-cooldown.json" if opencode else "cooldown.json")
            for code in (None, 429, 401, 403):
                with self.subTest(opencode=opencode, code=code):
                    error = {"code": code, "message": "service refused"}
                    if opencode:
                        event = {"type": "error", "error": error} if code else {"type": "text", "part": {"text": "done"}}
                    else:
                        result = {"status": "ERROR", "error": error} if code else {"status": "SUCCESS", "response": "done"}
                        event = {"event": "result", "result": result}
                    exe.write_text(f"#!/usr/bin/env python3\nprint({json.dumps(event)!r})\n")
                    exe.chmod(0o755)
                    out, raw = (unsafe, self.config) if code == 401 else (bad / "out", bad / "raw")
                    proc = self.run_task("--out", str(out), "--raw-log", str(raw))
                    self.assertIn("--out", proc.stderr)
                    self.assertIn("--raw-log", proc.stderr)
                    self.assertNotIn(bad.name, proc.stderr + proc.stdout)
                    self.assertNotIn(unsafe.name, proc.stderr + proc.stdout)
                    self.assertTrue(unsafe.is_symlink())
                    self.assertFalse(self.config.exists())
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertEqual(proc.returncode, int(bool(code)), proc.stderr)
                    response = json.loads(proc.stdout)
                    self.assertEqual(response["status"], "cooldown" if code else "ok")
                    self.assertEqual(response.get("engine") == "opencode", opencode)
                    usage = json.loads((self.state / "usage.jsonl").read_text().splitlines()[-1])
                    self.assertEqual(usage["status"], response["status"])
                    self.assertEqual(usage.get("engine") == "opencode", opencode)
                    if code:
                        self.assertGreater(json.loads(cooldown.read_text())["until"], time.time())
                        cooldown.unlink()
                    else:
                        self.assertEqual(response["text"], "done")
        self.assertEqual(bad.read_text(), "unchanged")

    def test_opencode_preflight_rejects_unsafe_or_unwritable_cooldown_files(self):
        self.env.update(OPENCODE_DISABLE="0", AGY_QUOTA_GUARD_DISABLE="1", AGY_TASK_MAX_5H="1")
        ledger = self.state / "usage.jsonl"
        ledger.write_text(json.dumps({"ts": time.time(), "lane": "batch", "status": "ok"}) + "\n")
        ledger.chmod(0o600)
        exe = self.exe.with_name("opencode")
        exe.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n(Path.home() / 'fallback').touch()\n"
            "print('{\"type\":\"text\",\"part\":{\"text\":\"done\"}}')\n"
        )
        exe.chmod(0o755)
        for name in ("opencode-cooldown.json.lock", "opencode-cooldown.json"):
            path = self.state / name
            for mode in (0o664, 0o400):
                with self.subTest(name=name, mode=mode):
                    raw = b'{"until": 0, "reason": "private-value"}'
                    path.write_bytes(raw)
                    path.chmod(mode)
                    proc = self.run_task()
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout)["status"], "rate_limited")
                    self.assertIn("warning: OpenCode", proc.stderr)
                    self.assertNotIn("private-value", proc.stderr + proc.stdout)
                    self.assertFalse((self.home / "called").exists())
                    self.assertFalse((self.home / "fallback").exists())
                    self.assertEqual(path.stat().st_mode & 0o777, mode)
                    self.assertEqual(path.read_bytes(), raw)
                    path.chmod(0o600)
        retry = self.run_task()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((self.home / "fallback").exists())
        self.assertEqual(json.loads(retry.stdout)["engine"], "opencode")
        records = [json.loads(line) for line in (self.state / "usage.jsonl").read_text().splitlines()]
        self.assertEqual([r["status"] for r in records], ["ok"] + ["rate_limited"] * 4 + ["ok"])

    def test_cooldown_write_failure_or_timeout_preserves_provider_result_and_usage(self):
        self.env.update(AGY_QUOTA_GUARD_DISABLE="1", AGY_ALLOW_TEST_PACING="1", AGY_BATCH_PACING_SEC="0")
        victim = self.home / "private-destination"
        victim.write_text("unchanged")
        for opencode in (False, True):
            if opencode:
                self.enable_fallback()
            exe = self.exe.with_name("opencode") if opencode else self.exe
            cooldown = self.state / ("opencode-cooldown.json" if opencode else "cooldown.json")
            lock = cooldown.with_suffix(".json.lock")
            for code, damage in ((429, "mode"), (401, "file-link"), (403, "lock-link"), (429, "held")):
                with self.subTest(opencode=opencode, code=code, damage=damage):
                    error = {"code": code, "message": "service refused"}
                    event = ({"type": "error", "error": error} if opencode else
                             {"event": "result", "result": {"status": "ERROR", "error": error}})
                    mutation = {
                        "mode": "lock.chmod(0o664)",
                        "file-link": "cooldown.unlink(missing_ok=True); cooldown.symlink_to(victim)",
                        "lock-link": "lock.unlink(); lock.symlink_to(victim)",
                        "held": "",
                    }[damage]
                    exe.write_text(
                        "#!/usr/bin/env python3\nfrom pathlib import Path\n"
                        f"lock, cooldown, victim = map(Path, {(str(lock), str(cooldown), str(victim))!r})\n"
                        f"{mutation}\nprint({json.dumps(event)!r})\n"
                    )
                    exe.chmod(0o755)
                    lock.touch(mode=0o600)
                    with lock.open("a+") as fd:
                        if damage == "held":
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        proc = self.run_task("--timeout", "1")
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    self.assertIn("warning: " + ("OpenCode" if opencode else "AGY"), proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertNotIn(victim.name, proc.stderr + proc.stdout)
                    self.assertEqual(victim.read_text(), "unchanged")
                    result = json.loads(proc.stdout)
                    self.assertEqual(result["status"], "cooldown")
                    self.assertIn("冷却记录未写入", result["error"])
                    self.assertIn("service refused", result["error"])
                    usage = json.loads((self.state / "usage.jsonl").read_text().splitlines()[-1])
                    self.assertEqual(usage["status"], result["status"])
                    self.assertEqual(usage["error"], result["error"])
                    self.assertEqual(usage.get("engine") == "opencode", opencode)
                    self.assertEqual(json.loads((self.state / "inflight.json").read_text()), {})
                    lock.unlink()
                    cooldown.unlink(missing_ok=True)
        self.assertEqual(len((self.state / "usage.jsonl").read_text().splitlines()), 8)

    def test_opencode_accounting_errors_keep_result_and_replay_same_receipt_once(self):
        self.enable_fallback()
        exe = self.exe.with_name("opencode")
        ledger = self.state / "usage.jsonl"
        cooldown = self.state / "opencode-cooldown.json"
        # Inject the failure at the first append, including an ambiguous write
        # where the entire line landed but the caller received an I/O error.
        wrapper = """
import json, runpy, sys
from pathlib import Path
_, script, fault = sys.argv
sys.argv = [script]
task = runpy.run_path(script)
guard = task["guard"]
append = guard.append_usage
def fail(path, rec, **kw):
    Path("attempt.json").write_text(json.dumps(rec))
    if fault == "config":
        raise guard.tunables.ConfigError("private-accounting-detail")
    if fault == "after":
        append(path, rec, **kw)
    raise OSError("private-accounting-detail")
guard.append_usage = fail
sys.exit(task["main"]())
"""
        expected = []
        for fault in ("config", "before", "after"):
            for limited in (False, True):
                with self.subTest(fault=fault, limited=limited):
                    event = ({"type": "error", "error": {"code": 429, "message": "service refused"}}
                             if limited else {"type": "text", "part": {"text": "done"}})
                    exe.write_text(f"#!/usr/bin/env python3\nprint({json.dumps(event)!r})\n")
                    exe.chmod(0o755)
                    proc = subprocess.run([sys.executable, "-c", wrapper, str(SCRIPT), fault],
                                          env=self.env, cwd=self.home, input="offline", text=True,
                                          capture_output=True, timeout=5, check=False)
                    self.assertEqual(proc.returncode, int(limited), proc.stderr)
                    self.assertIn("warning:", proc.stderr)
                    self.assertNotIn("private-accounting-detail", proc.stderr + proc.stdout)
                    result = json.loads(proc.stdout)
                    self.assertEqual(result["engine"], "opencode")
                    self.assertEqual(result["status"], "cooldown" if limited else "ok")
                    record = json.loads((self.home / "attempt.json").read_text())
                    self.assertNotIn(record["admission_id"], [r["admission_id"] for r in expected])
                    self.assertEqual(record["status"], result["status"])
                    self.assertEqual(record["engine"], "opencode")
                    if limited:
                        self.assertIn("service refused", result["error"])
                        self.assertEqual(record["error"], result["error"])
                        self.assertGreater(json.loads(cooldown.read_text())["until"], time.time())
                        cooldown.unlink()
                    else:
                        self.assertEqual(result["text"], "done")
                        self.assertEqual(record["usage"], result["usage"])
                    receipt = self.state / f".pending-usage-{record['admission_id']}.json"
                    self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(json.loads(receipt.read_text()), record)
                    self.assertEqual([json.loads(line) for line in ledger.read_text().splitlines()],
                                     expected + ([record] if fault == "after" else []))
                    expected.append(record)
                    for _ in range(2):
                        stats = self.status()
                        self.assertEqual(stats["aggregate_24h"], 0)
                        self.assertEqual(stats["pending_usage_count"], 0)
                        self.assertFalse(receipt.exists())
                        self.assertEqual([json.loads(line) for line in ledger.read_text().splitlines()], expected)

    def test_offline_environment_ignores_host_overrides(self):
        host = self.home / "host-state"
        with patch.dict(os.environ, {"AGY_TASK_STATE": str(host), "CODEX_TASK_STATE": str(host),
                                     "AGY_TASK_MAX_5H": "35", "CODEX_TASK_TUNABLES_FILE": str(host)}):
            self.env = offline_env(self.home)
            self.assertNotIn("CODEX_TASK_TUNABLES_FILE", self.env)
            self.assertNotEqual(self.env["CODEX_TASK_STATE"], str(host))
            self.assertEqual(self.status()["max_5h"], 0)
            self.assertFalse(host.exists())

    def test_outputs_replaced_by_links_after_preflight_are_skipped(self):
        self.env["AGY_QUOTA_GUARD_DISABLE"] = "1"
        self.exe.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n"
            "for name in ('raw', 'out'):\n"
            "    (Path.home() / name).symlink_to(Path.home() / 'private-destination')\n"
            "print('{\"event\":\"result\",\"result\":{\"status\":\"ERROR\",\"error\":{\"code\":429}}}')\n"
        )
        # Failure of the optional internal log must be equally harmless.
        (self.state / "runs").write_text("not a directory")
        proc = self.run_task("--out", str(self.home / "out"), "--raw-log", str(self.home / "raw"))
        self.assertEqual(json.loads(proc.stdout)["status"], "cooldown")
        self.assertIn("--out", proc.stderr)
        self.assertIn("--raw-log", proc.stderr)
        self.assertNotIn("private-destination", proc.stderr)
        self.assertFalse((self.home / "private-destination").exists())
        self.assertGreater(json.loads((self.state / "cooldown.json").read_text())["until"], time.time())
        self.assertEqual(json.loads((self.state / "usage.jsonl").read_text())["status"], "cooldown")
