"""Pydantic implementation of the AI background secretary v0.3 contract.

The contract package is deliberately independent from :mod:`abs_lab.schema`.
The latter is the v0.2 runtime schema and remains the compatibility surface for
the existing application.  New code can import the models in this module
without changing any v0.2 behaviour.

The definitions mirror ``开发文档-v1/02-数据契约-M0v0.3.md``.  Small legacy
models (``Reminder``, ``CareDecision`` and the action models) are included as
well because v0.3 is an additive contract and these are still used by the
v0.2 core.
"""
# The project supports Python 3.10+, while the local smoke-test host is 3.9;
# Optional[...] keeps Pydantic 2 annotation evaluation working on both.
# ruff: noqa: UP045
from __future__ import annotations

from typing import Any, Generic, Literal, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field


class ContractModel(BaseModel):
    """Base model used by every v0.3 contract type.

    Failing on undeclared fields catches a producer/consumer contract drift at
    the boundary instead of silently dropping data.  ``populate_by_name`` is
    enabled for the few models that expose JSON-friendly aliases.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# ---------------------------------------------------------------------------
# Shared scalar types

Modality = Literal["text", "image", "audio", "video", "mixed"]
Trust = Literal["trusted", "untrusted"]
Author = Literal["self", "other", "system"]
MemoryKind = Literal["commitment", "preference", "fact"]
Sensitivity = Literal["normal", "sensitive"]
MemoryStatus = Literal["pending_confirm", "active", "paused", "done", "dismissed"]
Direction = Literal["i_promised", "entrusted_to_me", "appointment", "self"]
Recurrence = Literal["daily", "weekdays", "weekly", "monthly", "yearly"]
RiskLevel = Literal["low", "medium", "high", "critical"]
Outcome = Literal["silent", "ask", "suggest", "remind"]


# ---------------------------------------------------------------------------
# v0.1 context and action models (kept for additive compatibility)


class Source(ContractModel):
    type: str
    name: Optional[str] = None
    uri: Optional[str] = None


class SourceRef(ContractModel):
    type: str
    value: str


class Conversation(ContractModel):
    platform: str
    id: str
    title: Optional[str] = None


class ContextItem(ContractModel):
    """An original context record from an active or passive input source."""

    # v0.1 fields.  ``id`` and ``created_at`` may be filled by Core when an
    # adapter omits them, as specified by the frozen v0.1 contract.
    id: Optional[str] = None
    modality: Modality = "text"
    source: Source
    timestamp: str
    content: str
    structured_fields: dict[str, Any] = Field(default_factory=dict)
    source_ref: Optional[SourceRef] = None
    embedding_ref: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    created_at: Optional[str] = None

    # v0.3 additions. Defaults preserve the ability of a v0.1 producer to be
    # upgraded at the Core boundary while new producers can set them exactly.
    plugin_id: str = "builtin.chat"
    trust: Trust = "trusted"
    author: Author = "self"
    conversation: Optional[Conversation] = None
    retain_until: Optional[str] = None


class MemoryItem(ContractModel):
    """A memory or pending candidate (``status=pending_confirm``)."""

    # v0.2 fields retained verbatim.
    id: str
    handle: int
    kind: MemoryKind
    category: str
    title: str
    content: str
    obj: Optional[str] = None
    domains: list[str] = Field(default_factory=list)
    sensitivity: Sensitivity = "normal"
    status: MemoryStatus
    counterpart: Optional[str] = None
    direction: Optional[Direction] = None
    due_at: Optional[str] = None
    due_has_time: bool = False
    recurrence: Optional[Recurrence] = None
    source_context_id: str
    confidence: float = Field(ge=0.0, le=1.0)
    created_at: str
    updated_at: str
    confirmed_at: Optional[str] = None

    # v0.3 additions.
    origin: Literal["chat", "passive", "learning", "agent"] = "chat"
    plugin_id: Optional[str] = None
    reason: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    dedupe_key: str = ""
    updates_memory_id: Optional[str] = None
    expires_at: Optional[str] = None


# The v0.3 document names a pending-confirm memory a ``Candidate``.  It is a
# stateful view rather than a second wire structure, so keep one schema and a
# descriptive alias for callers that use the product terminology.
Candidate = MemoryItem


class Reminder(ContractModel):
    id: str
    memory_id: str
    kind: Literal["due", "followup", "snooze", "overdue"]
    fire_at: str
    status: Literal["scheduled", "fired", "done", "snoozed", "dismissed", "cancelled"]
    reason: str
    fired_at: Optional[str] = None


class CareDecision(ContractModel):
    id: str
    trigger: Literal["message", "reminder", "brief"]
    outcome: Outcome
    memory_ids: list[str]
    reason: str
    context_id: Optional[str] = None
    created_at: str
    reaction: Optional[str] = None


class ActionRequest(ContractModel):
    """The v0.1 action request; risk is always re-evaluated by Core."""

    action_id: Optional[str] = None
    action_type: str
    task_desc: str
    params: dict[str, Any] = Field(default_factory=dict)
    context_ids: list[str] = Field(default_factory=list)
    requested_by: dict[str, str] = Field(default_factory=lambda: {"type": "user", "id": "local"})
    risk_level: Optional[RiskLevel] = None
    requires_confirmation: Optional[bool] = None
    created_at: Optional[str] = None


class Confirmation(ContractModel):
    title: str
    message: str
    risk_level: RiskLevel


class ActionError(ContractModel):
    code: str
    message: str
    retryable: bool = False


class ActionResult(ContractModel):
    action_id: str
    status: Literal["completed", "requires_confirmation", "failed", "denied", "cancelled"]
    result: Optional[dict[str, Any]] = None
    confirmation: Optional[Confirmation] = None
    error: Optional[ActionError] = None
    log_ref: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


# ---------------------------------------------------------------------------
# v0.3 approval and agent execution models


class Requester(ContractModel):
    type: Literal["user", "engine", "agent", "plugin"]
    id: str


class Approval(ContractModel):
    id: str
    kind: Literal["save", "action", "plan", "profile"]
    title: str
    detail: str
    risk: RiskLevel
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)
    reversible: bool
    payload_ref: str
    presentation: Literal["inline", "inbox", "toast", "modal"]
    status: Literal["pending", "approved", "rejected", "expired", "edited"]
    requested_by: Requester
    created_at: str
    expires_at: Optional[str] = None
    resolved_at: Optional[str] = None


class Budget(ContractModel):
    usd: float = Field(ge=0.0)
    seconds: float = Field(ge=0.0)


class Spent(ContractModel):
    usd: float = Field(default=0.0, ge=0.0)
    seconds: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)


class SubTaskResult(ContractModel):
    summary: str
    sources: list[str] = Field(default_factory=list)


class SubTask(ContractModel):
    id: str
    goal: str
    depends_on: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    model_role: Literal["planner", "worker", "fast", "local"]
    success_check: str
    max_steps: int = Field(ge=1)
    tainted: bool = False
    status: Literal["waiting", "running", "done", "failed", "skipped"]
    result: Optional[SubTaskResult] = None


class Plan(ContractModel):
    summary: str
    subtasks: list[SubTask] = Field(default_factory=list)
    risk_ceiling: str
    est_usd: float = Field(ge=0.0)
    est_seconds: float = Field(ge=0.0)
    questions: Optional[list[str]] = None


class TaskReportItem(ContractModel):
    id: str
    summary: str


class TaskCost(ContractModel):
    usd: float = Field(ge=0.0)
    seconds: float = Field(ge=0.0)


class TaskReport(ContractModel):
    summary: str
    per_subtask: list[TaskReportItem] = Field(default_factory=list)
    actions_taken: list[str] = Field(default_factory=list)
    pending_approvals: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    cost: TaskCost


class Task(ContractModel):
    id: str
    request: str
    context_id: str
    complexity: Literal["S0", "S1", "S2", "S3", "clarify"]
    status: Literal["planning", "awaiting_approval", "running", "verifying", "done", "failed", "cancelled"]
    plan: Optional[Plan] = None
    report: Optional[TaskReport] = None
    budget: Budget
    spent: Spent = Field(default_factory=Spent)
    created_at: str
    updated_at: str


class ToolCall(ContractModel):
    id: str
    subtask_id: str
    tool: str
    args_digest: str
    risk: str
    approval_id: Optional[str] = None
    idempotency_key: str
    outcome: Literal["ok", "denied", "failed", "in_progress"]
    ms: float = Field(ge=0.0)


# ---------------------------------------------------------------------------
# v0.3 learning models

ProfileDomain = Literal[
    "schedule", "reminder", "communication", "food", "travel", "work",
    "people", "device", "shopping", "other",
]
ProfileOrigin = Literal["explicit", "inferred"]
ProfileStatus = Literal["proposed", "active", "paused", "rejected", "review"]
ProfileTarget = Literal["reminder_timing", "care", "style", "planner", "retrieval"]
SignalType = Literal[
    "reminder_reaction", "candidate_decision", "edit", "task_feedback",
    "device_event", "active_time", "reply_style", "source_rule",
]


class ProfileTrait(ContractModel):
    id: str
    domain: ProfileDomain
    key: str
    value: str
    statement: str
    origin: ProfileOrigin
    status: ProfileStatus
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_ids: list[str] = Field(default_factory=list)
    applies_to: list[ProfileTarget] = Field(default_factory=list)
    sensitive: bool
    first_seen: str
    last_seen: str
    half_life_days: float = Field(ge=0.0)


class Signal(ContractModel):
    id: str
    type: SignalType
    subject_id: Optional[str] = None
    value: str
    ts: str
    plugin_id: Optional[str] = None


# ---------------------------------------------------------------------------
# v0.3 plugin models


class PluginRuntime(ContractModel):
    type: Literal["stdio", "http"]
    command: Optional[list[str]] = None
    url: Optional[str] = None


class PluginPermissions(ContractModel):
    data_read: list[str] = Field(default_factory=list)
    data_write: list[str] = Field(default_factory=list)
    network: list[str] = Field(default_factory=list)
    secrets: list[str] = Field(default_factory=list)


class PluginTool(ContractModel):
    name: str
    category: str
    permissions: Optional[PluginPermissions] = None


class PluginManifest(ContractModel):
    id: str
    name: str
    version: str
    kind: list[Literal["source", "capability", "channel"]] = Field(default_factory=list)
    runtime: PluginRuntime
    permissions: PluginPermissions
    tools: Optional[list[PluginTool]] = None
    config_schema: dict[str, Any] = Field(default_factory=dict)
    retention_days: Optional[int] = Field(default=None, ge=0)
    homepage: Optional[str] = None
    sha256: Optional[str] = None


class PluginGrant(ContractModel):
    plugin_id: str
    manifest_sha256: str
    granted: dict[str, Any] = Field(default_factory=dict)
    granted_at: str
    revoked_at: Optional[str] = None


# ---------------------------------------------------------------------------
# v0.3 events and API envelope helpers


EventType = Literal[
    "candidate.created", "candidate.resolved", "approval.requested",
    "approval.resolved", "reminder.fired", "surface.created", "task.updated",
    "subtask.updated", "task.report", "profile.proposed", "plugin.health",
    "memory.changed",
]


class Event(ContractModel):
    event_id: str
    type: EventType
    created_at: str
    payload: dict[str, Any] = Field(default_factory=dict)
    sensitive: bool = False


class APIError(ContractModel):
    code: str
    message: str
    retryable: bool = False


T = TypeVar("T")


class APIEnvelope(ContractModel, Generic[T]):
    ok: bool
    data: Optional[T] = None
    error: Optional[APIError] = None
    request_id: str


__all__ = [
    "APIEnvelope",
    "APIError",
    "ActionError",
    "ActionRequest",
    "ActionResult",
    "Approval",
    "Author",
    "Budget",
    "Candidate",
    "CareDecision",
    "Confirmation",
    "ContextItem",
    "Conversation",
    "Direction",
    "Event",
    "EventType",
    "MemoryItem",
    "MemoryKind",
    "MemoryStatus",
    "Modality",
    "Outcome",
    "Plan",
    "PluginGrant",
    "PluginManifest",
    "PluginPermissions",
    "PluginRuntime",
    "PluginTool",
    "ProfileTrait",
    "Recurrence",
    "Reminder",
    "Requester",
    "RiskLevel",
    "Signal",
    "Source",
    "SourceRef",
    "Spent",
    "SubTask",
    "SubTaskResult",
    "Task",
    "TaskCost",
    "TaskReport",
    "TaskReportItem",
    "ToolCall",
    "Trust",
]
