"""Web 接口：提醒推送、简报、统计、审计、设置、数据导出与清空、Obsidian 同步、M0 兼容接口。"""
from __future__ import annotations

from typing import Literal, Optional
import os

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from . import __version__, commands, insights, persona, render
from .config import config_file
from .privacy import HIDDEN_TEXT, HIDDEN_TITLE, contains_secret
from .policy import RISK
from .routes_memory import redact_text
from .schema import ActionRequest, ContextItem


class SettingsPatch(BaseModel):
    proactivity: Optional[str] = None
    persona: Optional[str] = None
    channel_private: Optional[bool] = None
    llm_share_sensitive: Optional[bool] = None


class RolePatch(BaseModel):
    """One model role.  Typed so 「"false"」 can no longer switch on allow_sensitive,
    and api_key_ref may only name a model-role secret (``<role>.<name>``), never
    a plugin's secret such as ``tulpa.token``."""

    model_config = ConfigDict(extra="forbid")
    base_url: Optional[str] = Field(default=None, pattern=r"^(https?://\S+)?$", max_length=500)
    api_key_ref: Optional[str] = Field(default=None, pattern=r"^((planner|worker|fast|local)\.[a-z0-9_]{1,40})?$")
    model: Optional[str] = Field(default=None, max_length=200)
    timeout_seconds: Optional[float] = Field(default=None, gt=0, le=600)
    max_tokens: Optional[int] = Field(default=None, gt=0, le=200_000)
    fallback_roles: Optional[list[Literal["planner", "worker", "fast", "local"]]] = None
    allow_sensitive: Optional[StrictBool] = None
    daily_budget_usd: Optional[float] = Field(default=None, ge=0)
    monthly_budget_usd: Optional[float] = Field(default=None, ge=0)
    input_price_per_million: Optional[float] = Field(default=None, ge=0)
    output_price_per_million: Optional[float] = Field(default=None, ge=0)


class ModelRolesPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: dict[str, RolePatch] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject", "edit"]
    fields: dict = Field(default_factory=dict)


class PluginInstall(BaseModel):
    path: str


class PluginGrant(BaseModel):
    granted: dict[str, list[str]] | None = None

    @field_validator("granted", mode="before")
    @classmethod
    def normalize_empty_list(cls, value):
        return {} if value == [] else value


class ProfileCreate(BaseModel):
    """A user-authored profile trait (or a validated learning proposal)."""

    domain: str
    key: str
    value: str = ""
    statement: str
    origin: str = "explicit"
    status: str = "active"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence_ids: list[str] = Field(default_factory=list)
    applies_to: list[str] = Field(default_factory=list)
    sensitive: bool = False
    half_life_days: float = Field(default=30.0, ge=0.0)


class ProfilePatch(BaseModel):
    domain: Optional[str] = None
    key: Optional[str] = None
    value: Optional[str] = None
    statement: Optional[str] = None
    origin: Optional[str] = None
    status: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    evidence_ids: Optional[list[str]] = None
    applies_to: Optional[list[str]] = None
    sensitive: Optional[bool] = None
    half_life_days: Optional[float] = Field(default=None, ge=0.0)


class LearningPause(BaseModel):
    paused: bool


class TaskCreate(BaseModel):
    """Request a trusted, user-created M4 task through the HTTP surface."""

    request: str = Field(min_length=1, max_length=4000)
    context_id: Optional[str] = None


def _task_engine(core):
    """Return the optional M4 task engine without making M2 a hard dependency."""
    return getattr(core, "tasks", None) or getattr(core, "task_engine", None)


def _public(value):
    """Convert contract/dataclass task objects to the JSON response shape."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public(item) for item in value]
    dump = getattr(value, "model_dump", None)
    if dump:
        return _public(dump())
    from dataclasses import asdict, is_dataclass
    if is_dataclass(value):
        return _public(asdict(value))
    return value


def _engine_call(engine, names: tuple[str, ...], *args, **kwargs):
    """Call the first supported method; lets minor engine naming evolve safely."""
    for name in names:
        method = getattr(engine, name, None)
        if callable(method):
            return method(*args, **kwargs)
    raise AttributeError(f"任务引擎缺少方法：{' / '.join(names)}")


def _learning_service(core):
    """Return the optional M5 learning/profile service.

    M5 is loaded lazily so M0--M4 installations can still start.  The
    learning worker exposes ``core.learning``; ``core.profile`` is retained
    as a compatibility alias for embedders that wire ProfileStore directly.
    """
    return getattr(core, "learning", None) or getattr(core, "profile", None)


def _learning_call(service, names: tuple[str, ...], *args, **kwargs):
    """Call a learning service method while tolerating older adapters."""
    last: Exception | None = None
    for name in names:
        method = getattr(service, name, None)
        if not callable(method):
            continue
        try:
            return method(*args, **kwargs)
        except TypeError as exc:
            last = exc
            if kwargs:
                try:
                    # A minimal adapter may expose list()/export() without
                    # keyword filters; let the API filter its result below.
                    return method(*args)
                except TypeError as exc2:
                    last = exc2
                try:
                    return method(*args, kwargs)
                except TypeError as exc2:
                    last = exc2
    if last:
        raise last
    raise AttributeError(f"学习服务缺少方法：{' / '.join(names)}")


def _approval_message(core, row: dict, decision: str) -> str:
    """Same wording as the chat path (「好的，已经记下：…会在…提醒你。」)."""
    if row.get("kind") != "save" or row.get("status") not in {"approved", "edited", "rejected"}:
        return ""
    if row["status"] == "rejected":
        return core.say("rejected") if decision == "reject" else ""
    mem = core.memory.get(row.get("payload_ref"))
    if not mem or mem.get("status") != "active":
        return ""
    if mem.get("sensitivity") == "sensitive" and not core.private:
        return f"好的，已经记下一条敏感记忆（#{mem['handle']}）。"
    nxt = core.store.one("SELECT * FROM reminders WHERE memory_id = ? AND status = 'scheduled' "
                         "ORDER BY fire_at LIMIT 1", (mem["id"],))
    return core.say("confirmed", title=mem["title"], handle=str(mem["handle"]),
                    extra=render.reminder_note(nxt, core.clock))


def _public_approval(core, row: dict) -> dict:
    result = dict(row)
    sensitive = result.pop("sensitivity", None) == "sensitive"
    if not core.private and sensitive:
        result.update(title=HIDDEN_TITLE, detail=HIDDEN_TEXT, reason=HIDDEN_TEXT, redacted=True)
    return result


def _public_trait(core, trait):
    row = _public(trait)
    if not isinstance(row, dict) or core.private:
        return row
    sensitive = row.get("sensitive") or contains_secret(row.get("key"), row.get("value"), row.get("statement"))
    if str(row.get("id", "")).startswith("profile_memory_"):
        # The legacy preference migration copied the memory's body and label
        # once. Respect a later reclassification or deletion of that source.
        mem = core.memory.get(row["id"].removeprefix("profile_memory_"))
        sensitive = sensitive or mem is None or mem["sensitivity"] == "sensitive"
    if sensitive:
        row.update(domain="other", key="", value=None, statement=HIDDEN_TEXT, evidence_ids=[], applies_to=[],
                   origin=None, redacted=True)
    return row


def register(app: FastAPI, core, ok, err, locked, outbox) -> None:
    @app.get("/api/v1/approvals")
    @locked
    def approvals(status: Optional[str] = "pending"):
        try:
            return ok({"items": [_public_approval(core, row) for row in core.approvals.list(status)]})
        except ValueError as exc:
            return err("INVALID_STATUS", str(exc))

    @app.post("/api/v1/approvals/{approval_id}")
    @locked
    def resolve_approval(approval_id: str, body: ApprovalDecision):
        try:
            row = core.approvals.resolve(approval_id, body.decision, body.fields)
            return ok({"approval": _public_approval(core, row),
                       "message": redact_text(core, _approval_message(core, row, body.decision),
                                              [core.memory.get(row.get("payload_ref"))])})
        except KeyError as exc:
            return err("APPROVAL_NOT_FOUND", str(exc), 404)
        except ValueError as exc:
            return err("INVALID_DECISION", str(exc), 422)

    # M4 task surface.  The engine is optional so installations that only
    # contain M0-M3 continue to expose the previous API unchanged.
    @app.get("/api/v1/tasks")
    @locked
    def tasks(status: Optional[str] = None):
        engine = _task_engine(core)
        if not engine:
            return err("TASKS_UNAVAILABLE", "任务执行引擎不可用。", 503)
        try:
            rows = _engine_call(engine, ("list", "list_tasks"), status=status) if status else \
                   _engine_call(engine, ("list", "list_tasks"))
            return ok({"items": _public(rows)})
        except (AttributeError, ValueError) as exc:
            return err("TASK_LIST_FAILED", str(exc), 422)

    @app.post("/api/v1/tasks")
    @locked
    def create_task(body: TaskCreate):
        engine = _task_engine(core)
        if not engine:
            return err("TASKS_UNAVAILABLE", "任务执行引擎不可用。", 503)
        try:
            creator = getattr(core, "create_task", None)
            task = creator(body.request, context_id=body.context_id or "ctx_unknown") if callable(creator) else \
                   _engine_call(engine, ("submit", "create", "create_task"), body.request,
                                context_id=body.context_id or "ctx_unknown")
            payload = {"task": _public(task)}
            approvals = getattr(core, "approvals", None)
            if approvals and isinstance(payload["task"], dict):
                payload["approval"] = next((_public_approval(core, a) for a in approvals.list("pending")
                                             if a.get("payload_ref") == payload["task"].get("id")), None)
            return ok(payload)
        except (AttributeError, ValueError) as exc:
            return err("TASK_CREATE_FAILED", str(exc), 422)

    @app.get("/api/v1/tasks/{task_id}")
    @locked
    def task(task_id: str):
        engine = _task_engine(core)
        if not engine:
            return err("TASKS_UNAVAILABLE", "任务执行引擎不可用。", 503)
        try:
            row = _engine_call(engine, ("get", "get_task"), task_id)
            if row is None:
                return err("TASK_NOT_FOUND", "任务不存在。", 404)
            return ok({"task": _public(row)})
        except KeyError as exc:
            return err("TASK_NOT_FOUND", str(exc), 404)
        except (AttributeError, ValueError) as exc:
            return err("TASK_GET_FAILED", str(exc), 422)

    @app.post("/api/v1/tasks/{task_id}/cancel")
    @locked
    def cancel_task(task_id: str):
        engine = _task_engine(core)
        if not engine:
            return err("TASKS_UNAVAILABLE", "任务执行引擎不可用。", 503)
        try:
            row = _engine_call(engine, ("cancel", "cancel_task"), task_id)
            # A cancelled task must not leave its plan card pending in the inbox.
            approvals = getattr(core, "approvals", None)
            if approvals:
                for card in approvals.list("pending"):
                    if card.get("kind") == "plan" and card.get("payload_ref") == task_id:
                        approvals.resolve(card["id"], "reject")
            return ok({"task": _public(row)})
        except KeyError as exc:
            return err("TASK_NOT_FOUND", str(exc), 404)
        except (AttributeError, ValueError) as exc:
            return err("TASK_CANCEL_FAILED", str(exc), 422)

    @app.post("/api/v1/tasks/{task_id}/retry")
    @locked
    def retry_task(task_id: str):
        engine = _task_engine(core)
        if not engine:
            return err("TASKS_UNAVAILABLE", "任务执行引擎不可用。", 503)
        from core.tasks.engine import TaskRetryConflict
        try:
            retry = getattr(core, "retry_task", None)
            row = retry(task_id) if retry else _engine_call(engine, ("retry", "retry_task"), task_id)
            payload = {"task": _public(row)}
            approvals = getattr(core, "approvals", None)
            if approvals and isinstance(payload["task"], dict):
                payload["approval"] = next((_public_approval(core, a) for a in approvals.list("pending")
                                             if a.get("payload_ref") == payload["task"].get("id")), None)
            return ok(payload)
        except TaskRetryConflict as exc:
            return err("TASK_RETRY_CONFLICT", str(exc), 409)
        except KeyError as exc:
            return err("TASK_NOT_FOUND", str(exc), 404)
        except (AttributeError, ValueError) as exc:
            return err("TASK_RETRY_FAILED", str(exc), 422)

    # M5 profile surface.  ProfileStore owns validation and persistence;
    # these handlers only map the stable HTTP contract to its small API.
    @app.get("/api/v1/profile/traits")
    @app.get("/api/v1/profile")
    @locked
    def profile_traits(status: Optional[str] = None, domain: Optional[str] = None):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            rows = _learning_call(service, ("list", "list_traits"), status=status, domain=domain)
            rows = _public(rows) or []
            # Older stores only support list() and let the API filter.
            if status or domain:
                rows = [row for row in rows
                        if (not status or row.get("status") == status)
                        and (not domain or row.get("domain") == domain)]
            return ok({"items": [_public_trait(core, row) for row in rows],
                       "learning_paused": bool(_learning_paused(service, core))})
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_LIST_FAILED", str(exc), 422)

    @app.post("/api/v1/profile/traits")
    @app.post("/api/v1/profile")
    @locked
    def create_profile(body: ProfileCreate):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            payload = body.model_dump(exclude_none=True)
            trait = _learning_call(service, ("create", "create_trait"), **payload)
            return ok({"trait": _public_trait(core, trait)})
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_CREATE_FAILED", str(exc), 422)

    @app.patch("/api/v1/profile/traits/{trait_id}")
    @app.patch("/api/v1/profile/{trait_id}")
    @locked
    def update_profile(trait_id: str, body: ProfilePatch):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        fields = body.model_dump(exclude_none=True)
        if not fields:
            return err("EMPTY_PATCH", "至少需要修改一个字段。", 422)
        try:
            trait = _learning_call(service, ("update", "update_trait"), trait_id, **fields)
            if trait is None:
                return err("PROFILE_NOT_FOUND", "画像不存在。", 404)
            return ok({"trait": _public_trait(core, trait)})
        except KeyError as exc:
            return err("PROFILE_NOT_FOUND", str(exc), 404)
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_UPDATE_FAILED", str(exc), 422)

    @app.post("/api/v1/profile/traits/{trait_id}/pause")
    @app.post("/api/v1/profile/{trait_id}/pause")
    @locked
    def pause_profile(trait_id: str):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            trait = _learning_call(service, ("pause", "pause_trait"), trait_id)
            if trait is None:
                return err("PROFILE_NOT_FOUND", "画像不存在。", 404)
            return ok({"trait": _public_trait(core, trait)})
        except KeyError as exc:
            return err("PROFILE_NOT_FOUND", str(exc), 404)
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_PAUSE_FAILED", str(exc), 422)

    @app.delete("/api/v1/profile/traits/{trait_id}")
    @app.delete("/api/v1/profile/{trait_id}")
    @locked
    def delete_profile(trait_id: str):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            result = _learning_call(service, ("delete", "delete_trait", "remove"), trait_id)
            if result is None or result is False:
                return err("PROFILE_NOT_FOUND", "画像不存在。", 404)
            return ok({"deleted": True, "trait": _public_trait(core, result)})
        except KeyError as exc:
            return err("PROFILE_NOT_FOUND", str(exc), 404)
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_DELETE_FAILED", str(exc), 422)

    @app.get("/api/v1/profile/export")
    @locked
    def export_profile():
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            exported = _learning_call(service, ("export", "export_traits", "export_profile"))
            data = _public(exported)
            if isinstance(data, list):
                return ok([_public_trait(core, trait) for trait in data])
            data["traits"] = [_public_trait(core, trait) for trait in data["traits"]]
            return ok(data)
        except (AttributeError, TypeError, ValueError) as exc:
            return err("PROFILE_EXPORT_FAILED", str(exc), 422)

    def _learning_paused(service, core) -> bool:
        checker = getattr(service, "is_learning_paused", None)
        if callable(checker):
            return bool(checker())
        value = getattr(service, "learning_paused", None)
        if value is not None:
            return bool(value)
        return core.store.get_setting("learning_paused") == "true"

    @app.get("/api/v1/profile/pause")
    @locked
    def learning_pause_state():
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            return ok({"paused": _learning_paused(service, core)})
        except (AttributeError, TypeError, ValueError) as exc:
            return err("LEARNING_PAUSE_FAILED", str(exc), 422)

    @app.post("/api/v1/profile/pause")
    @locked
    def learning_pause(body: LearningPause):
        service = _learning_service(core)
        if not service:
            return err("LEARNING_UNAVAILABLE", "学习与用户画像服务不可用。", 503)
        try:
            _learning_call(service, ("set_learning_paused", "pause_learning", "set_paused"), body.paused)
            return ok({"paused": _learning_paused(service, core)})
        except (AttributeError, TypeError, ValueError) as exc:
            return err("LEARNING_PAUSE_FAILED", str(exc), 422)

    @app.get("/api/v1/inbox")
    @locked
    def inbox(status: Optional[str] = "pending", source: Optional[str] = None):
        try:
            items = core.approvals.list(status)
        except ValueError as exc:
            return err("INVALID_STATUS", str(exc))
        if source:
            # M2 只有主动聊天候选；保留来源筛选契约，供后续 adapter 使用。
            items = [item for item in items if (item.get("requested_by") or {}).get("type") == source or source == "chat"]
        items = [_public_approval(core, item) for item in items]
        return ok({"items": items, "unread": len(items), "sources": ["chat"]})

    @app.get("/api/v1/health")
    def health():
        model_roles = {}
        if getattr(core, "model_config", None):
            model_roles = {name: {"model": cfg.model, "enabled": cfg.enabled} for name, cfg in core.model_config.roles.items()}
        return ok({"status": "ok", "version": __version__, "llm": bool(core.llm), "proactivity": core.proactivity,
                   "components": {"database": "ok", "events": "ok" if getattr(core, "events", None) else "disabled",
                                   "ingest": "ok" if getattr(core, "ingest", None) else "disabled"},
                   "models": model_roles,
                   "plugins": {"items": core.plugin_host.list() if getattr(core, "plugin_host", None) else [],
                               "health": core.ingest.health() if getattr(core, "ingest", None) else []},
                   "metrics": core.metrics.snapshot() if getattr(core, "metrics", None) else {}})

    @app.get("/api/v1/plugins")
    @locked
    def plugins():
        return ok({"items": core.plugin_host.list() if getattr(core, "plugin_host", None) else []})

    @app.post("/api/v1/plugins/install")
    @locked
    def install_plugin(body: PluginInstall):
        if not getattr(core, "plugin_host", None):
            return err("PLUGINS_UNAVAILABLE", "插件宿主不可用。", 503)
        try:
            manifest = core.plugin_host.install(body.path)
            return ok({"manifest": manifest.to_dict(), "digest": manifest.digest, "status": "installed"})
        except Exception as exc:
            return err("PLUGIN_INSTALL_FAILED", str(exc), 422)

    @app.post("/api/v1/plugins/{plugin_id}/grant")
    @locked
    def grant_plugin(plugin_id: str, body: PluginGrant):
        host = getattr(core, "plugin_host", None)
        if not host or plugin_id not in {item["id"] for item in host.list()}:
            return err("PLUGIN_NOT_FOUND", "插件不存在。", 404)
        manifest = host._plugins[plugin_id].manifest
        try:
            grant = core.grants.grant(manifest, body.granted)
            return ok({"grant": grant})
        except Exception as exc:
            return err("PLUGIN_GRANT_FAILED", str(exc), 422)

    @app.post("/api/v1/plugins/{plugin_id}/disable")
    @locked
    def disable_plugin(plugin_id: str):
        host = getattr(core, "plugin_host", None)
        if not host or plugin_id not in {item["id"] for item in host.list()}:
            return err("PLUGIN_NOT_FOUND", "插件不存在。", 404)
        host.stop(plugin_id)
        if core.grants:
            core.grants.revoke(plugin_id)
        return ok({"plugin_id": plugin_id, "status": "disabled"})

    @app.get("/api/v1/models")
    def models():
        roles = {}
        if getattr(core, "model_config", None):
            for name, cfg in core.model_config.roles.items():
                roles[name] = {"role": name, "base_url": cfg.base_url, "model": cfg.model,
                               "api_key_ref": cfg.api_key_ref, "timeout_seconds": cfg.timeout_seconds,
                               "max_tokens": cfg.max_tokens, "fallback_roles": cfg.fallback_roles}
        return ok({"roles": roles})

    @app.get("/api/v1/models/usage")
    def model_usage(role: Optional[str] = None, date: Optional[str] = None):
        ledger = getattr(getattr(core, "gateway", None), "usage", None)
        role_names = ledger.roles() if ledger else []
        return ok({"items": [ledger.totals(role, date=date)] if ledger else [],
                   "by_role": {r: ledger.totals(r, date=date) for r in role_names} if ledger else {}})

    @app.patch("/api/v1/models/roles")
    @locked
    def patch_model_roles(body: ModelRolesPatch):
        if not getattr(core, "model_config", None):
            return err("MODELS_UNAVAILABLE", "模型角色配置不可用。", 503)
        from dataclasses import asdict
        changed = []
        for name, patch in body.roles.items():
            if name not in core.model_config.roles:
                return err("UNKNOWN_ROLE", f"未知模型角色：{name}")
            values = patch.model_dump(exclude_unset=True)
            if values.get("api_key_ref") and not values["api_key_ref"].startswith(f"{name}."):
                return err("INVALID_KEY_REF", f"{name} 只能引用 {name}.* 名下的密钥。", 422)
            current = asdict(core.model_config.roles[name])
            current.update({k: v for k, v in values.items() if k in current and k != "role"})
            core.model_config.roles[name] = type(core.model_config.roles[name]).from_mapping(name, current)
            changed.append(name)
        return ok({"changed": changed, "roles": {n: asdict(c) for n, c in core.model_config.roles.items()}})

    @app.get("/api/v1/surface")
    @locked
    def surface():
        items = outbox.drain() + core.tick()
        if not core.private:
            for item in items:
                if item.get("sensitive"):
                    item.update(body=HIDDEN_TEXT, text=HIDDEN_TEXT)
        return ok({"items": items})

    @app.get("/api/v1/brief")
    @locked
    def brief():
        return ok(insights.brief(core))

    @app.get("/api/v1/stats")
    @locked
    def stats():
        return ok(insights.stats(core))

    @app.get("/api/v1/audit")
    @locked
    def audit(limit: int = 100):
        return ok({"items": core.store.all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(limit, 500),))})

    @app.get("/api/v1/settings")
    @locked
    def get_settings():
        return ok({"proactivity": core.proactivity, "persona": core.store.get_setting("persona"),
                   "personas": persona.available(), "llm": bool(core.llm), "risk_table": RISK,
                   "channel_private": core.private, "llm_share_sensitive": core.share_sensitive,
                   "vault_dir": str(core.settings.vault_dir), "data_dir": str(core.settings.data_dir),
                   "config_file": str(config_file()), "tz": core.settings.tz, "version": __version__,
                   "persona_names": {name: persona.load(name).get("display_name", name)
                                     for name in persona.available()}})

    @app.patch("/api/v1/settings")
    @locked
    def set_settings(body: SettingsPatch):
        out = []
        if body.proactivity:
            out.append(commands.dispatch(core, f"/主动程度 {body.proactivity}"))
        if body.persona:
            out.append(commands.dispatch(core, f"/人格 {body.persona}"))
        if body.channel_private is not None:
            out.append(commands.dispatch(core, f"/私密通道 {'开' if body.channel_private else '关'}"))
        if body.llm_share_sensitive is not None:
            out.append(commands.dispatch(core, f"/云端敏感 {'开' if body.llm_share_sensitive else '关'}"))
        return ok({"messages": out})

    @app.post("/api/v1/data/export")
    @locked
    def export_data():
        return ok(core.policy.request("data.export", "导出全部数据（JSON）"))

    @app.post("/api/v1/data/clear")
    @locked
    def clear_data():
        """只发起清空请求（高风险），要再调用 /action/{id}/confirm 才执行。"""
        return ok(core.policy.request("data.delete_all", "清空全部数据"))

    @app.post("/api/v1/vault/sync")
    @locked
    def vault_sync():
        return ok({"notes": core.sync_vault(), "vault_dir": str(core.settings.vault_dir)})

    @app.post("/api/v1/capture")
    @locked
    def capture(items: list[dict], request: Request):
        """内置/插件推送统一进入 ingest；外部插件必须提供独立令牌。"""
        payload_ids = {str(item.get("plugin_id") or "builtin.chat") for item in items}
        if len(payload_ids) != 1:
            return err("MIXED_PLUGIN_BATCH", "一批 capture 只能来自同一个插件。", 422)
        header_plugin = request.headers.get("x-abs-plugin-id")
        plugin_id = header_plugin or next(iter(payload_ids), "builtin.chat")
        if header_plugin and payload_ids != {"builtin.chat"} and payload_ids != {header_plugin}:
            return err("PLUGIN_ID_MISMATCH", "请求头插件身份与正文不一致。", 422)
        if plugin_id not in {"builtin.chat", "builtin.paste"}:
            if not header_plugin:
                return err("PLUGIN_ID_REQUIRED", "外部插件必须通过 X-ABS-Plugin-ID 声明身份。", 401)
            host = getattr(core, "plugin_host", None)
            loaded = host._plugins.get(plugin_id) if host else None
            if not loaded or not core.grants or not core.grants.valid(loaded.manifest):
                return err("PLUGIN_UNAUTHORIZED", "插件未安装或尚未授权当前清单。", 401)
            try:
                core.grants.require(loaded.manifest, "data_write", "context.create")
            except PermissionError:
                return err("PLUGIN_FORBIDDEN", "插件没有写入上下文的权限。", 403)
            token = request.headers.get("x-abs-plugin-token")
            auth = request.headers.get("authorization", "")
            if not token and auth.lower().startswith("bearer "):
                token = auth[7:]
            safe = "".join(ch if ch.isalnum() else "_" for ch in plugin_id).upper()
            expected = os.environ.get(f"ABS_PLUGIN_TOKEN_{safe}") or os.environ.get("ABS_PLUGIN_TOKEN")
            if not expected or token != expected:
                return err("PLUGIN_UNAUTHORIZED", "插件推送需要有效的插件令牌。", 401)
        if not getattr(core, "ingest", None):
            return err("INGEST_UNAVAILABLE", "摄取流水线不可用。", 503)
        report = core.ingest.ingest(items, plugin_id=plugin_id, now=core.clock.now())
        return ok({"accepted": report.accepted, "rejected": report.invalid, "duplicates": report.duplicates,
                   "discarded_other": report.discarded_other, "candidates": report.candidates,
                   "items": [{"id": context_id, "status": "accepted"} for context_id in report.context_ids],
                   "errors": report.errors})

    @app.post("/api/v1/action")
    @locked
    def action(req: ActionRequest):
        return ok(core.policy.request(req.action_type, req.task_desc, req.params, req.requested_by))

    @app.post("/api/v1/action/{action_id}/confirm")
    @locked
    def action_confirm(action_id: str):
        return ok(core.policy.confirm(action_id))

    @app.post("/api/v1/action/{action_id}/cancel")
    @locked
    def action_cancel(action_id: str):
        return ok(core.policy.cancel(action_id))
