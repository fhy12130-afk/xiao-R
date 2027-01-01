"""Tests for codex-task subscription guardrails and audit-codex blind auditor."""
from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_TASK = REPO_ROOT / "xiaor-cluster/control-plane/codex-task"
AUDIT_CODEX = REPO_ROOT / "xiaor-cluster/control-plane/audit-codex"


def _make_fake_codex(directory: Path) -> Path:
    script = directory / "fake_codex.py"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
out_file = None
for i, a in enumerate(args):
    if a == "-o" and i + 1 < len(args):
        out_file = Path(args[i + 1])

# Record launch timestamp if requested
log_path = os.environ.get("FAKE_CODEX_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "pid": os.getpid(), "args": args}) + "\\n")

sleep_s = float(os.environ.get("FAKE_CODEX_SLEEP", "0"))
if sleep_s > 0:
    time.sleep(sleep_s)

mode = os.environ.get("FAKE_CODEX_MODE", "ok")
if mode == "429":
    sys.stderr.write("Error 429: Rate limit exceeded. Try again in 45 minutes.\\n")
    sys.exit(1)
if mode == "401":
    sys.stderr.write("HTTP 401 Unauthorized: Bearer supersecret_tok_999999 refresh_token expired\\n")
    sys.exit(1)
if mode == "403":
    sys.stderr.write("HTTP 403 Forbidden\\n")
    sys.exit(1)
if mode == "fail":
    sys.stderr.write("Internal execution error\\n")
    sys.exit(1)
if mode == "json_review":
    reply = json.dumps({"verdict": "pass", "reason": "checked ok"})
elif mode == "audit":
    reply = json.dumps({
        "verdict": "pass",
        "answer": "yes",
        "confidence": "high",
        "issues": [],
        "evidence_used": ["evidence/metrics.txt"],
        "summary": "证据充分",
    }, ensure_ascii=False)
else:
    reply = f"OK:{prompt.strip()[:40]}"

print(json.dumps({"type": "thread.started", "thread_id": "thr-test-1"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}))
if out_file is not None:
    out_file.write_text(reply + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


class CodexTaskGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="codex-task-test-")
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.codex_home = self.root / "codex_home"
        self.codex_home.mkdir()
        (self.codex_home / "auth.json").write_text(json.dumps({
            "auth_mode": "chatgpt",
            "tokens": {"access_token": "tok-test", "refresh_token": "ref-test"},
        }))
        (self.codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n')
        self.xhome = self.root / "xiaor"
        (self.xhome / "router/evolve").mkdir(parents=True)
        self.work = self.root / "work"
        self.work.mkdir()
        self.fake = _make_fake_codex(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CODEX_TASK_", "AGY_", "FAKE_CODEX_"))}
        env.update({
            "HOME": str(self.root),
            "CODEX_TASK_STATE": str(self.state),
            "AGY_TASK_STATE": str(self.root / "agy-state"),
            "CODEX_TASK_HOME": str(self.codex_home),
            "CODEX_TASK_BIN": str(self.fake),
            "CODEX_TASK_NO_SG": "1",
            "CODEX_TASK_NO_PROXY": "1",
            "CODEX_TASK_PACING_SEC": "0",
            "CODEX_TASK_ALLOW_TEST_PACING": "1",
            "CODEX_TASK_MAX_CONCURRENCY": "2",
            "CODEX_TASK_MAX_5H": "12",
            "CODEX_TASK_MAX_DAY": "30",
            "XIAOR_HOME": str(self.xhome),
        })
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def _write_tunables(self, **fields):
        path = self.xhome / "router/tunables/codex-task.json"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "codex_task": fields}), encoding="utf-8")
        path.chmod(0o600)
        return path

    def _run(self, argv, *, prompt="hello", env_extra=None):
        return subprocess.run(
            [sys.executable, str(CODEX_TASK), *argv],
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
            env=self._env(**(env_extra or {})),
            timeout=20,
        )

    def test_real_defaults_without_tuning_env_and_production_pacing(self):
        clear = {
            "CODEX_TASK_MAX_5H": None, "CODEX_TASK_MAX_DAY": None, "CODEX_TASK_MAX_CONCURRENCY": None,
            "CODEX_TASK_PACING_SEC": None, "CODEX_TASK_ALLOW_TEST_PACING": None,
        }
        p = self._run(["status"], env_extra=clear)
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual((data["max_5h"], data["max_day"], data["concurrency"]["max"], data["pacing_sec"]),
                         (40, 80, 2, 60.0))
        self.assertEqual(data["tunables"]["state"], "default")
        self.assertEqual(set(data["tunables"]["sources"].values()), {"default"})
        self.assertTrue(data["can_launch"])
        self.assertEqual(data["blocked_by"], [])

        self._write_tunables(max_5h=3, pacing_sec=17.5)
        clear["CODEX_TASK_PACING_SEC"] = "0"
        status = json.loads(self._run(["status"], env_extra=clear).stdout)
        self.assertEqual(status["max_5h"], 3)
        self.assertEqual(status["pacing_sec"], 17.5)
        self.assertEqual(status["tunables"]["sources"]["pacing_sec"], "json")
        self.assertTrue(status["tunables"]["warnings"])

    def test_model_and_effort_precedence_and_validation(self):
        self._write_tunables(default_model="gpt-6.1-sol", default_effort="low")
        base = ["ask", "-C", str(self.work)]
        env = {"CODEX_TASK_MODEL": "gpt-6.2-astra", "CODEX_TASK_EFFORT": "medium"}
        for args, extra, model, effort in (
            ([], {}, "gpt-6.1-sol", "low"),
            ([], env, "gpt-6.2-astra", "medium"),
            (["--model", "gpt-6.2-sol", "--effort", "ultra"], env, "gpt-6.2-sol", "ultra"),
        ):
            p = self._run(base + args, env_extra=extra)
            self.assertEqual(p.returncode, 0, p.stderr)
            data = json.loads(p.stdout)
            self.assertEqual((data["model"], data["effort"]), (model, effort))
        for field in ("--model", "--effort"):
            valid = "high" if field == "--effort" else "gpt-6.3-astra"
            duplicate = self._run(base + [field, "private-value", field, valid])
            self.assertEqual(duplicate.returncode, 2)
            self.assertNotIn("private-value", duplicate.stdout + duplicate.stderr)
            for value in ("", "private-value", 'x"malformed'):
                with self.subTest(field=field, value=value):
                    p = self._run(base + [field, value], env_extra=env)
                    self.assertEqual(p.returncode, 2)
                    self.assertEqual(json.loads(p.stdout)["status"], "invalid_args")
                    if value:
                        self.assertNotIn(value, p.stdout + p.stderr)

    def test_rejected_and_degraded_configuration_warn_and_preserve_limits(self):
        env = {"CODEX_TASK_MAX_5H": None, "CODEX_TASK_MAX_DAY": None}
        path = self._write_tunables(skip_auth_check="do-not-disclose")
        p = self._run(["ask", "-C", str(self.work)], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("rejected", p.stderr)
        self.assertNotIn("do-not-disclose", p.stdout + p.stderr)
        self._write_tunables(max_5h=1)
        loaded = json.loads(self._run(["status"], env_extra=env).stdout)
        self.assertEqual(loaded["tunables"]["state"], "loaded")
        self.assertFalse(loaded["can_launch"])
        self.assertIn("max_5h", loaded["blocked_by"])
        path.unlink()
        denied = self._run(["ask", "-C", str(self.work)], env_extra=env)
        self.assertEqual(denied.returncode, 75, denied.stdout)
        self.assertIn("degraded", denied.stderr)
        self.assertEqual(json.loads(denied.stdout)["status"], "quota_cap")
        self._write_tunables(max_5h=2)
        recovered = json.loads(self._run(["status"], env_extra=env).stdout)
        self.assertTrue(recovered["can_launch"])
        self.assertEqual(recovered["last_5h"], 1)

    def test_host_guard_settings_do_not_leak_to_children(self):
        foreign = self.root / "foreign"
        with mock.patch.dict(os.environ, AGY_TASK_STATE=str(foreign), CODEX_TASK_STATE=str(foreign),
                             AGY_BATCH_PACING_SEC="0", CODEX_TASK_TUNABLES_FILE="host-only",
                             AGY_TASK_TUNABLES_FILE="host-only", AGY_QUOTA_GUARD_DISABLE="1"):
            env = self._env()
            self.assertEqual(env["AGY_TASK_STATE"], str(self.root / "agy-state"))
            self.assertEqual(env["CODEX_TASK_STATE"], str(self.state))
            for name in ("AGY_BATCH_PACING_SEC", "AGY_QUOTA_GUARD_DISABLE",
                         "AGY_TASK_TUNABLES_FILE", "CODEX_TASK_TUNABLES_FILE"):
                self.assertNotIn(name, env)
            self.assertEqual(self._run(["status"]).returncode, 0)
        self.assertFalse(foreign.exists())

    def test_readonly_source_limit_survives_status_and_launch_recheck(self):
        path = self._write_tunables(max_5h=1)
        path.chmod(0o644)
        lock = path.parent / ".tunables.lock"
        env = {"CODEX_TASK_MAX_5H": None, "CODEX_TASK_MAX_DAY": None, "FAKE_CODEX_LOG": self.root / "starts"}
        ask = ["ask", "-C", str(self.work)]
        path.parent.chmod(0o555)
        first = self._run(ask, env_extra=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(list(path.parent.iterdir()), [path])
        for existing in (False, True):
            if existing:
                path.parent.chmod(0o755)
                lock.touch(mode=0o444)
                path.parent.chmod(0o555)
            status = json.loads(self._run(["status"], env_extra=env).stdout)
            self.assertEqual(status["tunables"]["state"], "loaded")
            self.assertEqual(status["max_5h"], 1)
            self.assertIn("max_5h", status["blocked_by"])
            denied = self._run(ask, env_extra=env)
            self.assertEqual(denied.returncode, 75, denied.stderr)
            self.assertEqual(json.loads(denied.stdout)["status"], "quota_cap")
        path.parent.chmod(0o700)
        self.assertEqual(len((self.root / "starts").read_text().splitlines()), 1)

    def test_unsynchronized_config_never_launches_with_defaults(self):
        path = self._write_tunables(max_5h=1)
        log = self.root / "starts"
        env = {"CODEX_TASK_MAX_5H": None, "FAKE_CODEX_LOG": log}
        lock = path.parent / ".tunables.lock"
        lock.touch()
        lock.chmod(0o664)
        for args in (["status"], ["ask", "-C", str(self.work)]):
            result = self._run(args, env_extra=env)
            self.assertEqual(result.returncode, 75, result.stderr)
            data = json.loads(result.stdout)
            self.assertFalse(data["can_launch"])
            self.assertIn("tunables", data["blocked_by"])
            self.assertNotIn("max_5h", data)
        self.assertFalse(log.exists())

    def test_probe_error_on_high_slot_blocks_even_with_spare_capacity(self):
        real_open = os.open
        launch_log = self.root / "starts"
        env = self._env(CODEX_TASK_MAX_CONCURRENCY="4", FAKE_CODEX_LOG=launch_log)
        with mock.patch.dict(os.environ, env, clear=True):
            main = runpy.run_path(str(CODEX_TASK))["main"]
            for code in (errno.EACCES, errno.EIO):
                def fail_high_slot(path, *args, code=code, **kwargs):
                    if str(path).endswith("slot-3.lock"):
                        raise OSError(code, "private-error-text")
                    return real_open(path, *args, **kwargs)

                with self.subTest(code=code), mock.patch.object(os, "open", fail_high_slot):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(main(["status"]), 0)
                    status = json.loads(output.getvalue())
                    self.assertFalse(status["can_launch"])
                    self.assertIn("slot_probe_error", status["blocked_by"])
                    self.assertEqual(status["concurrency"]["active_slots"], [3])
                    errors = [{"slot": 3, "error": errno.errorcode[code]}]
                    self.assertEqual(status["slot_probe_errors"], errors)
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(main(["ask", "-C", str(self.work), "--prompt", "offline"]), 75)
                    denied = json.loads(output.getvalue())
                    self.assertEqual(denied["status"], "guard_error")
                    self.assertEqual(denied["detail"]["slot_probe_errors"], errors)
                    self.assertNotIn("private-error-text", str((status, denied)))
                    self.assertFalse(launch_log.exists())
                    self.assertFalse((self.state / "inflight.json").exists())
        # No physical slot files is normal on first start.
        status = json.loads(self._run(["status"]).stdout)
        self.assertEqual(status["slot_probe_errors"], [])
        self.assertTrue(status["can_launch"])

    def test_slot_link_and_fifo_cannot_be_treated_as_free(self):
        self.state.mkdir(mode=0o700)
        slot = self.state / "slot-3.lock"
        for kind in ("link", "fifo"):
            with self.subTest(kind=kind):
                if kind == "link":
                    slot.symlink_to(self.root / "missing")
                else:
                    os.mkfifo(slot)
                status = json.loads(self._run(["status"]).stdout)
                self.assertEqual(status["slot_probe_errors"][0]["slot"], 3)
                self.assertFalse(status["can_launch"])
                result = self._run(["ask", "-C", str(self.work)])
                self.assertEqual(result.returncode, 75)
                self.assertFalse((self.state / "usage.jsonl").exists())
                slot.unlink()

    def test_high_slot_is_counted_after_lowering_four_to_one(self):
        self.state.mkdir(mode=0o700)
        self._write_tunables(max_concurrency=4)
        env = {"CODEX_TASK_MAX_CONCURRENCY": None}
        with (self.state / "slot-3.lock").open("w") as high:
            fcntl.flock(high, fcntl.LOCK_EX)
            before = json.loads(self._run(["status"], env_extra=env).stdout)
            self.assertTrue(before["can_launch"])
            self.assertEqual(before["concurrency"]["max"], 4)
            self._write_tunables(max_concurrency=1)
            after = json.loads(self._run(["status"], env_extra=env).stdout)
            self.assertEqual(after["concurrency"]["active_slots"], [3])
            self.assertEqual(after["concurrency"]["max"], 1)
            self.assertTrue(after["tunables"]["draining"])
            self.assertFalse(after["can_launch"])
            self.assertIn("concurrency", after["blocked_by"])
            p = self._run(["ask", "-C", str(self.work), "--lock-wait", "0"], env_extra=env)
            self.assertEqual(p.returncode, 75, p.stdout)
            self.assertEqual(json.loads(p.stdout)["status"], "busy")
            self.assertFalse((self.state / "usage.jsonl").exists())
        p = self._run(["ask", "-C", str(self.work)], env_extra=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["slot"], 0)

    def _change_while_queued(self, name, change):
        self.state.mkdir(mode=0o700, exist_ok=True)
        out = self.work / name
        cmd = [sys.executable, str(CODEX_TASK), "ask", "-C", str(self.work), "--out-dir", str(out),
               "--lock-wait", "10", "--prompt", "queued"]
        env = self._env(CODEX_TASK_MAX_5H=None, CODEX_TASK_MAX_DAY=None, CODEX_TASK_MAX_CONCURRENCY=None)
        with (self.state / "launch.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as proc:
                try:
                    deadline = time.monotonic() + 5
                    while not out.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(out.exists(), "queued process did not reach the launch gate")
                    change(out)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                stdout, stderr = proc.communicate(timeout=10)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

    def test_queue_reloads_limits_and_model_inside_launch_lock(self):
        self._write_tunables(max_5h=10)
        p = self._change_while_queued("first", lambda _: self._write_tunables(
            max_5h=5, default_model="gpt-6.1-sol", default_effort="medium"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["model"], "gpt-6.1-sol")
        self.assertEqual(json.loads(p.stdout)["effort"], "medium")
        denied = self._change_while_queued("second", lambda _: self._write_tunables(max_5h=1))
        self.assertEqual(denied.returncode, 75, denied.stderr)
        self.assertEqual(json.loads(denied.stdout)["status"], "quota_cap")
        self.assertEqual(len((self.state / "usage.jsonl").read_text().splitlines()), 1)

    def test_output_swap_during_queue_does_not_write_or_leak_reservations(self):
        target = self.xhome / "router/tunables"
        target.mkdir(parents=True)

        def swap(out):
            out.rename(self.work / "original")
            out.symlink_to(target, target_is_directory=True)

        p = self._change_while_queued("swapped", swap)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(json.loads(p.stdout)["status"], "forbidden_path")
        self.assertEqual(list(target.iterdir()), [])
        status = json.loads(self._run(["status"]).stdout)
        self.assertEqual(status["inflight"], 0)
        self.assertEqual(status["concurrency"]["active_slots"], [])

    def test_status_and_auth_checks(self):
        p = self._run(["status"], prompt="")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["concurrency"]["max"], 2)
        self.assertEqual(data["max_5h"], 12)
        self.assertEqual(data["max_day"], 30)

        # Reject aaaapi provider misconfiguration
        (self.codex_home / "config.toml").write_text('model_provider = "aaaapi"\n')
        p2 = self._run(["ask", "-C", str(self.work), "--prompt", "hi"])
        self.assertEqual(p2.returncode, 75)
        self.assertEqual(json.loads(p2.stdout)["status"], "config_error")

        # Reject missing auth.json
        (self.codex_home / "config.toml").write_text('model = "gpt-6.3-astra"\n')
        (self.codex_home / "auth.json").unlink()
        p3 = self._run(["ask", "-C", str(self.work), "--prompt", "hi"])
        self.assertEqual(p3.returncode, 75)
        self.assertEqual(json.loads(p3.stdout)["status"], "not_logged_in")

    def _wait_for_launches(self, log_file, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if log_file.exists() and log_file.read_text().count("\n") >= count:
                return
            time.sleep(0.01)
        self.fail(f"Timed out waiting for {count} fake Codex launches in {log_file}")

    def test_concurrency_cap_two_slots(self):
        log_file = self.root / "launches.jsonl"

        def worker(idx):
            return self._run(
                ["ask", "-C", str(self.work), "--name", f"w{idx}", "--lock-wait", "5"],
                prompt=f"task-{idx}",
                env_extra={"FAKE_CODEX_SLEEP": "2.0", "FAKE_CODEX_LOG": log_file},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(worker, idx) for idx in range(2)]
            self._wait_for_launches(log_file, 2)
            # Third concurrent caller with --lock-wait 0 must immediately get busy (exit 75)
            p3 = self._run(["ask", "-C", str(self.work), "--name", "w2", "--lock-wait", "0"], prompt="task-2")
            results = [future.result() for future in workers]

        self.assertEqual(p3.returncode, 75, p3.stdout)
        self.assertEqual(json.loads(p3.stdout)["status"], "busy")
        self.assertEqual(results[0].returncode, 0, results[0].stdout)
        self.assertEqual(results[1].returncode, 0, results[1].stdout)
        slots = {json.loads(results[0].stdout)["slot"], json.loads(results[1].stdout)["slot"]}
        self.assertEqual(slots, {0, 1})

    def test_launch_pacing_staggers_concurrent_starts(self):
        log_file = self.root / "launches.jsonl"
        outs = [None, None]

        def worker(idx):
            outs[idx] = self._run(
                ["ask", "-C", str(self.work), "--name", f"p{idx}", "--lock-wait", "10"],
                prompt=f"pace-{idx}",
                env_extra={"CODEX_TASK_PACING_SEC": "1.6", "FAKE_CODEX_LOG": str(log_file)},
            )

        t1 = threading.Thread(target=worker, args=(0,))
        t2 = threading.Thread(target=worker, args=(1,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(outs[0].returncode, 0, outs[0].stdout)
        self.assertEqual(outs[1].returncode, 0, outs[1].stdout)
        rows = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
        self.assertEqual(len(rows), 2)
        gap = abs(rows[1]["ts"] - rows[0]["ts"])
        self.assertGreaterEqual(gap, 1.0, f"Expected launch stagger >= 1.0s, got {gap:.3f}s")

    def test_quota_cap_enforced(self):
        for i in range(2):
            p = self._run(["ask", "-C", str(self.work)], prompt=f"q{i}", env_extra={"CODEX_TASK_MAX_5H": "2"})
            self.assertEqual(p.returncode, 0, p.stdout)
        p3 = self._run(["ask", "-C", str(self.work)], prompt="q3", env_extra={"CODEX_TASK_MAX_5H": "2"})
        self.assertEqual(p3.returncode, 75)
        self.assertEqual(json.loads(p3.stdout)["status"], "quota_cap")

    def test_rate_limit_and_auth_trigger_cooldown_and_alert(self):
        p = self._run(["ask", "-C", str(self.work)], env_extra={"FAKE_CODEX_MODE": "429"})
        self.assertEqual(p.returncode, 75)
        body = json.loads(p.stdout)
        self.assertEqual(body["status"], "rate_limit")
        self.assertGreaterEqual(body["cooldown"]["seconds"], 2700)

        # Follow-up must immediately stop at cooldown without invoking fake_codex
        log_file = self.root / "should_not_run.jsonl"
        p2 = self._run(["ask", "-C", str(self.work)], env_extra={"FAKE_CODEX_LOG": str(log_file)})
        self.assertEqual(p2.returncode, 75)
        self.assertEqual(json.loads(p2.stdout)["status"], "cooldown")
        self.assertFalse(log_file.exists())

        alerts = [json.loads(l) for l in (self.xhome / "router/evolve/alerts.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertTrue(alerts)
        self.assertEqual(alerts[-1]["kind"], "codex_guard")
        self.assertIs(alerts[-1]["acked"], False)
        self.assertIn("rate_limit", alerts[-1]["title"])
        self.assertIn("429", alerts[-1]["body"])

        # Clear cooldown and verify 401 triggers auth cooldown and redacts Bearer secret
        self.assertEqual(self._run(["clear-cooldown"], prompt="").returncode, 0)
        p3 = self._run(["ask", "-C", str(self.work)], env_extra={"FAKE_CODEX_MODE": "401"})
        self.assertEqual(p3.returncode, 75)
        body3 = json.loads(p3.stdout)
        self.assertEqual(body3["status"], "auth_or_challenge")
        self.assertGreaterEqual(body3["cooldown"]["seconds"], 21600)
        self.assertNotIn("supersecret_tok_999999", (self.state / "usage.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn("supersecret_tok_999999", (self.xhome / "router/evolve/alerts.jsonl").read_text(encoding="utf-8"))

        self.assertEqual(self._run(["clear-cooldown"], prompt="").returncode, 0)
        p4 = self._run(["ask", "-C", str(self.work)], env_extra={"FAKE_CODEX_MODE": "403"})
        self.assertEqual(p4.returncode, 75)
        self.assertEqual(json.loads(p4.stdout)["status"], "auth_or_challenge")
        status = json.loads(self._run(["status"]).stdout)
        self.assertFalse(status["can_launch"])
        self.assertIn("cooldown", status["blocked_by"])

    def test_consecutive_failures_trip_circuit_breaker_and_clear_resets(self):
        for i in range(3):
            p = self._run(["ask", "-C", str(self.work)], env_extra={"FAKE_CODEX_MODE": "fail"})
            self.assertEqual(p.returncode, 1)
        p4 = self._run(["ask", "-C", str(self.work)])
        self.assertEqual(p4.returncode, 75)
        self.assertEqual(json.loads(p4.stdout)["status"], "cooldown")
        # After clearing cooldown, old failures must not immediately re-trip the breaker.
        self.assertEqual(self._run(["clear-cooldown"], prompt="").returncode, 0)
        p5 = self._run(["ask", "-C", str(self.work)], prompt="recovered")
        self.assertEqual(p5.returncode, 0, p5.stdout)

    def test_inflight_quota_reservation_blocks_second_slot(self):
        log_file = self.root / "launches.jsonl"
        with ThreadPoolExecutor(max_workers=1) as pool:
            slow = pool.submit(
                self._run,
                ["ask", "-C", str(self.work), "--name", "slow0", "--lock-wait", "5"],
                prompt="first",
                env_extra={"CODEX_TASK_MAX_5H": "1", "FAKE_CODEX_SLEEP": "2.0", "FAKE_CODEX_LOG": log_file},
            )
            self._wait_for_launches(log_file, 1)
            p1 = self._run(
                ["ask", "-C", str(self.work), "--name", "fast1", "--lock-wait", "5"],
                prompt="second",
                env_extra={"CODEX_TASK_MAX_5H": "1"},
            )
            p0 = slow.result()
        self.assertEqual(p0.returncode, 0, p0.stdout)
        self.assertEqual(p1.returncode, 75, p1.stdout)
        self.assertEqual(json.loads(p1.stdout)["status"], "quota_cap")

    def test_protected_write_paths_outputs_and_evolver_boundary(self):
        protected = self.xhome / "router/protected"
        protected.mkdir(parents=True)
        p1 = self._run(["write", "-C", str(protected), "--prompt", "edit"])
        self.assertEqual(p1.returncode, 2)
        self.assertEqual(json.loads(p1.stdout)["status"], "forbidden_path")

        # Even in read-only ask/review mode, --out-dir and --raw-log must reject protected paths & symlinks.
        p_out = self._run(["ask", "-C", str(self.work), "--out-dir", str(protected / "leak"), "--prompt", "hi"])
        self.assertEqual(p_out.returncode, 2)
        symlink_log = self.work / "bad.log"
        symlink_log.symlink_to(self.work / "target.txt")
        p_raw = self._run(["ask", "-C", str(self.work), "--raw-log", str(symlink_log), "--prompt", "hi"])
        self.assertEqual(p_raw.returncode, 2)

        core_repo = self.xhome / "router/core-repo"
        wt = core_repo / "worktrees/2026-12-20-prop1"
        wt.mkdir(parents=True)
        # Direct core-repo blocked even with flag
        p2 = self._run(["write", "-C", str(core_repo), "--allow-evolver-worktree", "--prompt", "edit"])
        self.assertEqual(p2.returncode, 2)
        # Non-worktree dir (including router/evolve/reviews or normal work/) blocked under --allow-evolver-worktree
        p_esc = self._run(["write", "-C", str(self.work), "--allow-evolver-worktree", "--prompt", "edit"])
        self.assertEqual(p_esc.returncode, 2)
        # Worktree without flag blocked
        p3 = self._run(["write", "-C", str(wt), "--prompt", "edit"])
        self.assertEqual(p3.returncode, 2)
        # Worktree with flag allowed
        p4 = self._run(["write", "-C", str(wt), "--allow-evolver-worktree", "--prompt", "edit"])
        self.assertEqual(p4.returncode, 0, p4.stdout)

        # API-key-only auth.json and empty-token chatgpt auth.json must be rejected in subscription mode
        (self.codex_home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-test-only"}))
        p_api = self._run(["ask", "-C", str(self.work), "--prompt", "hi"])
        self.assertEqual(p_api.returncode, 75)
        self.assertEqual(json.loads(p_api.stdout)["status"], "config_error")

        (self.codex_home / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {}}))
        p_empty = self._run(["ask", "-C", str(self.work), "--prompt", "hi"])
        self.assertEqual(p_empty.returncode, 75)
        self.assertEqual(json.loads(p_empty.stdout)["status"], "config_error")

        # Restore valid auth and verify state_dir, custom codex_home, and pre-existing --out-dir are blocked
        (self.codex_home / "auth.json").write_text(json.dumps({
            "auth_mode": "chatgpt", "tokens": {"access_token": "tok-test"},
        }))
        self.assertEqual(
            self._run(["ask", "-C", str(self.work), "--raw-log", str(self.state / "usage.jsonl"), "--prompt", "hi"]).returncode,
            2,
        )
        self.assertEqual(
            self._run(["ask", "-C", str(self.work), "--raw-log", str(self.codex_home / "auth.json"), "--prompt", "hi"]).returncode,
            2,
        )
        existing_out = self.work / "already-exists"
        existing_out.mkdir()
        self.assertEqual(
            self._run(["ask", "-C", str(self.work), "--out-dir", str(existing_out), "--prompt", "hi"]).returncode,
            2,
        )

    def test_control_plane_paths_blocked_before_worktree_exception(self):
        router = self.xhome / "router"
        workspace = router / "workspace"
        (workspace / "bin").mkdir(parents=True)
        write = ["write", "-C", str(workspace), "--add-dir", str(workspace / "bin")]
        ok = self._run(write)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        for target in (
            self.root / "opt/bin", router / "tunables", self.root / ".local/state/codex-task",
            self.root / ".local/state/agy-task",
        ):
            target.mkdir(parents=True)
            for cmd in (["write", "-C", str(target)], [*write, "--add-dir", str(target)],
                        ["ask", "-C", str(workspace), "--out-dir", str(target / "run")],
                        ["review", "-C", str(workspace), "--raw-log", str(target / "log")]):
                with self.subTest(cmd=cmd):
                    p = self._run(cmd)
                    self.assertEqual(p.returncode, 2, p.stderr)
                    self.assertEqual(json.loads(p.stdout)["status"], "forbidden_path")
            self.assertEqual(list(target.iterdir()), [])

        settings = router / "agy-router-settings.json"
        settings.write_text("keep")
        bad = self._run(["ask", "-C", str(workspace), "--raw-log", str(settings)])
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(settings.read_text(), "keep")
        wt = router / "core-repo/worktrees/a"
        wt.mkdir(parents=True)
        allowed = ["write", "-C", str(wt), "--allow-evolver-worktree"]
        # Even when the guard's own state path is nested inside an otherwise valid worktree.
        bad = self._run(allowed, env_extra={"AGY_TASK_STATE": wt / "private"})
        self.assertEqual(bad.returncode, 2)
        sibling = wt.parent / "b"
        sibling.mkdir()
        self.assertEqual(self._run([*allowed, "--add-dir", str(sibling)]).returncode, 2)
        link = wt / "alias"
        link.symlink_to(router / "tunables")
        self.assertEqual(self._run([*allowed, "--raw-log", str(link / "bypass")]).returncode, 2)
        self.assertFalse((router / "tunables/bypass").exists())

    def test_shared_module_ignores_shadow_in_workspace(self):
        (self.work / "xiaor_tunables.py").write_text('raise RuntimeError("workspace shadow loaded")')
        code = (
            "import importlib.util, importlib.machinery, runpy, sys\n"
            "assert runpy.run_path(sys.argv[1])['_cfg']()['max_5h'] == 12\n"
            "loader = importlib.machinery.SourceFileLoader('test_guard', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))\n"
            "loader.exec_module(module)\n"
            "assert module._cfg()['max_5h'] == 12\n"
        )
        p = subprocess.run([sys.executable, "-c", code, str(CODEX_TASK)], cwd=self.work,
                           capture_output=True, text=True, check=False, env=self._env(), timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_schema_review_and_audit_codex(self):
        schema = self.root / "schema.json"
        schema.write_text(json.dumps({
            "type": "object",
            "properties": {"verdict": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["verdict", "reason"],
            "additionalProperties": False,
        }))
        p = self._run(
            ["review", "-C", str(self.work), "--schema", str(schema)],
            prompt="review this",
            env_extra={"FAKE_CODEX_MODE": "json_review"},
        )
        self.assertEqual(p.returncode, 0, p.stdout)
        body = json.loads(p.stdout)
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["verdict"], "pass")

        # Test audit-codex blind wrapper
        rev = self.root / "rev1"
        (rev / "evidence").mkdir(parents=True)
        (rev / "codex_task.md").write_text("检查指标是否可靠\n", encoding="utf-8")
        (rev / "evidence/metrics.txt").write_text("MAE=0.12\n", encoding="utf-8")
        env = self._env(AUDIT_CODEX_TASK_BIN=str(CODEX_TASK), FAKE_CODEX_MODE="audit")
        p_aud = subprocess.run([sys.executable, str(AUDIT_CODEX), str(rev)], capture_output=True, text=True, check=False, env=env, timeout=20)
        self.assertEqual(p_aud.returncode, 0, p_aud.stderr)
        res = json.loads((rev / "codex.json").read_text(encoding="utf-8"))
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(res["answer"], "yes")
        self.assertEqual(res["engine"], "codex-sub")


if __name__ == "__main__":
    unittest.main()
