"""Web 接口：提醒推送、简报、统计、审计、设置、数据导出与清空、Obsidian 同步、M0 兼容接口。"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI
from pydantic import BaseModel, Field

from . import commands, insights, persona
from .policy import RISK
from .schema import ActionRequest, ContextItem


class SettingsPatch(BaseModel):
    proactivity: Optional[str] = None
    persona: Optional[str] = None
    channel_private: Optional[bool] = None
    llm_share_sensitive: Optional[bool] = None


class ModelRolesPatch(BaseModel):
    roles: dict[str, dict] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    decision: str
    fields: dict = Field(default_factory=dict)


def register(app: FastAPI, core, ok, err, locked, outbox) -> None:
    @app.get("/api/v1/approvals")
    @locked
    def approvals(status: Optional[str] = "pending"):
        try:
            return ok({"items": core.approvals.list(status)})
        except ValueError as exc:
            return err("INVALID_STATUS", str(exc))

    @app.post("/api/v1/approvals/{approval_id}")
    @locked
    def resolve_approval(approval_id: str, body: ApprovalDecision):
        try:
            return ok({"approval": core.approvals.resolve(approval_id, body.decision, body.fields)})
        except KeyError as exc:
            return err("APPROVAL_NOT_FOUND", str(exc), 404)
        except ValueError as exc:
            return err("INVALID_DECISION", str(exc), 422)

    @app.get("/api/v1/inbox")
    @locked
    def inbox(status: Optional[str] = "pending", source: Optional[str] = None):
        items = core.approvals.list(status)
        if source:
            # M2 只有主动聊天候选；保留来源筛选契约，供后续 adapter 使用。
            items = [item for item in items if (item.get("requested_by") or {}).get("type") == source or source == "chat"]
        return ok({"items": items, "unread": len(items), "sources": ["chat"]})

    @app.get("/api/v1/health")
    def health():
        model_roles = {}
        if getattr(core, "model_config", None):
            model_roles = {name: {"model": cfg.model, "enabled": cfg.enabled} for name, cfg in core.model_config.roles.items()}
        return ok({"status": "ok", "version": "0.2.1", "llm": bool(core.llm), "proactivity": core.proactivity,
                   "components": {"database": "ok", "events": "ok" if getattr(core, "events", None) else "disabled"},
                   "models": model_roles, "plugins": {},
                   "metrics": core.metrics.snapshot() if getattr(core, "metrics", None) else {}})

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
        for name, values in body.roles.items():
            if name not in core.model_config.roles:
                return err("UNKNOWN_ROLE", f"未知模型角色：{name}")
            current = asdict(core.model_config.roles[name])
            current.update({k: v for k, v in values.items() if k in current and k != "role"})
            core.model_config.roles[name] = type(core.model_config.roles[name]).from_mapping(name, current)
            changed.append(name)
        return ok({"changed": changed, "roles": {n: asdict(c) for n, c in core.model_config.roles.items()}})

    @app.get("/api/v1/surface")
    @locked
    def surface():
        items = outbox.drain() + core.tick()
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
                   "vault_dir": str(core.settings.vault_dir), "data_dir": str(core.settings.data_dir)})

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
    def capture(items: list[ContextItem]):
        """M0 /capture：adapter 上报原始上下文。只存原文，不自动生成记忆。"""
        ids = [core.memory.log_context(i.content, i.source.type, i.source.name or "", i.structured_fields,
                                       i.tags, i.timestamp, i.source_ref.model_dump() if i.source_ref else None)
               for i in items]
        return ok({"accepted": len(ids), "rejected": 0, "items": [{"id": i, "status": "accepted"} for i in ids]})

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
