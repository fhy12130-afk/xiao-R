"""Offline patrol scenarios. All writable state, jobs, locks and policies are temporary."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
import datetime
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import patrol


def snapshot(**updates):
    base = dict(deadlocks=[], stalled_oneshots=[], stale_inbox=[], mem_sync={"state": "synced"},
                service_alerts=[], disk_alerts=[], unread_evolve_alerts=0, wechat_fail=None,
                high_issues=[], decision_issues=[], info_notes=[], probe_health={})
    return {**base, **updates}


def disk(name="/scratch"):
    return snapshot(disk_alerts=[{"mount": name, "used_pct": 92}], high_issues=[f"disk:{name}:92%"])


REPORT = dict(resolved=True, root_cause="diagnosis", actions_taken=["repair"], notify_owner=False,
              urgent=False, wechat_text="", board_line="recovered")


class Sandbox(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context
        self.home = Path(self.enter(tempfile.TemporaryDirectory())).resolve()
        self.enter(patch.dict(os.environ, HOME=str(self.home), XIAOR_HOME=str(self.home),
                              XIAOR_STATE_DIR=str(self.home / "state")))
        (self.home / "persona.md").write_text("test")
        (self.home / "agy-task").touch()
        self.cfg = {
            "identity": {"timezone": "UTC", "persona_path": "persona.md"},
            "channels": {"wechat_enabled": True},
            "paths": {"bin_dir": str(self.home), "exec_settings": "policy.json"},
            "patrol": {"enabled": True, "checks": {"backup_status_path": str(self.home / "status.json")}},
        }
        self.enter(patch.object(patrol, "_owner_callname", return_value="test"))
        self.enter(patch.object(patrol, "_append_board"))
        self.enter(patch.object(patrol, "_append_history"))
        self.enter(patch.object(patrol.evolve_client, "record_failure"))
        self.enter(patch.object(patrol, "_read_alert_details"))
        self.push = self.enter(patch.object(patrol, "_push_via_alwayson", return_value="sent"))
        self.local_checks = patrol._run_zero_token_checks
        self.probe = self.enter(patch.object(patrol, "_run_zero_token_checks", return_value=disk()))
        self.enter(redirect_stderr(io.StringIO()))

    def poll(self, **options):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(patrol.run_patrol(self.cfg, as_json=True, **options), 0)
        return json.loads(out.getvalue())

    def state(self):
        return patrol._load_state(self.cfg)


class Notifications(Sandbox):
    def setUp(self):
        super().setUp()
        self.cfg["patrol"]["auto_remediate"] = {"enabled": False}
        self.start = 1800000000
        self.clock = self.enter(patch.object(patrol.time, "time", return_value=self.start))

    def record(self):
        record, = self.state()["last_alerts"].values()
        return record

    def test_legacy_observation_timestamp_does_not_suppress_first_delivery(self):
        issue = "needs review"
        self.probe.return_value = snapshot(decision_issues=[issue])
        sig = patrol._alert_signature([], [issue])
        patrol._save_state(self.cfg, {"last_alerts": {sig: self.start - 60}})
        self.assertEqual(self.poll(no_llm=True)["push"], "sent")
        self.assertTrue(self.poll(no_llm=True)["deduped"])

    def test_public_sync_ci_block_is_visible_immediately(self):
        queue = self.home / "router/evolve/public_queue"
        queue.mkdir(parents=True)
        (queue / "fail.json").write_text(json.dumps({
            "auto_evolved": True, "proposal_id": "candidate-1", "status": "blocked_ci", "error": "pytest failed",
        }))
        self.assertEqual(patrol._check_public_sync_queue(self.home),
                         ["自迭代 GitHub 同步被 CI 门禁拦截 [candidate-1]：pytest failed"])

    def test_twenty_minute_polls_for_thirteen_hours(self):
        sent = []
        for minute in range(0, 13 * 60 + 1, 20):
            self.clock.return_value = self.start + minute * 60
            result = self.poll(no_llm=True, if_due=True)
            if result["push"] == "sent":
                sent.append(minute)
            self.assertEqual(self.record()["last_seen"], self.clock.return_value)
            self.assertEqual(self.record()["last_notified"], self.start + sent[-1] * 60)
        self.assertEqual(sent, [0, 360, 720])
        self.assertEqual(self.push.call_count, 3)
        self.assertFalse(self.push.call_args.kwargs["urgent"])

    def test_silent_veto_error_and_escalation(self):
        issue = "same issue"
        self.probe.return_value = snapshot(decision_issues=[issue])
        self.cfg["channels"]["wechat_enabled"] = False
        self.poll(no_llm=True)
        self.cfg["channels"]["wechat_enabled"] = True
        with patch.object(patrol, "_call_agy", return_value={"notify": False}):
            self.poll()
        self.push.assert_not_called()
        self.push.side_effect = [OSError("offline"), "failed", "queued", "error", "sent"]
        for _ in range(2):
            self.poll(no_llm=True)
            self.assertNotIn("last_notified", self.record())
        self.assertEqual(self.poll(no_llm=True)["push"], "queued")
        self.assertTrue(self.poll(no_llm=True)["deduped"])
        self.probe.return_value = snapshot(high_issues=[issue])
        self.clock.return_value += 60
        self.assertEqual(self.poll(no_llm=True)["push"], "error")
        self.assertEqual(self.record()["notified_tier"], "decision")
        self.assertEqual(self.poll(no_llm=True)["push"], "sent")
        self.assertEqual(self.record()["notified_tier"], "high")
        self.assertTrue(self.poll(no_llm=True)["deduped"])

    def test_decision_veto_skips_reviews_for_two_hours_only(self):
        issue = "需要复核"
        self.probe.return_value = snapshot(decision_issues=[issue])
        with patch.object(patrol, "_call_agy", return_value={"notify": False}) as review:
            self.poll()
            self.assertEqual(self.record()["last_vetoed"], self.start)
            self.assertNotIn("last_notified", self.record())
            self.clock.return_value += 1200
            self.assertTrue(self.poll()["deduped"])
            review.assert_called_once()
            self.probe.return_value = snapshot(high_issues=[issue])
            self.assertFalse(self.poll()["deduped"])
            self.assertEqual(review.call_count, 2)
            self.probe.return_value = snapshot(decision_issues=[issue])
            self.clock.return_value = self.start + 7200
            review.return_value = {"notify": True, "wechat_text": "需要复核"}
            self.push.side_effect = ["failed", "queued"]
            self.assertEqual(self.poll()["push"], "failed")
            self.assertEqual(self.poll()["push"], "queued")
            self.assertEqual(review.call_count, 4)
            self.assertNotIn("last_vetoed", self.record())

    def test_mixed_evolution_and_disk_alerts_preserve_live_cooldown(self):
        alert = dict(id="first", title="版本回滚", body="校验失败")
        self.probe.return_value = dict(disk(), evolve_alerts_detail=[alert], unread_evolve_alerts=1,
                                       decision_issues=[patrol._evolve_issue(alert)])
        self.assertEqual(self.poll(no_llm=True)["push"], "sent")
        self.assertIn("版本回滚", self.push.call_args.args[1])
        self.clock.return_value += 1200
        self.assertTrue(self.poll(no_llm=True)["deduped"])
        next_alert = dict(alert, id="next", title="发布失败")
        self.probe.return_value = dict(disk(), evolve_alerts_detail=[alert, next_alert], unread_evolve_alerts=2,
                                       decision_issues=list(map(patrol._evolve_issue, [alert, next_alert])))
        self.clock.return_value += 1200
        self.assertEqual(self.poll(no_llm=True)["push"], "sent")
        self.assertIn("发布失败", self.push.call_args.args[1])
        self.assertNotIn("磁盘", self.push.call_args.args[1])
        self.assertNotIn("版本回滚", self.push.call_args.args[1])
        self.clock.return_value = self.start + 6 * 3600
        self.assertEqual(self.poll(no_llm=True)["push"], "sent")
        self.assertIn("磁盘 /scratch 已用 92%", self.push.call_args.args[1])
        self.assertNotIn("版本回滚", self.push.call_args.args[1])
        self.assertNotIn("发布失败", self.push.call_args.args[1])

    def test_quiet_hours_only_verified_urgent_fault_can_bypass_queue(self):
        self.cfg["patrol"]["quiet_hours"] = {"start": "23:00", "end": "09:00"}
        review = dict(notify=True, urgent=True, wechat_text="check", board_line="check")
        with patch.object(patrol, "_call_agy", return_value=review):
            self.probe.return_value = snapshot(decision_issues=["review"])
            self.poll()
            self.assertFalse(self.push.call_args.kwargs["urgent"])
            self.probe.return_value = disk()
            self.poll()
            self.assertTrue(self.push.call_args.kwargs["urgent"])
            review["urgent"] = False
            self.poll(force=True)
            self.assertFalse(self.push.call_args.kwargs["urgent"])

    def test_midnight_delivery_uses_previous_slot_date(self):
        self.cfg["patrol"].update(briefing_times=["23:55"], update_summary_md=False)
        now = datetime.datetime(2027, 1, 1, 0, 5, tzinfo=datetime.timezone.utc)
        self.assertIsNone(patrol._match_due_slot(self.cfg, {}, now.replace(minute=7)))
        data = dict(wechat_text="brief", headline="headline", board_line="brief")
        with patch.object(patrol.datetime, "datetime") as dates, \
                patch.object(patrol, "_collect_briefing_snapshot", return_value={}) as collect, \
                patch.object(patrol, "_deterministic_briefing", return_value=data), redirect_stdout(io.StringIO()):
            dates.now.return_value = now
            for _ in range(2):
                self.assertEqual(patrol.run_briefing(self.cfg, if_due=True, no_llm=True), 0)
        collect.assert_called_once_with(self.cfg, "23:55")
        self.push.assert_called_once_with(self.cfg, "brief", urgent=False)
        self.assertEqual(list(self.state()["briefings_sent"]), ["2026-12-31 23:55"])
        tonight = now.replace(hour=23, minute=56)
        self.assertEqual(patrol._match_due_slot(self.cfg, self.state(), tonight), "23:55")


class Ownership(Sandbox):
    def setUp(self):
        super().setUp()
        self.kill = self.enter(patch.object(patrol.os, "kill", side_effect=ProcessLookupError))
        self.job = self.home / "jobs" / "J1"
        self.job.mkdir(parents=True)
        (self.job / "pid").write_text("12345")
        (self.job / "meta.json").write_text(json.dumps({"target": "test"}))
        (self.job / "prompt.txt").write_text("x" * 50000 + " 「review」")
        self.sched = self.home / "workers/test/sched"
        self.sched.mkdir(parents=True)
        self.lock = self.sched / "review.lock"
        self.lock.write_text("12345")
        self.cfg["patrol"]["checks"]["deadlock_minutes"] = 0

    def scan(self):
        return patrol._find_deadlocks(self.cfg, patrol._active_job_targets(self.cfg))

    def heal(self, candidates):
        return patrol._auto_heal_deadlocks(self.cfg, candidates, False)

    def test_live_tail_role_and_unknown_metadata(self):
        self.kill.side_effect = None
        live, = patrol._active_job_targets(self.cfg)
        self.assertEqual(live.state, "alive")
        self.assertTrue(live.matches("test", "review"))
        self.assertEqual(self.scan(), [])
        self.kill.side_effect = PermissionError
        self.assertEqual(patrol._active_job_targets(self.cfg)[0].state, "unknown")
        self.assertEqual(self.scan(), [])
        self.kill.side_effect = ProcessLookupError
        for name in ("meta.json", "pid", "prompt.txt"):
            path = self.job / name
            saved = path.read_bytes()
            path.unlink()
            self.assertEqual(patrol._active_job_targets(self.cfg)[0].state, "unknown")
            self.assertEqual(self.scan(), [])
            path.write_bytes(saved)
        (self.job / "meta.json").write_text("[]")
        self.assertEqual(self.scan(), [])
        (self.job / "meta.json").write_text(json.dumps({"target": "other"}))
        self.assertEqual(self.scan(), [])
        self.assertTrue(self.lock.exists())

    def test_unknown_inventory_and_role_mentions_do_not_authorize_deletion(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            self.assertEqual(patrol._active_job_targets(self.cfg)[0].state, "unknown")
        (self.job / "prompt.txt").write_text("mention review in the report")
        self.assertEqual(self.scan(), [])
        (self.job / "meta.json").write_text(json.dumps({"target": "test", "role": "review"}))
        candidates = self.scan()
        self.assertEqual(len(candidates), 1)
        (self.job / "meta.json").unlink()
        self.assertEqual(self.heal(candidates), ([], []))
        self.assertTrue(self.lock.exists())

    def test_paused_replaced_reactivated_and_held_locks(self):
        candidates = self.scan()
        self.assertEqual(len(candidates), 1)
        pause = self.sched / "PAUSE"
        pause.touch()
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.heal(candidates), ([], []))
        self.assertTrue(pause.exists())
        pause.unlink()
        self.kill.side_effect = None
        self.assertEqual(self.heal(candidates), ([], []))
        self.kill.side_effect = ProcessLookupError
        with self.lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.heal(candidates), ([], []))
        self.lock.rename(self.sched / "old")
        self.lock.write_text("12345")
        self.assertEqual(self.heal(candidates), ([], []))
        self.assertTrue(self.lock.exists())
        self.assertEqual(self.heal(self.scan()), (["test/review.lock"], []))
        self.assertFalse(self.lock.exists())

    def test_directory_generation_and_missing_ownership(self):
        self.lock.write_text("")
        self.assertEqual(self.scan(), [])
        self.lock.unlink()
        self.lock.mkdir()
        self.assertEqual(self.scan(), [])
        owner = self.lock / "pid"
        owner.write_text("12345")
        old = self.scan()
        self.assertEqual(len(old), 1)
        directory = os.open(self.lock, os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            self.assertEqual(self.heal(old), ([], []))
        finally:
            os.close(directory)
        owner.write_text("12346")
        self.assertEqual(self.heal(old), ([], []))
        self.assertEqual(self.scan(), [])
        owner.write_text("12345")
        (self.lock / "unrelated").touch()
        self.assertEqual(self.scan(), [])
        self.assertTrue(owner.exists())

    def test_legacy_directory_owner_checks_inventory_and_generation(self):
        self.lock.unlink()
        self.lock.mkdir()
        owner = self.lock / "owner"
        owner.write_text("12345")
        self.assertEqual(self.heal(self.scan()), (["test/review.lock"], []))
        self.lock.mkdir()
        owner.write_text("legacy")
        self.assertEqual(self.scan(), [])
        (self.job / "exit").write_text("0")
        for raw in ("", " ", "x" * 129, "12345", "00123"):
            owner.write_text(raw)
            self.assertEqual(self.scan(), [])
        owner.write_text("legacy")
        old = self.scan()
        self.assertEqual(old[0]["owner"], {"owner": "legacy"})
        owner.rename(self.sched / "old")
        owner.write_text("legacy")
        self.assertEqual(self.heal(old), ([], []))
        self.assertTrue(owner.exists())
        self.assertEqual(self.heal(self.scan()), (["test/review.lock"], []))

    def test_unsafe_lock_snapshot_keeps_only_the_scheduler_label(self):
        candidates = self.scan()
        moved = self.home / "private-location"
        self.lock.rename(moved)
        self.lock.symlink_to(moved)
        healed, failures = self.heal(candidates)
        self.assertEqual(healed, [])
        self.assertEqual(failures, [f"skip_unsafe:{self.lock}"])
        self.assertEqual(patrol._remediation_snapshot({}, failures)["heal_failed"], ["test/sched/review.lock"])
        self.assertTrue(moved.exists())

    def test_failure_text_cannot_supply_an_untrusted_lock_label(self):
        failures = ["bad worker/review.lock:denied", "bad/../review.lock:denied",
                    "skip_unsafe:/private/test/sched/review.lock\nmore", "skip_unsafe:/private/test/review.lock"]
        self.assertEqual(patrol._remediation_snapshot({}, failures)["heal_failed"], ["unknown"] * 4)


class Remediation(Sandbox):
    def attempt(self, now, initial=None, force=True):
        return patrol._run_auto_remediation(self.cfg, self.state(), initial or disk(), [], now,
                                            dry=False, no_llm=False, force=force)

    def test_crash_after_action_does_not_reset_global_cooldown(self):
        now = 1800000000
        marker = self.home / "simulated-action"

        def crash(*args, **kwargs):
            self.assertEqual(self.state()["remediate_runs"], [now])
            marker.touch()
            raise RuntimeError("after action")

        with patch.object(patrol, "_call_agy_remediate", side_effect=crash) as execute:
            with self.assertRaisesRegex(RuntimeError, "after action"):
                self.attempt(now)
            self.assertTrue(marker.exists())
            for force in (False, True):
                self.assertEqual(self.attempt(now + 1799, disk("/other"), force)["skipped"], "cooldown")
            execute.assert_called_once()

    def test_reservation_failure_prevents_execution(self):
        with patch.object(patrol, "_save_state", side_effect=OSError), \
                patch.object(patrol, "_call_agy_remediate") as execute:
            with self.assertRaises(OSError):
                self.attempt(1800000000)
            execute.assert_not_called()

    def test_configured_cooldown_overrides_default_across_signatures(self):
        self.cfg["patrol"]["auto_remediate"] = {"cooldown_minutes": 45}
        now = 1800000000
        with patch.object(patrol, "_call_agy_remediate", return_value=None) as execute:
            self.assertTrue(self.attempt(now)["attempted"])
            for elapsed in (patrol.REMEDIATE_COOLDOWN_SECONDS, 45 * 60 - 1):
                self.assertEqual(self.attempt(now + elapsed, disk("/other"))["skipped"], "cooldown")
            self.assertTrue(self.attempt(now + 45 * 60, disk("/other"))["attempted"])
            self.assertEqual(execute.call_count, 2)

    def test_rolling_cap_over_twenty_survives_reload_and_force(self):
        self.cfg["patrol"]["auto_remediate"] = {"max_per_24h": 23, "cooldown_minutes": 1}
        now = datetime.datetime(2026, 12, 31, 23, 30, tzinfo=datetime.timezone.utc).timestamp()
        with patch.object(patrol, "_call_agy_remediate", return_value=None) as execute:
            for index in range(23):
                self.assertTrue(self.attempt(now + index * 60)["attempted"])
            self.assertEqual(len(self.state()["remediate_runs"]), 23)
            self.assertEqual(self.attempt(now + 30 * 60)["skipped"], "daily_cap")
            self.assertEqual(self.attempt(now + 86399)["skipped"], "daily_cap")
            self.assertEqual(execute.call_count, 23)
            self.assertTrue(self.attempt(now + 86400)["attempted"])
            self.assertEqual(len(self.state()["remediate_runs"]), 23)

    def test_configured_twenty_attempt_limit_includes_failed_actions(self):
        self.cfg["patrol"]["auto_remediate"] = {"max_per_24h": 20, "cooldown_minutes": 0}
        now = 1800000000
        with patch.object(patrol, "_call_agy_remediate", return_value=None) as execute:
            for index in range(20):
                self.assertFalse(self.attempt(now + index, disk(f"/test{index}"))["ok"])
            for force in (True, False):
                self.assertEqual(self.attempt(now + 100, disk("/new"), force)["skipped"], "daily_cap")
            self.assertEqual(execute.call_count, 20)

    def test_exact_original_targets_need_positive_evidence(self):
        self.cfg["patrol"]["auto_remediate"] = {"cooldown_minutes": 0, "max_per_24h": 10}
        initial = disk()
        initial.update(backup_alerts=[{"name": "mirror", "state": "failed"}],
                       service_alerts=[{"service": "sys:worker", "state": "failed"}],
                       mem_sync={"state": "broken"})
        healthy = dict.fromkeys(["service:sys:worker", "backup:mirror", "disk:/scratch", "mem_sync"], "healthy")
        with patch.object(patrol, "_call_agy_remediate", return_value=REPORT):
            for key in healthy:
                evidence = {**healthy, key: "unknown", "service:worker": "healthy"}
                self.probe.return_value = snapshot(probe_health=evidence)
                outcome = self.attempt(1800000000, initial)
                self.assertFalse(outcome["resolved"])
                self.assertEqual(outcome["unverified"], [key])
            self.probe.return_value = snapshot()
            self.assertFalse(self.attempt(1800000000, initial)["resolved"])
            self.probe.return_value = snapshot(probe_health=healthy)
            self.assertTrue(self.attempt(1800000000, initial)["resolved"])

    def test_unsupported_recovery_claim_stays_visible_after_empty_recheck(self):
        self.probe.side_effect = [disk(), snapshot()]
        with patch.object(patrol, "_call_agy_remediate", return_value=REPORT), \
                patch.object(patrol, "_call_agy", return_value={"notify": True, "board_line": "recovered"}):
            report = self.poll()
        self.assertEqual(report["tier"], "high")
        self.assertIn("unverified:disk:/scratch", report["board_line"])
        self.assertNotIn("recovered", report["board_line"])

    def test_missing_corrupt_and_healthy_status_files(self):
        self.cfg["patrol"]["checks"]["backup_keys"] = ["mirror"]
        backup = self.home / "status.json"
        world = self.home / "board/LIVE-STATE.json"
        world.parent.mkdir()
        for bad in (None, "{", "[]", "{}"):
            if bad is not None:
                backup.write_text(bad)
                world.write_text(bad)
            alerts = patrol._check_backups(self.cfg)
            self.assertEqual(alerts.health["backup:mirror"], "unknown")
            if bad is None:
                self.assertEqual(alerts, [])
                self.assertEqual(alerts.health["backup:status.json"], "unknown")
            elif bad in ("{", "[]"):
                self.assertEqual(alerts[0]["state"], "corrupt")
            self.assertEqual(patrol._check_world_state_freshness(self.cfg)["state"], "unverified")
            self.assertEqual(patrol._check_mem_sync(self.cfg)["state"], "unknown")
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertEqual(patrol._check_backups(self.cfg)[0]["state"], "unverified")
        for ok, ts, expected in [(True, "n/a", "unknown"), ("yes", time.time(), "unknown"),
                                 (False, time.time(), "abnormal"), (True, time.time(), "healthy")]:
            backup.write_text(json.dumps({"mirror": {"ok": ok, "ts": ts}}))
            self.assertEqual(patrol._check_backups(self.cfg).health["backup:mirror"], expected)
        world.write_text(json.dumps({"infra": {"mem_sync": {"state": "synced"}}}))
        self.assertIsNone(patrol._check_world_state_freshness(self.cfg))
        self.assertEqual(patrol._check_mem_sync(self.cfg)["state"], "synced")

    def test_backup_clock_skew_is_bounded_to_one_minute(self):
        self.cfg["patrol"]["checks"]["backup_keys"] = ["mirror"]
        with patch.object(patrol.time, "time", return_value=1800000000):
            for skew, expected in [(60, "healthy"), (61, "unknown")]:
                (self.home / "status.json").write_text(json.dumps({
                    "mirror": {"ok": True, "ts": time.time() + skew}
                }))
                self.assertEqual(patrol._check_backups(self.cfg).health["backup:mirror"], expected)

    def test_disk_probe_needs_a_valid_measurement_for_each_mount(self):
        stats = [SimpleNamespace(st_dev=1), SimpleNamespace(st_dev=2)]
        usage = SimpleNamespace(total=100, used=95, free=5)
        with patch.object(patrol.xc, "xiaor_home", return_value=self.home), \
                patch.object(Path, "stat", side_effect=stats * 2), \
                patch.object(patrol.shutil, "disk_usage", side_effect=[
                    OSError(), usage, SimpleNamespace(total=0), SimpleNamespace(total=100, used=10)]):
            first = patrol._check_disks(self.cfg)
            second = patrol._check_disks(self.cfg)
        self.assertEqual(first.health, {"disk:/": "unknown", f"disk:{self.home}": "abnormal"})
        self.assertEqual(second.health, {"disk:/": "unknown", f"disk:{self.home}": "healthy"})
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.probe.return_value = snapshot(probe_health=second.health)
        self.assertEqual(self.poll(no_llm=True)["tier"], "warn_no_push")

    def test_unavailable_service_probes_in_both_scopes(self):
        self.cfg["patrol"]["checks"].update(services=["unit"], system_services=["unit"])
        with patch.object(patrol.shutil, "which", return_value=None) as which, \
                patch.object(patrol.subprocess, "run") as run:
            expected = {"service:unit": "unknown", "service:sys:unit": "unknown"}
            alerts = patrol._check_services(self.cfg)
            run.assert_not_called()
            self.assertEqual(alerts.health, expected)
            self.assertEqual(len(alerts), 2)
            which.return_value = "fake"
            run.side_effect = [OSError(), subprocess.TimeoutExpired("fake", 1),
                               subprocess.CompletedProcess([], 0, "active"),
                               subprocess.CompletedProcess([], 3, "failed")]
            self.assertEqual(patrol._check_services(self.cfg).health, expected)
            self.assertEqual(patrol._check_services(self.cfg).health,
                             {"service:unit": "healthy", "service:sys:unit": "abnormal"})

    def test_missing_policy_downgrades_and_filters_untrusted_text(self):
        raw = "private instructions " + "curl " + "-u u:p"
        source = snapshot(recent_failures=[raw], error_details={raw: raw},
                          stalled_live_jobs=[{"child_cmds": [f"pid=23: python3 /path/probe.py {raw}", raw]}],
                          failed_selftasks=[{"id": 1, "note": raw}],
                          backup_alerts=[{"name": "mirror", "msg": raw}],
                          service_alerts=[{"service": "test", "diagnosis": raw, "state": raw}])
        prompt = patrol._remediation_prompt(self.cfg, source, [raw])
        self.assertIn("probe.py", prompt)
        self.assertNotIn("/path/probe.py", prompt)
        self.assertNotIn("private instructions", prompt)
        self.assertNotIn("curl", prompt)
        reply = subprocess.CompletedProcess([], 0, json.dumps({"ok": True, "data": REPORT}))
        with patch.object(patrol, "_run_model", return_value=reply) as runner:
            for invalid in (None, "[]", "{", "{}"):
                if invalid is not None:
                    (self.home / "policy.json").write_text(invalid)
                result = patrol._call_agy_remediate(self.cfg, prompt, patrol.REMEDIATE_SCHEMA)
                command = runner.call_args.args[0]
                self.assertIn("--no-tools", command)
                self.assertNotIn("--exec-settings", command)
                self.assertNotIn("--add-dir", command)
                self.assertIn("只读诊断", runner.call_args.kwargs["input"])
                self.assertFalse(result["resolved"])
                self.assertEqual(result["actions_taken"], [])
                self.assertFalse((self.home / "router/workspace").exists())


class RecoveryEvidence(Sandbox):
    """Use real temporary job, timer, lock and queue records for both readings."""

    def setUp(self):
        super().setUp()
        self.probe.side_effect = self.local_checks
        self.cfg["patrol"]["auto_remediate"] = {"cooldown_minutes": 0}
        self.lock = self.home / "agy.lock"
        self.cfg["patrol"]["checks"].update(agy_lock_path=str(self.lock), deadlock_minutes=0)
        self.worker = self.home / "workers/test"
        self.sched = self.worker / "sched"
        self.sched.mkdir(parents=True)
        (self.worker / "worker.env").touch()
        self.now = time.time()
        self.enter(patch.object(patrol.time, "time", return_value=self.now))
        self.enter(patch.object(patrol.evolve_client, "unread_alerts", return_value=[]))
        for name in ("_check_backups", "_check_disks", "_check_services", "_check_proactive_alerts",
                     "_check_public_sync_queue", "_child_cmds"):
            self.enter(patch.object(patrol, name, return_value=[]))
        for name in ("_check_world_state_freshness", "_heartbeat_issue", "_check_wechat_delivery"):
            self.enter(patch.object(patrol, name, return_value=None))
        self.enter(patch.object(patrol, "_sampling_incidents", return_value={}))
        self.enter(patch.object(patrol, "_check_gpu_idle", return_value=([], [])))
        self.enter(patch.object(patrol, "_check_mem_sync", return_value={"state": "synced"}))
        self.pid = self.enter(patch.object(patrol, "_pid_state", return_value="alive"))
        self.activity = self.enter(patch.object(patrol, "_latest_agy_run_mtime", return_value=0))
        self.enter(patch.object(patrol, "_inspect_lock_pids", return_value=(None, [])))
        self.enter(patch.object(patrol, "_proc_age_minutes", return_value=None))
        self.enter(patch.object(patrol, "_call_agy", return_value=None))
        self.enter(patch.object(patrol, "_call_agy_remediate", return_value=REPORT))

    def verify(self, before, failures=()):
        return patrol._run_auto_remediation(self.cfg, self.state(), before, list(failures), self.now,
                                            dry=False, no_llm=False, force=True)

    def job(self, name, age, role="review", code=None, model="gpt-test"):
        path = self.home / "jobs" / name
        path.mkdir(parents=True)
        (path / "pid").write_text("12345")
        (path / "meta.json").write_text(json.dumps({
            "target": "test", "started": self.now - age, "args": ["--model", model]
        }))
        (path / "prompt.txt").write_text("x" * 5000 + f"「{role}」")
        if code is not None:
            (path / "exit").write_text(str(code))
        return path

    def test_missing_jobs_directory_is_an_empty_inventory(self):
        checks = self.local_checks(self.cfg)
        self.assertEqual(checks["job_states"], {})
        self.assertEqual(patrol._unknown_count(checks), 0)
        self.assertEqual(self.poll()["tier"], "clean")

    def test_job_without_prompt_is_only_eligible_for_stall_monitoring(self):
        job = self.job("J1", 2500)
        (job / "prompt.txt").unlink()
        lock = self.sched / "review.lock"
        lock.write_text("12345")
        checks = self.local_checks(self.cfg)
        self.assertEqual(checks["job_states"]["J1"], "unknown")
        self.assertEqual(checks["stalled_live_jobs"][0]["reason"], "waiting_for_lock")
        self.pid.return_value = "dead"
        self.assertEqual(self.local_checks(self.cfg)["deadlocks"], [])
        self.pid.return_value = "alive"
        metadata = job / "meta.json"
        original = metadata.read_text()
        metadata.write_text('{"target":"test","started":0}')
        self.assertEqual(patrol._find_stalled_live_jobs(self.cfg)[0]["reason"], "waiting_for_lock")
        for bad in ("{", "[]", '{"target":"test"}', '{"target":"","started":1}',
                    '{"target":"test","started":-1}', '{"target":"test","started":"nan"}',
                    '{"target":"test","started":false}'):
            metadata.write_text(bad)
            self.assertEqual(patrol._find_stalled_live_jobs(self.cfg), [])
        metadata.write_text(original)
        (job / "pid").unlink()
        (job / "pid").symlink_to(lock)
        self.assertEqual(patrol._find_stalled_live_jobs(self.cfg), [])

    def test_stall_ends_on_exit_or_confirmed_death_of_original_pid(self):
        job = self.job("J1", 2500)
        before = self.local_checks(self.cfg)
        self.assertEqual(before["probe_health"]["job:J1"], "abnormal")
        marker = job / "exit"
        marker.write_text("invalid")
        self.assertEqual(self.verify(before)["unverified"], ["job:J1"])
        marker.write_text("143")
        self.assertTrue(self.verify(before)["resolved"])
        marker.unlink()
        self.pid.return_value = "dead"
        (job / "pid").write_text("12346")
        self.assertEqual(self.verify(before)["unverified"], ["job:J1"])
        (job / "pid").write_text("12345")
        self.assertTrue(self.verify(before)["resolved"])
        (job / "meta.json").write_text(json.dumps({"target": "test", "started": self.now}))
        self.assertEqual(self.verify(before)["unverified"], ["job:J1"])

    def test_lost_job_record_is_neither_recovery_nor_new_high_alert(self):
        job = self.job("J1", 2500)
        before = self.local_checks(self.cfg)
        (job / "meta.json").unlink()
        self.probe.side_effect = [before, self.local_checks(self.cfg)]
        result = self.poll()
        self.assertEqual(result["tier"], "warn_no_push")
        self.assertFalse(result["resolved"])
        self.assertEqual(result["unverified"], ["job:J1"])
        self.push.assert_not_called()

    def test_job_and_held_lock_recovery_allow_one_minute_of_clock_skew(self):
        events = self.job("J1", 2500) / "events.jsonl"
        before = self.local_checks(self.cfg)
        before["agy_lock_jam"] = {"holder_pid": 12345, "waiter_count": 1}
        self.lock.touch()
        with self.lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            patrol._inspect_lock_pids.return_value = (12345, [])
            patrol._proc_age_minutes.return_value = 1
            events.write_text("{}\n")
            os.utime(events, (self.now + 0.25,) * 2)
            self.assertTrue(self.verify(before)["resolved"])
            events.unlink()
            for skew, expected in [(60, "healthy"), (61, "unknown")]:
                self.activity.return_value = self.now + skew
                result = self.verify(before)
                health = result["post_checks"]["probe_health"]
                self.assertEqual(health["job:J1"], expected)
                self.assertEqual(health["agy_lock_jam"], expected)
                self.assertEqual(result["resolved"], expected == "healthy")

    def test_lock_holder_age_fallback_has_the_same_skew_limit(self):
        self.lock.touch()
        with self.lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            patrol._inspect_lock_pids.return_value = (12345, [])
            for age, expected in [(-1, "healthy"), (-61 / 60, "unknown"), (None, "unknown")]:
                patrol._proc_age_minutes.return_value = age
                health = {}
                self.assertIsNone(patrol._check_agy_lock_jam(self.cfg, health=health))
                self.assertEqual(health["agy_lock_jam"], expected)

    def test_lock_released_removed_or_handed_to_an_active_waiter(self):
        before = snapshot(agy_lock_jam={"holder_pid": 42, "waiter_count": 1})
        self.lock.touch()
        with self.lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.verify(before)["unverified"], ["agy_lock_jam"])
            patrol._inspect_lock_pids.return_value = (43, [])
            self.activity.return_value = self.now - 5
            self.assertTrue(self.verify(before)["resolved"])
        self.assertTrue(self.verify(before)["resolved"])
        self.lock.unlink()
        self.assertTrue(self.verify(before)["resolved"])
        self.cfg["patrol"]["checks"]["agy_lock_path"] = str(self.home / "missing/lock")
        self.assertEqual(self.verify(before)["unverified"], ["agy_lock_jam"])

    def test_timer_must_finish_even_after_it_leaves_the_alert_window(self):
        db = sqlite3.connect(patrol._state_dir(self.cfg) / "router.sqlite")
        self.addCleanup(db.close)
        with db:
            db.execute("CREATE TABLE router_timers (id INTEGER, kind TEXT, status TEXT, due_at REAL, note TEXT)")
            db.execute("INSERT INTO router_timers VALUES (1, 'selftask', 'failed', ?, '')", (self.now,))
            db.execute("INSERT INTO router_timers VALUES (2, 'selftask', 'done', ?, '')", (self.now,))
        before = self.local_checks(self.cfg)
        with db:
            db.execute("UPDATE router_timers SET due_at=0 WHERE id=1")
        result = self.verify(before)
        self.assertFalse(result["resolved"])
        self.assertEqual(result["unverified"], ["selftask:1"])
        with db:
            db.execute("UPDATE router_timers SET status='done' WHERE id=1")
        self.assertTrue(self.verify(before)["resolved"])
        with db:
            db.execute("DROP TABLE router_timers")
        self.assertFalse(self.verify(before)["resolved"])

    def test_heartbeat_requires_an_explicit_normal_reading(self):
        heartbeat = self.home / "board/HEARTBEAT.md"
        heartbeat.parent.mkdir()
        heartbeat.write_text("可能卡住")
        before = self.local_checks(self.cfg)
        heartbeat.unlink()
        self.assertEqual(self.verify(before)["unverified"], ["heartbeat"])
        heartbeat.write_text("心跳：正常")
        self.assertTrue(self.verify(before)["resolved"])

    def test_oneshot_requires_its_own_marker_and_inbox_requires_same_queue(self):
        oneshot = self.sched / "oneshot"
        inbox = self.worker / "mailbox/inbox"
        oneshot.mkdir()
        inbox.mkdir(parents=True)
        started = oneshot / "review.started"
        message = inbox / "a.msg"
        for path in (started, message):
            path.touch()
            os.utime(path, (self.now - 3600,) * 2)
        before = self.local_checks(self.cfg)
        started.unlink()
        (oneshot / "other.done").touch()
        inbox.rename(inbox.with_name("old"))
        inbox.mkdir()
        self.assertEqual(self.verify(before)["unverified"], ["inbox:test:a.msg", "oneshot:test:review"])
        (oneshot / "review.done").touch()
        self.assertEqual(self.verify(before)["unverified"], ["inbox:test:a.msg"])
        inbox.rmdir()
        inbox.with_name("old").rename(inbox)
        message.unlink()
        self.probe.side_effect = [before, self.local_checks(self.cfg)]
        self.assertEqual(self.poll()["tier"], "auto_remediated")
        self.push.assert_not_called()

    def test_failure_group_requires_newer_success_for_exact_worker_role_and_model(self):
        self.job("J1", 300, code=1)
        self.job("J2", 200, code=1)
        before = self.local_checks(self.cfg)
        self.assertEqual(len(before["recent_failures"]), 1)
        self.job("J3", 100, role="other", code=0)
        self.job("J4", 400, code=0)
        self.job("J5", 50, model="gpt-other", code=0)
        self.assertFalse(self.verify(before)["resolved"])
        records = [self.home / "jobs" / name / "meta.json" for name in ("J1", "J2")]
        for record in records:
            record.rename(record.with_suffix(".old"))
        result = self.verify(before)
        self.assertEqual(result["remaining_remediable"], [])
        self.assertFalse(result["resolved"])
        for record in records:
            record.with_suffix(".old").rename(record)
        self.job("J6", 10, code=0)
        self.assertTrue(self.verify(before)["resolved"])

    def test_failed_cleanup_requires_evidence_for_the_same_lock(self):
        self.job("J1", 2500)
        self.pid.return_value = "dead"
        lock = self.sched / "review.lock"
        lock.write_text("12345")
        os.utime(lock, (self.now - 600,) * 2)
        before = self.local_checks(self.cfg)
        with patch.object(Path, "unlink", side_effect=PermissionError("denied: /private/path\nother/role.lock")):
            _, failures = patrol._auto_heal_deadlocks(self.cfg, before["deadlocks"], False)
        self.assertEqual(len(failures), 1)
        self.assertEqual(patrol._remediation_snapshot(before, failures)["heal_failed"], ["test/sched/review.lock"])
        with lock.open() as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertFalse(self.verify(before, failures)["resolved"])
        result = self.verify(before, failures)
        self.assertEqual(result["post_healed"], ["test/review.lock"])
        self.assertTrue(result["resolved"])
        self.assertFalse(lock.exists())


class ModelRunner(Sandbox):
    def test_strict_envelopes_and_response_bounds(self):
        valid = dict(notify=True, urgent=False, headline="title", wechat_text="msg", board_line="", reason="")
        for schema, report, invalid in (
            (patrol.PATROL_SCHEMA, valid, [dict(valid, notify=1), dict(valid, headline=[]), {"urgent": False}]),
            (patrol.REMEDIATE_SCHEMA, REPORT, [dict(REPORT, actions_taken=["a"] * 5),
                                              dict(REPORT, actions_taken=["a" * 81]),
                                              dict(REPORT, root_cause="a" * 161)]),
        ):
            def parse(data, ok=True, rc=0):
                reply = subprocess.CompletedProcess([], rc, json.dumps({"ok": ok, "data": data}))
                return patrol._parse_model(reply, schema)[0]

            self.assertEqual(parse(report), report)
            for bad in [*invalid, dict(report, extra=True)]:
                self.assertIsNone(parse(bad))
            self.assertIsNone(parse(report, ok="true"))
            self.assertIsNone(parse(report, rc=1))

    def test_fallback_shares_finite_deadline(self):
        self.cfg["patrol"]["llm"] = {"timeout_seconds": -1}
        busy = subprocess.CompletedProcess([], 1, json.dumps({"ok": False, "status": "busy"}))
        start = time.monotonic()
        with patch.object(patrol, "_run_model", return_value=busy) as runner:
            patrol._call_agy(self.cfg, "test", "fast", "", patrol.PATROL_SCHEMA, fallback_interactive=True)
            first, retry = runner.call_args_list
            self.assertEqual(first.kwargs["deadline"], retry.kwargs["deadline"])
            self.assertTrue(0 < first.kwargs["deadline"] - start < 300)

    @unittest.skipUnless(sys.platform.startswith("linux") or sys.platform == "darwin",
                         "requires process groups and a supported liveness check")
    def test_hung_wrapper_and_orphaned_descendants_release_mode_lock(self):
        # Only launch an isolated sleeping interpreter. Never invoke the configured executable.
        spawn = subprocess.Popen
        marker = self.home / "child"
        self.cfg["patrol"]["llm"] = {"timeout_seconds": 1}
        self.cfg["patrol"]["auto_remediate"] = {"timeout_seconds": 1, "cooldown_minutes": 0}
        for maintenance, linger in ((False, True), (True, True), (True, False)):
            with self.subTest(maintenance=maintenance, linger=linger):
                marker.unlink(missing_ok=True)
                program = """
import os, sys, time
pid = os.fork()
if not pid:
    os.close(0)
    os.close(1)
    time.sleep(10)
    os._exit(0)
with open(sys.argv[1], 'w') as out:
    out.write(str(pid))
if sys.argv[2] == 'wait':
    time.sleep(10)
"""

                def launch(cmd, **kwargs):
                    self.assertTrue(kwargs["start_new_session"])
                    return spawn([sys.executable, "-I", "-S", "-c", program, str(marker),
                                  "wait" if linger else "exit"], cwd=self.home, **kwargs)

                self.cfg["patrol"]["auto_remediate"]["enabled"] = maintenance
                start = time.monotonic()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(patrol.subprocess, "Popen", side_effect=launch))
                    if maintenance:
                        stack.enter_context(patch.object(patrol, "_call_agy", return_value=None))
                    self.poll(force=True)
                self.assertLess(time.monotonic() - start, 4)
                with (self.home / "state/patrol-patrol.flock").open() as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                child = int(marker.read_text())
                status = Path(f"/proc/{child}/stat")
                for _ in range(100):
                    try:
                        if sys.platform == "darwin":
                            # macOS has no /proc. Signal 0 checks existence without sending a signal.
                            os.kill(child, 0)
                        elif status.read_text().split()[2] == "Z":
                            break
                    except (FileNotFoundError, ProcessLookupError):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("sleeping descendant survived cleanup")
