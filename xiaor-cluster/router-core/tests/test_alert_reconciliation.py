"""Offline integration checks for worker reports, scheduled briefs and owner chat."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest.mock import patch

import alwayson
import inbox_review as inbox
import patrol
import router_core
import router_memory
import session_history
from tests.test_inbox_review import InboxFixture


def at(clock):
    return int(datetime.fromisoformat("2026-12-30T" + clock).replace(tzinfo=timezone.utc).timestamp())


class NoticeTimezoneTests(unittest.TestCase):
    def test_only_recency_of_the_alert_is_corrected(self):
        records = [("#109 账号报错升级", at("12:42"), at("12:45"), at("12:46"))]
        for text, expected in (
            ("你刚才问的 #109 报错已处理。", "你刚才问的 #109 报错已处理。"),
            ("你刚刚问的 #109 账号刚才报错了。", "你刚刚问的 #109 账号12-30 12:42报错了。"),
            ("刚才收到你的问题，小店刚刚报了 #109 账号报错升级。尾声。",
             "刚才收到你的问题，小店12-30 12:42报了 #109 账号报错升级。尾声。"),
            ("小店刚才报了 #110 账号报错。", "小店刚才报了 #110 账号报错。"),
        ):
            with self.subTest(text=text):
                self.assertEqual(session_history.date_old_alerts(text, records, at("15:52"), timezone.utc),
                                 expected)

    def test_naive_delivery_uses_the_supplied_timezone(self):
        alert = "#109 账号报错升级"
        history = [{"role": "assistant", "content": alert, "_proactive": True,
                    "_ts": "2026-12-30T20:42:00"}]
        with patch.object(session_history, "proactive_wechat", return_value=()):
            for zone, expected in (("Asia/Shanghai", True), ("UTC", False)):
                with self.subTest(zone=zone):
                    cfg = {"identity": {"timezone": zone}}
                    recent, _ = session_history.notice_keys(None, at("12:45"), cfg, history)
                    self.assertEqual(session_history.alert_key(alert) in recent, expected)


class ReconciliationTests(InboxFixture):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, HOME=str(self.root), XIAOR_HOME=str(self.root), XIAOR_STATE_DIR=str(self.root),
                         ROUTER_BACKEND="gemini")
        env.start()
        self.addCleanup(env.stop)
        self.clock.return_value = self.now = at("23:00")
        self.board = self.root / "board"
        self.board.mkdir()
        self.identity = self.root / "identity.md"
        self.identity.write_text("测试")
        self.cfg = {"identity": {"timezone": "UTC", "persona_path": str(self.identity)},
                    "patrol": {"enabled": True}, "paths": {"weclaw_dir": str(self.root / "gateway")}}
        self.checks = {"high_issues": [], "decision_issues": [], "info_notes": []}
        self.replace("patrol._run_zero_token_checks", return_value=self.checks)
        self.replace("patrol._probe_hpc_readonly", return_value={})
        self.replace("patrol.collect_usage", return_value={"markdown": "", "claude_cost_usd": 0, "gemini_runs": 0})
        self.replace("alwayson.list_pending_reviews", return_value=[])
        self.chat_history = self.replace("session_history.recent_wechat", return_value=[])

    def worker(self, name, body, clock, paused=False):
        worker = self.root / "workers" / name
        (worker / "sched").mkdir(parents=True)
        (worker / "worker.env").touch()
        if paused:
            (worker / "sched" / "PAUSE").touch()
        path = self.board / (name + ".md")
        path.write_text(body)
        os.utime(path, (at(clock), at(clock)))

    def preview(self, draft=None):
        with patch.object(patrol, "_call_agy", return_value=draft), redirect_stdout(io.StringIO()) as output:
            rc = patrol.run_briefing(self.cfg, slot="23:00", dry=True, as_json=True, no_llm=draft is None)
        self.assertEqual(rc, 0)
        return json.loads(output.getvalue())

    def test_retired_host_and_deliberately_empty_queue_are_quiet(self):
        self.worker("ml-train", "21:42 暂停\n22:00 主动留空等数据", "22:00")
        router_memory.record_asset_state(self.c, "cloud-5090", "frozen", at("12:00"))
        issues = ["ml-train 空队列", "cloud-5090 断连，是否正常停租？"]
        for i, body in enumerate([*issues, "\n".join(issues)]):
            self.event(f"mail:old-{i}", body, "ml-train")
        inbox.run(self.c)
        self.gemini.assert_not_called()
        self.send.assert_not_called()
        self.checks["high_issues"] = issues + ["live-node 离线"]
        (self.board / "LIVE-STATE.md").write_text("\n".join(issues))
        (self.board / "LIVE-STATE.json").write_text(json.dumps({
            "gpu": {"cards": [{"host": "cloud-5090", "state": "离线"}]}}))
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        prompt = patrol._briefing_prompt(snap, "", [], "", 1200)
        result = self.preview()
        for text in (prompt, result["wechat_text"], result["summary_md_preview"]):
            self.assertNotRegex(text, "空队列|cloud-5090|正常停租")
        self.assertIn("live-node", result["wechat_text"])
        self.assertEqual(snap["checks"]["high_issues"], ["live-node 离线"])
        stale = self.preview({"wechat_text": "cloud-5090 断连，是否正常停租？"})
        self.assertNotIn("停租", stale["wechat_text"])
        self.assertIn("live-node", stale["wechat_text"])

    def test_patrol_suppresses_only_confirmed_duplicates_and_obsolete_alerts(self):
        router_memory.record_fact(self.c, "资产/cloud-a", "cloud-a 已退役", "wechat/owner",
                                  "2026-12-29T12:00:00+00:00")
        self.assertEqual(self.c.execute("select state from asset_states where asset='cloud-a'").fetchone()[0],
                         "retired")
        self.worker("train", "主动留空等数据", "22:00")
        alert = "#109 账号报错升级"
        session_history.record_proactive_turn(self.c, alert, now=self.now - 180)
        self.checks.update(high_issues=["cloud-a 离线", "train 空队列", alert], service_alerts=[],
                           deadlocks=[], stalled_oneshots=[], stale_inbox=[], disk_alerts=[],
                           unread_evolve_alerts=0, wechat_fail=None, mem_sync={})
        with redirect_stdout(io.StringIO()) as output, patch.object(patrol, "_push_via_alwayson") as push:
            self.assertEqual(patrol.run_patrol(self.cfg, dry=True, as_json=True, no_llm=True), 0)
        self.assertEqual(json.loads(output.getvalue())["tier"], "clean")
        push.assert_not_called()

    def test_quoted_probe_lines_do_not_acknowledge_live_patrol_faults(self):
        self.cfg["channels"] = {"wechat_enabled": True}
        self.worker("ml-train", "主动留空等数据", "22:00")
        router_memory.record_asset_state(self.c, "cloud-a", "frozen")
        measured = ["disk:/data:97%", "service:worker:failed"]
        forwarded = ["disk:/old:97%", "#109 账号报错升级"]
        digest = "\n".join("- " + line for line in measured + forwarded)
        session_history.record_proactive_turn(self.c, digest, now=self.now - 300)
        self.checks.update(
            high_issues=measured + forwarded + ["ml-train 空队列", "cloud-a 断连，是否正常停租？"],
            disk_alerts=[{"mount": "/data", "used_pct": 97}],
            service_alerts=[{"service": "worker", "state": "failed"}],
            deadlocks=[], stalled_oneshots=[], stale_inbox=[], unread_evolve_alerts=0,
            wechat_fail=None, mem_sync={},
        )
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertEqual(snap["checks"]["high_issues"], [])
        push = self.replace("patrol._push_via_alwayson", return_value="sent")
        self.replace("patrol.evolve_client.record_failure")
        for expected in ("sent", ""):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(patrol.run_patrol(self.cfg, as_json=True, no_llm=True), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result["tier"], "high")
            self.assertEqual(result["push"], expected)
            self.assertEqual(result["deduped"], not expected)
        push.assert_called_once()
        text = push.call_args.args[1]
        self.assertIn("磁盘 /data 已用 97%", text)
        self.assertIn("服务 worker 启动或运行失败", text)
        self.assertNotRegex(text, "/old|#109|空队列|cloud-a|停租")

    def test_bulleted_alerts_in_boards_and_draft_summary(self):
        self.worker("ml-train", "主动留空等数据", "22:00")
        router_memory.record_asset_state(self.c, "cloud-5090", "retired", at("12:00"))
        session_history.record_proactive_turn(self.c, "* #109 账号报错升级", now=self.now - 180)
        context = router_memory.AlertContext(self.c, self.cfg)
        self.assertTrue(context.suppress("#109 账号报错升级"))
        keep = "- cloud-5090 与 live-node 断连"
        for marker in ("- ", "  * ", "• "):
            lines = [marker + "cloud-5090 断连，是否正常停租？", marker + "ml-train 空队列",
                     marker + "#109 账号报错升级"]
            with self.subTest(marker=marker):
                self.assertEqual(context.filtered("\n".join([*lines, keep])), keep)
                for line in lines:
                    self.assertTrue(context.suppress(line, briefing=True))
        for name in ("LIVE-STATE.md", "OPEN-DECISIONS.md", "SUMMARY.md"):
            (self.board / name).write_text("- cloud-5090 断连，是否正常停租？\n* ml-train 空队列\n• live-node 离线")
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        for key in ("live_md", "open_decisions", "summary"):
            self.assertEqual(snap[key].strip(), "• live-node 离线")
        result = self.preview({"wechat_text": "睡前简报", "summary_md": "## 算力\n- cloud-5090 断连，是否正常停租？"})
        self.assertFalse(result["used_llm"])
        self.assertNotIn("正常停租", result["summary_md_preview"])

    def test_new_summary_and_reactivation_override_older_state(self):
        self.worker("ml-train", "主动留空等数据", "21:42")
        router_memory.record_asset_state(self.c, "node-1", "retired", at("18:33"))
        context = router_memory.AlertContext(self.c, self.cfg)
        self.assertTrue(context.suppress("node-1 离线"))
        self.assertFalse(context.suppress("node-10 离线"))
        self.assertFalse(context.suppress("node-1 离线，仍在计费"))
        self.assertFalse(context.suppress("队列为空", "other"))
        self.event("job:new", "ml-train 任务 new 结束。\n新数据到了，恢复训练", "ml-train")
        router_memory.record_asset_state(self.c, "node-1", "active")
        self.event("mail:empty", "队列为空", "ml-train")
        self.event("mail:down", "node-1 离线", "ml-train")
        inbox.run(self.c)
        for text in ("队列为空", "node-1 离线"):
            self.assertIn(text, self.gemini.call_args.args[0])

    def test_mixed_hosts_and_unrelated_failures_survive_both_filters(self):
        router_memory.record_asset_state(self.c, "cloud-5090", "retired", at("12:00"))
        self.worker("ml-train", "主动留空等数据", "22:00")
        mixed = ["cloud-5090, live-node 离线", "gpu_idle: cloud-5090, live-node",
                 "cloud-5090、live-node 断连", "cloud-5090 与 live-node 失联",
                 "cloud-5090 离线，live-node 宕机", "ml-train 空队列，服务异常",
                 "cloud-5090 离线 OOM", "cloud-5090 断连，超时", "cloud-5090 离线，余额不足"]
        context = router_memory.AlertContext(self.c, self.cfg)
        for issue in mixed:
            with self.subTest(issue=issue):
                self.assertFalse(context.suppress(issue, "ml-train"))
        quiet = ["cloud-5090 离线，是否正常停租？", "gpu_idle: cloud-5090", "ml-train 空队列",
                 "ml-train 空队列，cloud-5090 断连，如果正常停租就不用管"]
        self.checks["high_issues"] = quiet + mixed
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertEqual(snap["checks"]["high_issues"], mixed)
        for i, issue in enumerate(mixed[:2] + quiet):
            self.event(f"mail:mixed-{i}", issue, "ml-train")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        for issue in mixed[:2]:
            self.assertIn(issue, prompt)
        self.assertNotIn("是否正常停租", prompt)

    def test_evolve_requires_all_details_to_be_obsolete(self):
        router_memory.record_asset_state(self.c, "cloud-5090", "frozen")
        context = router_memory.AlertContext(self.c, self.cfg)
        quiet = {"id": "old", "title": "cloud-5090 离线", "body": "cloud-5090 断连"}
        live = [dict(quiet, id="a", body="live-node 服务异常"),
                dict(quiet, id="b", title="数据库超时"),
                dict(quiet, id="c", diagnosis="OOM")]
        alerts = [quiet, *live]
        checks = {"evolve_alerts_detail": [None, quiet, "bad", *live],
                  "evolve_alert_ids": [a["id"] for a in alerts],
                  "decision_issues": [patrol._evolve_issue(a) for a in alerts]}
        result = patrol._notification_checks(checks, context)
        self.assertEqual(result["evolve_alerts_detail"], live)
        self.assertEqual(result["evolve_alert_ids"], ["a", "b", "c"])
        expected = [patrol._evolve_issue(a) for a in live]
        self.assertEqual(result["decision_issues"], expected)
        self.assertEqual(patrol._pending_evolve(result, {})["decision_issues"], expected)
        self.assertIn(quiet, checks["evolve_alerts_detail"])

    def test_negated_reactivation_does_not_reverse_owner_facts(self):
        for i, (quote, expected) in enumerate((("已停租，不复租", "retired"),
                                               ("已退役，不再启用", "retired"),
                                               ("继续冻结，先不解冻", "frozen"))):
            with self.subTest(quote=quote):
                name = f"cloud-{i}"
                router_memory.record_fact(self.c, "资产/" + name, quote, "wechat/owner",
                                          "2026-12-30T12:00:00+00:00")
                row = self.c.execute("select state from asset_states where asset=?", (name,)).fetchone()
                self.assertEqual(row[0], expected)
                router_memory.record_fact(self.c, "主机/" + name, "先不重新启用", "wechat/owner",
                                          "2026-12-30T12:30:00+00:00")
                self.assertTrue(router_memory.AlertContext(self.c, self.cfg).suppress(name + " 断连"))
                router_memory.record_fact(self.c, "资产/" + name, "现已重新启用", "wechat/owner",
                                          "2026-12-30T13:00:00+00:00")
                self.assertFalse(router_memory.AlertContext(self.c, self.cfg).suppress(name + " 断连"))

    def test_briefing_keeps_scoped_idle_status_alongside_other_work(self):
        self.worker("ml-train", "主动留空等数据", "22:00")
        self.worker("hpc-ops", "运行中", "22:00")
        self.worker("paper", "paper 没有在途作业", "22:00")
        self.job("run-7", "hpc-ops")
        self.checks["job_states"] = {"run-7": "alive"}
        text = "paper 没有在途作业。ml-train 按计划空闲，主动留空等数据。"
        result = self.preview({"wechat_text": text, "summary_md": "ml-train 无在途作业"})
        self.assertTrue(result["used_llm"])
        self.assertIn(text, result["wechat_text"])
        self.assertIn("run-7", result["wechat_text"])
        for wrong in ("hpc-ops 无在途作业", "paper 没有在途作业，Router 也没在途作业"):
            with self.subTest(wrong=wrong):
                self.assertFalse(self.preview({"wechat_text": wrong})["used_llm"])

    def test_paused_board_does_not_override_router_timer_or_live_dispatch(self):
        self.worker("hpc-ops", "18:33 paused，me 这边没有在途作业", "18:33", paused=True)
        (self.board / "SUMMARY.md").write_text("无在途作业")
        self.job("run-7", "hpc-ops")
        self.job("ended", "hpc-ops", reported=1)
        self.checks["job_states"] = {"run-7": "alive"}
        with self.c:
            for clock, status in (("20:06", "done"), ("21:42", "open")):
                self.c.execute("""insert into router_timers(due_at,note,kind,status,created_at)
                                  values(?,?,'self',?,?)""",
                               (at("23:50"), "复查雄衡冒烟作业 26973820，19:43 提交，运行中", status, at(clock)))
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertTrue(snap["workers"][0]["paused"])
        prompt = patrol._briefing_prompt(snap, "", [], "", 1200)
        draft = {"headline": "简报", "wechat_text": "睡前简报", "summary_md": "简报", "board_line": "简报"}
        for result in (self.preview(), self.preview(draft), self.preview(dict(draft, wechat_text="没在途作业"))):
            for text in (prompt, result["wechat_text"], result["summary_md_preview"]):
                self.assertEqual(text.count("26973820"), 1)
                for part in ("19:43", "21:42", "雄衡冒烟", "运行中", "run-7", "看板已过期"):
                    self.assertIn(part, text)
                self.assertNotRegex(text, "ended|(?:没有?|无)在途作业")
        # A local dispatch can finish while the external job is still being tracked.
        self.checks["job_states"]["run-7"] = "dead"
        tracked = self.preview(dict(draft, wechat_text="me 这边没有在途作业"))
        self.assertFalse(tracked["used_llm"])
        for text in (tracked["wechat_text"], tracked["summary_md_preview"]):
            self.assertIn("26973820", text)
            self.assertIn("运行中", text)
            self.assertNotRegex(text, "run-7|(?:没有?|无)在途作业")
        with self.c:
            self.c.execute("""insert into turns(sid,role,text,ts)
                              values('self-2','assistant','作业 26973820 已完成',?)""", (at("22:55"),))
        self.assertNotIn("26973820", self.preview()["wechat_text"])

    def test_timer_status_belongs_to_one_job_and_probe_failures_are_not_job_failures(self):
        notes = ["旧作业 26973819 已完成，新提交作业 26973820，运行中",
                 "squeue check failed for job 26973821, retry on port 12345",
                 "20261230 复查队列，端口 54321", "复查作业，提交 20261230 的记录",
                 "复查 squeue -j 26973822", "复查作业 26973823", "复查作业 26973824"]
        turns = ["旧作业 26973819 已完成，新提交作业 26973820",
                 "job 26973823 FAILED, submitted job 26973821",
                 "squeue check failed for job 26973820", "job 26973821 check failed", "squeue -j 26973822 failed",
                 "job 26973824 state=COMPLETED and job 26973822 RUNNING"]
        with self.c:
            self.c.executemany("""insert into router_timers(due_at,note,kind,created_at)
                                  values(?,?,'self',?)""",
                               [(at("23:50"), note, at("21:42")) for note in notes])
            self.c.executemany("""insert into turns(sid,role,text,ts)
                                  values('self-2','assistant',?,?)""",
                               [(turn, at("21:42")) for turn in turns])
        activity = patrol._collect_briefing_snapshot(self.cfg, "23:00")["router_activity"]
        self.assertEqual(len(activity), 3, activity)
        for jid in ("26973820", "26973821", "26973822"):
            self.assertIn(jid, "\n".join(activity))
        self.assertIn("运行中", next(line for line in activity if "26973820" in line))
        self.assertNotRegex("\n".join(activity), "26973819|26973823|26973824|20261230|12345|54321")

    def test_paraphrased_jobs_are_supplemented_independently_in_each_field(self):
        self.job("run-7", "hpc-ops")
        self.checks["job_states"] = {"run-7": "alive"}
        with self.c:
            self.c.execute("""insert into router_timers(due_at,note,kind,created_at)
                              values(?,?,'self',?)""",
                           (at("23:50"), "19:43 提交雄衡冒烟作业 26973820，运行中", at("21:42")))
        draft = {"wechat_text": "雄衡的 26973820 还在跑。", "summary_md": "- run-7 仍在执行。"}
        result = self.preview(draft)
        self.assertTrue(result["used_llm"])
        for text in (result["wechat_text"], result["summary_md_preview"]):
            self.assertEqual(text.count("26973820"), 1)
            self.assertEqual(text.count("run-7"), 1)
        self.assertIn("19:43", result["summary_md_preview"])
        complete = "雄衡的 26973820 还在跑，run-7 也在执行。"
        result = self.preview({"wechat_text": complete, "summary_md": "作业 269738200 与 run-70"})
        self.assertEqual(result["wechat_text"], complete)
        self.assertIn("作业 26973820（", result["summary_md_preview"])
        self.assertIn("任务 run-7（", result["summary_md_preview"])

    def test_briefing_filters_delayed_proactive_by_origin_while_preserving_later_incidents(self):
        alert = "#109 账号报错升级"
        session_history.record_proactive_turn(self.c, alert, now=at("12:42"))
        session_history.notice_history(self.c, [], "#109 先观察不动", at("12:46"))
        delayed = {"role": "assistant", "_proactive": True, "content": alert,
                   "_created_at": at("12:42"), "_ts": at("13:01")}
        self.chat_history.return_value = [delayed]
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertNotIn(alert, snap["recent_wechat"])
        self.chat_history.return_value = [dict(delayed, _created_at=at("12:59")),
                                          dict(delayed, _created_at=None, _ts=at("13:15"))]
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertEqual(snap["recent_wechat"].count(alert), 2)

    def test_direct_alert_then_owner_closure_does_not_resurface_in_chat(self):
        alert = "#109 账号报错升级"
        self.clock.return_value = at("12:42")
        session_history.record_proactive_turn(self.c, alert)
        self.event("mail:shop", alert, "shop-ops")
        self.clock.return_value = at("12:45")
        inbox.run(self.c)
        self.gemini.assert_not_called()
        self.send.assert_not_called()
        self.checks["high_issues"] = [alert]
        self.assertNotIn("#109", self.preview()["wechat_text"])
        self.replace("router_core.ROOT", new=self.root)
        self.replace("router_core.workers", return_value=[])
        self.replace("router_core.PERSONA", new=self.identity)
        self.replace("router_core.INSTRUCTIONS", new=self.identity)
        self.replace("router_core.stickers.prompt_block", return_value="")
        self.chat_history.return_value = [
            {"role": "assistant", "content": alert, "_proactive": True, "_ts": at("12:42")}]
        chat = self.replace("alwayson.chat_with_gemini", return_value="好的")
        self.clock.return_value = at("12:46")
        router_core.ask(self.c, "wechat-owner", "先观察不动", "wechat")
        row = self.c.execute("select created_at,delivered_at,resolved_at from wechat_notices").fetchone()
        self.assertEqual(tuple(row), (at("12:42"), at("12:42"), at("12:46")))
        self.clock.return_value = at("15:52")
        snap = patrol._collect_briefing_snapshot(self.cfg, "23:00")
        self.assertNotIn(alert, snap["recent_wechat"])
        chat.side_effect = lambda *a, **kw: alwayson.guard_stalled_reply(
            "我们聊聊眼睛。小店那边刚才报了 #109 账号报错升级。其他正文和结尾。", None)
        reply = router_core.ask(self.c, "wechat-owner", "眼睛酸怎么回事", "wechat")
        self.assertNotIn("#109", str(chat.call_args.kwargs["messages"]))
        self.assertNotIn("刚才", reply)
        self.assertIn("12:42", reply)
        self.assertTrue(reply.startswith("我们聊聊眼睛。"))
        self.assertTrue(reply.endswith("其他正文和结尾。"))
        reply = router_core.ask(self.c, "wechat-owner", "#109 之前怎么了", "wechat")
        self.assertIn("12:42", reply)
        self.assertNotIn("刚才", reply)
        self.assertTrue(reply.endswith("其他正文和结尾。"))
        self.assertIn(alert, str(chat.call_args.kwargs["messages"]))

    def test_delayed_inbox_preserves_origin_and_new_incident_after_closure(self):
        alert = "#109 账号报错升级"
        self.clock.return_value = at("12:42")
        self.event("mail:first", alert, "shop-ops")
        self.gemini.return_value = (alert, "normal", "test")
        self.clock.return_value = at("12:45")
        inbox.run(self.c)
        session_history.notice_history(self.c, [], "#109 先不动观察", at("12:46"))
        row = self.c.execute("select created_at,delivered_at,resolved_at from wechat_notices").fetchone()
        self.assertEqual(tuple(row), (at("12:42"), at("12:45"), at("12:46")))
        self.clock.return_value = at("15:52")
        context = router_memory.AlertContext(self.c, self.cfg)
        self.assertTrue(context.suppress(alert, created_at=at("12:42")))
        self.assertFalse(context.suppress(alert, created_at=at("15:51")))

    def test_float_closing_turn_keeps_context_then_hides_closed_notice(self):
        alert = "#109 账号报错升级"
        messages = [{"role": "assistant", "content": alert, "_proactive": True, "_ts": at("12:42") + .25}]
        stamp = at("12:46") + .75
        closing, records = session_history.notice_history(self.c, messages, "先观察不动", stamp)
        self.assertEqual(closing[0]["content"], alert)
        self.assertEqual(records[0][3], stamp)
        later, _ = session_history.notice_history(self.c, messages, "眼睛酸怎么回事", stamp + .1)
        self.assertNotIn(alert, later[0]["content"])
        self.assertIn("已闭环", later[0]["content"])
        self.assertEqual(messages[0]["content"], alert)

    def test_second_incident_on_same_reference_closes_independently(self):
        first = "#109 账号报错升级"
        second = first + "，新增 503"
        session_history.record_proactive_turn(self.c, first, now=at("12:42"))
        session_history.notice_history(self.c, [], "#109 先不动观察", at("12:46"))
        session_history.record_proactive_turn(self.c, second, now=at("14:00"))
        _, records = session_history.notice_history(self.c, [], "#109 已处理", at("14:03"))
        self.assertEqual([(row[0], row[3]) for row in records],
                         [(first, at("12:46")), (second, at("14:03"))])
        context = router_memory.AlertContext(self.c, self.cfg)
        self.assertTrue(context.suppress(second, created_at=at("14:00")))
        self.assertFalse(context.suppress(second, created_at=at("15:00")))

    def test_two_unresolved_incidents_still_require_an_unambiguous_decision(self):
        for code in ("503", "504"):
            session_history.record_proactive_turn(self.c, "#109 账号报错 " + code, now=at("12:42"))
        _, records = session_history.notice_history(self.c, [], "#109 已处理", at("12:46"))
        self.assertEqual([row[3] for row in records], [None, None])

    def test_delivery_window_is_specific_to_event_and_confirmed_send(self):
        alert = "#109 账号报错升级"
        self.history.return_value = [
            self.message("高优告警：" + alert, age=180),
            self.message("#110 账号报错升级", age=601),
        ]
        session_history.record_proactive_turn(self.c, "#111 账号报错升级", delivered=False)
        for i, body in enumerate((alert, "#109 账号报错升级，新增 503", "#110 账号报错升级", "#111 账号报错升级")):
            self.event(f"mail:shop-{i}", body, "shop-ops")
        inbox.run(self.c)
        reviewed = self.gemini.call_args.args[0].split("本批事件原文")[-1]
        self.assertEqual(reviewed.count("#109"), 1)
        for text in ("新增 503", "#110", "#111"):
            self.assertIn(text, reviewed)
