"""Offline Router report constraints, including the WeChat self-task boundary."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import alwayson
import person_store
import router_core
import router_memory


RULE = "不汇报后台开发过程，只报测试上线后的最终结果"
QUOTE = ("然后你后台开发的过程什么的都没必要跟我汇报什么的，写代码主要用codex就好，"
         "然后最终结果测试完上线之后再统一汇报即可")
DETAILS = ("本地源码分支 deploy/v0.2.32-shop 提交 daf77708c，Mac 端 Go 1.27.5 默认编译、"
           "handler 全量单测、新增 14 组改写测试，蓝绿切到 172.18.0.10；"
           "备份 /srv/shop/config.bak.20261225-pre-rnone2med，b7436d6。")
DRAFT = ("商城搜索已通过测试并上线。" + DETAILS +
         "只影响商品搜索，订单不受影响。你无需操作，必要时可回滚。")
SUMMARY = "商城搜索已通过测试并上线。只影响商品搜索。订单不受影响。你无需操作。必要时可回滚。"


class DevelopmentReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "workspace"
        identity = self.root / "identity.md"
        identity.write_text("test", encoding="utf-8")
        for scope in (
            patch.multiple(router_core, ROOT=self.root, STATE=self.root, CONF=self.root,
                           PERSONA=identity, INSTRUCTIONS=identity),
            patch.dict(os.environ, ROUTER_BACKEND="gemini"),
            patch("router_core.xc.load_config", return_value={"paths": {"workspace": str(self.workspace)}}),
            patch("router_core.xc.list_mounted_skills", return_value=[]),
            patch("router_core.stickers.prompt_block", return_value=""),
            patch("router_core.workers", return_value=[]),
            patch("session_history.recent_wechat", return_value=[]),
        ):
            scope.start()
            self.addCleanup(scope.stop)
        self.db = router_core.db()
        self.addCleanup(self.db.close)

    def enable(self):
        row = person_store.record_observation(self.root, "wechat", RULE, explicit=True,
                                              category="表达习惯", source_text=QUOTE)
        self.assertEqual(row["development_report_style"], "results_only")
        self.assertEqual(person_store.read_development_report_style(self.root), "results_only")

    def assert_prompt(self, prompt):
        for phrase in ("不汇报后台开发过程", "测试、上线", "业务结果", "影响范围", "用户操作",
                       "可回滚", "分支名", "commit", "编译环境", "单测", ".bak", "内网 IP", "工作区笔记"):
            self.assertIn(phrase, prompt)
        self.assertNotIn(QUOTE, prompt)

    def test_selftask_prompt_saved_turn_and_push_use_only_outcome(self):
        self.enable()
        router_core.tool(self.db, "self_task", {"task": "修复商城搜索"}, "wechat", "owner", "修复商城搜索")
        saved = []

        def generate(c, sid, text, origin, **kwargs):
            reply = alwayson.guard_stalled_reply("[URGENT] " + DRAFT, None, generated=True)
            saved.append(reply)
            return reply

        with patch("alwayson.chat_with_gemini", side_effect=generate) as chat, \
                patch("alwayson.queue_or_push") as push, patch("builtins.print"):
            self.assertEqual(router_core.run_selfrun(self.db, 1), "done")
        self.assert_prompt(chat.call_args.kwargs["sysmsg"])
        self.assertNotIn("结果放在哪", chat.call_args.args[2])
        self.assertEqual(saved, ["[URGENT] " + SUMMARY])
        push.assert_called_once_with(self.db, SUMMARY, urgent=True, selftask=True)
        note, = (self.workspace / "notes").glob("*.md")
        self.assertIn(DETAILS, note.read_text(encoding="utf-8"))

    def test_callback_also_checks_unfiltered_drafts_and_respects_silence(self):
        self.enable()
        for _ in range(2):
            router_core.tool(self.db, "self_task", {"task": "更新搜索"}, "wechat", "owner", "更新搜索")
        with patch("router_core.ask", side_effect=[DRAFT, "[SILENT] " + DETAILS]), \
                patch("alwayson.queue_or_push") as push, patch("builtins.print"):
            for tid in (1, 2):
                self.assertEqual(router_core.run_selfrun(self.db, tid), "done")
        push.assert_called_once_with(self.db, SUMMARY, urgent=False, selftask=True)

    def test_wechat_claude_and_read_only_fallback(self):
        self.enable()
        (self.root / "model.json").write_text(json.dumps({"model": "offline", "token": "local" + "-only"}))
        result = {"content": [{"type": "text", "text": DRAFT}]}
        with patch.dict(os.environ, ROUTER_BACKEND="claude"), \
                patch("session_history.model_request", side_effect=[result, OSError("offline")]) as request, \
                patch("alwayson.fallback_chat_with_gemini", return_value=DRAFT) as fallback:
            for sid in ("primary", "fallback"):
                reply = router_core.ask(self.db, sid, "汇报后台任务", "wechat")
                self.assertEqual(reply, SUMMARY)
                self.assertEqual(alwayson.fetch_turns(self.db, sid)[-1][1], SUMMARY)
                self.assert_prompt(request.call_args.args[2]["system"])
            self.assert_prompt(fallback.call_args.args[3])

    def test_live_rules_are_unranked_and_follow_revision_and_deletion(self):
        rule = "长期沟通习惯。" * 20 + QUOTE
        router_memory.write(self.db, rule, "wechat", "owner", QUOTE)
        for index in range(15):
            router_memory.write(self.db, f"禁止事项 {index}", "wechat", "owner", "其他")
        self.assert_prompt(router_memory.development_report_prompt(self.db, self.root))
        router_memory.write(self.db, "恢复汇报开发过程", "wechat", "owner", "恢复", 1, rule)
        self.assertEqual(router_memory.development_report_prompt(self.db, self.root), "")
        router_memory.write(self.db, RULE, "wechat", "owner", RULE, 1, "恢复汇报开发过程")
        self.assert_prompt(router_memory.development_report_prompt(self.db, self.root))
        router_memory.remove(self.db, 1, RULE)
        self.assertEqual(router_memory.development_report_prompt(self.db, self.root), "")

    def test_no_opt_in_veto_and_ordinary_questions(self):
        person_store.record_observation(self.root, "wechat", "后台开发只报结果", source_text="今天什么天气？")
        with patch("alwayson.chat_with_gemini", return_value=DRAFT) as chat:
            self.assertEqual(router_core.ask(self.db, "a", "汇报进展", "wechat"), DRAFT)
            self.assertNotIn("后台开发汇报硬性约束", chat.call_args.kwargs["sysmsg"])
            self.enable()
            chat.return_value = "git branch 用于管理分支。"
            self.assertEqual(router_core.ask(self.db, "b", "分支是什么？", "wechat"), chat.return_value)
            self.assert_prompt(chat.call_args.kwargs["sysmsg"])
            person_store.veto_entry(self.root, RULE)
            chat.return_value = DRAFT
            self.assertEqual(router_core.ask(self.db, "c", "汇报进展", "wechat"), DRAFT)
        self.assertFalse(self.workspace.exists())

    def test_failed_or_unconfirmed_release_and_unwritable_notes(self):
        self.workspace.touch()
        with patch("sys.stderr"):
            failure = router_core._development_report(
                "更新未上线，旧版仍可用。请确认维护时间。" + DETAILS, workspace=self.workspace, background=True)
            unknown = router_core._development_report(DETAILS, workspace=self.workspace, background=True)
        self.assertEqual(failure, "更新未上线。旧版仍可用。请确认维护时间。")
        self.assertEqual(unknown, "最终结果尚待核实。")

    def test_inline_details_keep_action_and_rollback_and_redact_notes(self):
        draft = ("支付已上线（分支 feature/pay，commit ABCD123）。仅影响新订单，"
                 "请刷新页面。可回滚至 /srv/pay.bak。容器 10.0.0.4，192.168.1.10。"
                 "编译记录 curl " + "-u demo:PrivateFixture")
        reply = router_core._development_report(draft, workspace=self.workspace, background=True)
        self.assertEqual(reply, "支付已上线。仅影响新订单。请刷新页面。可回滚。")
        note, = (self.workspace / "notes").glob("*.md")
        content = note.read_text(encoding="utf-8")
        self.assertIn("feature/pay", content)
        self.assertNotIn("PrivateFixture", content)

    def test_report_excerpts_are_checked_after_readback(self):
        self.enable()

        def generate(*args, **kwargs):
            return alwayson.guard_stalled_reply("商城已上线。", None, generated=True)

        with patch("alwayson.chat_with_gemini", side_effect=generate), \
                patch("router_core._referenced_reports", return_value=[("E7", "延迟 12ms git commit 1bcdef9")]):
            reply = router_core.ask(self.db, "owner", "汇报后台任务的延迟", "wechat")
        self.assertEqual(reply, "商城已上线。")
        note, = (self.workspace / "notes").glob("*.md")
        self.assertIn("1bcdef9", note.read_text(encoding="utf-8"))
