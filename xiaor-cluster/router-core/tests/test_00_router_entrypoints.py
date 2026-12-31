"""Offline checks for the Router's owner commands and model-facing tools."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# unittest discover -s .../router-core/tests adds only tests/ to sys.path.
# Load the staging tree first, just as running from router-core/ would.
CORE_DIR = Path(__file__).resolve().parents[1]
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

import alwayson
import evolve_client
import router_core


class RouterEntrypointTests(unittest.TestCase):
    def test_ack_tool_and_command_share_the_same_alert_log(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(router_core, "ROOT", Path(folder)):
            home = Path(folder)
            for key in ("old", "open"):
                evolve_client.emit_alert(home, "warning", "rollback", "部署检查", "待核实", alert_id=key)
            name = "ack_evolve_alert"
            self.assertIn(name, {tool["name"] for tool in router_core.TOOLS})
            self.assertNotIn(name, alwayson._READ_ONLY_TOOLS)
            reply = router_core.tool(None, name, {"alert_id": "old"}, "wechat", user_text="确认 old 已恢复")
            self.assertEqual(reply, {"ok": True, "acked": 1})
            self.assertEqual([a["id"] for a in evolve_client.unread_alerts(home)], ["open"])
            result = router_core._handle_message_body(None, "wechat-owner", "/evolve ack all", "wechat")
            self.assertIn("1 条", result)
            self.assertEqual(evolve_client.unread_alert_count(home), 0)

    def test_fallback_and_brief_model_defaults_and_silent_fallback(self):
        with patch.dict(os.environ), patch("alwayson.live_state", return_value=""), \
                patch("alwayson._read_clip", return_value=""), patch("alwayson.format_reviews_text", return_value=""), \
                patch("session_history.append"), patch("session_history.label_auto"), \
                patch("alwayson.subprocess.run") as run:
            os.environ.pop("ROUTER_BRIEF_GEMINI_MODEL", None)
            run.return_value = subprocess.CompletedProcess([], 0, stdout='{"ok":true,"text":" [SILENT] "}')
            reply = alwayson.fallback_chat_with_gemini(None, "chat", "检查", "", history_messages=[], persist=False)
            self.assertEqual(reply, "[SILENT]")
            run.return_value.stdout = '{"ok":true,"text":"{}"}'
            alwayson.structured_with_gemini("", {})
            os.environ["ROUTER_BRIEF_GEMINI_MODEL"] = "custom"
            alwayson.structured_with_gemini("", {})
            commands = [c.args[0] for c in run.call_args_list]
            self.assertEqual([cmd[cmd.index("--model") + 1] for cmd in commands],
                             ["gemini-helium-high", "gemini-helium-high", "custom"])
