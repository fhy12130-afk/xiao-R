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


if __name__ == "__main__":
    unittest.main()
