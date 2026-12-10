"""插件授权记录：权限授权和 manifest hash 绑定，变更后自动失效。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable

from .manifest import PluginManifest


class GrantError(PermissionError):
    pass


class GrantStore:
    def __init__(self, conn: sqlite3.Connection, audit: Callable[..., None] | None = None):
        self.conn, self.audit = conn, audit
        self.conn.execute("""CREATE TABLE IF NOT EXISTS plugin_grants (
          plugin_id TEXT PRIMARY KEY, manifest_sha256 TEXT NOT NULL, granted TEXT NOT NULL,
          granted_at TEXT NOT NULL, revoked_at TEXT
        )""")
        self.conn.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def grant(self, manifest: PluginManifest, granted: dict[str, Any] | list | set | None = None) -> dict:
        if granted is None:
            granted = {key: list(values) for key, values in manifest.permissions.items()}
        elif not isinstance(granted, dict):
            if not isinstance(granted, (list, set)) or granted:
                raise GrantError("授权必须是按权限类型分组的对象")
            granted = {}
        allowed = {key: set(values) for key, values in manifest.permissions.items()}
        for key, values in granted.items():
            if key not in allowed or not isinstance(values, (set, tuple, list)) or any(
                not isinstance(value, str) or value not in allowed[key] for value in values
            ):
                raise GrantError(f"授权超出清单声明的权限：{key}")
        granted = {key: list(values) for key, values in granted.items()}
        now = self._now()
        self.conn.execute("INSERT INTO plugin_grants(plugin_id,manifest_sha256,granted,granted_at,revoked_at) "
                          "VALUES(?,?,?,?,NULL) ON CONFLICT(plugin_id) DO UPDATE SET manifest_sha256=excluded.manifest_sha256, "
                          "granted=excluded.granted, granted_at=excluded.granted_at, revoked_at=NULL",
                          (manifest.id, manifest.digest, json.dumps(granted, ensure_ascii=False), now))
        self.conn.commit()
        if self.audit:
            self.audit(now, "plugin.granted", manifest.id, manifest_sha256=manifest.digest)
        return self.get(manifest.id) or {}

    def revoke(self, plugin_id: str) -> bool:
        now = self._now()
        cur = self.conn.execute("UPDATE plugin_grants SET revoked_at=? WHERE plugin_id=? AND revoked_at IS NULL",
                                (now, plugin_id))
        self.conn.commit()
        if cur.rowcount and self.audit:
            self.audit(now, "plugin.revoked", plugin_id)
        return bool(cur.rowcount)

    def get(self, plugin_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM plugin_grants WHERE plugin_id=?", (plugin_id,)).fetchone()
        if not row:
            return None
        if isinstance(row, sqlite3.Row):
            row = dict(row)
        else:
            row = dict(zip(("plugin_id", "manifest_sha256", "granted", "granted_at", "revoked_at"), row))
        row["granted"] = json.loads(row["granted"])
        return row

    def valid(self, manifest: PluginManifest) -> bool:
        row = self.get(manifest.id)
        return bool(row and row["manifest_sha256"] == manifest.digest and not row["revoked_at"])

    def require(self, manifest: PluginManifest, area: str, value: str | None = None) -> None:
        self.require_permissions(manifest, {area: [value] if value is not None else None})

    def require_permissions(self, manifest: PluginManifest, required: dict) -> None:
        row = self.get(manifest.id)
        if not row or row["manifest_sha256"] != manifest.digest or row["revoked_at"]:
            raise GrantError(f"插件 {manifest.id} 尚未获得当前清单的有效授权")
        for area, values in required.items():
            granted = row["granted"].get(area, [])
            if (values is None and not granted) or (values is not None and not set(values).issubset(granted)):
                raise GrantError(f"插件 {manifest.id} 没有权限：{area}.{values}")


__all__ = ["GrantError", "GrantStore"]
