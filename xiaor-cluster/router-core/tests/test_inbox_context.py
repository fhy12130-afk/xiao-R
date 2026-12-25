"""Offline context checks shared by the inbox reviewers and worker monitor."""

import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import inbox_review
import router_core
import watch


class InboxContextTests(unittest.TestCase):
    def test_live_worker_with_an_old_directory_is_not_reported_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            (job / "pid").write_text(str(os.getpid()))
            stamp = time.time() - 300
            os.utime(job, (stamp, stamp))
            self.assertIsNone(watch._resolve_job_terminal_outcome(job))
            (job / "pid").write_text("0")
            os.utime(job, (stamp, stamp))
            self.assertEqual(watch._resolve_job_terminal_outcome(job), "已中断")

    def test_shared_batch_prompt_requires_verification_or_confirmed_facts_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(router_core, "STATE", Path(tmp)), \
                closing(router_core.db()) as db:
            inbox_review.initialize(db)
            persona = Path(tmp) / "persona.md"
            persona.write_text("称呼对方为“老大”")
            body = "paper 任务 draft 结束。\n已排版 20 页。\n【摘要已截断】完整记录见 draft/events.jsonl"
            db.execute("insert into events(source,worker,body) values('job:draft','paper',?)", (body,))
            db.commit()
            inbox_review.collect(db)
            sid = inbox_review.next_batch(db)
            history = [{"role": "user", "content": "投稿先不动", "_ts": time.time() - 60}]
            with patch.object(inbox_review.xc, "resolve_identity_file", return_value=persona), \
                    patch.object(inbox_review, "recent_wechat", return_value=history):
                prompt, _ = inbox_review._review_input(db, sid)
            for phrase in (body, "老大：投稿先不动", "严禁再催", "已拍板但因异常未派出",
                           "有只读工具可查就必须先查清本地明细", "无工具或无法读取时只汇报已确认的核心数据",
                           "不照搬半截摘要", "严禁用「你点头我就补查」"):
                self.assertIn(phrase, prompt)
