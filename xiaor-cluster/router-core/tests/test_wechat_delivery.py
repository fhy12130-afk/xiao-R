"""Offline coverage for WeChat text boundaries, retries and concurrent intake."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import io
import json
import os
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import patch

import alwayson
import router_core as router


class WechatPartsTests(unittest.TestCase):
    def test_mixed_paragraph_preserves_every_word_and_original_offset(self):
        # The old byte slice landed immediately after 睡 or github_.
        for prefix, word in (("甲" * 498 + "。", "睡眠"), ("x" * 1492 + " ", "github_sync")):
            with self.subTest(word=word):
                text = prefix + word + " 记录完成；" + "睡眠与传感器方案 github_sync 已完成。🚀" * 90
                parts = list(alwayson._wechat_text_parts(text))
                self.assertGreater(len(parts), 2)
                self.assertEqual(parts[0], (0, prefix.rstrip()))
                self.assertTrue(parts[1][1].startswith(word))
                cursor = 0
                for offset, part in parts:
                    self.assertGreaterEqual(offset, cursor)
                    self.assertFalse(text[cursor:offset].strip())
                    if offset:
                        self.assertTrue(text[offset - 1].isspace() or text[offset - 1] in "。；！？.!?;")
                    self.assertLessEqual(len(part.encode()), 1500)
                    self.assertTrue(text.startswith(part, offset))
                    cursor = offset + len(part)
                self.assertEqual(cursor, len(text))
                for token in ("睡眠", "github_sync"):
                    self.assertEqual(sum(part.count(token) for _, part in parts), text.count(token))

    def test_prefers_paragraph_then_sentence_or_newline_then_space(self):
        for sep in ("。", "；", "！", "？", ".", ";", "!", "?", "\n", "\r\n"):
            with self.subTest(sep=sep):
                first = "概览\r\n\r\n"
                second = "进度 github_sync" + sep
                third = "睡眠 传感器\t" + "乙" * 499
                parts = list(alwayson._wechat_text_parts(first + second + third))
                self.assertEqual([part for _, part in parts],
                                 ["概览", second.rstrip(), "睡眠 传感器", "乙" * 499])

    def test_exact_fit_and_unbreakable_runs(self):
        exact = "睡眠" * 250
        self.assertEqual(list(alwayson._wechat_text_parts(exact + " github_sync")),
                         [(0, exact), (len(exact) + 1, "github_sync")])
        self.assertEqual(list(alwayson._wechat_text_parts(" \n\t")), [])
        for run in ("github_sync" * 200, "睡眠" * 251, "睡眠，进度：更新" * 80):
            text = run + "；后文完整。"
            self.assertEqual(list(alwayson._wechat_text_parts(text)),
                             [(0, alwayson._WECHAT_OVERSIZE), (len(run) + 1, "后文完整。")])
            self.assertEqual(alwayson.limit_wechat_reply(text), alwayson._WECHAT_OVERSIZE + "\n后文完整。")

    def test_sticker_separator_counts_once_at_character_limit(self):
        tail = "\n\n[STICKER:wave]"
        prefix = "睡眠。" * 490
        for size in (1499, 1500, 1501):
            with self.subTest(size=size):
                final = "进" * (size - len(prefix + "已完成。" + tail)) + "已完成。"
                text = prefix + final + tail
                self.assertEqual(len(text), size)
                self.assertGreater(len(text.encode()), 1500)
                limited = alwayson.limit_wechat_reply(text)
                if size <= 1500:
                    self.assertEqual(limited, text)
                    self.assertEqual(alwayson.limit_wechat_reply(" \t" + text + " \n"), text)
                else:
                    self.assertTrue(limited.endswith(alwayson._WECHAT_TRUNCATED + tail))
                    self.assertLessEqual(len(limited), 1500)
                self.assertEqual(alwayson.limit_wechat_reply(limited), limited)

    def test_total_limit_does_not_clip_an_identifier_or_sticker(self):
        sticker = "[STICKER:wave]"
        text = "结论。\n" + "睡眠 github_sync " * 200 + sticker
        limited = alwayson.limit_wechat_reply(text)
        self.assertLessEqual(len(limited), alwayson.WECHAT_REPLY_CHARS)
        heading, body, notice, _, tag = limited.splitlines()
        self.assertEqual(heading, "结论。")
        self.assertIn(body.split()[-1], ("睡眠", "github_sync"))
        self.assertEqual(notice, alwayson._WECHAT_TRUNCATED)
        self.assertEqual(tag, sticker)
        self.assertEqual(alwayson.limit_wechat_reply(limited), limited)


class WechatDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = self.root / "queue"
        for name in ("processing", "pending", "done"):
            (self.queue / name).mkdir(parents=True)
        (self.root / "router-owner.json").write_text('{"User":"owner"}', encoding="utf-8")
        cfg = {"paths": {"weclaw_dir": str(self.root)}, "channels": {"wechat_api": "http://offline.invalid"}}
        for scope in (
            patch.dict(os.environ, XIAOR_STATE_DIR=str(self.root)),
            patch.multiple(router, ROOT=self.root, STATE=self.root, WECHAT_QUEUE=self.queue),
            patch("router_core.wechat_log"),
            patch("router_core.subprocess.run"),
            patch("alwayson.xc.load_config", return_value=cfg),
            patch("stickers.sticker_map", return_value={"wave": {"id": "wave", "url": "wave.png"}}),
        ):
            scope.start()
            self.addCleanup(scope.stop)
        self.sent = []

    def gateway(self, req, timeout):
        data = json.loads(req.data)
        self.sent.append(data.get("text") or data["media_url"])
        return io.BytesIO(b'{"status":"ok"}')

    def test_inbound_event_and_other_sender_wait_for_entire_batch(self):
        first = "睡眠" * 245 + "。"
        second = "github_sync 已完成，缓存已更新。"
        reply = first + second + "\n[STICKER:wave]"
        paused, resume = threading.Event(), threading.Event()
        blocked = queue.Queue()
        flock = fcntl.flock
        record = alwayson.record_wechat_event

        def observe_lock(guard, op):
            # Verify genuine contention without relying on scheduling or sleeps.
            if op & fcntl.LOCK_NB:
                return flock(guard, op)
            try:
                flock(guard, op | fcntl.LOCK_NB)
            except BlockingIOError:
                blocked.put(guard.name)
                flock(guard, op)

        def gateway(req, timeout):
            result = self.gateway(req, timeout)
            if self.sent == [first]:
                paused.set()
                self.assertTrue(resume.wait(15))
            return result

        def event(conn, kind):
            self.sent.append(kind)
            return record(conn, kind)

        with patch("urllib.request.urlopen", side_effect=gateway), \
                patch("alwayson.record_wechat_event", side_effect=event), \
                patch("alwayson.fcntl.flock", side_effect=observe_lock), \
                ThreadPoolExecutor(max_workers=4) as pool:
            batch = pool.submit(alwayson._push_wechat, reply)
            try:
                self.assertTrue(paused.wait(5))
                inbound = pool.submit(router.enqueue_wechat, "健康和传感器方案做完了吗？")
                inbound.result(timeout=5)
                staged, = (self.queue / "incoming").glob("*.json")
                self.assertNotIn("event_seq", json.loads(staged.read_text(encoding="utf-8")))
                publish = pool.submit(router._publish_wechat_incoming)
                other = pool.submit(alwayson._push_wechat, "另一条回复")
                media = pool.submit(alwayson._push_wechat_media, "other.png")
                for _ in range(3):
                    self.assertEqual(blocked.get(timeout=5), str(self.root / "wechat-batch.lock"))
                self.assertEqual(self.sent, [first])
                self.assertFalse(list((self.queue / "pending").glob("*.json")))
                self.assertFalse((self.queue / ".interject").exists())
            finally:
                resume.set()
            for task in (batch, publish, other, media):
                task.result(timeout=5)
        self.assertEqual(self.sent[:3], [first, second, "wave.png"])
        self.assertCountEqual(self.sent[3:], ["inbound", "另一条回复", "other.png"])
        self.assertFalse(staged.exists())
        pending, = (self.queue / "pending").glob("*.json")
        self.assertEqual(json.loads(pending.read_text(encoding="utf-8"))["event_seq"], 1)
        self.assertEqual(router._read_wechat_signal(".interject"), pending.stem)

    def test_runner_publishes_staged_arrivals_once_in_order(self):
        conn = router.db()
        self.addCleanup(conn.close)
        with ThreadPoolExecutor(max_workers=1) as pool, alwayson.wechat_batch_lock(self.root):
            for message in ("睡眠方案", "/ping"):
                pool.submit(router.enqueue_wechat, message).result(timeout=5)
            self.assertEqual(alwayson.wechat_watermark(conn), 0)
            self.assertEqual(len(list((self.queue / "incoming").glob("*.json"))), 2)

        with patch.dict(os.environ, ROUTER_WECHAT_NO_DEBOUNCE="1"), \
                patch("router_core._heartbeat"), patch("router_core.handle", return_value="收到") as handle, \
                patch("alwayson._push_wechat") as send:
            router.run_wechat_queue(conn)
            router.run_wechat_queue(conn)
        self.assertEqual([call.args[2] for call in handle.call_args_list], ["睡眠方案", "/ping"])
        self.assertEqual(send.call_count, 2)
        self.assertEqual(alwayson.wechat_watermark(conn), 2)
        done = sorted((self.queue / "done").glob("*.json"))
        self.assertEqual([json.loads(p.read_text(encoding="utf-8"))["event_seq"] for p in done], [1, 2])
        self.assertFalse(list((self.queue / "incoming").glob("*.json")))

    def test_retry_after_failed_pending_move_reuses_inbound_event(self):
        conn = router.db()
        self.addCleanup(conn.close)
        replace = os.replace

        def fail_pending_move(src, dst):
            if dst.parent == self.queue / "pending":
                raise OSError("pending unavailable")
            return replace(src, dst)

        with patch("router_core.os.replace", side_effect=fail_pending_move):
            router.enqueue_wechat("睡眠记录")
        self.assertEqual(alwayson.wechat_watermark(conn), 1)
        self.assertFalse((self.queue / ".interject").exists())
        router.enqueue_wechat("传感器方案")
        pending = sorted((self.queue / "pending").glob("*.json"))
        items = [json.loads(p.read_text(encoding="utf-8")) for p in pending]
        self.assertEqual([(item["text"], item["event_seq"]) for item in items],
                         [("睡眠记录", 1), ("传感器方案", 2)])
        self.assertEqual(alwayson.wechat_watermark(conn), 2)
        self.assertFalse(list((self.queue / "incoming").glob("*.json")))

    def test_failed_part_retries_from_original_offset_with_sticker(self):
        first = "甲" * 498 + "；"
        tail = "睡眠 github_sync 已完成。\n\n[STICKER:wave]"
        path = self.queue / "processing" / "one.json"
        item = {"id": "one", "reply": first + " " + tail, "status": "ok"}

        def fail_second(req, timeout):
            if self.sent:
                raise OSError("offline")
            return self.gateway(req, timeout)

        with patch("urllib.request.urlopen", side_effect=fail_second):
            self.assertFalse(router._deliver_wechat_reply(path, item))
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reply"], tail)
        with patch("urllib.request.urlopen", side_effect=self.gateway):
            self.assertTrue(router._deliver_wechat_reply(path, saved))
        self.assertEqual(self.sent, [first, "睡眠 github_sync 已完成。", "wave.png"])

    def test_queued_report_records_only_the_delivered_text(self):
        conn = router.db()
        self.addCleanup(conn.close)
        report = "进度。" + "甲" * 501 + "是否继续？睡眠方案已完成。"
        expected = "进度。" + alwayson._WECHAT_OVERSIZE + "\n睡眠方案已完成。"
        with patch("alwayson._quiet_now", return_value=True):
            self.assertEqual(alwayson.queue_or_push(conn, report, selftask=True), "queued")
        self.assertEqual(conn.execute("select text from pending_messages").fetchone()[0], expected)
        with patch("alwayson._quiet_now", return_value=False), \
                patch("alwayson._wechat_window_blocked", return_value=False), \
                patch("alwayson._clear_wechat_window_block"), \
                patch("urllib.request.urlopen", side_effect=self.gateway):
            alwayson.flush_pending(conn)
        self.assertEqual(self.sent, [expected])
        event, = conn.execute("select kind,body from wechat_chat_events")
        self.assertEqual(tuple(event), ("selftask", expected))

    def test_deferred_sync_and_direct_replies_share_a_total_budget(self):
        text = "睡眠和传感器方案 github_sync 已完成。" * 120
        limited = alwayson.limit_wechat_reply(text)
        path = self.queue / "processing" / "two.json"
        item = {"id": "two", "reply": text, "status": "ok"}
        self.assertFalse(router._deliver_wechat_reply(path, item, allow_send=False))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["reply"], limited)
        with patch("urllib.request.urlopen", side_effect=self.gateway):
            alwayson._push_wechat(text)
        self.assertGreater(len(self.sent), 1)
        self.assertLessEqual(sum(map(len, self.sent)), alwayson.WECHAT_REPLY_CHARS)
        self.assertTrue(self.sent[-1].endswith(alwayson._WECHAT_TRUNCATED))
        with patch("sys.argv", ["router", "wechat", "进度"]), \
                patch("router_core.wechat_deferred_enabled", return_value=False), \
                patch("router_core.db"), patch("router_core.save"), \
                patch("router_core.handle", return_value=text), patch("builtins.print") as output:
            router.main()
        output.assert_called_once_with(limited, flush=True)
