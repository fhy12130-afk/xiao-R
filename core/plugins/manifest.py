"""Plugin manifest v1 validation and stable hashing."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.policy import RISK_CATEGORIES

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10 via the small tomli dependency
    import tomli as tomllib  # type: ignore

PLUGIN_KINDS = {"source", "capability", "channel"}


class ManifestError(ValueError):
    """清单格式或风险类别不符合规范。"""


@dataclass(frozen=True)
class PluginTool:
    name: str
    category: str
    permissions: dict[str, tuple[str, ...]] | None = None


@dataclass(frozen=True)
class PluginManifest:
    id: str
    name: str
    version: str
    kind: tuple[str, ...]
    runtime: dict[str, Any]
    permissions: dict[str, tuple[str, ...]]
    tools: tuple[PluginTool, ...] = ()
    config_schema: dict[str, Any] = field(default_factory=dict)
    retention_days: int | None = None
    homepage: str | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "version": self.version,
            "kind": list(self.kind), "runtime": dict(self.runtime),
            "permissions": {k: list(v) for k, v in self.permissions.items()},
            "tools": [
                {"name": t.name, "category": t.category, **(
                    {"permissions": {k: list(v) for k, v in t.permissions.items()}}
                    if t.permissions is not None else {}
                )} for t in self.tools
            ],
            "config_schema": self.config_schema, "retention_days": self.retention_days,
            "homepage": self.homepage, "sha256": self.sha256,
        }

    @property
    def digest(self) -> str:
        """清单内容摘要，不把 manifest 内自带的 sha256 纳入计算。"""
        value = dict(self.to_dict())
        value.pop("sha256", None)
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(payload).hexdigest()


def _required(mapping: dict[str, Any], key: str) -> Any:
    value = mapping.get(key)
    if value is None or value == "":
        raise ManifestError(f"缺少必填字段：{key}")
    return value


def validate_manifest(data: dict[str, Any]) -> PluginManifest:
    if not isinstance(data, dict):
        raise ManifestError("清单必须是对象")
    plugin_id = str(_required(data, "id"))
    if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)+", plugin_id) or len(plugin_id) > 128:
        raise ManifestError("id 必须使用类似 example.weather 的小写命名空间")
    name, version = str(_required(data, "name")), str(_required(data, "version"))
    if not re.fullmatch(r"(?:0|[1-9]\d*)\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", version):
        raise ManifestError("version 必须是三段式 semver")
    kinds = tuple(data.get("kind") or ())
    if not kinds or any(k not in PLUGIN_KINDS for k in kinds):
        raise ManifestError(f"kind 只能是 {sorted(PLUGIN_KINDS)} 中的一项或多项")
    runtime = data.get("runtime") or {}
    if runtime.get("type") not in {"stdio", "http"}:
        raise ManifestError("runtime.type 必须是 stdio 或 http")
    if runtime["type"] == "stdio" and (not isinstance(runtime.get("command"), list) or not runtime["command"] or any(not isinstance(x, str) for x in runtime["command"])):
        raise ManifestError("stdio 插件必须提供非空的 runtime.command 字符串数组")
    if runtime["type"] == "http" and not runtime.get("url"):
        raise ManifestError("http 插件必须提供 runtime.url")
    permissions_raw = data.get("permissions") or {}
    permissions: dict[str, tuple[str, ...]] = {}
    for key in ("data_read", "data_write", "network", "secrets"):
        value = permissions_raw.get(key, [])
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ManifestError(f"permissions.{key} 必须是字符串数组")
        permissions[key] = tuple(value)
    tools: list[PluginTool] = []
    for tool in data.get("tools") or []:
        if not isinstance(tool, dict) or not tool.get("name") or not tool.get("category"):
            raise ManifestError("每个 tools 项都必须有 name 和 category")
        category = str(tool["category"])
        if category not in RISK_CATEGORIES:
            raise ManifestError(f"未知风险类别：{category}；插件不能自定义风险")
        required = tool.get("permissions")
        if required is not None:
            if not isinstance(required, dict):
                raise ManifestError("工具 permissions 必须是权限对象")
            for area, values in required.items():
                if area not in permissions or not isinstance(values, list) or any(
                    value not in permissions[area] for value in values
                ):
                    raise ManifestError(f"工具所需权限超出清单声明：{area}")
            if any(permissions.values()) and not any(required.values()):
                raise ManifestError("工具必须声明所需权限")
            required = {area: tuple(values) for area, values in required.items()}
        tools.append(PluginTool(str(tool["name"]), category, required))
    retention = data.get("retention_days")
    if retention is not None and (not isinstance(retention, int) or retention < 1):
        raise ManifestError("retention_days 必须是正整数")
    return PluginManifest(plugin_id, name, version, kinds, dict(runtime), permissions,
                          tuple(tools), dict(data.get("config_schema") or {}), retention,
                          data.get("homepage"), data.get("sha256"))


def load_manifest(path: str | Path) -> PluginManifest:
    path = Path(path)
    if path.name != "plugin.toml":
        raise ManifestError("插件清单文件必须命名为 plugin.toml")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"读取清单失败：{exc}") from exc
    manifest = validate_manifest(data)
    if manifest.sha256 and manifest.sha256 != manifest.digest:
        raise ManifestError("清单中的 sha256 与实际内容不一致")
    return manifest


__all__ = ["ManifestError", "PluginManifest", "PluginTool", "RISK_CATEGORIES", "load_manifest", "validate_manifest"]
