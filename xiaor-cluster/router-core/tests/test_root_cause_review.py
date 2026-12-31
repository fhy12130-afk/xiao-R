"""Check the actual investigation prompts without calling a model or device."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import casebook
import router_core


class RootCauseReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        identity = self.root / "identity.md"
        identity.write_text("test", encoding="utf-8")
        (self.root / "workers").mkdir()
        for scope in (
            patch.dict(os.environ, XIAOR_HOME=tmp.name, ROUTER_BACKEND="gemini"),
            patch.multiple(router_core, ROOT=self.root, STATE=self.root, CONF=self.root,
                           PERSONA=identity, INSTRUCTIONS=identity),
            patch("router_core.stickers.prompt_block", return_value=""),
        ):
            scope.start()
            self.addCleanup(scope.stop)
        self.db = router_core.db()
        self.addCleanup(self.db.close)

    def assert_review(self, prompt):
        self.assertIn(casebook.ROOT_CAUSE_REVIEW, prompt)
        self.assertIn("必须先读取产生该日志的执行脚本源码", prompt)
        self.assertIn("核对触发日志的分支", prompt)
        self.assertIn("读取底层工具的原始状态字段", prompt)
        self.assertIn("按故障时段交叉验证", prompt)
        self.assertIn("排除其他合理解释后才能确认根因", prompt)
        self.assertIn("脚本逻辑或原始状态任一未核验", prompt)
        self.assertIn("环境猜测只能标为“待核实假设”", prompt)
        self.assertIn("严禁使用“实锤原因”或据此推进架构级替代方案", prompt)

    def test_background_investigation_with_only_repeated_status_logs(self):
        for status in ("OFFLINE", "disconnected"):
            with self.subTest(status=status), patch("alwayson.chat_with_gemini", return_value="待查") as chat:
                task = (f"自动续签日志连续 140 小时只显示 {status}，未读脚本和设备元数据。"
                        "能把两台设备不在同一局域网列为实锤原因，优先改用手机端续签吗？")
                router_core.ask(self.db, "self-126", task, "wechat", long=True)
                self.assertEqual(chat.call_args.kwargs["messages"][-1]["content"], task)
                prompt = chat.call_args.kwargs["sysmsg"]
                self.assertIn(status, prompt)
                self.assertIn("只读 tunnelState 还是主动唤醒隧道", prompt)
                self.assertIn("设备原始元数据中的最近连接时间", prompt)
                self.assert_review(prompt)

    def test_read_only_planning_and_fallback_keep_review(self):
        config = {"model": "offline", "token": "local" + "-only"}
        (self.root / "model.json").write_text(json.dumps(config), encoding="utf-8")
        question = "仅讨论方案与只读查询，日志报错，已查脚本但缺少原始状态，是否更换架构？"
        with patch.dict(os.environ, ROUTER_BACKEND="claude"), \
                patch("session_history.model_request", side_effect=OSError("offline")) as request, \
                patch("alwayson.fallback_chat_with_gemini", return_value="待查") as fallback:
            router_core.ask(self.db, "planning", question, "terminal")
        self.assert_review(request.call_args.args[2]["system"])
        self.assert_review(fallback.call_args.args[3])

    def test_resumed_plan_keeps_review_when_only_metadata_is_available(self):
        payload = {"sid": "plan", "origin": "terminal", "turn_id": 0, "choice": "A",
                   "offer": "设备状态 disconnected，未读脚本。A：分析原因和方案 B：稍后再查"}
        with patch("alwayson.chat_with_gemini", return_value="待查") as chat:
            router_core._resume_confirmation(self.db, 1, payload)
        self.assert_review(chat.call_args.kwargs["sysmsg"])
