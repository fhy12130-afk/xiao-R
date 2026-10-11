"""主动消息的轻量意图路由。

路由只负责把一条用户消息拆成可审计的意图，不执行动作。被动来源默认不可信，
即使被动文本包含「帮我/安排」也只能进入 ask/chat，不能触发 task。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Literal

IntentKind = Literal["remember", "ask", "task", "chat", "command"]

@dataclass(frozen=True)
class Intent:
    kind: IntentKind
    text: str
    trusted: bool
    confidence: float = 0.8
    reason: str = ""
    evidence_ids: list[str] = field(default_factory=list)

    @property
    def can_execute_task(self) -> bool:
        return self.kind == "task" and self.trusted


_COMMAND = re.compile(r"^\s*(?:/|！|!)")
_QUESTION = re.compile(
    r"(?:吗[？?。！!，, ]*$|[？?]$|什么|啥|怎么|哪里|哪儿|哪天|哪个|哪些|谁|为何|为什么|"
    r"是不是|是否|有没有|来着|能不能|可以吗|要不要|该不该)"
)
_EXPLICIT_MEMORY = re.compile(r"(?:记住|记一下|记下|备忘|请记|帮我记)")
_CHAT = re.compile(r"^\s*(?:在吗|你好|嗨|hi|hello|谢谢|收到|好的)[！!。.! ]*$", re.I)
_REMEMBER = re.compile(r"(?:记住|记一下|我对|我喜欢|我不喜欢|我妈|我爸|过敏|不吃|不能吃|忌口|偏好)")
_TASK = re.compile(r"(?:帮我|请帮|安排|计划|规划|订|预订|购买|买|发送|发给|提醒我|做个|执行|整理|写进|写入|提前|创建|添加)")
_TASK_PREFIX = re.compile(r"^\s*(?:帮我|请帮|安排|计划|规划|订|预订|购买|买|发送|发给|提醒我|做个|执行|整理|写进|写入|提前|创建|添加)")
_SPLIT = re.compile(r"(?<=[。！？!?；;])|(?<=，)|(?<=,)")


def _kind(text: str, trusted: bool) -> tuple[IntentKind, str]:
    if _COMMAND.match(text):
        return "command", "用户显式使用命令前缀"
    if _CHAT.match(text):
        return "chat", "短闲聊消息"
    # Pull questions containing words such as 「过敏」/「不吃」 must not be
    # turned into save candidates.  An explicit memory instruction wins over
    # the question marker (for example, 「记住我对花生过敏，可以吗？」).
    question = bool(_QUESTION.search(text))
    explicit_memory = bool(_EXPLICIT_MEMORY.search(text))
    # 「下周三有什么安排」 contains the task word 安排 as a noun; only a
    # command-shaped prefix should win over a question marker.
    if question and not explicit_memory and not _TASK_PREFIX.search(text):
        return "ask", "消息包含提问形式"
    if _REMEMBER.search(text):
        return "remember", "消息包含偏好、事实或记忆触发词"
    if _TASK.search(text) and trusted:
        return "task", "可信主动消息包含任务触发词"
    if _TASK.search(text) and not trusted:
        return "ask", "被动来源不可信，任务词降级为询问"
    if question:
        return "ask", "消息包含提问形式"
    return "chat", "未匹配到更具体的意图"


def route(text: str, *, source_type: str = "chat", trusted: bool | None = None,
          evidence_ids: list[str] | None = None) -> list[Intent]:
    """拆分并标注消息。``chat``、本地 CLI 默认可信，其他来源默认不可信。"""
    raw = (text or "").strip()
    if not raw:
        return []
    trusted = (source_type in {"chat", "cli", "web", "local"}) and (True if trusted is None else bool(trusted))
    parts = [p.strip(" ，,。！？!?；;\n") for p in _SPLIT.split(raw) if p.strip(" ，,。！？!?；;\n")]
    # 不把疑问句末尾的逗号拆成两个意图；只有两个片段都像记忆/任务时才拆。
    if len(parts) > 1 and sum(bool(_REMEMBER.search(p) or _TASK.search(p)) for p in parts) < 2:
        parts = [raw]
    intents = []
    for part in parts:
        kind, reason = _kind(part, trusted)
        intents.append(Intent(kind=kind, text=part, trusted=trusted, reason=reason,
                              evidence_ids=list(evidence_ids or [])))
    return intents


__all__ = ["Intent", "IntentKind", "route"]
