"""OpenAPI/JSON Schema export helpers for the v0.3 contract.

The contract package does not require FastAPI at import time.  This keeps
schema generation usable from CI and from the front-end type generation step
even when the running Core is not started.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .models import (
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
    Plan,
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
    SubTask,
    SubTaskResult,
    Task,
    TaskCost,
    TaskReport,
    TaskReportItem,
    ToolCall,
)

CONTRACT_MODELS = {
    model.__name__: model
    for model in (
        Source, SourceRef, Conversation, ContextItem, MemoryItem, Reminder,
        CareDecision, ActionRequest, ActionError, Confirmation, ActionResult,
        Requester, Approval, Budget, Spent, SubTaskResult, SubTask, Plan,
        TaskReportItem, TaskCost, TaskReport, Task, ToolCall, ProfileTrait,
        Signal, PluginRuntime, PluginPermissions, PluginTool, PluginManifest,
        PluginGrant, Event, APIError,
    )
}


def export_json_schema() -> dict[str, Any]:
    """Return all model definitions in one JSON Schema document.

    Pydantic's ``$defs`` references are shared by all top-level definitions,
    avoiding duplicated nested structures in generated clients.
    """

    definitions: dict[str, Any] = {}
    for name, model in CONTRACT_MODELS.items():
        schema = model.model_json_schema(ref_template="#/$defs/{model}")
        definitions[name] = schema

    # Keep a stable top-level shape for tooling.  Each model still has its
    # own complete schema, including nested definitions, so this is also valid
    # input for validators that do not resolve sibling references.
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://abs.local/contracts/v0.3.schema.json",
        "title": "AI Background Secretary v0.3 contracts",
        "type": "object",
        "properties": {
            name: {"$ref": f"#/$defs/{name}"} for name in CONTRACT_MODELS
        },
        "additionalProperties": False,
        "$defs": definitions,
    }


def export_openapi() -> dict[str, Any]:
    """Return a minimal OpenAPI 3.1 document for contract consumers."""

    schemas: dict[str, Any] = {}
    for name, model in CONTRACT_MODELS.items():
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        schemas[name] = schema
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "AI Background Secretary contract",
            "version": "0.3.0",
            "description": "Machine-readable M0 v0.3 data contract.",
        },
        "paths": {},
        "components": {"schemas": schemas},
    }


def write_openapi(path: str | Path) -> Path:
    """Write a formatted OpenAPI file and return its resolved path."""

    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(export_openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Export abs-lab v0.3 OpenAPI schema")
    parser.add_argument("output", nargs="?", default="openapi.json")
    args = parser.parse_args()
    write_openapi(args.output)


if __name__ == "__main__":  # pragma: no cover - exercised by the CLI
    main()
