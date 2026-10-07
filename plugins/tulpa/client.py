"""Tulpa 只读适配器的可测试协议实现。真实 MCP transport 由宿主注入。"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from typing import Any, Callable

READ_TOOLS = {"get_data_status", "get_my_identity", "list_conversations", "get_messages_since", "get_context", "search_messages"}
WRITE_TOOLS = {"send_qq_message", "manage_qq_group", "start_chat_session"}


class TulpaError(RuntimeError):
    pass


class TulpaPermissionError(TulpaError):
    pass


@dataclass
class TulpaStatus:
    status: str = "stopped"
    last_error: str | None = None
    calls: int = 0


class TulpaClient:
    def __init__(self, transport: Callable[[str, dict[str, Any]], Any], *, conversation_ids: list[str],
                 platform: str = "qq", max_calls_per_minute: int = 120):
        if not conversation_ids:
            raise ValueError("Tulpa 必须明确选择至少一个会话，不能选择全部会话")
        self.transport = transport
        self.conversation_ids = set(conversation_ids)
        self.platform = platform
        self.max_calls = max_calls_per_minute
        self.calls: deque[float] = deque()
        self.status = TulpaStatus()
        self.identity: str | None = None

    def _call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        if tool not in READ_TOOLS:
            raise TulpaPermissionError("Tulpa 插件只允许只读工具；请在 Tulpa 里撤销发送和群管理权限后重新连接")
        now = monotonic()
        while self.calls and now - self.calls[0] >= 60:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls:
            raise TulpaError("Tulpa 请求达到每分钟限额，请稍后再试")
        self.calls.append(now)
        self.status.calls += 1
        return self.transport(tool, args or {})

    def start(self, available_tools: list[str] | None = None) -> TulpaStatus:
        names = set(available_tools or self._call("get_data_status").get("tools", []))
        forbidden = names & WRITE_TOOLS
        if forbidden:
            self.status.status = "rejected"
            raise TulpaPermissionError("请在 Tulpa 里撤销发送和群管理权限后重新连接")
        self.identity = str(self._call("get_my_identity").get("id"))
        self.status.status = "running"
        return self.status

    def poll(self, cursor: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if self.status.status != "running":
            self.start()
        cursor = cursor or {}
        messages: list[dict[str, Any]] = []
        next_cursor = dict(cursor)
        for conversation_id in sorted(self.conversation_ids):
            offset = cursor.get(conversation_id, {}).get("next_offset", 0) if isinstance(cursor.get(conversation_id), dict) else 0
            result = self._call("get_messages_since", {"conversation_id": conversation_id, "offset": offset,
                                                          "snapshot_max_id": cursor.get(conversation_id, {}).get("snapshot_max_id") if isinstance(cursor.get(conversation_id), dict) else None})
            for message in result.get("messages", []):
                if str(message.get("author_id")) != self.identity:
                    continue
                value = str(message.get("id"))
                timestamp = message.get("timestamp") or datetime.now(timezone.utc).isoformat()
                messages.append({"source": {"type": "tulpa", "name": self.platform}, "timestamp": timestamp,
                                 "content": str(message.get("content", "")),
                                 "source_ref": {"type": "tulpa_message", "value": value},
                                 "plugin_id": f"tulpa.{self.platform}", "trust": "untrusted", "author": "self",
                                 "conversation": {"platform": self.platform, "id": conversation_id},
                                 "structured_fields": {"message_id": value}})
            next_cursor[conversation_id] = {"snapshot_max_id": result.get("snapshot_max_id"),
                                            "next_offset": result.get("next_offset", offset)}
        return messages, next_cursor


__all__ = ["TulpaClient", "TulpaError", "TulpaPermissionError"]
