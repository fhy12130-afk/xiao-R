"""运行配置。来源优先级：环境变量 > 配置文件 > 默认值。

配置文件默认是 ~/.abs-lab/config.env（可以用 ABS_CONFIG_FILE 指定），每行一个 KEY=VALUE，# 开头是注释。
API key 建议写在这里：不要写进项目文件夹或 Obsidian 文件夹，也不要提交到 Git；文件权限建议设为 600。
数据目录默认放在 ~/.abs-lab，而不是项目文件夹或 Obsidian 文件夹：
那些文件夹可能被 iCloud / Obsidian Sync 同步，而记忆里可能有敏感信息。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def config_file() -> Path:
    return Path(os.environ.get("ABS_CONFIG_FILE", str(Path.home() / ".abs-lab" / "config.env"))).expanduser()


def _file_values() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = config_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip().removeprefix("export ").strip()] = value.strip().strip("'\"")
    return values


def _get(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value if value is not None else _file_values().get(name, default)


def _get_bool(name: str, default: bool) -> bool:
    value = _get(name, "")
    return default if value == "" else value.strip().lower() in {"1", "true", "yes", "on"}


def _default_data_dir() -> Path:
    return Path(os.environ.get("ABS_DATA_DIR", str(Path.home() / ".abs-lab"))).expanduser()


@dataclass
class Settings:
    data_dir: Path = field(default_factory=_default_data_dir)
    tz: str = field(default_factory=lambda: _get("ABS_TZ", "Asia/Shanghai"))
    # OpenAI 兼容接口（DeepSeek / 通义 / 智谱 / Kimi / 豆包 / 各种中转都支持）。地址一般以 /v1 结尾。
    llm_base_url: str = field(default_factory=lambda: _get("ABS_LLM_BASE_URL").rstrip("/"))
    llm_api_key: str = field(default_factory=lambda: _get("ABS_LLM_API_KEY"))
    llm_model: str = field(default_factory=lambda: _get("ABS_LLM_MODEL"))
    llm_timeout: float = field(default_factory=lambda: float(_get("ABS_LLM_TIMEOUT", "30") or 30))
    offline: bool = field(default_factory=lambda: _get_bool("ABS_OFFLINE", False))
    # 只有在非本机地址上提供 Web 服务时才需要
    api_token: str = field(default_factory=lambda: _get("ABS_API_TOKEN"))
    # Markdown 镜像目录。想在 Obsidian 里查看和修改，就把它指到 vault 里的一个子文件夹。
    # 敏感记忆无论如何都不会写进这里。
    vault_override: str = field(default_factory=lambda: _get("ABS_VAULT_DIR"))
    # Web 服务后台检查提醒的间隔（秒）
    tick_seconds: int = field(default_factory=lambda: int(_get("ABS_TICK_SECONDS", "15") or 15))

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model) and not self.offline

    @property
    def db_path(self) -> Path:
        return self.data_dir / "abs.sqlite3"

    @property
    def vault_dir(self) -> Path:
        return Path(self.vault_override).expanduser() if self.vault_override else self.data_dir / "vault"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.vault_dir, self.export_dir):
            path.mkdir(parents=True, exist_ok=True)
