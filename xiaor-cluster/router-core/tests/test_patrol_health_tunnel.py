"""Offline regressions for the 2026-12-21 health tunnel incident (UTC+08)."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import patrol


UNIT = "fhy-health-tunnel.service"
FORWARD_ERROR = "Error: remote port forwarding failed for listen port 18788\n"

# Local router/evolve/failures.jsonl lines 27–30, filtered to source "patrol"
# and summary "服务异常 fhy-health-tunnel.service". Columns are iso, detail
# and the bracketing restart counters in the last 40 user journal lines
# ending at each sample. Each window contained eight five-line cycles.
INCIDENT_SAMPLES = (
    ("2026-12-21T07:35:49.993937+08:00", "activating", 298, 305),
    ("2026-12-21T08:05:56.987365+08:00", "activating", 610, 617),
    ("2026-12-21T08:35:58.236517+08:00", "activating", 922, 929),
    ("2026-12-21T09:06:00.923549+08:00", "activating", 1233, 1240),
)


def restart_window(first, last):
    # Expand the repeated journal sequence with the endpoint description removed.
    return "".join(
        f"{UNIT}: Scheduled restart job, restart counter is at {counter}.\n"
        f"Started {UNIT}\n"
        f"{FORWARD_ERROR}"
        f"{UNIT}: Main process exited, code=exited, status=255/EXCEPTION\n"
        f"{UNIT}: Failed with result 'exit-code'.\n"
        for counter in range(first, last + 1)
    )


# Local stand-ins for command results and the patrol CLI keep the tests
# offline while exercising the actual history, board and failure writers.
def response(stdout, rc=0):
    return subprocess.CompletedProcess([], rc, stdout, "")


def running(start):
    micros = round(start * 1_000_000)
    return response(f"ActiveState=active\nSubState=running\nActiveEnterTimestampMonotonic={micros}\n")


class HealthTunnelTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        self.home = Path(enter(tempfile.TemporaryDirectory()))
        self.failures = self.home / "router/evolve/failures.jsonl"
        (self.home / "persona.md").write_text("Test patrol", encoding="utf-8")
        enter(patch.dict(os.environ, XIAOR_HOME=str(self.home), XIAOR_STATE_DIR=str(self.home / "state")))
        self.cfg = {"identity": {"persona_path": "persona.md", "timezone": "UTC"},
                    "patrol": {"enabled": True, "checks": {"services": [UNIT]}},
                    "channels": {"wechat_enabled": True}}
        for name in ("_active_job_targets", "_find_deadlocks", "_find_stalled_live_jobs",
                     "_find_failed_selftasks", "_find_stalled_oneshots", "_find_stale_inbox",
                     "_check_backups", "_check_disks", "_check_proactive_alerts"):
            enter(patch.object(patrol, name, return_value=[]))
        for name in ("_check_agy_lock_jam", "_check_wechat_delivery", "_check_world_state_freshness",
                     "_heartbeat_issue"):
            enter(patch.object(patrol, name, return_value=None))
        enter(patch.object(patrol, "_check_mem_sync", return_value={"state": "synced"}))
        enter(patch.object(patrol, "_check_gpu_idle", return_value=([], [])))
        enter(patch.object(patrol, "collect_usage", return_value={"consecutive_failures": []}))
        self.push = enter(patch.object(patrol, "_push_via_alwayson", return_value="sent"))
        self.verify = enter(patch.object(patrol, "_call_agy", return_value=None))
        self.remediate = enter(patch.object(patrol, "_call_agy_remediate",
                                           return_value={"resolved": True, "root_cause": "SSH"}))
        self.which = enter(patch.object(patrol.shutil, "which", return_value="/bin/systemctl"))
        self.command = enter(patch.object(patrol.subprocess, "run"))
        self.clock = enter(patch.object(patrol.time, "monotonic", return_value=100))
        self.sleep = enter(patch.object(patrol.time, "sleep"))

    def report(self, **kwargs):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(patrol.run_patrol(self.cfg, as_json=True, **kwargs), 0)
        return json.loads(output.getvalue())

    def rows(self):
        return [json.loads(line) for line in self.failures.read_text(encoding="utf-8").splitlines()]

    def test_dec21_restart_loop_keeps_four_patrol_observations(self):
        for iso, state, first, last in INCIDENT_SAMPLES:
            observed = datetime.fromisoformat(iso)
            self.command.side_effect = [response(state, 3), response(restart_window(first, last))]
            with patch.object(patrol.time, "time", return_value=observed.timestamp()), \
                    patch.object(patrol.evolve_client, "_now", return_value=observed):
                result = self.report(no_llm=True)
            self.assertEqual(result["tier"], "high")
            self.assertIn("18788 转发失败（采样 8 次）", result["board_line"])
            self.assertIn("退出码 255", result["board_line"])
            self.assertIn(f"反复重启（最近重启计数 {last}）", result["board_line"])
            self.assertNotIn("Scheduled restart job", result["board_line"])

        rows = self.rows()
        self.assertEqual(len(rows), 4)
        for row, (iso, state, _, last) in zip(rows, INCIDENT_SAMPLES):
            self.assertEqual((row["iso"], row["source"], row["summary"]),
                             (iso, "patrol", f"服务异常 {UNIT}"))
            self.assertTrue(row["detail"].startswith(f"{state} | "))
            self.assertIn(f"最近重启计数 {last}", row["detail"])
        self.push.assert_called_once()

        # The following 09:36 poll saw start 1377 still running. Retain
        # the four failure records and close the incident once in history.
        self.command.side_effect = [response("active"), running(50)] * 2
        self.assertEqual(self.report(no_llm=True)["tier"], "clean")
        self.assertEqual(self.report(no_llm=True)["tier"], "clean")
        history_path = self.home / "state/patrol_history.jsonl"
        history = [json.loads(line) for line in history_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([item["level"] for item in history], ["error"] * 4 + ["info"] * 2)
        for item, (_, _, _, last) in zip(history, INCIDENT_SAMPLES):
            self.assertIn("18788 转发失败", item["summary"])
            self.assertIn(f"最近重启计数 {last}", item["summary"])
        review = f"{UNIT} 隧道服务复核：已连续 active/running 至少 10 秒"
        self.assertIn(review, history[4]["summary"])
        self.assertNotIn(UNIT, history[5]["summary"])
        self.assertEqual((self.home / "router/logs/patrol.log").read_text(encoding="utf-8").count(review), 1)
        self.assertEqual(self.rows(), rows)
        self.push.assert_called_once()

    def test_missing_check_or_preview_cannot_close_pending_review(self):
        self.command.side_effect = [response("activating", 3), response(FORWARD_ERROR),
                                    response("active"), running(50), response("active"), running(50)]
        self.report(no_llm=True)
        self.cfg["patrol"]["checks"]["services"] = []
        self.assertNotIn("隧道服务复核", self.report(no_llm=True)["summary"])
        self.cfg["patrol"]["checks"]["services"] = [UNIT]
        self.report(dry=True)
        self.assertTrue(patrol._load_state(self.cfg)["health_tunnel_pending"])
        self.assertEqual(len(patrol._recent_history(self.cfg)), 2)
        self.assertIn("隧道服务复核", self.report(no_llm=True)["summary"])
        self.assertFalse(patrol._load_state(self.cfg)["health_tunnel_pending"])

    def test_forwarding_counts_alone_do_not_prove_restarts_or_change_signature(self):
        self.command.side_effect = [
            result for count in range(1, 5)
            for result in (response("activating\n", 3), response("private text\n" + FORWARD_ERROR * count))
        ]
        for _ in range(4):
            self.assertEqual(self.report(no_llm=True)["tier"], "high")
        rows = self.rows()
        self.assertEqual(len(rows), 4)
        for count, row in enumerate(rows, 1):
            self.assertEqual(row["source"], "patrol")
            self.assertEqual(row["summary"], f"服务异常 {UNIT}")
            self.assertIn("activating", row["detail"])
            self.assertIn(f"18788 转发失败（采样 {count} 次）", row["detail"])
            self.assertNotIn("反复重启", row["detail"])
            self.assertNotIn("private text", row["detail"])
        self.assertEqual(self.command.call_args_list[0].args[0], ["systemctl", "--user", "is-active", UNIT])
        self.assertEqual(self.command.call_args_list[1].args[0][:4], ["journalctl", "--user", "-u", UNIT])
        self.push.assert_called_once()
        self.assertIn(f"service:{UNIT}:activating", self.push.call_args.args[1])
        self.remediate.assert_not_called()

    def test_still_activating_during_review_remains_high_alongside_backup_failure(self):
        # The 07:38:39 patrol.log recovery claim fell between exit 335 at
        # 07:38:38.893814 and start 336 at 07:38:44.084556.
        self.command.side_effect = [response("activating", 3), response(restart_window(298, 305)),
                                    response("activating", 3), response(restart_window(328, 335))]
        self.verify.return_value = {"notify": False, "board_line": "瞬时 activating 已恢复正常"}
        backup = {"name": "nas_mirror", "state": "failed", "msg": "rc=20"}
        with patch.object(patrol, "_check_backups", return_value=[backup]):
            result = self.report()
        self.assertEqual(result["tier"], "high")
        self.assertIn("未确认恢复（activating）", result["board_line"])
        review = self.rows()[-1]["detail"]
        self.assertIn("未确认恢复（activating）", review)
        self.assertIn("最近重启计数 305", review)
        self.assertIn("最近重启计数 335", review)
        self.assertIn("backup:nas_mirror:failed", result["board_line"])
        self.assertNotIn("已恢复正常", patrol._recent_history(self.cfg)[-1]["summary"])
        self.push.assert_not_called()

    def test_dec21_next_patrol_clears_only_the_stable_tunnel(self):
        # Start 1377 survived to patrol.log line 622. Model the elapsed time
        # on a relative monotonic clock, without using wall time as uptime.
        start = datetime.fromisoformat("2026-12-21T09:19:09.580568+08:00")
        check = datetime.fromisoformat("2026-12-21T09:36:00+08:00")
        self.clock.return_value = 100 + (check - start).total_seconds()
        self.command.side_effect = [response("active"), running(100)]
        backup = {"name": "nas_mirror", "state": "failed", "msg": "rc=20"}
        with patch.object(patrol, "_check_backups", return_value=[backup]):
            result = self.report(no_llm=True)
        self.assertEqual(result["tier"], "high")
        self.assertIn("backup:nas_mirror:failed", result["board_line"])
        self.assertNotIn(UNIT, result["board_line"])
        self.assertFalse(self.failures.exists())
        self.sleep.assert_not_called()

    def test_active_between_restarts_cannot_confirm_model_claim(self):
        self.command.side_effect = [response("activating", 3), response(FORWARD_ERROR),
                                    response("active"), running(99), running(105), response(FORWARD_ERROR)]
        self.clock.side_effect = [100, 109]
        self.verify.return_value = {"notify": True, "board_line": "已恢复正常", "wechat_text": "已恢复正常"}
        result = self.report()
        self.sleep.assert_called_once_with(9)
        self.assertEqual(result["tier"], "high")
        self.assertIn("未确认恢复", result["board_line"])
        self.assertNotIn("已恢复正常", result["board_line"])
        self.assertIn(f"service:{UNIT}:unverified", self.push.call_args.args[1])
        self.assertIn("18788 转发失败", self.remediate.call_args.args[1])
        self.assertIn("自动重连或状态未核实时勿重启", self.remediate.call_args.args[1])
        self.assertIn("未确认恢复", self.verify.call_args.args[3])
        _, review = self.rows()
        self.assertEqual(review["source"], "patrol-selfheal")
        self.assertIn("未完全恢复", review["summary"])
        self.assertIn(f"service:{UNIT}:unverified", review["detail"])
        self.assertIn("未确认恢复", patrol._recent_history(self.cfg)[-1]["summary"])

    def test_stability_window_exceeds_longest_observed_start_interval(self):
        # Consecutive Started entries for counters 764 and 765 in the local
        # user journal. Replay a start change even if the recheck runs late.
        start = datetime.fromisoformat("2026-12-21T08:20:01.329752+08:00")
        following = datetime.fromisoformat("2026-12-21T08:20:07.830613+08:00")
        interval = (following - start).total_seconds()
        self.assertGreater(patrol._TUNNEL_STABLE_SECONDS, interval)
        self.clock.side_effect = [100.5, 120]
        self.command.side_effect = [response("active"), running(100), running(100 + interval),
                                    response(restart_window(764, 765))]
        issue, = patrol._check_services(self.cfg)
        self.assertEqual(issue["state"], "unverified")
        self.assertIn("最近重启计数 765", issue["diagnosis"])
        self.sleep.assert_called_once_with(9.5)

    def test_running_age_just_below_threshold_cannot_confirm_recovery(self):
        self.clock.side_effect = [109.999, 109.9999]
        self.command.side_effect = [response("active"), running(100), response("")]
        issue, = patrol._check_services(self.cfg)
        self.assertEqual(issue["state"], "unverified")
        self.assertAlmostEqual(self.sleep.call_args.args[0], 0.001)

    def test_continuous_running_confirms_recovery_and_records_review(self):
        self.command.side_effect = [response("activating", 3), response(FORWARD_ERROR),
                                    response("active"), running(99), running(99)]
        self.clock.side_effect = [100, 109]
        result = self.report()
        self.assertEqual(result["tier"], "auto_remediated")
        self.assertTrue(result["resolved"])
        self.assertIn("active/running", self.rows()[-1]["detail"])
        self.assertIn("active/running", patrol._recent_history(self.cfg)[-1]["summary"])
        board = (self.home / "board/patrol.md").read_text(encoding="utf-8")
        self.assertIn("隧道服务复核：已连续 active/running 至少 10 秒", result["board_line"])
        self.assertIn(result["board_line"], board)
        self.assertFalse(patrol._load_state(self.cfg)["health_tunnel_pending"])
        self.push.assert_not_called()
        self.verify.assert_not_called()

    def test_dry_run_and_missing_journal_leave_alert_actionable(self):
        self.command.side_effect = [response("failed", 3), subprocess.TimeoutExpired("journalctl", 5)]
        preview = self.report(dry=True)
        self.assertEqual(preview["high_issues"], [f"service:{UNIT}:failed"])
        self.assertEqual(preview["remediable_issues"], preview["high_issues"])
        self.assertIn("原因待核实", preview["summary"])
        self.assertFalse(self.failures.exists())
        self.assertEqual(patrol._recent_history(self.cfg), [])
        self.remediate.assert_not_called()
        self.push.assert_not_called()

    def test_cannot_verify_missing_or_inconsistent_status(self):
        self.which.return_value = None
        self.assertEqual(patrol._check_services(self.cfg)[0]["state"], "unverified")
        self.command.assert_not_called()
        self.which.return_value = "/bin/systemctl"
        for status in (response("ActiveState=active\nSubState=exited"),
                       response("ActiveState=active\nSubState=running"), running(101),
                       response(running(10).stdout, 1)):
            with self.subTest(status=status):
                self.command.side_effect = [response("active"), status, response("status=255/EXCEPTION")]
                issue, = patrol._check_services(self.cfg)
                self.assertEqual(issue["state"], "unverified")
                self.assertIn("退出码 255", issue["diagnosis"])
        self.sleep.assert_not_called()

    def test_stable_tunnel_and_other_scopes_need_no_journal_or_wait(self):
        self.cfg["patrol"]["checks"] = {"services": [UNIT, "other.service"], "system_services": [UNIT]}
        self.command.side_effect = [response("active"), running(50), response("activating", 3), response("failed", 3)]
        self.assertEqual(patrol._check_services(self.cfg), [
            {"service": "other.service", "state": "activating", "scope": "user"},
            {"service": f"sys:{UNIT}", "state": "failed", "scope": "system"},
        ])
        self.assertEqual(self.command.call_count, 4)
        self.sleep.assert_not_called()

    def test_other_user_services_only_use_is_active(self):
        services = ["normal.service", "other.timer", "other-tunnel.service", "broken.service"]
        self.cfg["patrol"]["checks"]["services"] = services
        self.command.side_effect = [response("active"), response("activating", 3),
                                    response("failed", 3), OSError("unavailable")]
        self.assertEqual(patrol._check_services(self.cfg), [
            {"service": "other.timer", "state": "activating", "scope": "user"},
            {"service": "other-tunnel.service", "state": "failed", "scope": "user"},
            {"service": "broken.service", "state": "err:unavailable", "scope": "user"},
        ])
        self.assertEqual([call.args[0] for call in self.command.call_args_list],
                         [["systemctl", "--user", "is-active", name] for name in services])
        self.clock.assert_not_called()
        self.sleep.assert_not_called()

    def test_only_new_tunnel_alert_reads_journal_during_other_service_recheck(self):
        self.cfg["patrol"]["checks"]["services"] = ["other.service", UNIT]
        self.command.side_effect = [
            response("failed", 3), response("active"), running(50),
            response("active"), response("activating", 3), response(restart_window(334, 335)),
        ]
        result = self.report()
        self.assertEqual(result["tier"], "high")
        self.assertIn(f"service:{UNIT}:activating", result["board_line"])
        self.assertNotIn("other.service", result["board_line"])
        self.assertIn("未确认恢复（activating）", result["board_line"])
        self.assertIn("最近重启计数 335", self.rows()[-1]["detail"])
        self.assertTrue(patrol._load_state(self.cfg)["health_tunnel_pending"])
        journals = [call.args[0] for call in self.command.call_args_list if call.args[0][0] == "journalctl"]
        self.assertEqual(journals, [
            ["journalctl", "--user", "-u", UNIT, "--since", "1 minute ago", "-n", "40", "--no-pager", "-o", "cat"]
        ])
        self.sleep.assert_not_called()

    def test_unrelated_user_remediation_keeps_disk_alert_and_normal_verification(self):
        self.cfg["patrol"]["checks"]["services"] = ["other.service"]
        self.command.side_effect = [response("failed", 3), response("active")]
        self.verify.return_value = {"notify": True, "board_line": "磁盘告警", "wechat_text": "磁盘空间不足"}
        with patch.object(patrol, "_check_disks", return_value=[{"mount": "/data", "used_pct": 97}]):
            result = self.report()
        self.assertEqual(result["tier"], "high")
        self.assertEqual(result["board_line"], "磁盘告警")
        self.assertEqual(self.push.call_args.args[1], "磁盘空间不足")
        self.assertNotIn(UNIT, self.remediate.call_args.args[1])
        self.assertIn("disk:/data:97%", self.verify.call_args.args[3])
        failure, review = self.rows()
        self.assertEqual((failure["summary"], failure["detail"]), ("服务异常 other.service", "failed"))
        self.assertIn("remaining=['disk:/data']", review["detail"])
        self.assertNotIn(UNIT, review["detail"])
        self.assertEqual(self.command.call_count, 2)
        self.sleep.assert_not_called()
