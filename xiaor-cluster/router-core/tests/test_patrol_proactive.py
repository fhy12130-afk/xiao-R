"""Exercise the real zero-token patrol with isolated gateway logs and Router state."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import patrol


class ProactivePatrolTests(unittest.TestCase):
    def replace(self, name, value):
        change = patch.object(patrol, name, return_value=value)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / "state"
        self.state.mkdir()
        self.database = self.state / "router.sqlite"
        self.failures = self.home / "router/evolve/failures.jsonl"
        self.logs = self.home / "gateway/logs"
        self.logs.mkdir(parents=True)
        (self.logs.parent / "router-owner.json").write_text('{"User":"owner","Account":"wx"}')
        self.cfg = {
            "identity": {"timezone": "UTC"},
            "paths": {"weclaw_dir": str(self.logs.parent)},
            "patrol": {"enabled": True},
            "channels": {"wechat_enabled": True},
        }
        self.now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc).timestamp()
        for change in (
            patch.dict(os.environ, XIAOR_HOME=str(self.home), XIAOR_STATE_DIR=str(self.state)),
            patch("time.time", return_value=self.now),
        ):
            change.start()
            self.addCleanup(change.stop)

        for name in ("_active_job_targets", "_find_deadlocks", "_find_stalled_live_jobs",
                     "_find_failed_selftasks", "_find_stalled_oneshots", "_find_stale_inbox",
                     "_check_backups", "_check_services"):
            self.replace(name, [])
        for name in ("_check_agy_lock_jam", "_check_wechat_delivery", "_check_world_state_freshness",
                     "_heartbeat_issue"):
            self.replace(name, None)
        self.replace("_check_mem_sync", {"state": "synced"})
        self.replace("_check_gpu_idle", ([], []))
        self.replace("collect_usage", {"consecutive_failures": []})
        self.disks = self.replace("_check_disks", [])
        self.push = self.replace("_push_via_alwayson", "sent")
        self.model = self.replace("_call_agy", None)
        self.remediate = self.replace("_call_agy_remediate", None)

    def stamp(self, age):
        return datetime.fromtimestamp(self.now - age, timezone.utc).isoformat()

    def deliver(self, text, age=0, **overrides):
        stamp = self.stamp(age)
        row = {"ts": stamp, "direction": "proactive", "wechat_user": "owner",
               "account_id": "wx", "message": text, **overrides}
        path = self.logs / (stamp[:10] + ".jsonl")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        return path

    def fact(self, subject, quote, age):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS confirmed_facts "
                       "(id INTEGER PRIMARY KEY, subject TEXT, quote TEXT, source TEXT, recorded TEXT)")
            db.execute("INSERT INTO confirmed_facts(subject,quote,source,recorded) VALUES(?,?,?,?)",
                       (subject, quote, "owner", self.stamp(age)))

    def report(self, **kwargs):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(patrol.run_patrol(self.cfg, as_json=True, **kwargs), 0)
        return json.loads(output.getvalue())

    def rows(self):
        return [json.loads(line) for line in self.failures.read_text(encoding="utf-8").splitlines()]

    def test_static_value_across_midnight_and_busy_chat_logged_only_once(self):
        self.deliver("⚠️ 12:00 云甲 余额不足：３.５０ 元！", 86400)
        for age in range(40, 0, -1):
            self.deliver("对话", age, direction="inbound", response="正常答复")
        self.deliver("11:59 云甲余额不足:3.50元\n云甲余额不足:3.50元")
        self.deliver("云乙余额不足:3.50元")
        self.deliver("云甲余额不足:3.51元")

        preview = self.report(dry=True)
        self.assertIn("疑似脏数据源", preview["summary"])
        self.assertFalse(self.failures.exists())
        result = self.report()
        self.assertEqual(result["tier"], "warn_no_push")
        self.assertEqual(result["tokens_used"], 0)
        self.assertFalse(result["wechat_sent"])
        self.assertEqual(result["checks"]["high_issues"], [])
        self.assertEqual(result["checks"]["decision_issues"], [])
        self.assertEqual(len(result["checks"]["push_findings"]), 1)
        self.report()
        row, = self.rows()
        self.assertEqual(row["source"], "patrol-proactive")
        self.assertIn("24h 重复推送 2 次", row["summary"])
        self.assertIn("云甲余额不足:3.50元", row["summary"])
        self.assertIn("session_history", row["detail"])
        self.assertIn(row["summary"], patrol._recent_history(self.cfg)[-1]["summary"])
        self.assertFalse(self.database.exists())
        self.push.assert_not_called()
        self.model.assert_not_called()
        self.remediate.assert_not_called()

    def test_excludes_non_owner_non_alert_and_out_of_window_records(self):
        text = "主机甲离线"
        self.deliver(text, 86401)
        self.deliver(text, -1)
        self.deliver(text, ts="bad time")
        self.deliver(text, wechat_user="other")
        self.deliver(text, account_id="other")
        self.deliver(text, direction="inbound", response=text)
        self.deliver(text, status="failed")
        self.deliver(text, status="queued")
        self.deliver(text + "\n" + text)
        for age in (10, 20):
            self.deliver("今日简报\n余额 3.50 元\n主机甲离线告警已恢复\n巡检无异常", age)
        path = self.deliver("主机乙离线")
        with path.open("a", encoding="utf-8") as stream:
            stream.write('null\n{broken\n{"direction":"proactive"')
        self.assertEqual(self.report()["tier"], "clean")
        self.assertFalse(self.failures.exists())
        self.push.assert_not_called()

    def test_shared_heading_and_value_alone_do_not_identify_an_alert(self):
        self.deliver("【告警】\n外部巡检：甲余额仅剩 3.50 元", 500)
        self.deliver("【告警】\n乙余额不足：3.50元", 400)
        self.deliver("【告警】\n甲余额不足：3.51元", 300)
        self.deliver("【告警】\n甲充值失败：3.50元", 200)
        self.assertEqual(self.report()["tier"], "clean")
        self.assertFalse(self.failures.exists())
        self.deliver("甲余额偏低：3.50元")
        self.report()
        row, = self.rows()
        self.assertIn("甲余额不足:3.50元", row["summary"])

    def test_completed_fact_matches_same_object_and_kind_after_cooldown(self):
        self.fact("云甲充值", "已经充值完成，私密备注", 25 * 3600)
        self.deliver("云甲余额不足：2.30元", 3600)
        self.deliver("云甲服务离线", 3600)
        self.deliver("云甲充值失败", 3600)
        self.deliver("云甲2余额不足：2.30元", 3600)
        before = self.database.read_bytes()
        result = self.report()
        self.assertEqual(result["tier"], "warn_no_push")
        row, = self.rows()
        self.assertIn("疑似误报", row["summary"])
        self.assertIn("confirmed_facts F1", row["summary"])
        self.assertIn("云甲余额不足", row["summary"])
        self.assertIn(row["summary"], result["summary"])
        self.assertNotIn("私密备注", self.failures.read_text(encoding="utf-8"))
        self.assertEqual(self.database.read_bytes(), before)
        self.push.assert_not_called()
        self.model.assert_not_called()

    def test_fact_timing_and_unresolved_or_superseded_facts(self):
        cooldown = patrol.ALERT_DEDUPE_SECONDS
        self.fact("甲余额", "已经处理", cooldown + 60)
        self.deliver("甲余额不足", 61)
        self.fact("乙余额", "已处理", 10)
        self.deliver("乙余额不足", 11)
        self.fact("丙余额", "还没处理完毕", cooldown + 60)
        self.deliver("丙余额不足")
        self.fact("丁余额", "已处理", cooldown + 60)
        self.fact("丁余额", "仍需处理", cooldown + 30)
        self.deliver("丁余额不足")
        self.assertEqual(self.report()["tier"], "clean")
        self.deliver("甲余额不足：1元", 60)
        self.assertIn("冷却后复发", self.report()["summary"])
        self.assertEqual(len(self.rows()), 1)

    def test_repeat_and_conflict_can_coexist_without_relogging_on_each_poll(self):
        self.fact("主机 A 离线", "已经修复", 10 * 3600)
        self.deliver("【预警】主机 A 离线", 3600)
        self.deliver("【预警】主机 A 离线", 300)
        self.deliver("【预警】主机 B 离线")
        self.deliver("【预警】主机 A 超时")
        first = self.report()
        self.assertIn("疑似误报", first["summary"])
        self.assertIn("疑似脏数据源", first["summary"])
        self.deliver("【预警】主机 A 离线")
        self.assertIn("重复推送 3 次", self.report()["summary"])
        self.assertEqual(len(self.rows()), 2)
        self.push.assert_not_called()

    def test_diagnostics_do_not_change_live_delivery_or_signature(self):
        self.disks.return_value = [{"mount": "/data", "used_pct": 97}]
        self.deliver("云甲余额过低：2元", 60)
        self.deliver("云甲余额过低：2元")
        result = self.report(no_llm=True)
        self.assertEqual(result["tier"], "high")
        self.assertEqual(result["push"], "sent")
        self.assertTrue(result["push_findings"])
        self.assertIn("disk:/data:97%", self.push.call_args.args[1])
        self.assertNotIn("云甲", self.push.call_args.args[1])
        self.deliver("云乙余额不足", 30)
        self.deliver("云乙余额不足")
        self.assertEqual(self.report(no_llm=True)["push"], "")
        self.push.assert_called_once()
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(list(patrol._load_state(self.cfg)["last_alerts"]),
                         [patrol._alert_signature(["disk:/data:97%"], [])])

    def test_failure_log_error_cannot_silence_first_live_alert(self):
        self.disks.return_value = [{"mount": "/data", "used_pct": 97}]
        for age in (1200, 300):
            self.deliver("- disk:/data:97%", age)
        with patch.object(patrol.evolve_client, "record_daily_failures", side_effect=OSError("disk full")), \
                redirect_stderr(io.StringIO()) as errors:
            result = self.report(no_llm=True)
        self.assertIn("disk full", errors.getvalue())
        self.assertEqual(result["push"], "sent")
        self.push.assert_called_once()
