"""Tests for model tiering (helium/neon-xhigh/carbon), perf_audit self-evolve loop,
0-token live job progress inspection, secret redaction, side-effect guards, and watch completions."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
ROUTER_CORE = REPO / "xiaor-cluster" / "router-core"
CONTROL_PLANE = REPO / "xiaor-cluster" / "control-plane"


def _load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _RouterCoreTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGY_", "CODEX_TASK_"))}
        env.update(HOME=tmp.name, XIAOR_HOME=tmp.name, AGY_TASK_STATE=str(Path(tmp.name) / "agy-state"),
                   CODEX_TASK_STATE=str(Path(tmp.name) / "codex-state"))
        clean_env = mock.patch.dict(os.environ, env, clear=True)
        clean_env.start()
        self.addCleanup(clean_env.stop)
        prev_tests = sys.modules.get("tests")
        path_patch = mock.patch.object(sys, "path", [str(ROUTER_CORE), *sys.path])
        path_patch.start()

        def _restore():
            path_patch.stop()
            if prev_tests is None:
                cur = sys.modules.get("tests")
                cur_file = getattr(cur, "__file__", "") or ""
                if cur_file and Path(cur_file).resolve().is_relative_to(ROUTER_CORE.resolve()):
                    sys.modules.pop("tests", None)
            else:
                sys.modules["tests"] = prev_tests

        self.addCleanup(_restore)


class ModelTieringAndDefaultsTests(_RouterCoreTestCase):
    def test_agy_task_tiers_effective_tier_and_opencode_helium_mapping(self):
        agy_task = _load_script("agy_task_mod", CONTROL_PLANE / "agy-task")
        self.assertEqual(agy_task.TIERS["fast"][0], "gemini-helium-high")
        self.assertEqual(agy_task.TIERS["deep"][0], "gemini-4-neon-xhigh")
        self.assertEqual(agy_task.TIERS["hardest"][0], "gemini-4-carbon-high")
        self.assertEqual(agy_task._infer_effective_tier("gemini-helium-medium", "deep"), "fast")
        self.assertEqual(agy_task._infer_effective_tier("gemini-4-neon-xhigh", "fast"), "deep")
        self.assertEqual(agy_task._infer_effective_tier("gemini-4-carbon-high", "fast"), "hardest")
        self.assertEqual(
            agy_task.map_gemini_to_opencode_model("gemini-helium-high"),
            "google-ai-plan/gemini-4-hydrogen#high",
        )
        self.assertEqual(
            agy_task.map_gemini_to_opencode_model("gemini-helium-medium"),
            "google-ai-plan/gemini-4-hydrogen#medium",
        )
        self.assertEqual(
            agy_task.map_gemini_to_opencode_model("gemini-4-neon-xhigh"),
            "google-ai-plan/gemini-4-neon#high",
        )
        self.assertEqual(
            agy_task.map_gemini_to_opencode_model("gemini-4-carbon-high"),
            "google-ai-plan/gemini-4-carbon#high",
        )

    def test_router_defaults_and_fast_debounce(self):
        import memory_daily
        import xiaor_config

        self.assertEqual(memory_daily.FLUSH_MODEL, "gemini-helium-medium")
        ch = xiaor_config.DEFAULT_CONFIG["channels"]
        self.assertEqual(ch["wechat_debounce_seconds"], 8.0)
        self.assertEqual(ch["wechat_media_debounce_seconds"], 15.0)
        self.assertEqual(ch["wechat_debounce_max_wait_seconds"], 40.0)
        self.assertEqual(ch["wechat_interject_debounce_seconds"], 4.0)
        self.assertEqual(
            xiaor_config.DEFAULT_CONFIG["patrol"]["auto_remediate"]["model"],
            "gemini-helium-high",
        )

    def test_format_tools_doc_preserves_enums_nested_fields_and_safety_rules(self):
        import alwayson
        import router_core

        doc = alwayson._format_tools_doc(router_core.TOOLS + [router_core.PHONE_DECISIONS])
        self.assertIn("all|gpu|hpc|infra|workers|research|models", doc)
        self.assertIn("不要写密钥", doc)
        self.assertIn("instruction", doc)
        self.assertIn("fact|instruction", doc)
        self.assertIn("YYYY-MM-DD", doc)
        self.assertIn("protected", doc)


class PrivacyAndSideEffectGuardTests(_RouterCoreTestCase):
    def test_agentctl_only_exempts_numeric_llm_usage_counters(self):
        agentctl = _load_script("agentctl_usage", CONTROL_PLANE / "agentctl")
        sensitive = dict.fromkeys(("otp_token", "auth_token", "access_token", "api_token",
                                   "refresh_token", "token", "unknown_tokens", "input_token"), 123456)
        usage = {"input_tokens": 12, "output_tokens": 13, "tokens": 25,
                 "cache_read_input_tokens": 8, "cache_creation_input_tokens": 2, "reasoning_tokens": 1}
        for redact in (agentctl._redact_progress_obj, agentctl._redact_preserve_obj):
            with self.subTest(redactor=redact.__name__):
                cleaned = redact({"usage": usage, **sensitive, "cached_tokens": "123456", "total_tokens": True})
                self.assertEqual(cleaned.pop("usage"), usage)
                self.assertEqual(set(cleaned.values()), {"[REDACTED]"})
                self.assertEqual(cleaned["otp_token"], "[REDACTED]")

    def test_redaction_covers_bearer_basic_cookie_curl_u_cli_flags_pem_and_url_creds(self):
        agentctl = _load_script("agentctl_red_mod", CONTROL_PLANE / "agentctl")
        ws = _load_script("ws_red_mod", CONTROL_PLANE / "world-state")
        import alwayson
        import watch

        # Construct the synthetic PEM envelope at runtime so source scans see no private key.
        pem_label = "RSA PRIVATE KEY"
        samples = [
            "curl -H 'Authorization: Bearer plainTokenValue987' https://api.example.com",
            "curl -H 'Authorization: Basic dXNlcjpzZWNyZXQ=' -u alice:CurlPass888 https://api.example.com",
            "Cookie: a=1; sid=MultiCookieSecret777; theme=dark",
            'Cookie: auth="QuotedCookieSecret444"; theme=dark',
            "tool --token mySecretToken456 --api-key anotherSecret789 run",
            "https://alice:SuperSecretPass@db.internal:5432/app",
            "redis://:EmptyUserRedisPass666@cache.internal:6379/0",
            "cmd failed: echo SudoPipePass555 | sudo -S whoami",
            "cmd failed: echo FullPathSudo333 | /usr/bin/sudo -S whoami",
            "redis-cli -a RedisAuthPass222 ping",
            "redis-cli -a'QuotedRedisPass321' ping",
            "curl -ualice:CompactUserPass111 https://example.org",
            "curl -u'alice:QuotedCurlPass432' https://example.org",
            "curl 'https://example.org?a=1&b=2' -u alice:QueryAmpPass543",
            "curl -u alice:'MixedQuotePass654' https://example.org",
            "curl -U proxy:ProxySecret765 -u alice:SecondUserPass876 https://example.org",
            "MYSQL_PWD='foo EnvQuotedPass987' mysql -uadmin -pInlineMySqlPass109",
            'MYSQL_PWD="foo UnclosedDoubleEnv112',
            r"MYSQL_PWD=foo\ EscapedSpaceEnv223 mysql -uadmin",
            "Cookie=auth=abc; csrf=CookieEqCsrf334",
            "redis-cli -h ${HOST} -a BraceHostRedis445",
            "curl http://[::1]/ -u alice:Ipv6BracketCurl556",
            "curl -x http://u:ProxyUrlPass667@proxy -u user:SecondCurlAfterProxy778",
            f"-----BEGIN {pem_label}-----\nsecretkeydata\n-----END {pem_label}-----",
            "header Authorization: Bearer unprefixedSecretXYZ123456",
        ]
        secrets = (
            "plainTokenValue987", "dXNlcjpzZWNyZXQ=", "CurlPass888", "MultiCookieSecret777",
            "QuotedCookieSecret444", "mySecretToken456", "anotherSecret789", "SuperSecretPass",
            "EmptyUserRedisPass666", "SudoPipePass555", "FullPathSudo333", "RedisAuthPass222",
            "QuotedRedisPass321", "CompactUserPass111", "QuotedCurlPass432", "QueryAmpPass543",
            "MixedQuotePass654", "ProxySecret765", "SecondUserPass876", "EnvQuotedPass987",
            "InlineMySqlPass109", "UnclosedDoubleEnv112", "EscapedSpaceEnv223", "CookieEqCsrf334",
            "BraceHostRedis445", "Ipv6BracketCurl556", "ProxyUrlPass667", "SecondCurlAfterProxy778",
            "secretkeydata", "unprefixedSecretXYZ123456",
        )
        agy_task = _load_script("agy_task_red_mod", CONTROL_PLANE / "agy-task")
        for s in samples:
            r1 = agentctl._redact_brief(s, 300)
            r2 = ws._redact_secret_text(s)
            r3 = watch._redact_watch_text(s)
            r4 = alwayson._brief_evidence(s, 300)
            r5 = agy_task._safe_error_text({"Cookie": s, "accessToken": s, "accessKey": s, "msg": s}, limit=300)
            for sec in secrets:
                self.assertNotIn(sec, r1)
                self.assertNotIn(sec, r2)
                self.assertNotIn(sec, r3)
                self.assertNotIn(sec, r4)
                self.assertNotIn(sec, r5)

        # Structured accessKey / MYSQL_PWD keys must be redacted on all structured helpers
        self.assertNotIn("CamKey999", agy_task._safe_error_text({"accessKey": "CamKey999"}, limit=200))
        self.assertNotIn("MysqlEnv999", agy_task._safe_error_text({"MYSQL_PWD": "MysqlEnv999"}, limit=200))
        self.assertNotIn("CamKey999", agentctl._redact_brief({"accessKey": "CamKey999"}, 200))
        self.assertNotIn("MysqlEnv999", agentctl._redact_brief({"MYSQL_PWD": "MysqlEnv999"}, 200))
        self.assertNotIn("CamKey999", json.dumps(watch._redact_watch_obj({"accessKey": "CamKey999"})))
        self.assertNotIn("MysqlEnv999", json.dumps(watch._redact_watch_obj({"MYSQL_PWD": "MysqlEnv999"})))
        self.assertNotIn("CamKey999", json.dumps(alwayson._redact_evidence_obj({"accessKey": "CamKey999"})))
        self.assertNotIn("MysqlEnv999", json.dumps(alwayson._redact_evidence_obj({"MYSQL_PWD": "MysqlEnv999"})))

        # Long 500-char stderr with Cookie header at start -> must redact BEFORE trailing slice!
        long_stderr = "Cookie: auth=" + ("A" * 450) + "TailSecret999"
        self.assertNotIn("TailSecret999", agy_task._safe_error_text(None, fallback=long_stderr, limit=400))
        # _safe_abort_command strict allowlist drops positional secrets & env-prefix quoted secrets
        self.assertNotIn("RedisAuthPass222", alwayson._safe_abort_command("redis-cli -a RedisAuthPass222 ping"))
        self.assertNotIn("CompactUserPass111", alwayson._safe_abort_command("curl -ualice:CompactUserPass111 https://example.org"))
        self.assertEqual(
            alwayson._safe_abort_command("MYSQL_PWD='foo DummySecret' mysql -uadmin"),
            "[已脱敏命令]",
        )
        self.assertNotIn("DummySecret", alwayson._safe_abort_command("MYSQL_PWD='foo DummySecret' mysql -uadmin"))

        # Benign commands MUST NOT be mangled by short-flag redaction (preserves recall -> forget_memory exact match)
        for benign in (
            "python -u train.py --epochs 10",
            "git add -A . && git status",
            "curl -s https://example.org/health && python -u worker.py",
        ):
            self.assertEqual(alwayson._redact_preserve_format(benign), benign)
            self.assertEqual(watch._redact_watch_text(benign), benign)
            self.assertEqual(agentctl._redact_brief(benign, 200), benign)
            self.assertEqual(ws._redact_secret_text(benign), benign)
            self.assertEqual(agy_task._redact_agy_text(benign), benign)

        # Cooldown/quota error detection: avoid port/token substring false positives, catch long structured 429
        self.assertFalse(agy_task._is_quota_or_auth_error(None, "Connection refused (port 14031)", "", include_auth=True))
        self.assertFalse(agy_task._is_quota_or_auth_error(None, "failed usage input_tokens:14293", "", include_auth=False))
        self.assertTrue(agy_task._is_quota_or_auth_error({"msg": "x" * 700, "statusCode": 429}, "x" * 400, "", include_auth=False))
        self.assertTrue(agy_task._is_quota_or_auth_error({"nested": {"code": 403}}, "forbidden", "", include_auth=True))
        self.assertFalse(agentctl._is_agy_quota_err(None, "failed", "", '{"usage":{"input_tokens":14293}}'))
        self.assertFalse(agentctl._is_agy_quota_err({"msg": "conn refused"}, "conn refused", "", "", fail_resp=""))
        self.assertTrue(agentctl._is_agy_quota_err(None, "", "", "", fail_resp="HTTP 429 Too Many Requests"))
        self.assertTrue(agentctl._is_agy_quota_err({"msg": "y" * 700, "statusCode": 429}, "y" * 200, "", ""))

        self.assertTrue(agentctl._is_agy_quota_err({"status": "ERROR", "statusCode": 429}, "", "", ""))
        self.assertTrue(agy_task._is_quota_or_auth_error({"status": "ERROR", "statusCode": 429}, "", "", include_auth=False))
        self.assertFalse(agy_task._is_quota_or_auth_error({"usage": {"code": 429}}, "normal error", "", include_auth=False))

        # Lone Unicode surrogates (\udfff) + Gemini session write redaction must succeed cleanly
        with tempfile.TemporaryDirectory() as td_u:
            out_json = os.path.join(td_u, "surrogate.json")
            agy_task.atomic_json(out_json, {"error": "bad \udfff surrogate", "k\ud800": ["v\udfff"]})
            loaded = json.loads(Path(out_json).read_text(encoding="utf-8"))
            self.assertIn("surrogate", loaded["error"])
            self.assertIn("surrogate", agy_task._safe_error_text({"msg": "err \udfff surrogate"}))
            self.assertIn("surrogate", agentctl._redact_brief("err \udfff surrogate", 100))
            sess_path = os.path.join(td_u, "gemini-sess.jsonl")
            agentctl._append_gemini_entry(sess_path, {
                "type": "assistant",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "name": "run_command", "input": {"CommandLine": "MYSQL_PWD='foo SessSecret99' mysql"}},
                    {"type": "text", "text": "HTTP 429 \udfff bad"},
                ]},
            })
            sess_raw = Path(sess_path).read_text(encoding="utf-8")
            self.assertNotIn("SessSecret99", sess_raw)
            self.assertIn("HTTP 429", sess_raw)

        # Multiline memory text must preserve newlines & indentation through _redact_evidence_obj
        multiline = "M1:\n  规则第一行\n  规则第二行"
        self.assertEqual(alwayson._redact_evidence_obj({"text": multiline})["text"], multiline)

        # Linear-time performance guard on 16 KiB pure-alpha AND 2048 consecutive spaces (no ReDoS)
        for stress in ("a" * 16384, "--token" + (" " * 2048) + "val"):
            t0 = time.monotonic()
            watch._redact_watch_text(stress)
            ws._redact_secret_text(stress)
            agentctl._redact_brief(stress, 140)
            alwayson._brief_evidence(stress, 140)
            self.assertLess(time.monotonic() - t0, 0.25)

    def test_watch_completions_error_priority_redaction_and_oversized_unconfirmed(self):
        import watch

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Case 1: exit=0 with business ERROR + secret redaction -> must NOT close originating event
            jid = "20261224-120001-aabbcc"
            jdir = root / "jobs" / jid
            jdir.mkdir(parents=True)
            (jdir / "exit").write_text("0\n", encoding="utf-8")
            events_data = [
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "旧轮次成功"}}),
                json.dumps({"event": "result", "result": {
                    "status": "ERROR",
                    "error": "auth failed Cookie: x=1; sid=SecretCookie999 Authorization: Bearer secretBear999",
                    "response": "",
                }}),
            ]
            (jdir / "events.jsonl").write_text("\n".join(events_data) + "\n", encoding="utf-8")

            # Case 2: exit=0 with oversized >512 KiB final ERROR line -> unconfirmed, must NOT auto-close event
            jid2 = "20261224-120002-ddeeff"
            jdir2 = root / "jobs" / jid2
            jdir2.mkdir(parents=True)
            (jdir2 / "exit").write_text("0\n", encoding="utf-8")
            (jdir2 / "events.jsonl").write_bytes(
                b'{"event":"result","result":{"status":"ERROR","error":"' + (b"E" * 600000) + b'"}}\n'
            )

            # Case 3: exit=0 with structured JSON Cookie error + empty result={} must NOT leak or auto-close
            jid3 = "20261224-120003-112233"
            jdir3 = root / "jobs" / jid3
            jdir3.mkdir(parents=True)
            (jdir3 / "exit").write_text("0\n", encoding="utf-8")
            (jdir3 / "events.jsonl").write_text(
                json.dumps({"event": "result", "result": {"status": "ERROR", "error": {"Cookie": "auth=DummySecretJson; lang=zh"}}}) + "\n",
                encoding="utf-8",
            )
            jid4 = "20261224-120004-445566"
            jdir4 = root / "jobs" / jid4
            jdir4.mkdir(parents=True)
            (jdir4 / "exit").write_text("0\n", encoding="utf-8")
            (jdir4 / "events.jsonl").write_text(json.dumps({"event": "result", "result": {}}) + "\n", encoding="utf-8")

            # Case 5: Old SUCCESS followed by new step + truncated ERROR -> must NOT auto-close
            jid5 = "20261224-120005-778899"
            jdir5 = root / "jobs" / jid5
            jdir5.mkdir(parents=True)
            (jdir5 / "exit").write_text("0\n", encoding="utf-8")
            (jdir5 / "events.jsonl").write_text(
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "轮1成功"}}) + "\n"
                + json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE"}}) + "\n"
                + '{"event":"result","result":{"status":"ERROR","error":"trunc\n',
                encoding="utf-8",
            )

            # Case 6: Codex 300KB earlier output followed by clean item.completed + turn.completed -> MUST succeed & close!
            jid6 = "20261224-120006-a1b2c3"
            jdir6 = root / "jobs" / jid6
            jdir6.mkdir(parents=True)
            (jdir6 / "exit").write_text("0\n", encoding="utf-8")
            (jdir6 / "events.jsonl").write_bytes(
                b'{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"' + (b"x" * 300000) + b'"}}\n'
                + b'{"type":"item.completed","item":{"type":"agent_message","text":"Codex all good"}}\n'
                + b'{"type":"turn.completed"}\n'
            )

            # Case 7: Claude terminal_reason="api_error" -> must NOT auto-close
            jid7 = "20261224-120007-d4e5f6"
            jdir7 = root / "jobs" / jid7
            jdir7.mkdir(parents=True)
            (jdir7 / "exit").write_text("0\n", encoding="utf-8")
            (jdir7 / "events.jsonl").write_text(
                json.dumps({"type": "result", "terminal_reason": "api_error", "result": "partial"}) + "\n",
                encoding="utf-8",
            )

            # Case 8: Codex turn.completed -> turn.started -> item.started (no final turn.completed) -> must NOT auto-close!
            jid8 = "20261224-120008-99aa11"
            jdir8 = root / "jobs" / jid8
            jdir8.mkdir(parents=True)
            (jdir8 / "exit").write_text("0\n", encoding="utf-8")
            (jdir8 / "events.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "旧轮次消息"}}),
                    json.dumps({"type": "turn.completed"}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "item.started", "item": {"id": "i2", "type": "command_execution", "command": "pytest"}}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Case 9: Claude old success -> system/init or stream_event -> must NOT auto-close!
            jid9 = "20261224-120009-bb1122"
            jdir9 = root / "jobs" / jid9
            jdir9.mkdir(parents=True)
            (jdir9 / "exit").write_text("0\n", encoding="utf-8")
            (jdir9 / "events.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "result", "subtype": "success", "result": "旧Claude成功"}),
                    json.dumps({"type": "system", "subtype": "init"}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Case 10: Codex old success -> thread.started + empty {"type":"result"} -> must NOT auto-close!
            jid10 = "20261224-120010-cc3344"
            jdir10 = root / "jobs" / jid10
            jdir10.mkdir(parents=True)
            (jdir10 / "exit").write_text("0\n", encoding="utf-8")
            (jdir10 / "events.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "旧Codex线程"}}),
                    json.dumps({"type": "turn.completed"}),
                    json.dumps({"type": "thread.started"}),
                    json.dumps({"type": "result"}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Case 11: Deeply nested error (depth 30) + lone surrogate MUST NOT crash or block jid12!
            jid11 = "20261224-120011-dd5566"
            jdir11 = root / "jobs" / jid11
            jdir11.mkdir(parents=True)
            (jdir11 / "exit").write_text("0\n", encoding="utf-8")
            deep_err = "boom"
            for _ in range(30):
                deep_err = {"nested": deep_err}
            (jdir11 / "events.jsonl").write_bytes(
                (json.dumps({"event": "result", "result": {"status": "ERROR", "error": deep_err}}) + "\n").encode("utf-8")
                + b'{"type":"result","subtype":"error","error":"bad \\ud800 surrogate"}\n'
            )

            # Case 12: Empty events.jsonl, standalone {"type":"error"}, deleted worker, and live PID read error
            jid_empty = "20261224-120012-000001"
            jdir_empty = root / "jobs" / jid_empty
            jdir_empty.mkdir(parents=True)
            (jdir_empty / "exit").write_text("0\n", encoding="utf-8")
            (jdir_empty / "events.jsonl").write_text("", encoding="utf-8")

            jid_err_ev = "20261224-120012-000002"
            jdir_err_ev = root / "jobs" / jid_err_ev
            jdir_err_ev.mkdir(parents=True)
            (jdir_err_ev / "exit").write_text("0\n", encoding="utf-8")
            (jdir_err_ev / "events.jsonl").write_text(
                json.dumps({"type": "error", "message": "auth failure"}) + "\n", encoding="utf-8"
            )

            jid_bad_pid = "20261224-120012-000004"
            jdir_bad_pid = root / "jobs" / jid_bad_pid
            jdir_bad_pid.mkdir(parents=True)
            (jdir_bad_pid / "pid").mkdir()  # create subdir BEFORE backdating mtime so watch enters the >90s PID read!
            os.utime(jdir_bad_pid, (time.time() - 300, time.time() - 300))
            with self.assertRaises(OSError):
                watch._resolve_job_terminal_outcome(jdir_bad_pid)

            # Empty exit file (mid-write race window) -> must stay reported=0 and NOT misreport failure
            jid_race_exit = "20261224-120012-000005"
            jdir_race_exit = root / "jobs" / jid_race_exit
            jdir_race_exit.mkdir(parents=True)
            (jdir_race_exit / "exit").write_text("", encoding="utf-8")
            (jdir_race_exit / "events.jsonl").write_text(
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "race ok"}}) + "\n",
                encoding="utf-8",
            )

            # ERROR -> init (no final result in retry turn) -> must NOT inherit stale failure summary
            jid_err_init = "20261224-120012-000006"
            jdir_err_init = root / "jobs" / jid_err_init
            jdir_err_init.mkdir(parents=True)
            (jdir_err_init / "exit").write_text("0\n", encoding="utf-8")
            (jdir_err_init / "events.jsonl").write_text(
                "\n".join([
                    json.dumps({"event": "result", "result": {"status": "ERROR", "error": "上一轮旧失败正文"}}),
                    json.dumps({"event": "init"}),
                ]) + "\n",
                encoding="utf-8",
            )

            # Case 13: Clean subsequent job AFTER jid11 + deleted worker + bad pid -> MUST still complete & close event 21!
            jid12 = "20261224-120013-ee7788"
            jdir12 = root / "jobs" / jid12
            jdir12.mkdir(parents=True)
            (jdir12 / "exit").write_text("0\n", encoding="utf-8")
            (jdir12 / "events.jsonl").write_text(
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "后续任务正常汇报"}}) + "\n",
                encoding="utf-8",
            )

            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                create table events(id integer primary key, source text unique, worker text, body text, status text default 'open');
                create table jobs(id text primary key, worker text, origin text, reported integer default 0);
                insert into events(id, source, worker, body, status) values(10, 'src:1', 'shop-ops', 'orig', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120001-aabbcc', 'shop-ops', 'event:10', 0);
                insert into events(id, source, worker, body, status) values(11, 'src:2', 'shop-ops', 'orig2', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120002-ddeeff', 'shop-ops', 'event:11', 0);
                insert into events(id, source, worker, body, status) values(12, 'src:3', 'shop-ops', 'orig3', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120003-112233', 'shop-ops', 'event:12', 0);
                insert into events(id, source, worker, body, status) values(13, 'src:4', 'shop-ops', 'orig4', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120004-445566', 'shop-ops', 'event:13', 0);
                insert into events(id, source, worker, body, status) values(14, 'src:5', 'shop-ops', 'orig5', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120005-778899', 'shop-ops', 'event:14', 0);
                insert into events(id, source, worker, body, status) values(15, 'src:6', 'shop-ops', 'orig6', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120006-a1b2c3', 'shop-ops', 'event:15', 0);
                insert into events(id, source, worker, body, status) values(16, 'src:7', 'shop-ops', 'orig7', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120007-d4e5f6', 'shop-ops', 'event:16', 0);
                insert into events(id, source, worker, body, status) values(17, 'src:8', 'shop-ops', 'orig8', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120008-99aa11', 'shop-ops', 'event:17', 0);
                insert into events(id, source, worker, body, status) values(18, 'src:9', 'shop-ops', 'orig9', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120009-bb1122', 'shop-ops', 'event:18', 0);
                insert into events(id, source, worker, body, status) values(19, 'src:10', 'shop-ops', 'orig10', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120010-cc3344', 'shop-ops', 'event:19', 0);
                insert into events(id, source, worker, body, status) values(20, 'src:11', 'shop-ops', 'orig11', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120011-dd5566', 'shop-ops', 'event:20', 0);
                insert into events(id, source, worker, body, status) values(22, 'src:12a', 'shop-ops', 'orig12a', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120012-000001', 'shop-ops', 'event:22', 0);
                insert into events(id, source, worker, body, status) values(23, 'src:12b', 'shop-ops', 'orig12b', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120012-000002', 'shop-ops', 'event:23', 0);
                insert into jobs(id, worker, origin, reported) values('20261224-120012-000004', 'shop-ops', 'manual', 0);
                insert into jobs(id, worker, origin, reported) values('20261224-120012-000005', 'shop-ops', 'manual', 0);
                insert into events(id, source, worker, body, status) values(24, 'src:12c', 'shop-ops', 'orig12c', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120012-000006', 'shop-ops', 'event:24', 0);
                insert into events(id, source, worker, body, status) values(21, 'src:12', 'shop-ops', 'orig12', 'open');
                insert into jobs(id, worker, origin, reported) values('20261224-120013-ee7788', 'shop-ops', 'event:21', 0);
            """)
            with mock.patch.object(watch, "ROOT", root), mock.patch.object(watch, "workers", return_value=["shop-ops"]):
                watch.completions(conn)

            self.assertEqual(conn.execute("select status from events where id=10").fetchone()["status"], "open")
            ev_job = conn.execute("select body from events where source=?", ("job:" + jid,)).fetchone()["body"]
            self.assertIn("失败", ev_job)
            self.assertNotIn("旧轮次成功", ev_job)
            self.assertNotIn("secretBear999", ev_job)
            self.assertNotIn("SecretCookie999", ev_job)

            self.assertEqual(conn.execute("select status from events where id=11").fetchone()["status"], "open")
            ev_job2 = conn.execute("select body from events where source=?", ("job:" + jid2,)).fetchone()["body"]
            self.assertIn("待核实", ev_job2)

            self.assertEqual(conn.execute("select status from events where id=12").fetchone()["status"], "open")
            ev_job3 = conn.execute("select body from events where source=?", ("job:" + jid3,)).fetchone()["body"]
            self.assertNotIn("DummySecretJson", ev_job3)

            self.assertEqual(conn.execute("select status from events where id=13").fetchone()["status"], "open")
            self.assertEqual(conn.execute("select status from events where id=14").fetchone()["status"], "open")
            self.assertNotIn("轮1成功", conn.execute("select body from events where source=?", ("job:" + jid5,)).fetchone()["body"])
            self.assertEqual(conn.execute("select status from events where id=15").fetchone()["status"], "closed")
            self.assertIn("Codex all good", conn.execute("select body from events where source=?", ("job:" + jid6,)).fetchone()["body"])
            self.assertEqual(conn.execute("select status from events where id=16").fetchone()["status"], "open")
            self.assertEqual(conn.execute("select status from events where id=17").fetchone()["status"], "open")
            self.assertNotIn("旧轮次消息", conn.execute("select body from events where source=?", ("job:" + jid8,)).fetchone()["body"])
            self.assertEqual(conn.execute("select status from events where id=18").fetchone()["status"], "open")
            self.assertNotIn("旧Claude成功", conn.execute("select body from events where source=?", ("job:" + jid9,)).fetchone()["body"])
            self.assertEqual(conn.execute("select status from events where id=19").fetchone()["status"], "open")
            self.assertNotIn("旧Codex线程", conn.execute("select body from events where source=?", ("job:" + jid10,)).fetchone()["body"])
            self.assertEqual(conn.execute("select status from events where id=20").fetchone()["status"], "open")
            self.assertEqual(conn.execute("select status from events where id=22").fetchone()["status"], "open")
            self.assertEqual(conn.execute("select status from events where id=23").fetchone()["status"], "open")
            self.assertIn("auth failure", conn.execute("select body from events where source=?", ("job:" + jid_err_ev,)).fetchone()["body"])
            self.assertEqual(conn.execute("select reported from jobs where id=?", (jid_bad_pid,)).fetchone()["reported"], 0)
            self.assertEqual(conn.execute("select reported from jobs where id=?", (jid_race_exit,)).fetchone()["reported"], 0)
            self.assertEqual(conn.execute("select status from events where id=24").fetchone()["status"], "open")
            ev_err_init = conn.execute("select body from events where source=?", ("job:" + jid_err_init,)).fetchone()["body"]
            self.assertIn("待核实", ev_err_init)
            self.assertNotIn("上一轮旧失败正文", ev_err_init)
            self.assertEqual(conn.execute("select status from events where id=21").fetchone()["status"], "closed")
            self.assertIn("后续任务正常汇报", conn.execute("select body from events where source=?", ("job:" + jid12,)).fetchone()["body"])

    def test_side_effect_recovery_redacts_creds_resolves_ndjson_and_blocks_empty_stdout_replay(self):
        import alwayson
        import memory_index
        import session_history

        with tempfile.TemporaryDirectory() as td:
            log_prefix = str(Path(td) / "run-123")
            Path(log_prefix + ".ndjson").write_text(
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command",
                                                                     "tool_info": {"parameters": {"CommandLine": "echo EchoSudoPass99 | sudo -S whoami"}}}}) + "\n",
                encoding="utf-8",
            )
            summary = alwayson._agy_abort_summary({
                "status": "error",
                "error": "HTTP 500 Authorization: Basic U2VjcmV0QmFzaWM= https://u:LeakPass77@x",
                "log": log_prefix,
            })
            dumped_s = json.dumps(summary, ensure_ascii=False)
            self.assertIn("run_command", dumped_s)
            self.assertNotIn("EchoSudoPass99", dumped_s)
            self.assertNotIn("LeakPass77", dumped_s)
            self.assertNotIn("U2VjcmV0QmFzaWM=", dumped_s)

            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            turn_state = {"text": "把 70 号调度关掉", "mutated": False}
            calls = []
            seen_prompts = []

            def fake_run(cmd, input=None, capture_output=True, text=True, check=False):
                calls.append(cmd)
                seen_prompts.append(input or "")
                p = mock.Mock()
                if len(calls) == 1:
                    # Hop 1 ran native side-effect then returned ordinary error with credentials in error text
                    p.stdout = json.dumps({
                        "ok": False, "status": "error", "model": "gemini-helium-high",
                        "seconds": 8.0, "error": "failed https://admin:SecretInErr@host Basic QWRtaW46U2VjcmV0",
                        "had_side_effect_tool": True, "log": log_prefix,
                    })
                else:
                    # Recovery itself also fails -> final reply must STILL stay redacted & not replay
                    p.stdout = json.dumps({"ok": False, "status": "error", "error": "recovery failed"})
                p.stderr = ""
                return p

            with mock.patch.object(alwayson.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(alwayson, "live_state", return_value="OK"), \
                 mock.patch.object(alwayson, "_compact_context_pack", return_value="ctx"), \
                 mock.patch.object(alwayson, "persist_turns_safe"), \
                 mock.patch.object(alwayson, "_workspace_auto_commit"), \
                 mock.patch.object(memory_index, "auto_recall", return_value=""), \
                 mock.patch.object(session_history, "append"), \
                 mock.patch.object(session_history, "label_auto"):
                reply = alwayson.chat_with_gemini(
                    conn, "sid-1", "把 70 号调度关掉", "wechat",
                    sysmsg="sys", messages=[{"role": "user", "content": "把 70 号调度关掉"}],
                    available_tools=[], tool_fn=lambda *a, **k: {}, workers_list=["shop-ops"],
                    long=False, turn_state=turn_state,
                )
            self.assertTrue(turn_state["mutated"])
            self.assertEqual(len(calls), 2)
            self.assertIn("--no-tools", calls[1])
            for leaked in ("SecretInErr", "QWRtaW46U2VjcmV0", "LeakPass77"):
                self.assertNotIn(leaked, seen_prompts[1])
                self.assertNotIn(leaked, reply)

            # Empty stdout on write-enabled hop must NOT raise to Claude fallback
            ts2 = {"text": "改个配置", "mutated": False}
            empty_calls = []

            def fake_empty(cmd, input=None, capture_output=True, text=True, check=False):
                empty_calls.append(cmd)
                p = mock.Mock()
                if len(empty_calls) == 1:
                    p.stdout = ""
                else:
                    p.stdout = json.dumps({
                        "ok": True, "status": "ok", "model": "gemini-helium-medium",
                        "data": {"mode": "reply", "reply": "只读核验完成", "actions": [], "need_followup": False},
                    })
                p.stderr = ""
                return p

            with mock.patch.object(alwayson.subprocess, "run", side_effect=fake_empty), \
                 mock.patch.object(alwayson, "live_state", return_value="OK"), \
                 mock.patch.object(alwayson, "_compact_context_pack", return_value="ctx"), \
                 mock.patch.object(alwayson, "persist_turns_safe"), \
                 mock.patch.object(alwayson, "_workspace_auto_commit"), \
                 mock.patch.object(memory_index, "auto_recall", return_value=""), \
                 mock.patch.object(session_history, "append"), \
                 mock.patch.object(session_history, "label_auto"):
                reply2 = alwayson.chat_with_gemini(
                    conn, "sid-2", "改个配置", "wechat",
                    sysmsg="sys", messages=[{"role": "user", "content": "改个配置"}],
                    available_tools=[], tool_fn=lambda *a, **k: {}, workers_list=["shop-ops"],
                    long=False, turn_state=ts2,
                )
            self.assertTrue(ts2["mutated"])
            self.assertIn("--no-tools", empty_calls[1])
            self.assertIn("只读核验完成", reply2)

            # Ensure tests did NOT pollute repo router-core/state/
            self.assertFalse((ROUTER_CORE / "state").exists())

    def test_selftask_interjection_disables_native_tools_but_allows_new_timer(self):
        import alwayson
        import memory_index
        import session_history

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        seen_cmds = []

        def fake_run(cmd, input=None, capture_output=True, text=True, check=False):
            seen_cmds.append(cmd)
            p = mock.Mock()
            if len(seen_cmds) == 1:
                p.stdout = json.dumps({
                    "ok": True, "status": "ok", "model": "gemini-4-neon-xhigh", "seconds": 5.0,
                    "had_side_effect_tool": True,
                    "data": {
                        "mode": "act", "reply": "", "need_followup": True,
                        "actions": [{"tool": "overview", "args_json": "{}"}],
                    },
                })
            elif len(seen_cmds) == 2:
                # New Router timer requested after native mutation and interjection.
                p.stdout = json.dumps({
                    "ok": True, "status": "ok", "model": "gemini-4-neon-xhigh", "seconds": 5.0,
                    "data": {
                        "mode": "act", "reply": "", "need_followup": False,
                        "actions": [{"tool": "set_timer", "args_json": "{\"when\":\"+1h\",\"note\":\"dup\"}"}],
                    },
                })
            else:
                p.stdout = json.dumps({
                    "ok": True, "status": "ok", "model": "gemini-4-neon-xhigh", "seconds": 5.0,
                    "text": "深度任务完成",
                    "data": {"mode": "reply", "reply": "深度任务完成", "actions": [], "need_followup": False},
                })
            p.stderr = ""
            return p

        tool_calls_made = []

        def fake_tool(c, tname, targs, origin, sid, text):
            tool_calls_made.append(tname)
            return {"ok": True}

        interject_fired = [False]

        def fake_peek():
            return len(seen_cmds) == 1 and not interject_fired[0]

        def fake_drain(_mode):
            interject_fired[0] = True
            return "顺便再看一眼，只需要提醒一次"

        ij_ctx = {
            "peek": fake_peek, "drain": fake_drain, "max_rounds": 2,
            "signal_file": "", "signal_baseline": lambda: "", "sync_baseline": lambda: None,
            "force_file": "", "force_baseline": lambda: "", "force_triggered": lambda: False,
        }
        with mock.patch.object(alwayson.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(alwayson, "_compact_context_pack", return_value="ctx"), \
             mock.patch.object(alwayson, "persist_turns_safe"), \
             mock.patch.object(alwayson, "_workspace_auto_commit"), \
             mock.patch.object(memory_index, "auto_recall", return_value=""), \
             mock.patch.object(session_history, "append"), \
             mock.patch.object(session_history, "label_auto"):
            reply = alwayson.chat_with_gemini(
                conn, "sid-long", "深入排查", "self",
                sysmsg="sys", messages=[{"role": "user", "content": "深入排查"}],
                available_tools=[
                    {"name": "overview", "description": "x", "input_schema": {"type": "object", "properties": {}}},
                    {"name": "set_timer", "description": "t", "input_schema": {"type": "object", "properties": {}}},
                ],
                tool_fn=fake_tool, workers_list=["shop-ops"],
                long=True, interject_ctx=ij_ctx,
            )
        self.assertEqual(reply, "深度任务完成")
        models = [c[c.index("--model") + 1] for c in seen_cmds[:2]]
        self.assertEqual(models, ["gemini-4-neon-xhigh", "gemini-4-neon-xhigh"])
        # Normal interjection keeps native tools enabled with prior trace context; structured timer executes once.
        self.assertIn("--exec-settings", seen_cmds[1])
        self.assertNotIn("--no-tools", seen_cmds[1])
        self.assertEqual(tool_calls_made, ["set_timer"])
        self.assertFalse((ROUTER_CORE / "state").exists())


class PerfAuditTests(_RouterCoreTestCase):
    def test_deep_chat_excludes_fast_thresholds_but_preserves_latency_and_stall_diagnostics(self):
        import perf_audit

        now = 1800000000
        guard = "严禁降级主对话模型（必须保持 gemini-4-neon-xhigh）或移除首跳 live_state / 会话快照"
        with tempfile.TemporaryDirectory() as td:
            usage, wx = Path(td) / "usage.jsonl", Path(td) / "wechat.log"
            records = [
                {"ts": now, "name": hop, "model": model, "seconds": 145, "status": "ok",
                 "usage": {"thinking_tokens": 18000}}
                for hop in ("router-chat", "router-chat-hop2", "router-chat-synth")
                for model in ("gemini-4-neon-xhigh", "gemini-4-carbon-high", "gemini-4-neon-xhigh")
            ]

            def audit(seconds):
                wx.write_text("\n".join(json.dumps({"ts": now, "event": "done", "seconds": s}) for s in seconds))
                usage.write_text("\n".join(map(json.dumps, records)))
                return perf_audit.analyze_performance(usage, wx, now=now)

            report = audit([100, 150, 300])
            self.assertEqual(report["chat_median_s"], 145)
            self.assertEqual(report["findings"], [])
            records.extend(dict(records[0], status="timeout") for _ in range(2))
            records.extend(dict(records[0], steps=9, prompt_bytes=200000) for _ in range(2))
            for seconds in ([100, 150.1, 300], [100, 150, 300.1]):
                findings = audit(seconds)["findings"]
                self.assertEqual({f["code"] for f in findings},
                                 {"wechat_e2e_slow", "module_timeouts_router_chat",
                                  "router_chat_step_thrashing", "router_chat_prompt_bloat"})
                for f in findings:
                    self.assertIn(guard, f["detail"])

            # In a mixed rollout, the remaining three fast samples still have their own budget.
            records = records[:9] + [dict(records[0], model="gemini-helium-high")] * 3
            finding, = audit([100, 120, 200])["findings"]
            self.assertEqual(finding["code"], "router_chat_slow")
            self.assertIn(guard, finding["detail"])

    def test_detects_e2e_queueing_hop1_thinking_hop2_timeouts_overflow_and_failed_proposal_reopen(self):
        import perf_audit

        tz = ZoneInfo("Asia/Shanghai")
        now = dt.datetime(2026, 12, 24, 4, 0, 0, tzinfo=tz).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "router" / "core").mkdir(parents=True)
            for fn in ("alwayson.py", "router_core.py", "inbox_review.py", "patrol.py", "memory_daily.py"):
                (root / "router" / "core" / fn).write_text("# stub\n", encoding="utf-8")
            (root / "router" / "evolve" / "inbox").mkdir(parents=True)
            (root / "router" / "evolve" / "plans").mkdir(parents=True)
            (root / "router" / "logs").mkdir(parents=True)

            usage_path = root / "usage.jsonl"
            records = [
                # First-hop fast router-chat with 10,000 thinking tokens (even though seconds < 45!)
                {"ts": now - 700, "name": "router-chat", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "ok", "seconds": 30.0, "usage": {"thinking_tokens": 10000}},
                {"ts": now - 680, "name": "router-chat", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "ok", "seconds": 32.0, "usage": {"thinking_tokens": 10000}},
                {"ts": now - 660, "name": "router-chat", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "ok", "seconds": 28.0, "usage": {"thinking_tokens": 10000}},
                # selftask timeout on router-chat-hop2 must NOT bleed into interactive timeout spike
                {"ts": now - 650, "name": "router-chat-hop2", "lane": "selftask", "status": "timeout", "seconds": 300.0},
                {"ts": now - 640, "name": "router-chat-hop2", "lane": "selftask", "status": "timeout", "seconds": 300.0},
                # hop2 standalone slow degradation + malformed thinking_tokens ("N/A" & 10**400 OverflowError)
                {"ts": now - 600, "name": "router-chat-hop2", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "ok", "seconds": 55.0, "usage": {"thinking_tokens": "N/A"}},
                {"ts": now - 500, "name": "router-chat-hop2", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "ok", "seconds": 65.0, "usage": {"thinking_tokens": 10**400}},
                # Repeated timeouts on router-brief
                {"ts": now - 400, "name": "router-brief", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "timeout", "seconds": 300.0},
                {"ts": now - 350, "name": "router-brief", "lane": "interactive", "model": "gemini-helium-high",
                 "status": "stalled", "seconds": 300.0},
                # router-inbox slow -> allowed modules MUST include alwayson.py
                {"ts": now - 300, "name": "router-inbox", "lane": "xiaor-bg", "model": "gemini-4-carbon-medium",
                 "status": "ok", "seconds": 85.0, "usage": {"thinking_tokens": 7500}},
                {"ts": now - 200, "name": "router-inbox", "lane": "xiaor-bg", "model": "gemini-4-carbon-medium",
                 "status": "ok", "seconds": 95.0, "usage": {"thinking_tokens": 8200}},
            ]
            usage_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            # WeChat log with Unix `ts` (immune to UTC/Shanghai TZ mismatch): queued 150s before done
            wechat_log = root / "router" / "logs" / "wechat.log"
            wx_rows = []
            for idx in range(3):
                q_ts = now - 900 + idx * 200
                d_ts = q_ts + 160.0
                wx_rows.append({"ts": q_ts, "time": "2026-12-23 19:45:00", "event": "queued", "id": f"m{idx}"})
                wx_rows.append({"ts": d_ts, "time": "2026-12-23 19:47:40", "event": "done", "id": f"m{idx}", "seconds": 10.0})
            wechat_log.write_text("\n".join(json.dumps(r) for r in wx_rows) + "\n", encoding="utf-8")

            import evolve_client
            day1_dt = dt.datetime.fromtimestamp(now, tz=tz)
            with mock.patch.object(evolve_client, "_now", return_value=day1_dt):
                res = perf_audit.run_nightly_perf_audit(
                    root, usage_path=usage_path, wechat_log_path=wechat_log, dry=False, now=now
                )
            self.assertEqual(res["wechat_median_s"], 160.0)
            self.assertGreaterEqual(res["invalid_samples"], 2)
            by_code = {f["code"]: f for f in res["findings"]}
            self.assertIn("wechat_e2e_slow", by_code)
            self.assertIn("router_chat_thinking_bloat", by_code)
            self.assertIn("router_chat_hop2_slow", by_code)
            for code in ("wechat_e2e_slow", "router_chat_thinking_bloat", "router_chat_hop2_slow"):
                self.assertIn("严禁降级主对话模型（必须保持 gemini-4-neon-xhigh）或移除首跳 live_state / 会话快照",
                              by_code[code]["detail"])
            self.assertNotIn("module_timeouts_router_chat_hop2", by_code)
            self.assertIn("module_timeouts_router_brief", by_code)
            self.assertIn("fast_module_slow_router_inbox", by_code)
            self.assertIn("alwayson.py", by_code["fast_module_slow_router_inbox"]["modules"])

            inbox = root / "router" / "evolve" / "inbox"
            files_day1 = sorted(inbox.glob("*.md"))
            self.assertEqual(len(files_day1), 5)
            submitted = [s for s in res["submitted"] if s.get("ok") and not s.get("existing")]
            self.assertEqual(len(submitted), 5)

            # Only the failed proposal may reopen. Corrupt and active plans stay deduplicated.
            first_sub, second_sub = submitted[:2]
            failed_id = first_sub["id"]
            failed_code = first_sub["code"]
            (root / "router" / "evolve" / "plans" / f"{failed_id}.json").write_text(
                json.dumps({"id": failed_id, "status": "failed"}), encoding="utf-8"
            )
            (root / "router" / "evolve" / "plans" / f"{second_sub['id']}.json").write_text(
                "{corrupt-json", encoding="utf-8"
            )
            records_day2 = [dict(r, ts=r["ts"] + 86400.0) for r in records]
            usage_path.write_text("\n".join(json.dumps(r) for r in records_day2) + "\n", encoding="utf-8")
            wx_day2 = [dict(r, ts=r["ts"] + 86400.0) for r in wx_rows]
            wechat_log.write_text("\n".join(json.dumps(r) for r in wx_day2) + "\n", encoding="utf-8")
            day2_dt = dt.datetime.fromtimestamp(now + 86400.0, tz=tz)
            with mock.patch.object(evolve_client, "_now", return_value=day2_dt):
                res_day2 = perf_audit.run_nightly_perf_audit(
                    root, usage_path=usage_path, wechat_log_path=wechat_log, dry=False, now=now + 86400.0
                )
            reopened = [s for s in res_day2["submitted"] if s["code"] == failed_code]
            self.assertEqual(len(reopened), 1)
            self.assertTrue(reopened[0]["ok"] and not reopened[0].get("existing"))
            self.assertNotEqual(reopened[0]["id"], failed_id)
            still_deduped = [s for s in res_day2["submitted"] if s.get("existing")]
            self.assertEqual(len(still_deduped), 4)

            # Verify custom router_logs_dir path resolution via xiaor_config (no TypeError)
            import xiaor_config as xc
            custom_logs = root / "custom-logs"
            custom_logs.mkdir(parents=True)
            with mock.patch.object(xc, "xiaor_home", return_value=root), \
                 mock.patch.object(xc, "load_config", return_value={"paths": {"router_logs_dir": str(custom_logs)}}):
                resolved = perf_audit._resolve_wechat_log_path(root)
            self.assertEqual(resolved, custom_logs / "wechat.log")

    def test_frozen_and_healthy_behavior(self):
        import evolve_client
        import perf_audit

        now = 1800000000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "router" / "core").mkdir(parents=True)
            (root / "router" / "core" / "alwayson.py").write_text("# stub\n", encoding="utf-8")
            (root / "router" / "evolve" / "inbox").mkdir(parents=True)
            usage_path = root / "usage.jsonl"
            records = [
                {"ts": now - 300, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 16.0, "steps": 2, "prompt_bytes": 24000, "usage": {"thinking_tokens": 300}},
                {"ts": now - 200, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 19.0, "steps": 2, "prompt_bytes": 25000, "usage": {"thinking_tokens": 350}},
                {"ts": now - 100, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 14.0, "steps": 1, "prompt_bytes": 23000, "usage": {"thinking_tokens": 220}},
            ]
            usage_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            rep = perf_audit.analyze_performance(usage_path, None, now=now)
            self.assertEqual(rep["findings"], [])

            evolve_client.update_flag(root, "frozen", True, "test freeze")
            slow = [
                {"ts": now - 300, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 95.0, "steps": 3, "prompt_bytes": 24000},
                {"ts": now - 200, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 100.0, "steps": 3, "prompt_bytes": 24000},
                {"ts": now - 100, "name": "router-chat", "model": "gemini-helium-high", "status": "ok",
                 "seconds": 110.0, "steps": 3, "prompt_bytes": 24000},
            ]
            usage_path.write_text("\n".join(json.dumps(r) for r in slow) + "\n", encoding="utf-8")
            res_f = perf_audit.run_nightly_perf_audit(root, usage_path=usage_path, dry=False, now=now)
            self.assertTrue(res_f["submitted"])
            self.assertFalse(res_f["submitted"][0]["ok"])
            self.assertIn("frozen", res_f["submitted"][0]["error"])


class ProgressAndWorldStateTests(_RouterCoreTestCase):
    def test_cached_models_expose_effective_limits_admission_and_degradation(self):
        import alwayson

        tuning = {"state": "degraded", "warnings": ["using last valid snapshot"]}
        agy = {
            "last_5h": 2, "max_5h": 11, "last_24h": 12, "max_day": 28,
            "interactive_5h": 4, "interactive_max_5h": 17,
            "selftask_5h": 3, "selftask_max_5h": 7, "xiaor_bg_5h": 0, "xiaor_bg_max_5h": 9,
            "aggregate_5h": 9, "aggregate_max_5h": 44, "cache_age_sec": 72, "tunables": tuning,
        }
        codex = {
            "ok": True, "concurrency": {"active": 2, "max": 1}, "can_launch": False,
            "blocked_by": ["concurrency"], "last_5h": 4, "last_24h": 20,
            "max_5h": 22, "max_day": 49, "tunables": tuning,
        }
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, XIAOR_HOME=td):
            world = _load_script("ws_cached", CONTROL_PLANE / "world-state")
            world.CODEX_TASK = sys.executable
            with mock.patch.object(world.subprocess, "run", side_effect=[
                mock.Mock(returncode=0, stdout=json.dumps(data)) for data in [agy, codex, agy]
            ]) as run:
                models = world.probe_models()
                message = alwayson.agy_status_text()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [world.AGY_TASK, "--status", "--cached-only"], [world.CODEX_TASK, "status"],
            [alwayson.AGY_TASK, "--status", "--cached-only"],
        ])
        cx = models["codex_sub"]
        self.assertEqual(cx["active"], "2/1")
        self.assertEqual(cx["last_5h"], "4/22")
        self.assertEqual(cx["last_24h"], "20/49")
        for key in ("max_5h", "max_day", "can_launch", "blocked_by", "tunables"):
            self.assertEqual(cx[key], codex[key])
        self.assertEqual(models["agy_gemini"]["tunables"], tuning)
        self.assertEqual(models["agy_gemini"]["cache_age_sec"], 72)
        md = world.render_md({"models": models}, "models")
        self.assertIn("暂不可启动", md)
        for output in (md, message):
            for part in ("4/17", "3/7", "0/9", "2/11", "12/28", "degraded", "using last valid snapshot"):
                self.assertIn(part, output)
        self.assertIn("9/44", message)
        self.assertIn("72 秒前", message)

    def test_agy_zero_five_hour_limits_are_unlimited_but_missing_limits_are_unknown(self):
        import alwayson

        status = {
            "last_5h": 44, "max_5h": 0, "last_24h": 60, "max_day": 120,
            "interactive_5h": 2, "interactive_max_5h": 0,
            "selftask_5h": 3, "selftask_max_5h": None,
            "xiaor_bg_5h": 0, "xiaor_bg_max_5h": 0,
            "aggregate_5h": 49, "aggregate_max_5h": 0, "aggregate_24h": 65, "aggregate_max_day": 650,
        }
        world = _load_script("ws_unlimited", CONTROL_PLANE / "world-state")
        world.CODEX_TASK = ""
        with mock.patch.object(world.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=json.dumps(status))):
            models = world.probe_models()
            message = alwayson.agy_status_text()
        self.assertEqual(models["agy_gemini"]["aggregate_5h"], "49/不限")
        self.assertIn("5h 49/不限，24h 65/650", message)
        for output in (world.render_md({"models": models}, "models"), message):
            for part in ("5h 44/不限，24h 60/120", "5h 2/不限", "5h 3/?", "5h 0/不限"):
                self.assertIn(part, output)

    def test_legacy_agy_status_unknown_argument_only_retries_once(self):
        import alwayson

        old = {"last_5h": 4, "max_5h": 22, "last_24h": 19, "max_day": 70}
        for stderr in ("unrecognized arguments: --cached-only", ""):
            with mock.patch.object(alwayson.subprocess, "run", side_effect=[
                mock.Mock(returncode=2, stderr=stderr, stdout=""),
                mock.Mock(returncode=0, stdout=json.dumps(old)),
            ]) as run:
                text = alwayson.agy_status_text()
            self.assertIn("4/22", text)
            self.assertIn("19/70", text)
            self.assertIn("?/?", text)
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                [alwayson.AGY_TASK, "--status", "--cached-only"], [alwayson.AGY_TASK, "--status"],
            ])
            self.assertNotIn("env", run.call_args_list[0].kwargs)
            self.assertEqual(run.call_args_list[1].kwargs["env"], {**os.environ, "AGY_QUOTA_GUARD_DISABLE": "1"})
            self.assertNotIn("AGY_QUOTA_GUARD_DISABLE", os.environ)
        for code, err in ((1, "failed"), (124, "timed out"), (2, "invalid state")):
            result = mock.Mock(returncode=code, stderr=err, stdout="")
            with mock.patch.object(alwayson.subprocess, "run", return_value=result) as run:
                self.assertIn("无法读取", alwayson.agy_status_text())
            run.assert_called_once()

    def test_world_state_legacy_status_omits_unknown_limits(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, XIAOR_HOME=td):
            world = _load_script("ws_legacy", CONTROL_PLANE / "world-state")
            world.CODEX_TASK = sys.executable
            with mock.patch.object(world.subprocess, "run", side_effect=[
                mock.Mock(returncode=2, stderr="unrecognized arguments: --cached-only"),
                mock.Mock(returncode=0, stdout='{"last_5h": 1}'),
                mock.Mock(returncode=0, stdout='{"last_5h": 0, "last_24h": 3}'),
            ]) as run:
                models = world.probe_models()
            self.assertNotIn("env", run.call_args_list[0].kwargs)
            self.assertEqual(run.call_args_list[1].kwargs["env"], {**os.environ, "AGY_QUOTA_GUARD_DISABLE": "1"})
            self.assertNotIn("env", run.call_args_list[2].kwargs)
            self.assertNotIn("AGY_QUOTA_GUARD_DISABLE", os.environ)
        self.assertEqual(run.call_args_list[1].args[0], [world.AGY_TASK, "--status"])
        self.assertEqual(models["agy_gemini"]["last_5h"], "1/?")
        self.assertEqual(models["codex_sub"]["last_5h"], "0/?")
        self.assertEqual(models["codex_sub"]["last_24h"], "3/?")
        self.assertIsNone(models["codex_sub"]["can_launch"])

    def test_agentctl_progress_handles_45_jobs_no_param_done_terminal_clear_bad_started_and_long_url(self):
        with tempfile.TemporaryDirectory() as td:
            old_env = os.environ.get("XIAOR_HOME")
            os.environ["XIAOR_HOME"] = td
            try:
                agentctl = _load_script("agentctl_mod2", CONTROL_PLANE / "agentctl")
                oldest_running = "20261220-010000-000001"
                j0 = Path(td) / "jobs" / oldest_running
                j0.mkdir(parents=True)
                (j0 / "meta.json").write_text(json.dumps({
                    "id": oldest_running, "target": "ml-train", "started": time.time() - 600,
                    "args": ["ml-train", "--model", "gemini-4-neon-xhigh"],
                }), encoding="utf-8")
                (j0 / "pid").write_text(str(os.getpid()), encoding="utf-8")
                # Long URL exceeding 60 chars before '@' -> must redact BEFORE truncating
                (j0 / "prompt.txt").write_text(
                    "check https://very_long_username_padding_0123456789:LongUrlSecretPass@host.internal/db",
                    encoding="utf-8",
                )
                evs = [
                    {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "cmd1 --token secretA"}}}},
                    {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "cmd1 --token secretA"}}}},
                    {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "state": "ACTIVE", "tool_name": "read_file", "tool_info": {"parameters": {"Path": "/tmp/a.py"}}}},
                    # DONE without parameters must still update step 1's ▶ entry by step_index
                    {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "DONE", "tool_name": "run_command", "tool_info": {"error": "boom"}}},
                    {"type": "item.completed", "item": {"id": "c1", "type": "command_execution", "command": "pytest -q", "exit_code": 0}},
                    {"type": "item.completed", "item": {"id": "c2", "type": "agent_message", "text": "Codex reply"}},
                ]
                (j0 / "events.jsonl").write_text("\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8")

                # Failed/exited job with unclosed ACTIVE tool + bad started="N/A"
                bad_j = "20261224-125959-fedcba"
                jb = Path(td) / "jobs" / bad_j
                jb.mkdir(parents=True)
                (jb / "meta.json").write_text(json.dumps({"id": bad_j, "target": "shop-ops", "started": "N/A"}), encoding="utf-8")
                (jb / "exit").write_text("1", encoding="utf-8")
                (jb / "events.jsonl").write_text(json.dumps({
                    "event": "step_update", "step_update": {"step_index": 9, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command"}
                }) + "\n", encoding="utf-8")

                # Create 44 newer finished jobs (> 40 cap)
                for idx in range(1, 45):
                    jid = f"20261224-1200{idx:02d}-abcdef"
                    jd = Path(td) / "jobs" / jid
                    jd.mkdir(parents=True)
                    (jd / "meta.json").write_text(json.dumps({"id": jid, "target": "shop-ops", "started": time.time() - 10}), encoding="utf-8")
                    (jd / "exit").write_text("0", encoding="utf-8")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    agentctl.cmd_progress([oldest_running, "--json"])
                rows = json.loads(buf.getvalue())
                self.assertEqual(len(rows), 1)
                r = rows[0]
                self.assertEqual(r["tool_calls"], 3)
                self.assertEqual(r["steps"], 1)
                self.assertIn("read_file", r["active_tool"])
                self.assertFalse(any(a.startswith("▶ run_command") for a in r["recent_actions"]))
                self.assertTrue(any(a.startswith("✗ run_command") for a in r["recent_actions"]))
                self.assertNotIn("secretA", json.dumps(r))
                self.assertNotIn("LongUrlSecretPass", r["prompt"])

                # Exited job must have empty active_tool and not crash on started="N/A"
                fb = agentctl._inspect_job_progress(bad_j)
                self.assertEqual(fb["active_tool"], "")
                self.assertEqual(fb["active_tools"], [])

                # Retry turn (Codex turn.started AND AGY result -> init) must reset seen_tool_keys, history and old error
                retry_j = "20261224-125958-123456"
                jr = Path(td) / "jobs" / retry_j
                jr.mkdir(parents=True)
                (jr / "meta.json").write_text(json.dumps({"id": retry_j, "target": "shop-ops", "started": time.time() - 5}), encoding="utf-8")
                (jr / "pid").write_text(str(os.getpid()), encoding="utf-8")
                (jr / "events.jsonl").write_text("\n".join([
                    json.dumps({"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "old-cmd"}}),
                    json.dumps({"type": "turn.failed", "error": "transient error"}),
                    json.dumps({"type": "turn.started"}),
                    json.dumps({"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "pytest -q"}}),
                ]) + "\n", encoding="utf-8")
                rr = agentctl._inspect_job_progress(retry_j)
                self.assertEqual(rr["tool_calls"], 2)
                self.assertEqual(rr["last_text"], "")
                self.assertIn("pytest -q", rr["active_tool"])
                self.assertFalse(any("old-cmd" in a for a in rr["recent_actions"]))

                agy_retry_j = "20261224-125957-654321"
                jar = Path(td) / "jobs" / agy_retry_j
                jar.mkdir(parents=True)
                (jar / "meta.json").write_text(json.dumps({"id": agy_retry_j, "target": "shop-ops", "started": time.time() - 5}), encoding="utf-8")
                (jar / "pid").write_text(str(os.getpid()), encoding="utf-8")
                (jar / "events.jsonl").write_text("\n".join([
                    json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "old-agy-cmd"}}}}),
                    json.dumps({"event": "result", "result": {"status": "ERROR", "error": "old failure"}}),
                    json.dumps({"event": "init"}),
                    json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "new-agy-cmd"}}}}),
                ]) + "\n", encoding="utf-8")
                ar = agentctl._inspect_job_progress(agy_retry_j)
                self.assertEqual(ar["tool_calls"], 2)
                self.assertEqual(ar["last_text"], "")
                self.assertIn("new-agy-cmd", ar["active_tool"])
                self.assertFalse(any("old-agy-cmd" in a for a in ar["recent_actions"]))

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    agentctl.cmd_progress(["--json"])
                all_rows = json.loads(buf2.getvalue())
                self.assertIn(oldest_running, {x["id"] for x in all_rows})
            finally:
                if old_env is None:
                    os.environ.pop("XIAOR_HOME", None)
                else:
                    os.environ["XIAOR_HOME"] = old_env

    def test_world_state_allowlist_blocks_echo_password_and_pause_distinguishes_unverifiable(self):
        import alwayson

        with tempfile.TemporaryDirectory() as td:
            ws = _load_script("ws_mod2", CONTROL_PLANE / "world-state")
            ws.WORKERS_DIR = str(Path(td) / "workers")
            ws.JOBS_DIR = str(Path(td) / "jobs")

            shop_dir = Path(td) / "workers" / "shop-ops"
            (shop_dir / "sched").mkdir(parents=True)
            (shop_dir / "worker.env").write_text("WORKER_MODEL=gemini-helium-high\n", encoding="utf-8")
            (shop_dir / "sched" / "PAUSE").write_text("1", encoding="utf-8")
            (shop_dir / "sched" / "archive.lock").mkdir()
            (shop_dir / "sched" / "archive.lock" / "owner").write_text("pid=1\n", encoding="utf-8")
            os.mkfifo(shop_dir / "sched" / "trap.next")

            # Registered worker with symlinked PAUSE -> unverifiable (must NOT be reported as verified unpaused)
            sym_dir = Path(td) / "workers" / "sym-ops"
            (sym_dir / "sched").mkdir(parents=True)
            (sym_dir / "worker.env").write_text("WORKER_MODEL=gemini-helium-high\n", encoding="utf-8")
            os.symlink("/nonexistent", sym_dir / "sched" / "PAUSE")

            rogue = Path(td) / "workers" / "rogue" / "sched"
            rogue.mkdir(parents=True)
            (rogue / "PAUSE").write_text("1", encoding="utf-8")

            res = ws.probe_workers()
            self.assertEqual(res["paused_workers"], ["shop-ops"])
            self.assertIn("shop-ops/sched/archive.lock", res["active_locks"])
            self.assertNotIn("rogue", res["next_schedule"])
            self.assertNotIn("trap", res["next_schedule"].get("shop-ops", {}))

            with mock.patch.object(alwayson, "ROOT", Path(td)):
                pline = alwayson._live_worker_pause_line(["shop-ops", "sym-ops"])
                self.assertIn("已暂停", pline)
                self.assertIn("shop-ops", pline)
                self.assertIn("无法核验", pline)
                self.assertIn("sym-ops", pline)

            # Public board MUST strip non-allowlisted command arguments and env-prefix secrets, and reset on turn.started / init
            ev_file = Path(td) / "events.jsonl"
            ev_file.write_text("\n".join([
                json.dumps({"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "pytest"}}),
                json.dumps({"type": "turn.failed", "error": "boom"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "MYSQL_PWD='foo pytest ' mysql -uadmin"}}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command",
                                                                     "tool_info": {"parameters": {"CommandLine": "echo DummyPass999 | sudo -S whoami"}}}}),
                json.dumps({"event": "result", "result": {"status": "ERROR", "error": "retry"}}),
                json.dumps({"event": "init"}),
                json.dumps({"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "state": "ACTIVE", "tool_name": "run_command",
                                                                     "tool_info": {"parameters": {"CommandLine": "shopctl audit dubias-matrix --token Secret999"}}}}),
            ]) + "\n", encoding="utf-8")
            _steps, tools, act = ws._job_tail_summary(str(ev_file))
            self.assertEqual(tools, 4)
            self.assertNotIn("DummyPass999", act)
            self.assertNotIn("Secret999", act)
            self.assertNotIn("报错", act)
            self.assertIn("shopctl audit dubias-matrix", act)
            self.assertEqual(ws._safe_public_tool_arg("run_command", {"CommandLine": "MYSQL_PWD='foo pytest ' mysql"}), "")


if __name__ == "__main__":
    unittest.main()
