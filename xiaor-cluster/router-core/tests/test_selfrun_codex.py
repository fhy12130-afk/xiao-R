"""Exercise the timer boundary without starting services, agents or network clients."""
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import alwayson
import router_core


class CodexSelfrunTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        alwayson.initialize(self.db)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for scope in (
            patch.dict(os.environ, XIAOR_HOME=tmp.name),
            patch.object(router_core, "STATE", Path(tmp.name) / "router/state"),
            patch.object(alwayson.xc, "load_config", return_value={"identity": {"timezone": "UTC"}}),
            patch.object(alwayson, "owner_callname", return_value="主人"),
            patch.object(alwayson, "_quiet_now", return_value=True),
            patch.object(alwayson, "flush_pending"),
            patch.object(router_core.memory, "development_report_prompt", return_value="仅报结果"),
            patch("builtins.print"),
        ):
            scope.start()
            self.addCleanup(scope.stop)

    def schedule(self, kind, note, source=""):
        if kind == "self":
            args = {"when": "+20m", "kind": kind, "note": note}
            return router_core.tool(self.db, "set_timer", args, "wechat", "owner", source)["id"]
        router_core.tool(self.db, "self_task", {"task": note}, "wechat", "owner", source)
        return self.db.execute("select max(id) from router_timers").fetchone()[0]

    def fire(self, error=None):
        with self.db:
            self.db.execute("update router_timers set due_at=0 where status='open'")
        with patch("subprocess.run", side_effect=error) as launch:
            alwayson.fire_due_timers(self.db, Mock())
        return [call.args[0] for call in launch.call_args_list]

    def test_alarm_and_chat_forward_the_same_environment_by_name(self):
        proxy = "http://" + "u" + ":" + "p" + "@proxy.invalid:3128"
        env = {"HTTPS_PROXY": proxy, "http_proxy": proxy, "all_proxy": proxy,
               "NO_PROXY": "localhost", "XDG_RUNTIME_DIR": "/run/user/123",
               "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/123/bus"}
        ids = [self.schedule(kind, "交给 Codex 写代码") for kind in ("self", "selftask")]
        with patch.dict(os.environ, env, UNRELATED_VALUE="unrelated"):
            commands = self.fire()
        self.assertCountEqual([cmd[-1] for cmd in commands], list(map(str, ids)))
        for cmd in commands:
            self.assertEqual(cmd[:2], ["systemd-run", "--user"])
            self.assertEqual(cmd[-2], "selfrun")
            for key in env:
                self.assertIn("--setenv=" + key, cmd)
            self.assertNotIn(proxy, str(cmd))
            self.assertNotIn("UNRELATED_VALUE", str(cmd))

    def test_service_launch_timeout_reports_uncertainty_and_keeps_the_owner_binding(self):
        tid = self.schedule("self", "实现页面", "请交给 Codex")
        commands = self.fire(subprocess.TimeoutExpired("systemd-run", 20))
        self.assertEqual(len(commands), 1)
        self.assertEqual(self.db.execute("select status from router_timers").fetchone()[0], "failed")
        self.assertEqual(router_core.setting(self.db, f"selftask_source_quote:{tid}"), "请交给 Codex")
        message, = self.db.execute("select text from pending_messages").fetchone()
        self.assertIn("环境阻塞", message)
        self.assertIn("无法确认", message)
        self.assertNotIn("未消耗", message)

    def test_restricted_alarm_reports_both_failures_without_dispatch_or_self_writing(self):
        tid = self.schedule("self", "落实健康方案 P0/P1", "可以用Codex做")
        self.assertEqual(len(self.fire()), 1)
        errors = [subprocess.TimeoutExpired("curl", 6), PermissionError("private host detail")]
        with patch("subprocess.run", side_effect=errors) as run, \
                patch.object(router_core, "ask", return_value="已经写完测通") as ask:
            self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
        ask.assert_not_called()
        self.assertEqual(run.call_count, 2)
        network, host = run.call_args_list
        self.assertEqual(network.args[0][:3], ("curl", "-q", "--head"))
        # An origin 403/405/429 is a completed HTTPS exchange. Only transport
        # failures should make this HEAD request return a nonzero exit code.
        for flag in ("--fail", "--fail-with-body", "-f"):
            self.assertNotIn(flag, network.args[0])
        self.assertTrue(network.args[0][-1].startswith("https://chatgpt.com/"))
        self.assertEqual(host.args[0][:3], ("systemctl", "--user", "show"))
        for probe in (network, host):
            self.assertLessEqual(probe.kwargs["timeout"], 6)
            self.assertEqual(probe.kwargs["stderr"], subprocess.DEVNULL)
            self.assertNotIn("codex-task", str(probe))
        self.assertEqual(self.db.execute("select status from router_timers").fetchone()[0], "failed")
        self.assertEqual(router_core.setting(self.db, f"selftask_source_quote:{tid}"), "")
        message, = self.db.execute("select text from pending_messages where status='pending'").fetchone()
        for phrase in (f"T{tid}", "环境阻塞", "网络或代理", "宿主机", "未向 Codex 派工", "未消耗", "未完成"):
            self.assertIn(phrase, message)
        for phrase in ("private host detail", "写完测通", "[SILENT]"):
            self.assertNotIn(phrase, message)

    def test_either_unreachable_proxy_or_invisible_host_blocks_chat_task(self):
        cases = [((code, 0), "网络或代理") for code in (5, 6, 7, 28, 35, 56, 60)]
        for codes, reason in cases + [((0, 1), "宿主机")]:
            with self.subTest(codes=codes):
                tid = self.schedule("selftask", "开发页面", "交由 CODEX 实现")
                results = [subprocess.CompletedProcess([], code) for code in codes]
                with patch("subprocess.run", side_effect=results) as run, patch("router_core.ask") as ask:
                    self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
                ask.assert_not_called()
                self.assertEqual(run.call_count, 2)
                message, = self.db.execute("select text from pending_messages join pending_selftasks "
                                           "on id=message_id order by id desc limit 1").fetchone()
                self.assertIn(reason, message)
                self.assertIn(f"T{tid}", message)

    def test_success_probes_before_dispatch_and_keeps_codex_requirement(self):
        for kind, note in (("self", "交给 Codex 写代码，若预检失败禁止调用 Codex"),
                           ("self", "交给 Codex 写代码，预检失败禁止调用 Codex"),
                           ("selftask", "用 Codex 写 P0 和 P1")):
            with self.subTest(kind=kind, note=note):
                tid = self.schedule(kind, note, "请落实健康方案")
                order = []

                def probe(cmd, **kwargs):
                    order.append(cmd[0])
                    return subprocess.CompletedProcess(cmd, 0)

                def dispatch(db, sid, text, origin, **kwargs):
                    order.append("ask")
                    return "已收到 Codex 回执"

                with patch("subprocess.run", side_effect=probe), patch("router_core.ask", side_effect=dispatch) as ask:
                    self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
                self.assertEqual(order, ["curl", "systemctl", "ask"])
                self.assertTrue(ask.call_args.kwargs["long"])
                prompt = ask.call_args.args[2]
                self.assertNotIn("禁止向 Codex 派工", prompt)
                for phrase in ("指定 Codex", "实际执行终端", "排查并回报", "禁止静默自写替代", "宣称写完测通"):
                    self.assertIn(phrase, prompt)

    def test_guarded_delegation_still_blocks_on_failed_preflight(self):
        guarded = "若预检失败，禁止调用 Codex。通过后交由本机的 Codex 实现。"
        tid = self.schedule("self", "实现健康方案", guarded)
        self.assertEqual(len(self.fire()), 1)
        with patch("subprocess.run", side_effect=[subprocess.CompletedProcess([], code) for code in (56, 0)]) as run, \
                patch("router_core.ask") as ask:
            self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["curl", "systemctl"])
        ask.assert_not_called()
        message, = self.db.execute("select text from pending_messages").fetchone()
        self.assertIn("未消耗 Codex 额度", message)

    def test_mac_codex_does_not_select_or_veto_local_codex(self):
        for note in ("用 mac-codex 写代码", "mac-codex 实现", "不要用 mac-codex 写代码"):
            with self.subTest(note=note), patch("subprocess.run") as run, \
                    patch("router_core.ask", return_value="[SILENT]") as ask:
                tid = self.schedule("self", note)
                self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
                run.assert_not_called()
                prompt = ask.call_args.args[2]
                self.assertNotIn("指定 Codex", prompt)
                self.assertNotIn("禁止向 Codex 派工", prompt)

    def test_owner_veto_overrides_generated_delegation(self):
        for source in ("不要交由 Codex", "不要委托 Codex", "别派给 Codex", "不要指定 Codex",
                       "不要用本机 Codex", "不要用本机的 Codex 写代码", "不要通过 Codex",
                       "don't delegate to codex", "do not ask Codex", "用 Codex 写代码。算了，禁止调用 Codex",
                       "上次预检失败，不要用 Codex"):
            with self.subTest(source=source), patch("subprocess.run") as run, \
                    patch("router_core.ask", return_value="[SILENT]") as ask:
                tid = self.schedule("self", "交由 Codex 实现", source)
                self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
                run.assert_not_called()
                self.assertIn("禁止向 Codex 派工", ask.call_args.args[2])

    def test_unrelated_tasks_and_status_queries_do_not_probe(self):
        with patch("subprocess.run") as run, patch("router_core.ask", return_value="[SILENT]") as ask:
            for note in ("查一下巡检进度", "不要用 Codex 写代码", "用 codex-task status 查询额度"):
                tid = self.schedule("self", note)
                self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
            tid = self.schedule("self", "用 Codex 写代码", "不要使用 Codex")
            self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
            self.assertIn("禁止向 Codex 派工", ask.call_args.args[2])
        run.assert_not_called()
        self.assertEqual(ask.call_count, 4)

    def test_deferred_alarm_rechecks_before_attempting_again(self):
        tid = self.schedule("self", "实现健康方案", "请交给 Codex")
        ready = subprocess.CompletedProcess([], 0)
        probes = [ready, ready, FileNotFoundError(), ready]
        with patch("subprocess.run", side_effect=probes) as run, \
                patch("router_core.ask", side_effect=RuntimeError("gemini chat hop0 busy: test")) as ask:
            self.assertEqual(router_core.run_selfrun(self.db, tid), "deferred")
            self.assertEqual(router_core.setting(self.db, f"selftask_source_quote:{tid}"), "请交给 Codex")
            self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
        ask.assert_called_once()
        self.assertEqual(run.call_count, 4)
        self.assertEqual(router_core.setting(self.db, f"selfrun-retry:{tid}"), "")

    def test_restriction_in_native_terminal_or_silence_cannot_be_reported_as_success(self):
        for draft in ("环境阻塞，路由发现失败，已自行写完测通", "**环境阻塞**，已自行写完测通",
                      "【环境阻塞】已自行写完测通", "### **环境阻塞**\n已自行写完测通", "[SILENT]"):
            with self.subTest(draft=draft):
                tid = self.schedule("self", "Codex 实现健康方案")
                with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)), \
                        patch("router_core.ask", return_value=draft):
                    self.assertEqual(router_core.run_selfrun(self.db, tid), "failed")
                message, = self.db.execute("select text from pending_messages order by id desc limit 1").fetchone()
                self.assertIn(f"T{tid}", message)
                self.assertIn("排查", message)
                self.assertNotIn("写完测通", message)
                self.assertNotIn("[SILENT]", message)

    def test_generated_alarm_prompt_is_not_bound_as_owner_evidence(self):
        timer = router_core.tool(self.db, "set_timer", {"when": "+20m", "kind": "self", "note": "核对结果"},
                                 "wechat", "self-8", "系统任务书里要求用 Codex 写代码")
        self.assertEqual(router_core.setting(self.db, f"selftask_source_quote:{timer['id']}"), "")
