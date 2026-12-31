"""Exercise the real zero-token patrol with isolated gateway logs and Router state."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import alwayson
import casebook
import memory_daily
import patrol
import router_core
import session_history


class PatrolDeliveryTests(unittest.TestCase):
    def test_only_first_accepted_pushes_are_added_to_owner_turns(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "router.sqlite"
            with closing(sqlite3.connect(path)) as db, \
                    patch.object(router_core, "db", side_effect=lambda: sqlite3.connect(path)), \
                    patch.object(alwayson, "queue_or_push", return_value="sent") as push:
                # Historical databases lacking turns must not break delivery.
                self.assertEqual(patrol._push_via_alwayson({}, "表还不存在"), "sent")
                db.execute("create table turns (sid text, role text, text text, ts integer)")
                for status in ("sent", "queued", "partial_queued", "deferred_retry", "failed"):
                    push.return_value = status
                    for _ in range(2):
                        self.assertEqual(patrol._push_via_alwayson({}, "业务通知 " + status), status)
                for body in (" ", " [SILENT] ", "[SILENT]\n\n已定好了回头复查"):
                    self.assertEqual(patrol._push_via_alwayson({}, body), "silent")
                self.assertEqual(push.call_count, 11)
                self.assertEqual(db.execute("select sid,role,text from turns where ts>0 order by rowid").fetchall(),
                                 [("wechat-owner", "assistant", "业务通知 " + status)
                                  for status in ("sent", "queued", "partial_queued", "deferred_retry")])

    def test_quiet_queue_flush_does_not_record_again_or_replay_legacy_silence(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(router_core, "STATE", Path(folder)), \
                patch.object(alwayson, "_wechat_window_blocked", return_value=False), \
                patch.object(alwayson, "_clear_wechat_window_block"), \
                patch.object(alwayson, "_wechat_context_token_info", return_value=(1, 0)), \
                patch.object(alwayson, "_push_wechat") as send, \
                patch.object(alwayson, "_quiet_now", return_value=True) as quiet:
            self.assertEqual(patrol._push_via_alwayson({}, "提醒内容"), "queued")
            send.assert_not_called()
            with closing(router_core.db()) as db:
                alwayson._enqueue_pending_message(db, "[SILENT]\n\n已定好了回头复查（明早）")
                quiet.return_value = False
                alwayson.flush_pending(db)
                alwayson.flush_pending(db)
                send.assert_called_once_with("提醒内容")
                row, = alwayson.fetch_turns(db, "wechat-owner")
                self.assertEqual(row[:2], ("assistant", "提醒内容"))
                db.execute("pragma query_only=on")
                session_history.record_proactive_turn(db, "只读时也不能崩溃")
                self.assertEqual(alwayson.fetch_turns(db, "wechat-owner"), [row])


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
        self.replace("collect_usage", {
            "consecutive_failures": [], "claude_cost_usd": 0.0, "gemini_runs": 0, "markdown": "无用量",
        })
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

    def test_sampling_decision_follows_each_new_round_even_within_push_cooldown(self):
        self.model.return_value = {"notify": False, "wechat_text": "#32 可能只是偶尔波动，先不用管。",
                                   "board_line": "#32 先不用管。#32 14:28 采样 0/2 超时，建议排查上游。"}
        times = [(8, 30), (14, 28), (18, 15)]
        results = ["0/3 超时", "0/2 超时", "1/2 少采样"]
        trail = ["08:30 0/3超时", "14:28 0/2超时", "18:15 1/2少采样"]
        with patch.object(router_core, "STATE", self.state), closing(router_core.db()) as c:
            for n, (hour, minute) in enumerate(times, 1):
                now = datetime(2026, 12, 25, hour, minute, tzinfo=timezone.utc).timestamp()
                with patch("time.time", return_value=now):
                    body = f"ccmax 分组 #32 {results[n - 1]}"
                    casebook.typed(c, "shop-ops", f"round-{n}", "notice", body)
                    result = self.report()
                    if n == 1:
                        self.assertEqual(result["tier"], "clean")
                        self.push.assert_not_called()
                        self.model.assert_not_called()
                        continue
                    self.assertEqual(result["tier"], "decision")
                    self.assertEqual(self.push.call_count, n - 1)
                    for text in (self.model.call_args.args[3], result["board_line"], self.push.call_args.args[1]):
                        self.assertIn(f"#32 当日已连续 {n} 轮采样异常", text)
                        self.assertIn(" → ".join(trail[:n]), text)
                        self.assertIn("排查", text)
                        self.assertIn("暂缓调度", text)
                        self.assertNotIn("偶尔波动", text)
                        self.assertNotIn("先不用管", text)
                    if n == 2:
                        self.assertIn("#32 14:28 采样 0/2 超时", result["board_line"])
                        day = memory_daily.daily_path("2026-12-25")
                        day.parent.mkdir(parents=True, exist_ok=True)
                        day.write_text("".join(
                            f"- 14:{minute} 〔{tag}〕{result['board_line']}\n"
                            for minute, tag in ((30, "巡检"), (31, "patrol"), (32, "worker"))
                        ), encoding="utf-8")
                    with patch("time.time", return_value=now + 600):
                        repeated = self.report()
                    self.assertIn(f"#32 当日已连续 {n} 轮采样异常", repeated["board_line"])
                    self.assertEqual(self.model.call_count, n - 1)
                    self.assertEqual(self.push.call_count, n - 1)
        self.remediate.assert_not_called()

    def test_sampling_midnight_and_expiring_first_round_do_not_restart_cooldown(self):
        day = memory_daily.daily_path("2026-12-20")
        day.parent.mkdir(parents=True, exist_ok=True)
        day.write_text("- 00:10 〔巡检〕#32 0/3 超时\n"
                       "- 22:00 〔巡检〕#32 0/2 超时\n"
                       "- 23:50 〔巡检〕#32 1/2 少采样\n", encoding="utf-8")
        midnight = datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp()
        for offset, label in [(-5, "当日已连续 3"), (5, "近24小时已连续 3"), (11, "近24小时已连续 2")]:
            with self.subTest(offset=offset), patch("time.time", return_value=midnight + offset * 60):
                result = self.report()
                self.assertIn(f"#32 {label} 轮采样异常", result["board_line"])
                self.model.assert_called_once()
                self.push.assert_called_once()
        memory_daily.daily_path("2026-12-21").write_text("- 00:20 〔巡检〕#32 1/2 少采样\n", encoding="utf-8")
        with patch("time.time", return_value=midnight + 1200):
            self.report()
        self.assertEqual(self.model.call_count, 2)
        self.assertEqual(self.push.call_count, 2)
        self.assertIn("12-21 00:20 1/2少采样", self.push.call_args.args[1])

    def test_earlier_identical_daily_round_is_not_a_delayed_receipt_copy(self):
        day = memory_daily.daily_path("2026-12-20")
        day.parent.mkdir(parents=True, exist_ok=True)
        day.write_text("- 08:30 〔worker〕shop-ops：#32 0/2 超时\n"
                       "- 11:15 〔worker〕shop-ops：#32 0/2 超时\n", encoding="utf-8")
        with patch.object(router_core, "STATE", self.state), closing(router_core.db()) as c, \
                patch("time.time", return_value=self.now - 3600):
            casebook.typed(c, "shop-ops", "sample", "notice", "#32 0/2 超时\n其它详情")
        self.report(no_llm=True)
        self.push.assert_called_once()
        text = self.push.call_args.args[1]
        self.assertIn("#32 当日已连续 2 轮采样异常", text)
        self.assertIn("08:30 0/2超时 → 11:00 0/2超时", text)
        self.assertNotIn("11:15", text)

    def test_later_identical_worker_round_survives_each_receipts_copy_window(self):
        day = memory_daily.daily_path("2026-12-20")
        day.parent.mkdir(parents=True, exist_ok=True)
        day.write_text("- 08:45 〔worker〕shop-ops：#32 0/2 超时\n"
                       "- 10:15 〔worker〕shop-ops：#32 0/2 超时\n"
                       "- 11:30 〔worker〕shop-ops：#32 0/2 超时\n", encoding="utf-8")
        with patch.object(router_core, "STATE", self.state), closing(router_core.db()) as c:
            for minutes_ago in (210, 120):
                with patch("time.time", return_value=self.now - minutes_ago * 60):
                    casebook.typed(c, "shop-ops", f"round-{minutes_ago}", "notice", "#32 0/2 超时")
        result = self.report(no_llm=True)
        self.assertEqual(result["tier"], "decision")
        self.push.assert_called_once()
        text = self.push.call_args.args[1]
        self.assertIn("#32 当日已连续 3 轮采样异常", text)
        self.assertIn("08:30 0/2超时 → 10:00 0/2超时 → 11:30 0/2超时", text)

    def test_fast_daily_clock_crossing_midnight_stays_on_receipt_day(self):
        day = memory_daily.daily_path("2026-12-20")
        day.parent.mkdir(parents=True, exist_ok=True)
        day.write_text("- 22:00 〔巡检〕#32 0/3 超时\n"
                       "- 23:59 〔worker〕shop-ops：00:01 #32 1/2 采样正常\n", encoding="utf-8")
        with patch("time.time", return_value=self.now + 12 * 3600 - 60):
            text = self.report(no_llm=True)["board_line"]
        self.assertIn("#32 当日已连续 2 轮采样异常", text)
        self.assertIn("22:00 0/3超时 → 23:59 1/2少采样", text)

    def test_sampling_uses_rolling_day_and_skips_delayed_daily_copy(self):
        previous = memory_daily.daily_path("2026-12-19")
        previous.parent.mkdir(parents=True, exist_ok=True)
        previous.write_text("- 11:59 〔worker〕shop-ops：#32 0/3 超时\n"
                            "- 23:00 〔worker〕shop-ops：#32 2/2 满 45s 无首字超时\n", encoding="utf-8")
        memory_daily.daily_path("2026-12-20").write_text(
            "- 11:15 〔worker〕shop-ops：#32 1/2 少采样\n", encoding="utf-8")
        with patch.object(router_core, "STATE", self.state), closing(router_core.db()) as c, \
                patch("time.time", return_value=self.now - 3600):
            casebook.typed(c, "shop-ops", "sample", "notice", "#32 1/2 少采样")
        self.assertEqual(self.report(dry=True)["tier"], "decision")
        self.push.assert_not_called()
        self.report(no_llm=True)
        self.push.assert_called_once()
        text = self.push.call_args.args[1]
        self.assertIn("#32 近24小时已连续 2 轮采样异常", text)
        self.assertIn("12-19 23:00 2/2超时 → 12-20 11:00 1/2少采样", text)
        self.assertNotIn("当日", text)
        with patch.object(session_history, "recent_wechat", return_value=[]), \
                patch.object(alwayson, "list_pending_reviews", return_value=[]), redirect_stdout(io.StringIO()) as preview:
            self.assertEqual(patrol.run_briefing(self.cfg, dry=True, no_llm=True, as_json=True, slot="23:00"), 0)
        briefing = json.loads(preview.getvalue())["wechat_text"]
        self.assertEqual(briefing.count(text), 1)
        self.assertNotIn("巡检提醒：。", briefing)
        self.model.assert_not_called()

    def test_missing_cause_read_by_alert_id_before_review_and_delivery(self):
        patrol.evolve_client.emit_alert(self.home, "error", "probe", "接口探测失败", "未附报错",
                                        alert_id="probe-65")
        path = self.home / "router/logs/patrol.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("probe-65 请求 45s 超时\nprobe-650 90s 超时\n"
                        "probe-65 HTTP 200\nprobe-65 HTTP 302\n", encoding="utf-8")
        self.model.return_value = {
            "notify": True, "wechat_text": "告警原因不明。建议再派工补测。",
            "board_line": "接口探测失败，因摘要截断暂未看到。\n已通知。\n等待恢复。"
        }
        result = self.report()
        self.model.assert_called_once()
        self.push.assert_called_once()
        self.assertEqual(result["board_line"].splitlines(), [result["board_line"]])
        self.assertIn("已通知。 等待恢复。", result["board_line"])
        for text in (self.model.call_args.args[3], self.push.call_args.args[1], result["board_line"]):
            self.assertIn("接口探测失败", text)
            self.assertIn("45s 超时", text)
            self.assertNotIn("90s", text)
            self.assertNotIn("因摘要截断暂未看到", text)
            self.assertNotIn("补测", text)
            self.assertNotIn("重测", text)
        self.remediate.assert_not_called()
        self.assertEqual(self.report()["tier"], "decision")
        self.push.assert_called_once()

    def test_only_failure_status_codes_supply_diagnoses(self):
        for value in ("HTTP 100", "HTTP 204", "HTTP 301", "HTTP 4040", "exit=0", "rc=0"):
            self.assertEqual(patrol._error_signal(value), "")
        for value in ("HTTP 403", "HTTP 504", "退出码 255", "exit=1", "rc=127"):
            self.assertEqual(patrol._error_signal(value), value)

    def test_patrol_and_briefing_keep_factual_updates_with_diagnosis(self):
        patrol.evolve_client.emit_alert(self.home, "error", "probe", "接口异常", "45s 超时",
                                        alert_id="probe-65")
        progress = "已修复摘要截断问题。论文补测完成。昨晚重测通过。今天再测的结果一致。无需重测。"
        draft = progress + "摘要截断了。目前未看到详细数据。建议再派工补测。"
        self.model.return_value = {"notify": True, "wechat_text": draft, "board_line": draft}
        result = self.report()
        with patch.object(session_history, "recent_wechat", return_value=[]), \
                patch("alwayson.list_pending_reviews", return_value=[]), redirect_stdout(io.StringIO()) as preview:
            self.assertEqual(patrol.run_briefing(self.cfg, dry=True, as_json=True, slot="23:00"), 0)
        briefing = json.loads(preview.getvalue())
        self.assertTrue(briefing["used_llm"])
        for text in (result["board_line"], self.push.call_args.args[1], briefing["wechat_text"]):
            self.assertIn("45s 超时", text)
            self.assertIn(progress, text)
            for phrase in ("摘要截断了", "未看到", "建议再派工"):
                self.assertNotIn(phrase, text)

    def test_raw_alert_tail_and_selftask_log_survive_without_a_model(self):
        patrol.evolve_client.emit_alert(self.home, "error", "probe", "接口故障",
                                        "前置说明" * 70 + "请求 45s 超时")
        path = self.home / "router/logs/selfrun.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("T22 connection refused\nT220 93s 超时\n", encoding="utf-8")
        patrol._find_failed_selftasks.return_value = [
            {"id": 22, "kind": "selftask", "status": "failed", "age_min": 1, "note": "失败"}
        ]
        self.report(no_llm=True)
        self.model.assert_not_called()
        text = self.push.call_args.args[1]
        self.assertIn("45s 超时", text)
        self.assertIn("T22：connection refused", text)
        self.assertNotIn("93s", text)
        self.assertLessEqual(len(text.encode()), 1200)

    def test_only_actionable_unread_evolution_alerts_reach_patrol_and_briefing(self):
        emit = patrol.evolve_client.emit_alert
        emit(self.home, "info", "evolve_done", "常规发版", "观测通过")
        emit(self.home, "warning", "wechat_window", "窗口过期", "不再推送")
        emit(self.home, "critical", "old", "已确认", "旧告警")
        patrol.evolve_client.ack_alerts_by_kind(self.home, "old")
        clean = self.report()
        self.assertEqual(clean["tier"], "clean")
        self.assertEqual(clean["checks"]["unread_evolve_alerts"], 0)
        self.assertEqual(clean["checks"]["decision_issues"], [])
        self.assertEqual(clean["checks"]["evolve_alerts_detail"], [])
        self.push.assert_not_called()
        self.model.assert_not_called()

        for level in ("warning", "critical", "error"):
            emit(self.home, level, "rollback", f"{level}回滚", f"{level}原因")
        checks = patrol._run_zero_token_checks(self.cfg)
        self.assertEqual(checks["unread_evolve_alerts"], 3)
        details = checks["evolve_alerts_detail"]
        self.assertEqual({item["level"] for item in details}, {"critical", "warning", "error"})
        self.assertEqual(self.report(dry=True)["evolve_alerts_detail"], details)
        self.assertEqual(self.report()["tier"], "decision")
        patrol_prompt = self.model.call_args.args[3]
        with patch.object(session_history, "recent_wechat", return_value=[]), \
                patch("alwayson.list_pending_reviews", return_value=[]), redirect_stdout(io.StringIO()):
            self.assertEqual(patrol.run_briefing(self.cfg, dry=True, slot="23:00"), 0)
        self.assertEqual(self.model.call_args.args[1], "xiaor-briefing")
        briefing_prompt = self.model.call_args.args[3]
        for prompt in (patrol_prompt, briefing_prompt):
            self.assertIn('"evolve_alerts_detail":', prompt)
            for item in details:
                self.assertIn(item["id"], prompt)
        for item in details:
            for text in ("\n".join(checks["decision_issues"]), patrol_prompt, briefing_prompt,
                         self.push.call_args.args[1]):
                for value in (item["ts"], item["level"], item["title"], item["body"]):
                    self.assertIn(value, text)
                self.assertNotIn("常规发版", text)
                self.assertNotIn("窗口过期", text)

    def test_evolution_snapshot_counts_all_but_bounds_and_redacts_prompt_data(self):
        for n in range(23):
            patrol.evolve_client.emit_alert(
                self.home, "warning", "rollback", f"回滚 {n}", "原因 token=" + "secret-fixture"
            )
        checks = patrol._run_zero_token_checks(self.cfg)
        self.assertEqual(checks["unread_evolve_alerts"], 23)
        self.assertEqual(len(checks["evolve_alerts_detail"]), 20)
        self.assertEqual(checks["evolve_alerts_detail"][0]["title"], "回滚 22")
        self.assertIn("另有 3 条", checks["decision_issues"][-1])
        prompt = patrol._checks_for_model(checks)
        self.assertNotIn("secret-fixture", prompt)
        self.assertNotIn("secret-fixture", "\n".join(checks["decision_issues"]))
        self.assertEqual(prompt.count("回滚 22"), 1)

    def test_static_alerts_remind_on_new_ids_only_and_retry_failed_delivery(self):
        client = patrol.evolve_client
        for key in ("first", "second"):
            client.emit_alert(self.home, "error", "rollback", "版本回滚",
                              "校验未通过 simulated=False", alert_id=key)
        self.push.side_effect = ["failed", "deferred_retry", "sent"]
        self.assertEqual(self.report()["push"], "failed")
        self.assertEqual(self.report()["push"], "deferred_retry")
        self.assertIn("Router 自迭代演进告警", self.push.call_args.args[1])
        self.assertIn("校验未通过", self.push.call_args.args[1])
        self.assertNotIn("simulated", self.push.call_args.args[1])
        self.assertIn("ml-train 科研待复核", self.model.call_args.args[3])
        self.assertTrue(self.report()["deduped"])
        with patch("time.time", return_value=self.now + 96 * 3600):
            self.assertTrue(self.report()["deduped"])
            client.ack_evolve_alert(self.home, "first")
            self.assertTrue(self.report()["deduped"])
            self.assertEqual(self.model.call_count, 2)
            client.emit_alert(self.home, "error", "rollback", "版本回滚", "校验未通过 simulated=False",
                              alert_id="third")
            self.assertEqual(self.report()["push"], "sent")
            self.assertEqual(self.push.call_args.args[1].count("版本回滚"), 1)
            self.assertEqual(self.model.call_count, 3)

    def test_evolve_owner_ack_preserves_other_rows_and_splits_proposal_statuses(self):
        client = patrol.evolve_client
        for key in ("a", "b"):
            client.emit_alert(self.home, "warning", "rollback", f"版本 {key}", "还没恢复", alert_id=key)
        directory = self.home / "router/evolve"
        path = directory / "alerts.jsonl"
        raw = b"invalid\xff\n" + '{"id":"c","title":"line\u2028break","acked":true}\n'.encode()
        with path.open("ab") as stream:
            stream.write(raw)
        (directory / "plans").mkdir()
        for status, title in (("deferred_unapproved", "优化队列"), ("pending_user", "修改展示"),
                              ("deployed", "已发布任务")):
            (directory / f"plans/{status}.json").write_text(json.dumps({"title": title, "status": status}))
        status = client.handle_owner_command("/evolve", "", self.home)
        for word in ("deferred_unapproved", "pending_user", "优化队列", "修改展示", "未读告警 2"):
            self.assertIn(word, status)
        self.assertNotIn("已发布任务", status)
        self.assertIn("用法", client.handle_owner_command("/evolve", "ack", self.home))
        self.assertIn("1 条", client.handle_owner_command("/evolve", "ack a", self.home))
        self.assertEqual([row["id"] for row in client.unread_alerts(self.home)], ["b"])
        self.assertEqual(client.ack_evolve_alert(self.home, "a"), 0)
        self.assertIn("1 条", client.handle_owner_command("/evolve", "ack all", self.home))
        self.assertEqual(client.unread_alert_count(self.home), 0)
        self.assertTrue(path.read_bytes().endswith(raw))

    def test_briefing_and_patrol_do_not_repeat_delivered_evolution_alerts(self):
        self.cfg["patrol"]["update_summary_md"] = False
        client = patrol.evolve_client
        client.emit_alert(self.home, "error", "rollback", "队列回滚", "复审未过", alert_id="first")
        with patch.object(session_history, "recent_wechat", return_value=[]), \
                patch("alwayson.list_pending_reviews", return_value=[]), redirect_stdout(io.StringIO()):
            self.assertEqual(patrol.run_briefing(self.cfg, slot="23:00", no_llm=True), 0)
            self.assertIn("队列回滚", self.push.call_args.args[1])
            self.assertTrue(self.report(no_llm=True)["deduped"])
            self.push.assert_called_once()
            client.emit_alert(self.home, "error", "rollback", "检查器回滚", "验证未过", alert_id="second")
            self.assertEqual(self.report(no_llm=True)["push"], "sent")
            self.assertIn("检查器回滚", self.push.call_args.args[1])
            self.assertEqual(patrol.run_briefing(self.cfg, slot="22:00", no_llm=True), 0)
            self.assertNotIn("回滚", self.push.call_args.args[1])

    def test_briefing_reads_only_configured_owner_and_redacts_before_history_budget(self):
        # The URL's '@' falls beyond the 6000-character cutoff. Cutting it first loses
        # the clue that the preceding text is a credential.
        prefix = "当前配置 " + "进" * 5960
        content = prefix + " https://" + "fixture:WXBoundary" + "x" * 80 + "@example.invalid"
        self.deliver(content, direction="inbound")
        self.deliver("其他账号的对话", direction="inbound", account_id="other")
        fallback = {"paths": {"weclaw_dir": str(self.home / "another-gateway")}}
        with patch.object(patrol.xc, "load_config", return_value=fallback), \
                patch.object(alwayson, "list_pending_reviews", return_value=[]):
            self.assertEqual(session_history.recent_wechat(), [])
            source, = session_history.recent_wechat(cfg=self.cfg)
            self.assertEqual(source["content"], content)
            chat = patrol._collect_briefing_snapshot(self.cfg, "23:00")["recent_wechat"]
        self.assertIn("用户：当前配置", chat)
        self.assertIn("已脱敏", chat)
        self.assertNotIn("WXBoundary", chat)
        self.assertNotIn("其他账号", chat)

    def test_alerts_redact_before_both_storage_and_patrol_limits(self):
        def sample(size):
            return ("文" * (size - 34)) + " https://" + "fixture:URLBoundary" + "x" * 80 + "@example.invalid"

        alert = patrol.evolve_client.emit_alert(self.home, "warning", "rollback", sample(160), sample(1000))
        self.assertNotIn("URLBoundary", alert["title"] + alert["body"])
        # The release supervisor also writes directly to this log. Its rows may be unredacted.
        path = self.home / "router/evolve/alerts.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**alert, "id": "legacy", "title": sample(160), "body": sample(240)}) + "\n")
        checks = patrol._run_zero_token_checks(self.cfg)
        first = checks["evolve_alerts_detail"][0]
        self.assertEqual(first["id"], "legacy")
        for key, limit in (("title", 160), ("body", 240)):
            self.assertIn("已脱敏", first[key])
            self.assertLessEqual(len(first[key]), limit)
        self.assertNotIn("URLBoundary", json.dumps(checks))
        self.assertNotIn("URLBoundary", patrol._checks_for_model(checks))

    def test_briefing_and_alert_prompts_sanitize_untrusted_source_rows(self):
        pem = "RSA PRIVATE KEY"
        samples = [
            "sshpass " + "-p ShellFixture ssh example.invalid",
            "Bearer " + "BearerFixture", json.dumps({"api_key": "Json" + "Fixture"}),
            "Bearer " + "abc", json.dumps({"access_token": 'quoted"' + "Fixture text"}),
            "curl " + "-u user:CurlFixture https://example.invalid",
            "ssh://" + "user:UrlFixture@example.invalid",
            f"-----BEGIN {pem}-----\nPemFixture\n-----END {pem}-----",
        ]
        rows = [{"role": "user", "content": text} for text in samples]
        alerts = [{"id": f"a-{n}", "ts": self.stamp(0), "level": "error", "kind": "rollback",
                   "title": text, "body": text} for n, text in enumerate(samples)]
        with patch.object(session_history, "recent_wechat", return_value=rows), \
                patch.object(patrol.evolve_client, "unread_alerts", return_value=alerts), \
                patch.object(alwayson, "list_pending_reviews", return_value=[]):
            snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        checks = snap["checks"]
        self.assertEqual(len(checks["evolve_alerts_detail"]), len(rows))
        self.assertEqual(snap["recent_wechat"].count("用户："), len(rows))
        for text in (snap["recent_wechat"], json.dumps(checks), patrol._checks_for_model(checks)):
            self.assertNotIn("Fixture", text)
            self.assertNotIn("Bearer " + "abc", text)

    def test_repeated_proactive_alert_never_reintroduces_password_in_diagnostics(self):
        for age in (20, 10):
            self.deliver("主机离线 sshpass " + "-p FixtureArgument ssh example.invalid", age)
        result = self.report()
        self.assertIn("重复推送", result["summary"])
        self.assertNotIn("fixtureargument", json.dumps(result).lower())
        self.assertNotIn("fixtureargument", self.failures.read_text().lower())

    def test_briefing_cross_checks_dated_boards_and_chat_without_echoing_stale_requests(self):
        board = self.home / "board"
        board.mkdir()
        worker = self.home / "workers" / "paper"
        worker.mkdir(parents=True)
        (worker / "worker.env").touch()
        persona = self.home / "persona.md"
        persona.write_text("称呼对方为“老大”")
        self.cfg["identity"]["persona_path"] = str(persona)
        for index, (name, body) in enumerate((
            ("LIVE-STATE.md", "服务在线"), ("SUMMARY.md", "纸稿排队中"),
            ("OPEN-DECISIONS.md", "是否提交纸稿"), ("paper.md", "旧" * 1100 + "队列末尾"),
        )):
            path = board / name
            path.write_text(body)
            ts = self.now - 3600 + index * 60
            os.utime(path, (ts, ts))
        history = [
            {"role": "user", "content": "提交纸稿先不动", "_ts": self.stamp(600)},
            {"role": "assistant", "_proactive": True, "content": "实测已完成排版", "_ts": self.stamp(300)},
            {"role": "assistant", "content": "已选 A，但派工异常", "_ts": self.stamp(120)},
        ]
        with patch.object(session_history, "recent_wechat", return_value=history) as recent, \
                patch("alwayson.list_pending_reviews", return_value=[{"id": "A", "title": "再确认纸稿"}]), \
                redirect_stdout(io.StringIO()) as preview:
            self.assertEqual(patrol.run_briefing(self.cfg, dry=True, as_json=True, slot="23:00"), 0)
        recent.assert_called_once_with(max_items=24, max_chars=6000, cfg=self.cfg,
                                       redact=alwayson._redact_preserve_format)
        prompt = self.model.call_args.args[3]
        for minute in range(4):
            self.assertIn(f"看板更新于 2026-12-20 11:0{minute}", prompt)
        for item in ("SUMMARY.md", "纸稿排队中", "OPEN-DECISIONS.md", "是否提交纸稿", "队列末尾",
                     "11:50] 用户：提交纸稿先不动", "11:55] 小r主动汇报：实测已完成排版",
                     "11:58] 小r：已选 A，但派工异常", "以最新对话汇报为准", "不用管", "严禁再列入待拍板",
                     "已拍板但因异常未派出", "如实提醒跟进"):
            self.assertIn(item, prompt)
        # The offline fallback cannot safely turn old requests into fresh decision reminders.
        result = json.loads(preview.getvalue())
        self.assertFalse(result["used_llm"])
        self.assertTrue(result["wechat_text"].startswith("老大，"))
        for text in (result["wechat_text"], result["summary_md_preview"]):
            self.assertNotIn("是否提交纸稿", text)
            self.assertNotIn("再确认纸稿", text)
        self.push.assert_not_called()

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
        self.assertIn("磁盘 /data 已用 97%", self.push.call_args.args[1])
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

    def test_sampling_patrol_shows_channel_name_and_clears_on_slashless_recovery(self):
        fail_body = (
            "- 分组「kiro 正价号」(#22, anthropic, 0.45x) / "
            "账号「猪头肉0.35」(#65) [claude-opus-5-5]："
            "Dubias 指纹检测未完成（2/2次采样失败：HTTP 403 [REDACTED]）"
        )
        ok_body = (
            "- 分组「kiro 正价号」(#22, anthropic, 0.45x) / "
            "账号「猪头肉0.35」(#65) [claude-opus-5-5]："
            "match → claude-opus-5.5(2次采样/未校准，第1名)"
        )
        with patch.object(router_core, "STATE", self.state), closing(router_core.db()) as c:
            for idx, (hour, minute) in enumerate([(2, 15), (6, 15)], 1):
                now = datetime(2026, 12, 28, hour, minute, tzinfo=timezone.utc).timestamp()
                with patch("time.time", return_value=now):
                    casebook.typed(c, "shop-ops", f"named-{idx}", "notice", fail_body)
            now = datetime(2026, 12, 28, 6, 20, tzinfo=timezone.utc).timestamp()
            with patch("time.time", return_value=now):
                result = self.report(no_llm=True)
            self.assertEqual(result["tier"], "decision")
            pushed_text = self.push.call_args.args[1]
            self.assertIn("渠道「猪头肉0.35」(#65，分组「kiro 正价号」) 当日已连续 2 轮采样异常", pushed_text)

            now_ok = datetime(2026, 12, 28, 10, 15, tzinfo=timezone.utc).timestamp()
            with patch("time.time", return_value=now_ok):
                casebook.typed(c, "shop-ops", "named-3", "notice", ok_body)
                recovered = self.report(no_llm=True)
            self.assertEqual(recovered["tier"], "clean")
