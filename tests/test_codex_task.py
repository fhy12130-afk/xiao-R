"""Tests for codex-task subscription guardrails and audit-codex blind auditor."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest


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
        env = dict(os.environ)
        env.update({
            "CODEX_TASK_STATE": str(self.state),
            "CODEX_TASK_HOME": str(self.codex_home),
            "CODEX_TASK_BIN": str(self.fake),
            "CODEX_TASK_NO_SG": "1",
            "CODEX_TASK_NO_PROXY": "1",
            "CODEX_TASK_PACING_SEC": "0",
            "CODEX_TASK_MAX_CONCURRENCY": "2",
            "CODEX_TASK_MAX_5H": "12",
            "CODEX_TASK_MAX_DAY": "30",
            "XIAOR_HOME": str(self.xhome),
        })
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def _run(self, argv, *, prompt="hello", env_extra=None):
        return subprocess.run(
            [sys.executable, str(CODEX_TASK), *argv],
            input=prompt,
            capture_output=True,
            text=True,
            env=self._env(**(env_extra or {})),
            timeout=20,
        )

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

    def test_concurrency_cap_two_slots(self):
        results = [None, None]

        def worker(idx):
            results[idx] = self._run(
                ["ask", "-C", str(self.work), "--name", f"w{idx}", "--lock-wait", "5"],
                prompt=f"task-{idx}",
                env_extra={"FAKE_CODEX_SLEEP": "1.2"},
            )

        t1 = threading.Thread(target=worker, args=(0,))
        t2 = threading.Thread(target=worker, args=(1,))
        t1.start()
        t2.start()
        time.sleep(0.35)
        # Third concurrent caller with --lock-wait 0 must immediately get busy (exit 75)
        p3 = self._run(["ask", "-C", str(self.work), "--name", "w2", "--lock-wait", "0"], prompt="task-2")
        t1.join()
        t2.join()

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
        res0 = [None]

        def slow():
            res0[0] = self._run(
                ["ask", "-C", str(self.work), "--name", "slow0", "--lock-wait", "5"],
                prompt="first",
                env_extra={"CODEX_TASK_MAX_5H": "1", "FAKE_CODEX_SLEEP": "1.2"},
            )

        t = threading.Thread(target=slow)
        t.start()
        time.sleep(0.35)
        p1 = self._run(
            ["ask", "-C", str(self.work), "--name", "fast1", "--lock-wait", "5"],
            prompt="second",
            env_extra={"CODEX_TASK_MAX_5H": "1"},
        )
        t.join()
        self.assertEqual(res0[0].returncode, 0, res0[0].stdout)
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
        p_aud = subprocess.run([sys.executable, str(AUDIT_CODEX), str(rev)], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(p_aud.returncode, 0, p_aud.stderr)
        res = json.loads((rev / "codex.json").read_text(encoding="utf-8"))
        self.assertEqual(res["verdict"], "pass")
        self.assertEqual(res["answer"], "yes")
        self.assertEqual(res["engine"], "codex-sub")


if __name__ == "__main__":
    unittest.main()
