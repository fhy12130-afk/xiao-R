"""数据契约。

ContextItem / ActionRequest / ActionResult 沿用 M0 v0.1 冻结版的字段。
MemoryItem / Reminder / CareDecision 是 v0.2 新增的契约，已并入 v0.3，
见 docs/契约-v0.3-冻结记录.md 和 core/contracts/。
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

Modality = Literal["text", "image", "audio", "video", "mixed"]
MemoryKind = Literal["commitment", "preference", "fact"]
Sensitivity = Literal["normal", "sensitive"]
MemoryStatus = Literal["pending_confirm", "active", "paused", "done", "dismissed"]
Direction = Literal["i_promised", "entrusted_to_me", "appointment", "self"]
RiskLevel = Literal["low", "medium", "high", "critical"]
Outcome = Literal["silent", "ask", "suggest", "remind"]
Recurrence = Literal["daily", "weekdays", "weekly", "monthly", "yearly"]
# 类别：承诺 i_promised / entrusted / appointment / todo / reminder；
# 偏好（用户本人）allergy / diet / like / dislike / habit / communication；
# 事实 person_date / note / person_pref（别人的偏好或忌口）/ person_info（关于别人的事实）


class Source(BaseModel):
    type: str
    name: Optional[str] = None
    uri: Optional[str] = None


class SourceRef(BaseModel):
    type: str
    value: str


class ContextItem(BaseModel):
    """M0 v0.1：系统收到的一条原始上下文（一条聊天消息、一个日历事件……）。"""
    id: Optional[str] = None
    modality: Modality = "text"
    source: Source
    timestamp: str
    content: str
    structured_fields: dict[str, Any] = Field(default_factory=dict)
    source_ref: Optional[SourceRef] = None
    embedding_ref: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    confidence: float = 1.0
    created_at: Optional[str] = None


class MemoryItem(BaseModel):
    """v0.2 新增：用户确认过的一条记忆，出处指回 ContextItem。"""
    id: str
    handle: int  # 给人用的短编号，聊天里写 #3
    kind: MemoryKind
    category: str
    title: str
    content: str
    obj: Optional[str] = None  # 偏好或约束指向的具体对象，例如过敏原「芝麻」
    domains: list[str] = Field(default_factory=list)
    sensitivity: Sensitivity = "normal"
    status: MemoryStatus
    counterpart: Optional[str] = None
    direction: Optional[Direction] = None
    due_at: Optional[str] = None
    due_has_time: bool = False
    recurrence: Optional[Recurrence] = None
    source_context_id: str
    confidence: float
    created_at: str
    updated_at: str
    confirmed_at: Optional[str] = None


class Reminder(BaseModel):
    id: str
    memory_id: str
    kind: Literal["due", "followup", "snooze", "overdue"]
    fire_at: str
    status: Literal["scheduled", "fired", "done", "snoozed", "dismissed", "cancelled"]
    reason: str
    fired_at: Optional[str] = None


class CareDecision(BaseModel):
    """v0.2 新增：每一次「要不要开口」的判断，以及用户的反应。"""
    id: str
    trigger: Literal["message", "reminder", "brief"]
    outcome: Outcome
    memory_ids: list[str]
    reason: str
    context_id: Optional[str] = None
    created_at: str
    reaction: Optional[str] = None


class ActionRequest(BaseModel):
    """M0 v0.1。risk_level 由内核策略表决定，调用方传进来的值会被忽略。"""
    action_type: str
    task_desc: str
    params: dict[str, Any] = Field(default_factory=dict)
    context_ids: list[str] = Field(default_factory=list)
    requested_by: dict[str, str] = Field(default_factory=lambda: {"type": "user", "id": "local"})
