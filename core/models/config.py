"""四个模型角色的配置。

配置只描述模型，不把角色名写死在调用代码里。默认值适合离线启动；
真实接口通过 ``ABS_MODEL_CONFIG`` JSON 或 ``ABS_<ROLE>_*`` 环境变量覆盖。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ROLES = ("planner", "worker", "fast", "local")


@dataclass
class RoleConfig:
    role: str
    base_url: str = ""
    api_key_ref: str = ""
    model: str = ""
    timeout_seconds: float = 30.0
    max_tokens: int = 2048
    fallback_roles: list[str] = field(default_factory=list)
    allow_sensitive: bool = False
    daily_budget_usd: float = 0.0
    monthly_budget_usd: float = 0.0
    input_price_per_million: float = 0.0
    output_price_per_million: float = 0.0

    @classmethod
    def from_mapping(cls, role: str, value: dict[str, Any]) -> "RoleConfig":
        allowed = {f.name for f in cls.__dataclass_fields__.values() if f.name != "role"}
        data = {k: v for k, v in value.items() if k in allowed}
        data.setdefault("fallback_roles", [])
        return cls(role=role, **data)

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.model)


def _defaults() -> dict[str, RoleConfig]:
    return {
        "planner": RoleConfig("planner", model="gpt-5.5", fallback_roles=["worker"]),
        "worker": RoleConfig("worker", model="claude-sonnet", fallback_roles=["fast"]),
        "fast": RoleConfig("fast", model="claude-haiku", fallback_roles=["local"]),
        # 本地模型是可选的：只有用户配置地址后才发起连接。
        "local": RoleConfig("local", model="qwen3.5", allow_sensitive=True),
    }


@dataclass
class ModelConfig:
    roles: dict[str, RoleConfig] = field(default_factory=_defaults)

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "ModelConfig":
        env = environ or os.environ
        roles = _defaults()
        raw_file = env.get("ABS_MODEL_CONFIG", "")
        if raw_file:
            path = Path(raw_file).expanduser()
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                source = payload.get("roles", payload)
                for role, value in source.items():
                    if role in ROLES and isinstance(value, dict):
                        roles[role] = RoleConfig.from_mapping(role, {**asdict(roles[role]), **value})
            except (OSError, ValueError) as exc:
                raise ValueError(f"无法读取 ABS_MODEL_CONFIG：{exc}") from exc
        for role in ROLES:
            prefix = f"ABS_{role.upper()}_"
            current = asdict(roles[role])
            mapping = {
                "base_url": env.get(prefix + "BASE_URL"),
                "api_key_ref": env.get(prefix + "API_KEY_REF"),
                "model": env.get(prefix + "MODEL"),
                "timeout_seconds": env.get(prefix + "TIMEOUT"),
                "max_tokens": env.get(prefix + "MAX_TOKENS"),
                "fallback_roles": env.get(prefix + "FALLBACK"),
                "allow_sensitive": env.get(prefix + "ALLOW_SENSITIVE"),
                "daily_budget_usd": env.get(prefix + "DAILY_BUDGET_USD"),
                "monthly_budget_usd": env.get(prefix + "MONTHLY_BUDGET_USD"),
                "input_price_per_million": env.get(prefix + "INPUT_PRICE"),
                "output_price_per_million": env.get(prefix + "OUTPUT_PRICE"),
            }
            for key, value in mapping.items():
                if value in (None, ""):
                    continue
                if key in {"timeout_seconds", "daily_budget_usd", "monthly_budget_usd", "input_price_per_million", "output_price_per_million"}:
                    current[key] = float(value)
                elif key == "max_tokens":
                    current[key] = int(value)
                elif key == "fallback_roles":
                    current[key] = [x.strip() for x in value.split(",") if x.strip()]
                elif key == "allow_sensitive":
                    current[key] = str(value).lower() in {"1", "true", "yes", "on"}
                else:
                    current[key] = value
            roles[role] = RoleConfig.from_mapping(role, current)
        return cls(roles)

    def role(self, name: str) -> RoleConfig:
        if name not in self.roles:
            raise KeyError(f"未知模型角色：{name}")
        return self.roles[name]

    def as_dict(self) -> dict[str, Any]:
        return {name: asdict(cfg) for name, cfg in self.roles.items()}
