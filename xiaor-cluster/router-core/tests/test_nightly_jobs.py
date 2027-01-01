"""Offline timing, retry and batching checks for the two nightly background jobs."""
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import evolve_inspector as inspector
import memory_daily
import memory_dream as dream
import person_store
import router_core as core
import session_history


class Clock:
    def __init__(self):
        self.now = 0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class NightlyJobs(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        timer = patch.object(core, "time", self.clock)
        timer.start()
        self.addCleanup(timer.stop)

    def test_queue_does_not_consume_execution_budget(self):
        for wait in (200, 290):  # The second total exceeds the execution limit.
            with self.subTest(wait=wait):
                self.clock.now = 0
                attempts = []

                def run(cmd, **kwargs):
                    self.assertEqual(cmd[cmd.index("--lock-wait") + 1], "0")
                    self.assertEqual(cmd[cmd.index("--timeout") + 1], "300")
                    self.assertIn("--no-tools", cmd)
                    if not self.clock.now:
                        # The final five seconds of queue time are the poll interval.
                        self.clock.now = wait - 5
                        return subprocess.CompletedProcess(cmd, 1, stdout='{"ok":false,"status":"busy"}')
                    self.clock.now += 50
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok":true,"data":{"merges":[]}}')

                with patch.object(core.subprocess, "run", side_effect=run):
                    data = core.nightly_json("dream-person-merge", "prompt", {}, timeout=300, attempts=attempts)
                self.assertEqual(data, {"merges": []})
                row, = attempts
                self.assertEqual((row["status"], row["queue_seconds"], row["exec_seconds"]), ("ok", wait, 50))

    def test_queue_expiry_does_not_start_another_queue_wait(self):
        attempts = []
        data = core.nightly_json("job", "", {}, queue_timeout=7, attempts=attempts,
                                 llm_fn=lambda prompt, schema: {"status": "busy"})
        self.assertIsNone(data)
        row, = attempts
        self.assertEqual((row["status"], row["phase"], row["queue_seconds"], row["exec_seconds"]),
                         ("timeout", "queue", 7, 0))
        self.assertEqual(self.clock.now, 7)

    def test_execution_retry_uses_only_unused_queue_budget(self):
        attempts = []
        busy = {"status": "busy"}
        model = Mock(side_effect=[busy, {"status": "timeout", "steps": 0}, busy, busy])
        self.assertIsNone(core.nightly_json("job", "", {}, queue_timeout=7, attempts=attempts, llm_fn=model))
        self.assertEqual([(a["phase"], a["queue_seconds"]) for a in attempts],
                         [("execution", 5), ("queue", 2)])
        self.assertEqual(self.clock.sleeps, [5, 5, 2])

    def test_short_final_queue_wait_still_probes_for_admission(self):
        busy = {"status": "busy"}
        model = Mock(side_effect=[busy, busy, {"ok": True, "data": {"value": 1}}])
        attempts = []
        result = core.nightly_json("job", "", {}, queue_timeout=7, attempts=attempts, llm_fn=model)
        self.assertEqual(result, {"value": 1})
        self.assertEqual(self.clock.sleeps, [5, 2])
        self.assertEqual(attempts[0]["queue_seconds"], 7)

    def test_decoded_callback_schema_can_own_task_field_names(self):
        for value in ({"status": "busy"}, {"ok": False}, {"status": "timeout", "ok": True}):
            with self.subTest(value=value):
                schema = {"type": "object", "properties": {key: {} for key in value}}
                model = Mock(return_value=value)
                self.assertEqual(core.nightly_json("job", "", schema, llm_fn=model), value)
                model.assert_called_once_with("", schema)
        self.assertEqual(self.clock.sleeps, [])

    def test_task_envelope_remains_distinct_from_nested_status_payload(self):
        schema = {"properties": {"ok": {}, "status": {}}}
        payload = {"ok": False, "status": "busy"}
        model = Mock(side_effect=[{"status": "timeout", "steps": 0}, {"ok": True, "data": payload}])
        self.assertEqual(core.nightly_json("job", "", schema, llm_fn=model), payload)
        self.assertEqual(self.clock.sleeps, [5])
        raw = {"value": 1}
        self.assertEqual(core.nightly_json("job", "", {}, llm_fn=Mock(return_value=raw)), raw)

    def test_success_near_deadline_survives_process_overhead(self):
        def run(cmd, **kwargs):
            self.assertEqual(cmd[cmd.index("--timeout") + 1], "300")
            self.assertEqual(kwargs["timeout"], 310)
            self.clock.now += 301.5
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok":true,"data":{"merges":[]}}')

        attempts = []
        with patch.object(core.subprocess, "run", side_effect=run):
            data = core.nightly_json("job", "", {}, timeout=300, attempts=attempts)
        self.assertEqual(data, {"merges": []})
        row, = attempts
        self.assertEqual((row["status"], row["exec_seconds"]), ("ok", 301.5))

    def test_subprocess_watchdog_has_unknown_progress_and_never_retries(self):
        attempts = []
        with patch.object(core.subprocess, "run", side_effect=subprocess.TimeoutExpired("job", 310)) as run:
            self.assertIsNone(core.nightly_json("job", "", {}, attempts=attempts))
        run.assert_called_once()
        row, = attempts
        self.assertEqual((row["status"], row["steps"]), ("timeout", None))

    def test_malformed_task_envelopes_record_error(self):
        for result in ({"ok": True, "status": "ok", "data": []}, {"status": None}, {"status": "ok"},
                       {"status": ""}, {"status": []}):
            with self.subTest(result=result):
                attempts = []
                self.assertIsNone(core.nightly_json("job", "", {}, attempts=attempts, llm_fn=Mock(return_value=result)))
                row, = attempts
                self.assertEqual(row["status"], "error")

    def test_execution_has_its_own_cutoff(self):
        def slow(prompt, schema):
            self.clock.now += 301
            return {"ok": True, "steps": 1, "data": {"merges": []}}

        attempts = []
        self.assertIsNone(core.nightly_json("job", "", {}, timeout=300, llm_fn=slow, attempts=attempts))
        row, = attempts
        self.assertEqual((row["status"], row["queue_seconds"], row["exec_seconds"]), ("timeout", 0, 301))

    def test_only_confirmed_zero_step_timeout_retries_once(self):
        for result in (None, {"status": "error", "steps": 0}, {"status": "timeout"},
                       {"status": "timeout", "steps": False}, {"status": "timeout", "steps": 0, "phase": "queue"},
                       {"status": "timeout", "steps": 0, "had_side_effect_tool": True},
                       {"status": "timeout", "steps": 1}, {"status": "timeout", "steps": 0, "tool_calls": 1}):
            with self.subTest(result=result):
                model = Mock(return_value=result)
                self.assertIsNone(core.nightly_json("job", "", {}, llm_fn=model))
                model.assert_called_once_with("", {})
        self.assertEqual(self.clock.sleeps, [])
        model = Mock(return_value={"status": "timeout", "steps": 0})
        self.assertIsNone(core.nightly_json("job", "", {}, llm_fn=model))
        self.assertEqual(model.call_count, 2)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertGreater(self.clock.sleeps[0], 0)

    def test_profile_batches_preserve_order_and_collect_only_in_batch_renames(self):
        size = dream.PERSON_MERGE_BATCH_SIZE
        topics = [{"category": "偏好", "subject": f"主题{i}", "observation": f"记录{i}"}
                  for i in range(2 * size + 1)]
        payload = {"topics": topics, "instruction": "仅合并同义标题"}
        batches = []

        def model(prompt, schema):
            batch = json.loads(prompt)
            self.assertEqual(batch["instruction"], payload["instruction"])
            batches.append(batch["topics"])
            return {"merges": [{"category": "偏好", "from_subject": topic["subject"], "to_subject": "标题"}
                               for topic in batch["topics"]] +
                    [{"category": "偏好", "from_subject": "未提供", "to_subject": "标题"}] +
                    [{"category": "偏好", "from_subject": batch["topics"][0]["subject"], "to_subject": bad}
                     for bad in (None, 5, ["标题"])]}

        result = dream.merge_person_topics(payload, llm_fn=model)
        self.assertEqual([len(b) for b in batches], [size, size, 1])
        self.assertEqual([t for batch in batches for t in batch], topics)
        self.assertEqual([m["from_subject"] for m in result["merges"]], [t["subject"] for t in topics])
        self.assertEqual(result["failed_batches"], 0)

    def test_profile_retry_only_replays_failed_batch_and_keeps_tail(self):
        topics = [{"category": "偏好", "subject": str(i)} for i in range(5)]

        def success(index):
            merge = {"category": "偏好", "from_subject": str(index), "to_subject": "合并标题"}
            return subprocess.CompletedProcess([], 0, stdout=json.dumps({"ok": True, "data": {"merges": [merge]}}))

        timeout = subprocess.CompletedProcess([], 1, stdout='{"ok":false,"status":"timeout","steps":0}')
        attempts = []
        with patch.object(core.subprocess, "run", side_effect=[success(0), timeout, success(2), success(4)]) as run:
            result = dream.merge_person_topics({"topics": topics}, batch_size=2, attempts=attempts)
        self.assertEqual([json.loads(c.kwargs["input"])["topics"] for c in run.call_args_list],
                         [topics[:2], topics[2:4], topics[2:4], topics[4:]])
        self.assertEqual([a["status"] for a in attempts], ["ok", "timeout", "ok", "ok"])
        self.assertEqual([m["from_subject"] for m in result["merges"]], ["0", "2", "4"])
        self.assertEqual(result["failed_batches"], 0)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertGreater(self.clock.sleeps[0], 0)

    def test_profile_keeps_successful_batches_around_an_exhausted_retry(self):
        topics = [{"category": "偏好", "subject": str(i)} for i in range(3)]
        renames = [{"category": "偏好", "from_subject": str(i), "to_subject": "合并标题"} for i in (0, 2)]
        timeout = {"status": "timeout", "steps": 0}
        model = Mock(side_effect=[{"merges": renames[:1]}, timeout, timeout, {"merges": renames[1:]}])
        data = dream.merge_person_topics({"topics": topics}, batch_size=1, llm_fn=model)
        self.assertEqual(data, {"merges": renames, "failed_batches": 1})
        self.assertEqual(self.clock.sleeps, [5])

    def _dream_cycle(self, home, use_llm=True):
        dream.paths(home)["base"].mkdir(parents=True, exist_ok=True)
        with patch.object(memory_daily, "flush") as flush, patch.object(dream.mi, "refresh"), \
                patch.object(dream, "light", return_value={}) as light, \
                patch.object(dream, "rem", return_value={}) as rem, \
                patch.object(dream, "deep", return_value={"mode": "test", "applied": []}) as deep, \
                patch.object(dream, "evaluate", return_value={}) as evaluate, \
                patch.object(dream, "_write_diary") as diary, patch.object(dream, "git_snapshot"):
            summary = dream._run(home, None, use_llm)
        for stage in (flush, light, rem, deep, evaluate, diary):
            stage.assert_called_once()
        saved = json.loads(dream.paths(home)["last"].read_text(encoding="utf-8"))
        self.assertEqual(saved["person_merge"], summary["person_merge"])
        return summary["person_merge"]

    def test_dream_cycle_distills_once_through_batched_store_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            for i in range(dream.PERSON_MERGE_BATCH_SIZE + 1):
                person_store.record_observation(home, "wechat", f"观察{i}", subject_key=f"主题{i}")
            with patch.object(person_store, "distill_observations", wraps=person_store.distill_observations) as store, \
                    patch.object(memory_daily, "agy_json") as daily, \
                    patch.object(core, "_nightly_agy", return_value={"ok": True, "data": {"merges": []}}) as agy:
                report = self._dream_cycle(home)
                self.assertEqual(self._dream_cycle(home, use_llm=False), {"skipped": "no_llm"})
        store.assert_called_once()
        daily.assert_not_called()
        self.assertEqual(agy.call_count, 2)
        self.assertEqual([len(json.loads(c.args[1])["topics"]) for c in agy.call_args_list],
                         [dream.PERSON_MERGE_BATCH_SIZE, 1])
        self.assertNotIn("error", report)
        self.assertEqual((report["successful_batches"], report["failed_batches"]), (2, 0))
        self.assertEqual([a["name"] for a in report["attempts"]], ["dream-person-merge"] * 2)

    def test_full_dream_has_no_second_or_unbatched_merge_in_later_stages(self):
        size = dream.PERSON_MERGE_BATCH_SIZE
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                for i in range(size + 1):
                    person_store.record_observation(home, "wechat", f"观察{i}", subject_key=f"主题{i}")
                memory_daily.append([f"长期项目决定编号 {i}" for i in range(6)], tag="长期", home=home,
                                    day=dream._today().isoformat(), stamp=False)
                batches = []

                def run(cmd, **kwargs):
                    if cmd[0] == "git":  # Layout initialization stays offline.
                        return subprocess.CompletedProcess(cmd, 0)
                    batches.append((cmd[cmd.index("--name") + 1], cmd[cmd.index("--lock-wait") + 1],
                                    len(json.loads(kwargs["input"])["topics"])))
                    if failed:
                        return subprocess.CompletedProcess(cmd, 1, stdout='{"status":"error"}')
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok":true,"data":{"merges":[]}}')

                def daily(name, prompt, schema, **kwargs):
                    if name == "memory-dream-rem":
                        # Data arriving after the merge must not trigger an unbounded fallback.
                        person_store.record_observation(home, "wechat", "新观察", subject_key="新主题")
                    return {"tags": [], "conflicts": [], "ops": [], "items": []}

                with patch.object(person_store, "distill_observations", wraps=person_store.distill_observations) as store, \
                        patch.object(session_history, "recent_wechat", return_value=[]), \
                        patch.object(dream.mi, "request_vector_sync"), patch.object(subprocess, "run", side_effect=run), \
                        patch.object(memory_daily, "agy_json", side_effect=daily) as provider:
                    report = dream.run(home=home)
                store.assert_called_once()
                self.assertEqual(batches, [("dream-person-merge", "0", size), ("dream-person-merge", "0", 1)])
                self.assertEqual(report["person_merge"]["failed_batches"], 2 if failed else 0)
                self.assertEqual([call.args[0] for call in provider.call_args_list],
                                 ["memory-dream-rem", "memory-dream-deep", "memory-eval"])

    def test_repeat_dream_reuses_only_successful_unchanged_profile_inputs_for_today(self):
        success = {"ok": True, "data": {"merges": []}}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(dream, "_today", return_value=datetime(2026, 12, 29).date()) as today, \
                patch.object(core, "_nightly_agy", side_effect=[{"status": "error"}, success, success,
                                                               success, success]) as agy, \
                patch.object(person_store, "distill_observations", wraps=person_store.distill_observations) as store:
            home = Path(folder)
            for i in range(2):
                person_store.record_observation(home, "wechat", f"观察{i}", subject_key=f"主题{i}")
            self.assertEqual(self._dream_cycle(home)["error"], "all_batches_failed")
            result = self._dream_cycle(home)
            self.assertEqual(result["successful_batches"], 1)
            self.assertEqual(self._dream_cycle(home), {**result, "reused": True})
            self.assertEqual(store.call_count, 2)
            person_store.record_observation(home, "wechat", "另一条观察", subject_key="新主题")
            self.assertNotIn("reused", self._dream_cycle(home))
            (home / "router/person/vetoed.md").write_text("- 新主题\n", encoding="utf-8")
            self.assertNotIn("reused", self._dream_cycle(home))
            today.return_value = datetime(2026, 12, 30).date()
            self.assertNotIn("reused", self._dream_cycle(home))
            self.assertEqual(store.call_count, 5)
            self.assertEqual([len(json.loads(c.args[1])["topics"]) for c in agy.call_args_list], [2, 2, 3, 2, 2])

    def test_failed_batches_are_distinct_from_successful_empty_results(self):
        topics = [{"category": "偏好", "subject": str(i)} for i in range(dream.PERSON_MERGE_BATCH_SIZE + 1)]
        failed = {"status": "error"}
        empty = {"ok": True, "data": {"merges": []}}
        for outcomes, expected_counts in (([failed] * 4, (4, 0)), ([failed, failed, failed, empty], (3, 1))):
            with self.subTest(expected_counts=expected_counts), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                person_store.record_observation(home, "wechat", "观察", subject_key="主题")
                results = []

                def distill(home, *, merge_fn):
                    for _ in range(2):
                        results.append(merge_fn({"topics": topics}))

                with patch.object(person_store, "distill_observations", side_effect=distill), \
                        patch.object(core, "_nightly_agy", side_effect=outcomes):
                    report = dream._dream_person_merge(home)
                self.assertEqual((report["failed_batches"], report["successful_batches"]), expected_counts)
                self.assertIsNone(results[0])
                if expected_counts[1]:
                    self.assertEqual(results[1], {"merges": [], "failed_batches": 1})
                    self.assertNotIn("error", report)
                else:
                    self.assertIsNone(results[1])
                    self.assertEqual(report["error"], "all_batches_failed")

    def test_profile_exceptions_do_not_abort_dream_stages(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            for i in range(2):
                person_store.record_observation(home, "wechat", f"观察{i}", subject_key=f"主题{i}")
            with patch.object(core, "_nightly_agy", side_effect=KeyError("private detail")):
                report = self._dream_cycle(home)
            self.assertEqual(report["error"], "KeyError")
            self.assertNotIn("private detail", str(report))
            with patch.object(person_store, "distill_observations", side_effect=RuntimeError("private detail")):
                self.assertEqual(self._dream_cycle(home), {"error": "RuntimeError"})

    def test_dry_inspection_uses_daily_provider_with_redacted_in_window_hops(self):
        now = datetime(2026, 12, 29, 3, 20, tzinfo=timezone.utc).timestamp()
        finding = {"code": "repeat_assignment", "kind": "stupid_execution", "severity": "high",
                   "title": "重复派工", "evidence_quote": "这次    重复派工了", "diagnosis": "未核对派工记录",
                   "expected_fix": "派工前核对", "acceptance": "重复请求只派一次", "modules": ["router_core.py"]}
        hidden = "hidden-" + "fixture"
        actions = [{"tool": "assign", "ok": False, "result": {"token": hidden}}]
        rows = [
            session_history.message("user", "过期对话", now - 90000, "1"),
            session_history.message("user", "这次 重复派工了", now - 90, "2"),
            session_history.message("assistant", "[hop1 actions] " + json.dumps(actions), now - 80, "3"),
            session_history.message("assistant", "[hop2 actions] 工具超时", now - 75, "4"),
            session_history.message("user", "未来对话", now + 60, "5"),
        ]
        response = {"findings": [finding], "morning_digest": "复核完成"}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(session_history, "recent_wechat", return_value=[]), \
                patch.object(memory_daily, "agy_json", return_value=response) as provider, \
                patch.object(core, "_nightly_agy") as scheduled:
            home = Path(folder)
            sessions = home / "router/sessions"
            sessions.mkdir(parents=True)
            trace = sessions / "trace.jsonl"
            trace.write_text("".join(json.dumps(row) + "\n" for row in rows))
            os.utime(trace, (now, now))
            usage = home / "usage.jsonl"
            usage.write_text(json.dumps({"ts": now - 70, "name": "dream-person-merge", "status": "timeout",
                                         "queue_seconds": 200, "exec_seconds": 50}))
            report = inspector.run_nightly_dialogue_inspection(home, now=now, dry=True, usage_path=usage)
        scheduled.assert_not_called()
        provider.assert_called_once()
        name, prompt, schema = provider.call_args.args
        self.assertEqual(name, "evolve-dialogue-inspector")
        self.assertIs(schema, inspector.SCHEMA)
        self.assertEqual(provider.call_args.kwargs, {"tier": "deep", "lane": "xiaor-bg", "timeout": 420})
        for phrase in ("动作 2 跳", "assign", "工具超时", '"queue_seconds": 200', '"exec_seconds": 50'):
            self.assertIn(phrase, prompt)
        for phrase in (hidden, "过期对话", "未来对话"):
            self.assertNotIn(phrase, prompt)
        self.assertEqual([item["code"] for item in report["findings"]], ["repeat_assignment"])
        self.assertEqual(report["morning_digest"], "复核完成")
        self.assertEqual(report["submitted"], [])

    def test_inspector_retries_once_and_accepts_legacy_two_argument_callback(self):
        model = Mock(side_effect=[{"status": "timeout", "steps": 0, "tool_calls": 0},
                                  {"findings": [], "morning_digest": "完成"}])
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user 材料")):
            home = Path(folder)
            report = inspector.run_nightly_dialogue_inspection(
                home, usage_path=home / "usage.jsonl", dry=True, llm_fn=model)
        self.assertEqual(report["morning_digest"], "完成")
        self.assertEqual([a["status"] for a in report["attempts"]], ["timeout", "ok"])
        self.assertEqual(model.call_args_list[0], model.call_args_list[1])
        self.assertEqual(len(model.call_args.args), 2)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertGreater(self.clock.sleeps[0], 0)

    def test_inspection_waits_out_dream_window_only(self):
        for hour, minute, delay in ((2, 59, 0), (3, 20, 900), (3, 35, 0), (4, 0, 0)):
            stamp = datetime(2026, 12, 29, hour, minute, tzinfo=timezone.utc).timestamp()
            self.assertEqual(inspector._inspection_delay(stamp, timezone.utc), delay)

    def test_live_inspection_owns_wait_returns_real_report_and_deduplicates(self):
        stamp = datetime(2026, 12, 29, 3, 20, tzinfo=timezone.utc).timestamp()
        results = [{"status": "timeout", "steps": 0, "tool_calls": 0},
                   {"ok": True, "data": {"findings": [], "morning_digest": "完成"}}]
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(inspector, "time") as clock, \
                patch.object(inspector.perf_audit, "_resolve_audit_tz", return_value=timezone.utc), \
                patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user 材料")) as wechat, \
                patch.object(inspector, "_submit", return_value=[]) as submit, \
                patch.object(core, "_nightly_agy", side_effect=results) as agy:
            clock.time.return_value = stamp
            home = Path(folder)
            path = home / "router/evolve/reports/nightly-review-2026-12-29.json"

            def inspect():
                return inspector.run_nightly_dialogue_inspection(home, usage_path=home / "usage.jsonl")

            def wait(delay):
                agy.assert_not_called()
                self.assertFalse(path.exists())
                overlap = inspect()
                self.assertFalse(overlap["ok"])
                self.assertEqual(overlap["skipped"], "already_running")
                self.clock.now += delay
                clock.time.return_value += delay

            clock.sleep.side_effect = wait
            report = inspect()
            self.assertEqual(inspect(), report)
            clock.sleep.assert_called_once_with(900)
            wechat.assert_called_once_with(stamp - 86400, stamp, timezone.utc)
            self.assertEqual(self.clock.sleeps, [5])
            self.assertEqual(agy.call_count, 2)
            submit.assert_called_once_with(home, "2026-12-29", [])
            self.assertEqual(agy.call_args.args[0], "evolve-dialogue-inspector")
            self.assertEqual(agy.call_args.kwargs["timeout"], 420)
            self.assertEqual(report["morning_digest"], "完成")
            self.assertEqual([(a["status"], a["queue_seconds"], a["exec_seconds"]) for a in report["attempts"]],
                             [("timeout", 0, 0), ("ok", 0, 0)])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), report)

    def test_window_failure_is_observable_and_leaves_no_completion_marker(self):
        stamp = datetime(2026, 12, 29, 3, 0, tzinfo=timezone.utc).timestamp()
        timeout = {"status": "timeout", "steps": 0}
        success = {"ok": True, "data": {"findings": [], "morning_digest": "恢复"}}
        with tempfile.TemporaryDirectory() as folder, patch.object(inspector, "time") as clock, \
                patch.object(inspector.perf_audit, "_resolve_audit_tz", return_value=timezone.utc), \
                patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user 材料")), \
                patch.object(core, "_nightly_agy", side_effect=[RuntimeError("offline"), timeout, timeout, success]):
            home = Path(folder)
            clock.time.return_value = stamp
            path = home / "router/evolve/reports/nightly-review-2026-12-29.json"

            def inspect():
                return inspector.run_nightly_dialogue_inspection(home, usage_path=home / "usage.jsonl")

            with self.assertRaisesRegex(RuntimeError, "offline"):
                inspect()
            clock.sleep.assert_called_once_with(2100)
            self.assertFalse(path.exists())
            clock.time.return_value += 2100
            failed = inspect()
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["skipped"], "llm_unavailable")
            self.assertEqual([a["status"] for a in failed["attempts"]], ["timeout", "timeout"])
            self.assertFalse(path.exists())
            # Skips written by an earlier release must not suppress a fresh run.
            path.write_text(json.dumps({**failed, "ok": True}), encoding="utf-8")
            report = inspect()
            self.assertEqual(report["morning_digest"], "恢复")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), report)

    def test_dry_preview_honors_provider_success_after_lock_and_launch_overhead(self):
        def preview(name, prompt, schema, **kwargs):
            self.assertEqual(kwargs["timeout"], 420)
            self.clock.now += 425
            return {"findings": [], "morning_digest": "预览"}

        with tempfile.TemporaryDirectory() as folder, patch.object(inspector, "time") as clock, \
                patch.object(inspector.perf_audit, "_resolve_audit_tz", return_value=timezone.utc), \
                patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user 材料")), \
                patch.object(memory_daily, "agy_json", side_effect=preview):
            clock.time.return_value = datetime(2026, 12, 29, 3, 20, tzinfo=timezone.utc).timestamp()
            home = Path(folder)
            report = inspector.run_nightly_dialogue_inspection(home, dry=True, usage_path=home / "usage.jsonl")
            clock.sleep.assert_not_called()
            self.assertEqual(report["morning_digest"], "预览")
            self.assertEqual(report["attempts"][0]["status"], "ok")
            self.assertFalse((home / "router/evolve/reports").exists())

    def test_explicit_time_is_replayed_without_reading_wall_clock_or_scheduling(self):
        stamp = datetime(2026, 12, 29, 3, 5, tzinfo=timezone.utc).timestamp()
        result = {"ok": True, "data": {"findings": [], "morning_digest": "回放"}}
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(inspector, "time") as clock, \
                patch.object(inspector.perf_audit, "_resolve_audit_tz", return_value=timezone.utc), \
                patch.object(inspector, "_wechat", return_value=([{"has_user_turn": True}], "user 材料")), \
                patch.object(core, "_nightly_agy", return_value=result):
            home = Path(folder)
            report = inspector.run_nightly_dialogue_inspection(home, now=stamp, usage_path=home / "usage.jsonl")
            clock.time.assert_not_called()
            clock.sleep.assert_not_called()
            self.assertEqual((report["ts"], report["morning_digest"]), (stamp, "回放"))
