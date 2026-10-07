"""Home Assistant 暴露实体的最小只读/受控动作适配器。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from core.policy import authorize


class HomeAssistantError(RuntimeError):
    pass


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    room: str
    domain: str
    state: Any
    exposed: bool = True

    @property
    def category(self) -> str:
        return {"light": "device.light", "switch": "device.switch", "climate": "device.climate",
                "media_player": "device.media", "cover": "device.cover", "lock": "device.lock",
                "alarm_control_panel": "device.alarm", "camera": "device.camera"}.get(self.domain, "device.camera")


class HomeAssistantClient:
    def __init__(self, transport: Callable[[str, dict[str, Any]], Any]):
        self.transport = transport
        self._idempotent: dict[str, dict[str, Any]] = {}

    def devices(self) -> list[Device]:
        rows = self.transport("entity.list", {}) or []
        return [Device(str(row["id"]), str(row.get("name", row["id"])), str(row.get("room", "未分组")),
                       str(row.get("domain", "")), row.get("state"), bool(row.get("exposed", False)))
                for row in rows if row.get("exposed", False)]

    def action(self, entity_id: str, action: str, value: Any = None, *, idempotency_key: str,
               requested_by: str = "system", dry_run: bool = False) -> dict[str, Any]:
        device = next((item for item in self.devices() if item.id == entity_id), None)
        if device is None:
            raise HomeAssistantError("设备不存在或没有在 HA 中暴露")
        decision = authorize(device.category, requested_by=requested_by)
        if not decision.allowed:
            raise HomeAssistantError(decision.reason)
        if dry_run:
            return {"dry_run": True, "preview": f"将对 {device.name} 执行 {action} {value or ''}".strip(),
                    "risk": decision.risk, "requires_confirmation": decision.requires_confirmation}
        if decision.requires_confirmation:
            return {"ok": False, "status": "requires_confirmation", "entity_id": entity_id,
                    "risk": decision.risk, "requires_confirmation": True, "message": decision.reason}
        if idempotency_key in self._idempotent:
            return self._idempotent[idempotency_key]
        result = self.transport("entity.action", {"entity_id": entity_id, "action": action, "value": value})
        output = {"ok": True, "entity_id": entity_id, "result": result, "risk": decision.risk,
                  "requires_confirmation": decision.requires_confirmation}
        self._idempotent[idempotency_key] = output
        return output


__all__ = ["Device", "HomeAssistantClient", "HomeAssistantError"]
