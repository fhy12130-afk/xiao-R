"""Offline checks for stale inbox reports and independent morning deliveries."""

import os
from datetime import datetime, timezone
from unittest.mock import patch

import alwayson
import casebook
import inbox_review as inbox
import router_core
from tests.test_inbox_review import InboxFixture


BRIEF = "早呀，超算的两组任务都跑完了，结果已归档。"
QUOTES = ("E105 overseer 原文「ClearML 卡住约 45 min」\n"
          "E10 overseer 原文「AutoDL 还在计费，证书有效到 11-24。详见 board/SUMMARY.md 第 1、6 节」 ")


class InboxExpiryTests(InboxFixture):
    def test_unconfirmed_alerts_are_separate_from_0900_selftask(self):
        morning = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
        self.clock.return_value = now = int(morning.timestamp())
        old = now - 30 * 86400
        with self.c:
            self.c.executemany(
                "insert into events(id,source,worker,body,created_at) values(?,?,?,?,?)",
                [(10, "worker:overseer:billing", "overseer", "AutoDL 还在计费", old),
                 (105, "job:clearml", "overseer", "ClearML 卡住约 45 min", now),
                 (106, "mail:certificate", "paper", "证书有效到 11-24", old),
                 (107, "worker:overseer:legacy", "router", "旧来源", now),
                 (108, "overseer", "router", "旧通知", now)],
            )
            self.c.execute("insert into router_timers(id,due_at,note,kind,status,created_at) "
                           "values(1,?,'汇报超算完跑结果和耗时','selftask','running',?)", (now, now - 600))
        inbox.run(self.c)
        inbox.run(self.c)
        self.gemini.assert_not_called()
        self.send.assert_not_called()
        rows = self.c.execute("""select event,q.created_at,q.suppressed,b.state from inbox_queue q
                                 join inbox_batch b on b.id=q.batch order by event""")
        self.assertEqual([tuple(row) for row in rows],
                         [(10, old, 1, "expired"), (105, now, 1, "expired"),
                          (106, old, 1, "expired"), (107, now, 1, "expired"),
                          (108, now, 1, "expired")])
        self.assertIsNone(inbox.next_batch(self.c))

        identity = self.root / "identity.md"
        identity.write_text("test", encoding="utf-8")
        self.replace("router_core.datetime").datetime.now.return_value = morning
        self.replace("router_core.workers", return_value=[])
        self.replace("router_core.xc.load_config", return_value={})
        self.replace("router_core.xc.list_mounted_skills", return_value=[])
        self.replace("router_core.stickers.prompt_block", return_value="")
        self.replace("session_history.recent_wechat", return_value=[self.message(QUOTES)])
        push = self.replace("alwayson._push_wechat")
        saved = []

        def generate(c, sid, text, origin, **kwargs):
            # Even a tool read during this turn must not force a raw prefix.
            kwargs["tool_fn"](c, "case_history", {"ref": "E105"}, origin, sid, text)
            saved.append(alwayson.guard_stalled_reply(BRIEF, None))
            return saved[-1]

        reports = {"reports": [{"report": "ClearML 耗时 45 min"}]}
        with patch.dict(os.environ, ROUTER_BACKEND="gemini"), \
                patch.multiple(router_core, ROOT=self.root, CONF=self.root, PERSONA=identity, INSTRUCTIONS=identity), \
                patch("router_core.tool", return_value=reports), \
                patch("alwayson.chat_with_gemini", side_effect=generate) as chat:
            self.assertEqual(router_core.run_selfrun(self.c, 1), "done")
        self.assertIn("09:00", chat.call_args.args[2])
        self.assertNotIn("overseer", str(chat.call_args.kwargs["messages"]))
        self.assertEqual(saved, [BRIEF])
        push.assert_called_once_with(BRIEF)
        self.assertNotRegex(push.call_args.args[0], r"overseer 原文|E\d+|AutoDL|ClearML|board/SUMMARY")

    def test_legacy_morning_flush_removes_only_leading_readbacks(self):
        push = self.replace("alwayson._push_wechat")
        self.quiet.return_value = True
        alwayson._enqueue_pending_message(self.c, QUOTES)
        alwayson._enqueue_pending_message(self.c, QUOTES + BRIEF)
        alwayson.queue_or_push(self.c, "E24 paper 原文「旧「内部」记录」\n独立提醒")
        alwayson.flush_pending(self.c)
        push.assert_not_called()
        self.quiet.return_value = False
        alwayson.flush_pending(self.c)
        alwayson.flush_pending(self.c)
        self.assertEqual([call.args[0] for call in push.call_args_list], [BRIEF, "独立提醒"])
        self.assertEqual([r[0] for r in self.c.execute("select status from pending_messages order by id")],
                         ["expired", "sent", "sent"])

    def test_background_context_omits_unrelated_choices_and_batches(self):
        with self.c:
            self.c.execute("insert into inbox_batch(id,state,message) values('history','sent',?)", (QUOTES,))
        self.replace("alwayson._live_worker_pause_line", return_value="")
        self.replace("alwayson.list_pending_reviews", return_value=[])
        self.replace("alwayson.person_store.read_profile_for_prompt", return_value="")
        self.replace("casebook.choices", return_value=[{"text": "无关待办"}])
        interactive = alwayson._compact_context_pack(self.c, [], wechat=True)
        background = alwayson._compact_context_pack(self.c, [], wechat=True, background=True)
        for phrase in ("无关待办", "overseer 原文"):
            self.assertIn(phrase, interactive)
            self.assertNotIn(phrase, background)

    def test_legacy_outbox_uses_queue_age_across_restarts(self):
        event = self.event("job:old", "历史告警")
        old = self.now - 30 * 86400
        with self.c:
            self.c.execute("update events set created_at=null where id=?", (event,))
            self.c.execute("insert into inbox_batch(id,state,message) values('old','outbox','历史告警')")
            self.c.execute("insert into inbox_queue(event,version,batch,queued_at) values(?,0,'old',?)",
                           (event, old))
        inbox.initialize(self.c)
        inbox.initialize(self.c)
        inbox.run(self.c)
        self.assertEqual(tuple(self.c.execute(
            "select created_at,suppressed from inbox_queue where event=?", (event,)
        ).fetchone()), (old, 1))
        self.assertEqual(tuple(self.c.execute(
            "select state,message from inbox_batch where id='old'"
        ).fetchone()), ("expired", ""))
        self.gemini.assert_not_called()
        self.send.assert_not_called()

    def test_delayed_collection_keeps_fresh_receipt_without_old_body(self):
        self.clock.return_value -= 30 * 86400
        casebook.typed(self.c, "paper", "stable", "ask", "旧问题等确认")
        casebook.typed(self.c, "paper", "stable", "notice", "旧进展")
        self.clock.return_value = self.now
        casebook.typed(self.c, "paper", "stable", "notice", "新进展")
        inbox.run(self.c)
        prompt = self.gemini.call_args.args[0]
        self.assertNotIn("旧问题", prompt)
        self.assertNotIn("旧进展", prompt)
        self.assertIn("新进展", prompt)
        self.send.assert_called_once_with("新消息")

    def test_deferred_mixed_retry_rebuilt_at_ttl_boundary(self):
        self.clock.return_value = self.now - 72 * 3600
        self.event("mail:old", "旧通知")
        self.clock.return_value = self.now
        self.event("worker:overseer-backup:ok", "新通知", "overseer-backup")
        self.blocked.return_value = True
        self.gemini.return_value = ("旧通知和新通知", "normal", "test")
        inbox.run(self.c)
        self.assertIn("旧通知", self.gemini.call_args.args[0])
        with self.c:
            self.c.execute("update inbox_batch set sends=1 where state='outbox'")
        self.clock.return_value += 1
        self.blocked.return_value = False
        self.gemini.return_value = ("新通知", "normal", "test")
        inbox.run(self.c)
        self.assertEqual(self.gemini.call_count, 2)
        self.assertNotIn("旧通知", self.gemini.call_args.args[0])
        self.send.assert_called_once_with("新通知")
        states = self.c.execute("""select b.state from inbox_queue q join inbox_batch b on b.id=q.batch
                                   order by q.event""")
        self.assertEqual([row[0] for row in states], ["expired", "sent"])

    def test_expiry_during_review_blocks_delivery(self):
        self.event("job:pending", "等待确认")

        def review(prompt, persona):
            self.clock.return_value += 72 * 3600 + 1
            return "等待确认", "high", "test"

        self.gemini.side_effect = review
        inbox.run(self.c)
        self.send.assert_not_called()
        self.assertEqual(tuple(self.c.execute("select state,message,sends from inbox_batch").fetchone()),
                         ("expired", "", 0))
