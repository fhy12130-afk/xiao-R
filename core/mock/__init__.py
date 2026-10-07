"""Schema-valid mock payloads for v0.3 contract and front-end development."""
from __future__ import annotations

from typing import Any

from core.contracts import (
    ActionError,
    ActionRequest,
    ActionResult,
    APIError,
    Approval,
    Budget,
    CareDecision,
    Confirmation,
    ContextItem,
    Conversation,
    Event,
    MemoryItem,
    PluginGrant,
    PluginManifest,
    PluginPermissions,
    PluginRuntime,
    PluginTool,
    ProfileTrait,
    Reminder,
    Requester,
    Signal,
    Source,
    SourceRef,
    Spent,
    SubTaskResult,
    Task,
    TaskCost,
    TaskReportItem,
    ToolCall,
)
from core.contracts.models import Plan, SubTask, TaskReport

from .data import MOCK_DATA

MOCK_MODELS: dict[str, type[Any]] = {
    "Source": Source,
    "SourceRef": SourceRef,
    "Conversation": Conversation,
    "ContextItem": ContextItem,
    "MemoryItem": MemoryItem,
    "Reminder": Reminder,
    "CareDecision": CareDecision,
    "ActionRequest": ActionRequest,
    "ActionError": ActionError,
    "Confirmation": Confirmation,
    "ActionResult": ActionResult,
    "Approval": Approval,
    "Requester": Requester,
    "Budget": Budget,
    "Spent": Spent,
    "SubTaskResult": SubTaskResult,
    "Task": Task,
    "Plan": Plan,
    "SubTask": SubTask,
    "ToolCall": ToolCall,
    "TaskReport": TaskReport,
    "TaskReportItem": TaskReportItem,
    "TaskCost": TaskCost,
    "ProfileTrait": ProfileTrait,
    "Signal": Signal,
    "PluginManifest": PluginManifest,
    "PluginRuntime": PluginRuntime,
    "PluginPermissions": PluginPermissions,
    "PluginTool": PluginTool,
    "PluginGrant": PluginGrant,
    "Event": Event,
    "APIError": APIError,
}

# Short aliases kept for small scripts and notebooks that used the M0 mock
# naming convention.
MOCKS = MOCK_DATA


def validate_mocks() -> dict[str, Any]:
    """Validate and return every fixture keyed by contract model name."""

    return {name: MOCK_MODELS[name].model_validate(payload) for name, payload in MOCK_DATA.items()}


def get_mock(name: str) -> Any:
    """Return one validated mock by model name.

    ``KeyError`` is intentional for unknown names so CI catches a typo in a
    fixture reference rather than silently returning an arbitrary payload.
    """

    if name not in MOCK_MODELS:
        raise KeyError(f"Unknown contract mock: {name}")
    return MOCK_MODELS[name].model_validate(MOCK_DATA[name])


def validate_all() -> dict[str, Any]:
    """Alias for :func:`validate_mocks` used by CI smoke checks."""

    return validate_mocks()


__all__ = ["MOCKS", "MOCK_DATA", "MOCK_MODELS", "get_mock", "validate_all", "validate_mocks"]
