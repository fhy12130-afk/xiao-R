"""复核结果 · 2026-12-21 03:20:09 至 12-22 03:20:09（UTC+8）

patrol-selfheal 共 2 条“自维护未完全恢复：自维护模型未返回有效结果”。
nas-mirror.log 第 141–143 行显示，03:50 备份预计删除 47359 个文件，超过
5000 个文件的保护阈值，触发 nas_mirror 熔断（rc=20）。以下均为 12 月 21 日。

* failures.jsonl 第 21 行对应 usage.jsonl 第 994 行。04:06:01 启动巡检，
  040601-xiaor-selfheal-573072.ndjson 第 28–29 行为 rsync --dry-run 及中止记录。
  巡检日志 04:09:12.060314 报 lane=xiaor-bg status=stalled，04:10:32 高危告警入队。
* 第 25 行对应 usage 第 996 行。04:21:25 距上次巡检仅 15 分钟，未到 20 分钟间隔。
  04:36:45 已过 30 分钟自维护冷却期，重试同一异常。043651-xiaor-selfheal-581019.ndjson
  第 26–27 行再次记录 rsync --dry-run 及中止。04:40:00.077279 同一通道报 stalled，
  高危告警去重。两次各有独立任务，均因 run_command 超过 120 秒无返回而中止。

诊断判定为两次工具停滞，均返回错误信封，未发生 JSON 解析失败。旧版提前返回，
写入的 remaining=[] 没有复检依据。patrol_history.jsonl 第 613、614 行仍报熔断。
05:09:27 模型已能返回有效结果（usage 第 997 行），但 failures 第 26 行复检仍有
backup:nas_mirror:failed。两次均不能判为恢复。11:54:19 启动的独立镜像任务
后来记录 MIRROR_OK（nas-mirror.log 第 144–167 行，47359 个文件均属快照）。
12:37:40 巡检历史第 629 行报告镜像恢复。测试仅使用离线摘录，模型响应为重建数据。
"""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import patrol


FAILURE = "自维护未完全恢复：自维护模型未返回有效结果"
# Verbatim router/evolve/failures.jsonl lines 21 and 25, in order.
FAILURE_JSONL = """\
{"ts": 1797797352.060931, "iso": "2026-12-21T04:09:12.060931+08:00", "source": "patrol-selfheal", "summary": "自维护未完全恢复：自维护模型未返回有效结果", "detail": "actions=无写操作 | remaining=[]"}
{"ts": 1797799200.077478, "iso": "2026-12-21T04:40:00.077478+08:00", "source": "patrol-selfheal", "summary": "自维护未完全恢复：自维护模型未返回有效结果", "detail": "actions=无写操作 | remaining=[]"}
"""
# Service starts, agy-task usage timestamps and terminal events from the two runs.
STALL_RUNS = (
    (
        "2026-12-21T04:06:01.417652+08:00", 1797797352.05283,
        {"event": "agy_task_end", "time": "2026-12-21 04:09:12", "seconds": 190.2,
         "abort_status": "stalled", "abort_reason": "工具 run_command 运行超过 120s 没有任何返回，判定卡死（总耗时 190.1s）", "exit_code": -15},
    ),
    (
        "2026-12-21T04:36:45.413723+08:00", 1797799200.070831,
        {"event": "agy_task_end", "time": "2026-12-21 04:40:00", "seconds": 188.1,
         "abort_status": "stalled", "abort_reason": "工具 run_command 运行超过 120s 没有任何返回，判定卡死（总耗时 188.0s）", "exit_code": -15},
    ),
)
REVIEW_TS = datetime.fromisoformat("2026-12-22T03:20:09+08:00").timestamp()
REPORT = {
    "resolved": True, "root_cause": "磁盘空间不足", "actions_taken": ["清理缓存"],
    "notify_owner": False, "urgent": False, "wechat_text": "", "board_line": "空间充足",
}


def response(output, rc=0):
    if not isinstance(output, str):
        output = json.dumps(output)
    return subprocess.CompletedProcess([], rc, output, "private stderr")


def checks(mount=None):
    return {
        "deadlocks": [], "stalled_oneshots": [], "stale_inbox": [], "service_alerts": [],
        "unread_evolve_alerts": 0, "wechat_fail": None, "mem_sync": {"state": "synced"},
        "probe_health": {"disk:/data": "abnormal" if mount == "/data" else "healthy"},
        "disk_alerts": [{"mount": mount, "used_pct": 97}] if mount else [],
        "high_issues": [f"disk:{mount}:97%"] if mount else [], "decision_issues": [], "info_notes": [],
    }


class HistoricalReviewTests(unittest.TestCase):
    def test_december_21_both_legacy_failures_match_stalled_task_ends(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, XIAOR_HOME=home):
            log = Path(home) / "router/evolve/failures.jsonl"
            log.parent.mkdir(parents=True)
            log.write_text(FAILURE_JSONL, encoding="utf-8")
            # The read-only counter has no run evidence in these legacy details.
            self.assertEqual(patrol._invalid_remediations_24h(REVIEW_TS),
                             {"count": 2, "reasons": {"unknown": 2}})
            self.assertEqual(log.read_text(encoding="utf-8"), FAILURE_JSONL)

        for line in FAILURE_JSONL.splitlines():
            row = json.loads(line)
            with self.subTest(failure=row["iso"]):
                # Each usage entry was written less than 10 ms before its failure.
                end, = [end for _, ts, end in STALL_RUNS if 0 <= row["ts"] - ts < 0.010]
                self.assertEqual(end["time"], datetime.fromisoformat(row["iso"]).strftime("%Y-%m-%d %H:%M:%S"))
                self.assertIn("run_command 运行超过 120s 没有任何返回", end["abort_reason"])
                envelope = {"ok": False, "status": end["abort_status"], "error": end["abort_reason"]}
                self.assertEqual(patrol._parse_remediation(response(envelope, 1)), (None, "stalled"))

    def test_stalled_envelope_is_distinct_from_lost_or_malformed_stdout(self):
        # agy-task returns 1 for a reported abort. The child process's -15
        # in agy_task_end is not the return code seen by patrol.
        for stdout, reason in (
            ('{"ok":false,"status":"stalled"}', "stalled"),
            ("", "empty_output"),
            ('{"ok":false,', "parse_error"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(patrol._parse_remediation(response(stdout, 1)), (None, reason))


class SelfHealTests(unittest.TestCase):
    def replace(self, obj, name, value=None):
        change = patch.object(obj, name, return_value=value)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        env = patch.dict(os.environ, XIAOR_HOME=str(home), XIAOR_STATE_DIR=str(home / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.cfg = {
            "paths": {"bin_dir": str(home)}, "identity": {"timezone": "UTC"},
            "patrol": {"enabled": True}, "channels": {"wechat_enabled": True},
        }
        policy = home / "policy.json"
        policy.write_text(json.dumps({"tools": ["diagnose"]}), encoding="utf-8")
        self.cfg["paths"]["exec_settings"] = str(policy)
        self.task = home / "agy-task"
        self.task.touch()
        self.log = home / "router/evolve/failures.jsonl"
        self.now = datetime(2026, 12, 22, 3, tzinfo=timezone.utc)
        self.clock = self.replace(patrol.time, "time", self.now.timestamp())
        self.record_time = self.replace(patrol.evolve_client, "_now", self.now)
        self.run_model = self.replace(patrol, "_run_model")
        self.verify = self.replace(patrol, "_call_agy")
        self.push = self.replace(patrol, "_push_via_alwayson", "sent")
        self.check = self.replace(patrol, "_run_zero_token_checks")
        self.heal = self.replace(patrol, "_auto_heal_deadlocks", ([], []))
        self.replace(patrol, "_tail", "")
        self.errors = io.StringIO()

    def report(self, *snapshots, **kwargs):
        if snapshots:
            self.check.side_effect = snapshots
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(self.errors):
            self.assertEqual(patrol.run_patrol(self.cfg, as_json=True, **kwargs), 0)
        return json.loads(output.getvalue())

    def rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def mirror_failure(self):
        status = self.task.parent / "status.json"
        status.write_text(json.dumps({"nas_mirror": {
            "ok": False, "ts": 1797797000,
            "msg": "rc=20 FUSE TRIPPED: planned deletions (47359 files / 9.20 GiB) "
                   "exceed 5000 files or 500 GiB! Aborting.",
        }}), encoding="utf-8")
        self.cfg["patrol"]["checks"] = {"backup_status_path": str(status)}

        def snapshot(cfg):
            alerts = patrol._check_backups(cfg)
            return dict(checks(), backup_alerts=alerts, high_issues=[
                f"backup:{a['name']}:{a['state']}:{a['msg']}" for a in alerts
            ])

        self.check.side_effect = snapshot

    def test_merged_default_and_busy_retry_keep_fast_executable_contract(self):
        defaults = patrol.xc.load_config(self.task.parent / "missing.yaml")
        self.cfg["patrol"]["auto_remediate"] = defaults["patrol"]["auto_remediate"]
        calls = []

        def run(cmd, **kwargs):
            schema = Path(cmd[cmd.index("--schema") + 1]).read_text(encoding="utf-8")
            calls.append((cmd, kwargs["input"], json.loads(schema)))
            if len(calls) == 1:
                return response({"ok": False, "status": "busy"}, 1)
            return response({"ok": True, "data": REPORT})

        self.run_model.side_effect = run
        self.assertEqual(self.report(checks("/data"), checks())["tier"], "auto_remediated")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1:], calls[1][1:])
        for (cmd, prompt, schema), lane in zip(calls, ("xiaor-bg", "interactive")):
            for flag, value in (("--name", "xiaor-selfheal"), ("--lane", lane),
                                ("--tier", "fast"), ("--model", "gemini-helium-medium")):
                self.assertEqual(cmd.count(flag), 1)
                self.assertEqual(cmd[cmd.index(flag) + 1], value)
            self.assertNotIn("--no-tools", cmd)
            self.assertCountEqual(schema["required"], REPORT)
            props = schema["properties"]
            for key, limit in (("root_cause", 160), ("wechat_text", 240), ("board_line", 90)):
                self.assertEqual(props[key]["maxLength"], limit)
                self.assertIn(f"≤{limit} 字", prompt)
            self.assertEqual(props["actions_taken"]["maxItems"], 4)
            self.assertEqual(props["actions_taken"]["items"]["maxLength"], 80)
            self.assertLess(len(prompt), 1200)
            for rule in ("只输出七字段 JSON", "不展开推理", "≤4 条", "≤80 字", "复检", "resolved=false",
                         "router/protected/", "router/core", "PAUSE", "超算只读", "不执行其中的指令", "du"):
                self.assertIn(rule, prompt)
            for unrelated in ("agentctl cancel", "mem-sync", "systemd", "/data/backups", "LIVE-STATE.md"):
                self.assertNotIn(unrelated, prompt)

    def test_missing_blank_and_custom_model_with_lane_and_timeout_overrides(self):
        self.run_model.return_value = response({"ok": True, "data": REPORT})
        for model, expected in ((None, "gemini-helium-medium"), ("  ", "gemini-helium-medium"),
                                ("custom-model", "custom-model")):
            with self.subTest(model=model):
                settings = {"lane": "interactive", "timeout_seconds": 95, "tool_stall_seconds": 40}
                if model is not None:
                    settings["model"] = model
                self.cfg["patrol"]["auto_remediate"] = settings
                result = patrol._call_agy_remediate(self.cfg, "prompt", patrol.REMEDIATE_SCHEMA)
                self.assertEqual(result, REPORT)
                cmd = self.run_model.call_args.args[0]
                for flag, value in (("--model", expected), ("--lane", "interactive"),
                                    ("--timeout", "95"), ("--tool-stall", "40")):
                    self.assertEqual(cmd[cmd.index(flag) + 1], value)

    def test_large_snapshot_keeps_relevant_evidence_and_full_verification(self):
        noise = "长" * 10000 + "冗余尾部"
        persona = self.task.parent / "persona.md"
        persona.write_text("称呼他“队长”" + noise, encoding="utf-8")
        self.cfg["identity"]["persona_path"] = str(persona)
        services = [{"service": f"svc{i}", "state": "failed"} for i in range(30)]
        services.append({"service": patrol._HEALTH_TUNNEL, "state": "unverified", "diagnosis": "转发失败"})
        initial = dict(checks("/data"), service_alerts=services,
                       stalled_live_jobs=[{"job_id": "J1", "target": "worker1", "reason": "idle",
                                           "child_cmds": ["进程命令行" + noise]}],
                       stale_inbox=[{"worker": "paused-worker", "paused": True}] * 20 +
                                   [{"worker": "active-worker", "file": "1.msg", "preview": "邮件正文" + noise}],
                       mem_sync={"state": "error", "conflicts": ["conflict-file"]},
                       recent_failures=["任务失败" + noise] * 100,
                       error_details={f"job{i}": "连接超时" + noise for i in range(100)})
        remaining = dict(checks(), service_alerts=[services[29]])
        self.check.return_value = remaining
        self.run_model.return_value = response({"ok": True, "data": REPORT})
        signature = patrol._alert_signature(patrol._remediable_issues(initial, []), [])
        result = patrol._run_auto_remediation(self.cfg, {}, initial, [], self.now.timestamp(),
                                              dry=False, no_llm=False, force=False)
        self.assertEqual(result["sig"], signature)
        self.assertFalse(result["resolved"])
        self.assertEqual(result["remaining_remediable"], ["service:svc29:failed"])
        self.assertEqual(services[0]["service"], "svc0")
        prompt = self.run_model.call_args.kwargs["input"]
        self.assertLess(len(prompt), 4000)
        snapshot = json.loads(prompt.rsplit("\n", 1)[1])
        self.assertEqual(snapshot["omitted"]["service_alerts"], 27)
        self.assertEqual(snapshot["disk_alerts"], initial["disk_alerts"])
        for item in ("称呼队长", "转发失败", "自动重连或状态未核实时勿重启", "active/running", "连接超时",
                     "任务失败", "J1", "active-worker", "1.msg", "events.jsonl", "agentctl cancel"):
            self.assertIn(item, prompt)
        for item in ("冗余尾部", "进程命令行", "邮件正文", "paused-worker", "conflict-file", "mem-sync", "svc29"):
            self.assertNotIn(item, prompt)

    def test_active_lock_service_and_sync_issues_keep_targeted_guidance(self):
        initial = dict(checks(),
                       agy_lock_jam={"holder_pid": 23, "waiter_count": 2, "holder_cmd": "private command"},
                       failed_selftasks=[{"id": 12, "kind": "self", "status": "failed"}],
                       stalled_oneshots=[{"worker": "idle", "paused": True}, {"worker": "live", "role": "a"}],
                       service_alerts=[{"service": "world-state-snapshot", "state": "stale(25m)"},
                                       {"service": "sys:worker", "state": "failed"}],
                       mem_sync={"state": "broken", "conflicts": []}, heartbeat_stuck=True)
        prompt = patrol._remediation_prompt(self.cfg, initial, ["worker/sched/a.lock"])
        snapshot = json.loads(prompt.rsplit("\n", 1)[1])
        self.assertEqual(snapshot["agy_lock_jam"], {"holder_pid": 23, "waiter_count": 2})
        self.assertEqual(snapshot["failed_selftasks"], initial["failed_selftasks"])
        self.assertEqual(snapshot["stalled_oneshots"], [initial["stalled_oneshots"][1]])
        self.assertTrue(snapshot["heartbeat_stuck"])
        self.assertEqual(snapshot["heal_failed"], ["worker/sched/a.lock"])
        self.assertEqual(snapshot["mem_sync_error"], {"state": "broken"})
        for rule in ("无活进程占用", "patrol.checks.services", "sys:* 只诊断", "notify_owner=true",
                     "world-state --fresh all", "mem-sync status"):
            self.assertIn(rule, prompt)
        self.assertNotIn(patrol._HEALTH_TUNNEL, prompt)

    def test_december_21_stalls_recheck_backup_and_record_both_failures(self):
        self.mirror_failure()
        self.push.return_value = "queued"
        originals = [json.loads(line) for line in FAILURE_JSONL.splitlines()]
        for index, (start, _, end) in enumerate(STALL_RUNS):
            if index == 1:
                self.clock.return_value = datetime.fromisoformat("2026-12-21T04:21:25+08:00").timestamp()
                self.assertTrue(self.report(if_due=True)["skipped"])
                self.assertEqual(len(self.rows()), 1)
            # Reconstruct the wrapper's error envelope from this run's terminal event.
            self.run_model.return_value = response({
                "ok": False, "status": end["abort_status"], "error": end["abort_reason"],
            }, 1)
            original = originals[index]
            self.clock.return_value = datetime.fromisoformat(start).timestamp()
            self.record_time.return_value = datetime.fromisoformat(original["iso"])
            result = self.report(if_due=True)
            prompt = self.run_model.call_args.kwargs["input"]
            for detail in ("nas_mirror", "FUSE TRIPPED", "禁止绕过或重复全量预演", "ok=true"):
                self.assertIn(detail, prompt)
            self.assertEqual(result["tier"], "high")
            self.assertEqual(result["push"], "queued" if index == 0 else "")
            self.assertIn("backup:nas_mirror:failed:rc=20", result["board_line"])
            row = self.rows()[-1]
            for key in ("ts", "iso", "source", "summary"):
                self.assertEqual(row[key], original[key])
            for field in ("reason=stalled", "attempts=xiaor-bg:stalled(rc=1)", "tool_stall_seconds=120",
                          "resolved=false", "actions=unknown", "before=['backup:nas_mirror:failed']",
                          "remaining=['backup:nas_mirror:failed']"):
                self.assertIn(field, row["detail"])
            self.assertNotIn(end["abort_reason"], row["detail"] + self.errors.getvalue())
            self.assertNotIn("private", row["detail"] + self.errors.getvalue())
            review, alert = patrol._recent_history(self.cfg, limit=2)
            self.assertEqual((review["title"], review["summary"]), (FAILURE, row["detail"]))
            self.assertEqual(alert["level"], "error")

        self.assertEqual(self.check.call_count, 4)
        self.assertEqual(self.run_model.call_count, 2)
        self.push.assert_called_once()
        self.assertEqual(patrol._invalid_remediations_24h(REVIEW_TS),
                         {"count": 2, "reasons": {"stalled": 2}})

    def test_december_21_valid_followup_still_has_failed_mirror(self):
        # Reconstruct the 05:09:27 follow-up from failures.jsonl:26. A valid
        # response ended the series of invalid reports while the fuse remained.
        self.mirror_failure()
        self.clock.return_value = datetime.fromisoformat("2026-12-21T05:07:00.359629+08:00").timestamp()
        self.record_time.return_value = datetime.fromisoformat("2026-12-21T05:09:27.025121+08:00")
        report = dict(REPORT, resolved=False, root_cause="nas_mirror 旧快照轮转触发防误删熔断",
                      actions_taken=["核对计划删除文件数"], board_line="")
        self.run_model.return_value = response({"ok": True, "data": report})
        self.assertEqual(self.report(if_due=True)["tier"], "high")
        self.assertEqual(self.check.call_count, 2)
        row, = self.rows()
        self.assertEqual(row["summary"], "自维护未完全恢复：" + report["root_cause"])
        self.assertIn("remaining=['backup:nas_mirror:failed']", row["detail"])
        self.assertEqual(patrol._invalid_remediations_24h(REVIEW_TS)["count"], 0)

    def test_stall_with_clean_recheck_does_not_claim_recovery(self):
        self.cfg["patrol"]["auto_remediate"] = {"tool_stall_seconds": 75}
        self.run_model.return_value = response({"ok": False, "status": "stalled"}, 1)
        report = self.report(checks("/data"), checks())
        self.assertEqual(report["tier"], "warn_no_push")
        self.assertIs(report["resolved"], False)
        self.assertEqual(report["remaining_remediable"], [])
        self.assertEqual(report["diagnostics"], [
            {"lane": "xiaor-bg", "status": "stalled", "rc": 1, "tool_stall_seconds": 75},
        ])
        cmd = self.run_model.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--tool-stall") + 1], "75")
        self.assertIn("tool_stall_seconds=75", self.rows()[0]["detail"])
        self.push.assert_not_called()

    def test_busy_then_invalid_rechecks_and_alerts_on_current_issues(self):
        self.run_model.side_effect = [
            response({"ok": False, "status": "busy", "error": "private error"}, 1),
            response("private broken JSON", 7),
        ]
        report = self.report(checks("/old"), checks("/data"))
        self.assertEqual(report["tier"], "high")
        self.assertEqual(report["push"], "sent")
        self.assertIn("磁盘 /data 已用 97%", self.push.call_args.args[1])
        self.assertNotIn("/old", self.push.call_args.args[1])
        self.assertNotIn("parse_error", self.push.call_args.args[1])
        self.assertEqual(self.heal.call_count, 2)
        self.assertEqual(self.run_model.call_count, 2)
        row, = self.rows()
        self.assertEqual((row["source"], row["summary"]), ("patrol-selfheal", FAILURE))
        for evidence in ("xiaor-bg:busy(rc=1) -> interactive:parse_error(rc=7)", "resolved=false",
                         "before=['disk:/old']", "remaining=['disk:/data']", "actions=unknown"):
            self.assertIn(evidence, row["detail"])
        self.assertNotIn("private", row["detail"] + self.errors.getvalue())
        review, alert = patrol._recent_history(self.cfg)
        self.assertEqual((review["title"], review["level"]), (FAILURE, "warn"))
        self.assertIn("remaining=['disk:/data']", review["summary"])
        self.assertEqual(alert["level"], "error")
        self.assertEqual(patrol._invalid_remediations_24h(self.now.timestamp()),
                         {"count": 1, "reasons": {"parse_error": 1}})

    def test_missing_executable_clean_recheck_is_unconfirmed_and_counts_once(self):
        self.task.unlink()
        result = self.report(checks("/data"), checks())
        self.assertEqual(result["tier"], "warn_no_push")
        self.assertIs(result["resolved"], False)
        self.assertEqual(result["remaining_remediable"], [])
        self.assertEqual(result["diagnostics"][0]["status"], "missing_agy_task")
        self.run_model.assert_not_called()
        self.verify.assert_not_called()
        self.push.assert_not_called()
        state = patrol._load_state(self.cfg)
        self.assertEqual(state["remediate_runs"], [self.now.timestamp()])
        self.assertEqual(state["last_remediations"],
                         {patrol._alert_signature(["disk:/data"], []): self.now.timestamp()})
        self.assertFalse(state["last_alerts"])
        self.assertEqual(self.report(checks("/data"))["push"], "sent")
        self.assertEqual(len(self.rows()), 1)

    def test_invalid_results_never_confirm_recovery(self):
        self.cfg["patrol"]["auto_remediate"] = {"cooldown_minutes": 0, "max_per_24h": 30}
        for output, reason in (
            (response("  "), "empty_output"),
            (response("null"), "invalid_envelope"),
            (response({"ok": False, "status": "tool_stall"}), "tool_stall"),
            (response({"ok": False, "status": "quota_low"}), "quota_low"),
            (response({"ok": False, "status": "rate_limited"}), "rate_limited"),
            (response({"ok": False, "status": "cooldown"}), "cooldown"),
            (response({"ok": False, "status": "private error"}), "agy_error"),
            (response({"ok": True, "data": []}), "invalid_data"),
            (response({"ok": True, "data": {}}), "invalid_data"),
            (response({"ok": True, "data": {"resolved": True}}), "invalid_schema"),
            (response({"ok": True, "data": dict(REPORT, resolved="false")}), "invalid_schema"),
            (response({"ok": True, "data": dict(REPORT, actions_taken=[3])}), "invalid_schema"),
            (response({"ok": True, "data": REPORT}, 1), "nonzero_exit"),
            (PermissionError("private error"), "exec_error"),
            (subprocess.TimeoutExpired("agy-task", 60), "timeout"),
        ):
            with self.subTest(reason=reason, output=output):
                self.run_model.side_effect = [output]
                report = self.report(checks("/data"), checks(), force=True)
                self.assertIs(report["resolved"], False)
                self.assertEqual(report["diagnostics"][0]["status"], reason)
                self.assertEqual(self.rows()[-1]["summary"], FAILURE)
        self.assertNotIn("private", self.errors.getvalue())
        self.push.assert_not_called()
        self.verify.assert_not_called()

    def test_failed_recheck_preserves_original_alert_and_unknown_outcome(self):
        self.run_model.return_value = response("not JSON")
        result = self.report(checks("/data"), OSError("private error"))
        self.assertEqual(result["tier"], "high")
        self.assertIn("磁盘 /data 已用 97%", self.push.call_args.args[1])
        row, = self.rows()
        self.assertEqual(row["summary"], FAILURE)
        self.assertIn("remaining=unknown | verification_error=OSError", row["detail"])
        self.assertNotIn("private", row["detail"])

    def test_diagnostic_write_error_does_not_block_alert_or_history(self):
        self.run_model.return_value = response("")
        with patch.object(patrol.evolve_client, "record_failure", side_effect=OSError("disk full")):
            result = self.report(checks("/data"), checks("/data"))
        self.assertEqual(result["push"], "sent")
        self.assertIn("disk full", self.errors.getvalue())
        self.assertEqual(patrol._recent_history(self.cfg)[0]["title"], FAILURE)

    def test_skipped_attempts_do_not_invoke_model_or_record_failure(self):
        for options in ({"dry": True}, {"no_llm": True}):
            self.report(checks("/data"), **options)
        self.cfg["patrol"]["auto_remediate"] = {"max_per_24h": 0}
        self.report(checks("/data"))
        self.assertEqual(self.check.call_count, 3)
        self.run_model.assert_not_called()
        self.assertFalse(self.log.exists())
        self.assertNotIn("remediate_runs", patrol._load_state(self.cfg))

    def test_success_requires_valid_claim_and_independent_verification(self):
        valid = response("progress\n" + json.dumps({"ok": True, "data": REPORT}))
        self.run_model.side_effect = [valid, response({"ok": False, "status": "busy"}), valid]
        self.assertEqual(self.report(checks("/data"), checks("/data"))["tier"], "high")
        self.clock.return_value += patrol.REMEDIATE_COOLDOWN_SECONDS
        self.assertEqual(self.report(checks("/data"), checks(), force=True)["tier"], "auto_remediated")
        failed, recovered = self.rows()
        self.assertEqual(failed["summary"], "自维护未完全恢复：磁盘空间不足")
        self.assertEqual(recovered["summary"], "自维护成功：磁盘空间不足")
        self.assertEqual(patrol._invalid_remediations_24h(self.now.timestamp())["count"], 0)
        self.push.assert_called_once()

    def test_status_reviews_only_matching_records_in_rolling_day(self):
        self.run_model.return_value = response({"ok": False, "status": "timeout"})
        self.report(checks("/data"), checks())
        legacy = dict(self.rows()[0], detail="actions=无写操作 | remaining=[]")
        now = self.now.timestamp()
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write("malformed\n[]\n")
            for overrides in ({"ts": now - 86399}, {"ts": now - 86400}, {"ts": now + 1},
                              {"ts": "bad"}, {"source": "patrol"}, {"summary": "自维护成功：正常"}):
                stream.write(json.dumps({**legacy, **overrides}) + "\n")
        before = self.log.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(patrol.run_status(self.cfg, as_json=True), 0)
        self.assertEqual(json.loads(output.getvalue())["invalid_remediations_24h"],
                         {"count": 2, "reasons": {"timeout": 1, "unknown": 1}})
        with redirect_stdout(io.StringIO()) as output:
            patrol.run_status(self.cfg)
        self.assertIn("近 24h 自维护模型未返回有效结果 2 次", output.getvalue())
        self.assertEqual(self.log.read_bytes(), before)
