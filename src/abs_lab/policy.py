"""风险策略：每个动作都要经过这里。风险等级只由这张表决定，调用方传进来的不算。

沿用 M0 v0.1 Action 契约：
- low：直接执行。medium：用户自己要求的直接执行，系统提议的要确认。
- high：必须确认。critical：第一阶段完全禁用，直接拒绝（CRITICAL_ACTION_DISABLED）。
- 表里没有的动作一律拒绝，不猜。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .clock import Clock, to_iso
from .storage import Store, new_id

RISK = {
    "message.draft": "low",
    "notify.user": "low",
    "calendar.export_ics": "medium",
    "data.export": "medium",  # 导出文件包含敏感内容，所以不是 low
    "memory.delete": "high",
    "data.delete_all": "high",
    "message.send": "critical",
    "payment.pay": "critical",
    "post.publish": "critical",
    "device.unlock": "critical",
}

Handler = Callable[[dict[str, Any]], dict[str, Any]]


class Policy:
    def __init__(self, store: Store, clock: Clock, handlers: dict[str, Handler]):
        self.store, self.clock, self.handlers = store, clock, handlers

    def _save(self, aid: str, action_type: str, task_desc: str, params: dict, risk: str, status: str,
              requested_by: dict, result: dict) -> None:
        now = to_iso(self.clock.now())
        self.store.execute(
            "INSERT INTO actions(id, action_type, task_desc, params, risk_level, status, requested_by, result, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "status = excluded.status, result = excluded.result, updated_at = excluded.updated_at",
            (aid, action_type, task_desc, json.dumps(params, ensure_ascii=False), risk, status,
             json.dumps(requested_by), json.dumps(result, ensure_ascii=False), now, now))
        self.store.audit(now, f"action.{status}", aid, action_type=action_type, risk_level=risk)

    def request(self, action_type: str, task_desc: str, params: dict | None = None,
                requested_by: dict | None = None) -> dict[str, Any]:
        params, requested_by = params or {}, requested_by or {"type": "user", "id": "local"}
        risk = RISK.get(action_type)
        aid = new_id("act")
        if risk is None or (risk != "critical" and action_type not in self.handlers):
            status, result = "failed", {"error": {"code": "UNKNOWN_ACTION_TYPE", "retryable": False,
                                                  "message": f"策略表里没有 {action_type}，不执行。"}}
        elif risk == "critical":
            status, result = "failed", {"error": {"code": "CRITICAL_ACTION_DISABLED", "retryable": False,
                                                  "message": "第一阶段禁用发送、付款、发布这类不可撤回的动作。"}}
        elif risk == "high" or (risk == "medium" and requested_by.get("type") != "user"):
            status, result = "requires_confirmation", {"confirmation": {
                "title": f"确认执行：{task_desc}", "message": task_desc, "risk_level": risk}}
        else:
            status, result = self._run(action_type, params)
        self._save(aid, action_type, task_desc, params, risk or "high", status, requested_by, result)
        return {"action_id": aid, "status": status, "risk_level": risk or "high", **result}

    def confirm(self, action_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM actions WHERE id = ?", (action_id,))
        if not row or row["status"] != "requires_confirmation":
            return {"action_id": action_id, "status": "failed",
                    "error": {"code": "NOT_AWAITING_CONFIRMATION", "message": "这个动作不在等待确认。",
                              "retryable": False}}
        status, result = self._run(row["action_type"], row["params"])
        self._save(action_id, row["action_type"], row["task_desc"], row["params"], row["risk_level"],
                   status, json.loads(row["requested_by"]), result)
        return {"action_id": action_id, "status": status, "risk_level": row["risk_level"], **result}

    def cancel(self, action_id: str) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM actions WHERE id = ?", (action_id,))
        if row and row["status"] == "requires_confirmation":
            self._save(action_id, row["action_type"], row["task_desc"], row["params"], row["risk_level"],
                       "cancelled", json.loads(row["requested_by"]), {})
        return {"action_id": action_id, "status": "cancelled"}

    def awaiting(self) -> list[dict]:
        return self.store.all("SELECT * FROM actions WHERE status = 'requires_confirmation' ORDER BY created_at")

    def _run(self, action_type: str, params: dict) -> tuple[str, dict]:
        try:
            return "completed", {"result": self.handlers[action_type](params)}
        except Exception as exc:  # 动作失败要结构化返回，不能让整个服务崩掉
            return "failed", {"error": {"code": "ACTION_FAILED", "message": str(exc), "retryable": True}}
