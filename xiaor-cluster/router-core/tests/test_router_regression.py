"""Self-contained stdlib regression tests for router-core staging sandboxes.

Executed automatically by `evolver_runner.STAGING_SCRIPT` (`python3 -m unittest discover -s tests`).
Keep zero external dependencies and mutate only temporary directories.
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


CORE_DIR = Path(__file__).resolve().parents[1]
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))


class RouterCoreRegressionTests(unittest.TestCase):
    def test_all_python_modules_import_cleanly(self):
        for name in (
            "xiaor_config",
            "evolve_client",
            "inbox_review",
            "stickers",
            "memory_index",
            "person_store",
        ):
            __import__(name)

    def test_inbox_review_initialize_and_next_batch_empty(self):
        import inbox_review

        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "create table events(id integer primary key, source text, body text, "
                "sent integer default 0, status text default 'open')"
            )
            conn.execute("create table case_receipts(id integer primary key, event_id integer, body text)")
            inbox_review.initialize(conn)
            batch = inbox_review.next_batch(conn, include_outbox=False)
            self.assertIsNone(batch)
        finally:
            conn.close()

    def test_evolve_client_protected_module_and_alerts_roundtrip(self):
        import evolve_client

        with tempfile.TemporaryDirectory(prefix="router-reg-") as tmp:
            home = Path(tmp)
            (home / "router/evolve").mkdir(parents=True)
            policy = evolve_client._policy(home)
            self.assertTrue(evolve_client._protected_module(home, "router/protected/policy.json", policy))
            self.assertFalse(evolve_client._protected_module(home, "inbox_review.py", policy))
            aid = evolve_client.emit_alert(home, "warning", "test_kind", "title", "body")
            self.assertTrue(aid)
            self.assertEqual(evolve_client.unread_alert_count(home), 1)
            acked = evolve_client.ack_alerts_by_kind(home, "test_kind")
            self.assertEqual(acked, 1)
            self.assertEqual(evolve_client.unread_alert_count(home), 0)

    def test_memory_index_redact_strips_secret_tokens(self):
        import memory_index

        fake_key = "sk-" + "a" * 24
        cleaned = memory_index.redact(f"token={fake_key} ok")
        self.assertNotIn(fake_key, cleaned)
        self.assertIn("ok", cleaned)

    def test_stickers_extract_without_manifest_leaves_plain_text(self):
        import stickers

        text, found = stickers.extract_stickers("你好 [STICKER:nonexistent]", cfg={})
        self.assertEqual(found, [])
        self.assertIn("你好", text)

    def test_router_core_ping_cli_in_isolated_home(self):
        had_state = (CORE_DIR / "state").exists()
        with tempfile.TemporaryDirectory(prefix="router-ping-") as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": tmp,
                "XIAOR_HOME": tmp,
                "XIAOR_STATE_DIR": str(state_dir),
                "XIAOR_CONFIG": str(Path(tmp) / "xiaor.yaml"),
                "ROUTER_DEFERRED": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
            }
            p = subprocess.run(
                [sys.executable, str(CORE_DIR / "router_core.py"), "cmd", "/ping"],
                cwd=str(CORE_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(p.stdout.strip().splitlines()[-1].startswith("pong "), p.stdout)
            self.assertTrue((state_dir / "heartbeat.json").is_file())
            if not had_state:
                self.assertFalse((CORE_DIR / "state").exists())

    def test_selfrun_marks_done_and_queues_on_wechat_http_500_prepare_failed(self):
        import io
        import json
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        import alwayson
        import router_core

        with tempfile.TemporaryDirectory(prefix="router-t163-") as tmp:
            root = Path(tmp)
            weclaw = root / "weclaw"
            weclaw.mkdir()
            (weclaw / "router-owner.json").write_text('{"User":"owner"}', encoding="utf-8")
            (weclaw / "context-tokens.json").write_text("{}", encoding="utf-8")
            cfg = {
                "identity": {"timezone": "UTC"},
                "paths": {"weclaw_dir": str(weclaw)},
                "channels": {"wechat_enabled": True, "wechat_api": "http://127.0.0.1:18012/api/send"},
            }
            state_dir = root / "state"
            state_dir.mkdir()
            with patch.object(router_core, "STATE", state_dir), \
                    patch.dict(os.environ, XIAOR_STATE_DIR=str(state_dir)), \
                    patch.object(router_core, "ROOT", root):
                conn = router_core.db()
                try:
                    with conn:
                        conn.execute(
                            "insert into router_timers(id,due_at,kind,note,status,created_at) "
                            "values(163,0,'self','查超算','running',0)"
                        )
                        conn.execute("insert into settings(k,v) values('selftask_source_quote:163','查一下')")

                    attempts = []
                    state = {"fail": True}

                    def fake_urlopen(req, timeout=20):
                        body = json.loads(req.data.decode("utf-8"))
                        attempts.append(body["text"])
                        if state["fail"]:
                            raise urllib.error.HTTPError(
                                req.full_url,
                                500,
                                "Internal Server Error",
                                {},
                                io.BytesIO(b'{"error":"send failed: prepare failed"}'),
                            )
                        return io.BytesIO(b'{"status":"ok"}')

                    with patch.object(alwayson.xc, "load_config", return_value=cfg), \
                            patch.object(alwayson, "_quiet_now", return_value=False), \
                            patch.object(router_core, "CFG", cfg), \
                            patch.object(router_core, "ask", return_value="超算进度正常，T166 已排好。"), \
                            patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
                            patch("builtins.print"):
                        result = router_core.run_selfrun(conn, 163)
                        self.assertEqual(result, "done")
                        timer_status = conn.execute("select status from router_timers where id=163").fetchone()[0]
                        self.assertEqual(timer_status, "done")
                        self.assertIsNone(
                            conn.execute("select v from settings where k='selftask_source_quote:163'").fetchone()
                        )
                        queued = [
                            tuple(r)
                            for r in conn.execute(
                                "select text, status from pending_messages where status='pending'"
                            ).fetchall()
                        ]
                        self.assertEqual(queued, [("超算进度正常，T166 已排好。", "pending")])

                        # Once WeChat recovers (200), flush_pending delivers the queued message without loss.
                        state["fail"] = False
                        alwayson.flush_pending(conn)
                        self.assertEqual(
                            [tuple(r) for r in conn.execute("select status from pending_messages").fetchall()],
                            [("sent",)],
                        )
                        self.assertEqual(attempts, ["超算进度正常，T166 已排好。", "超算进度正常，T166 已排好。"])
                finally:
                    conn.close()

    def test_queue_or_push_partial_http_500_only_retries_remaining_chunk(self):
        import io
        import json
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        import alwayson

        with tempfile.TemporaryDirectory(prefix="router-500-chunk-") as tmp:
            root = Path(tmp)
            weclaw = root / "weclaw"
            weclaw.mkdir()
            (weclaw / "router-owner.json").write_text('{"User":"owner"}', encoding="utf-8")
            (weclaw / "context-tokens.json").write_text("{}", encoding="utf-8")
            cfg = {
                "paths": {"weclaw_dir": str(weclaw)},
                "channels": {"wechat_api": "http://127.0.0.1:18012/api/send"},
            }
            conn = sqlite3.connect(":memory:")
            try:
                alwayson.initialize(conn)
                chunk1 = "甲" * 400
                chunk2 = "乙" * 400
                sent = []
                fail_second = {"active": True}

                def fake_urlopen(req, timeout=20):
                    txt = json.loads(req.data.decode("utf-8"))["text"]
                    if txt.startswith("乙") and fail_second["active"]:
                        fail_second["active"] = False
                        raise urllib.error.HTTPError(
                            req.full_url,
                            500,
                            "Internal Server Error",
                            {},
                            io.BytesIO(b'{"error":"send failed: prepare failed"}'),
                        )
                    sent.append(txt)
                    return io.BytesIO(b'{"status":"ok"}')

                with patch.dict(os.environ, XIAOR_STATE_DIR=str(root)), \
                        patch.object(alwayson.xc, "load_config", return_value=cfg), \
                        patch.object(alwayson, "_quiet_now", return_value=False), \
                        patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                    res = alwayson.queue_or_push(conn, chunk1 + "\n\n" + chunk2, urgent=True)
                    self.assertEqual(res, "partial_queued")
                    self.assertEqual(sent, [chunk1])
                    alwayson.flush_pending(conn)
                    self.assertEqual(sent, [chunk1, chunk2])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
