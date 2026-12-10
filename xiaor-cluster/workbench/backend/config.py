"""Environment-driven configuration for Router Web Workbench.

Zero hardcoded personal paths, usernames, hostnames, IPs, or secrets.
Supports both 24/7 hub deployment (Headscale/Tailscale bind) and
WSL2 standalone single-machine deployment (127.0.0.1:8788).
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


def _first_existing(*candidates: Path | str | None) -> Path | None:
    for item in candidates:
        if not item:
            continue
        p = Path(item).expanduser()
        if p.exists():
            return p
    return None


def _resolve_bin(env_key: str, binary_name: str, extra_dirs: list[Path] | None = None) -> Path | None:
    explicit = os.environ.get(env_key, "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.exists() else None
    home = Path.home()
    candidates: list[Path | str | None] = [
        home / "opt" / "bin" / binary_name,
        home / ".local" / "bin" / binary_name,
    ]
    if extra_dirs:
        for d in extra_dirs:
            candidates.append(d / binary_name)
    which_hit = shutil.which(binary_name)
    if which_hit:
        candidates.append(which_hit)
    return _first_existing(*candidates)


def _default_xiaor_home() -> Path:
    for key in ("XIAOR_HOME", "AGENTS"):
        v = os.environ.get(key, "").strip()
        if v:
            return Path(v).expanduser()
    conventional = Path("/data/agents")
    if conventional.is_dir():
        return conventional
    return Path.home() / ".xiaor"


def load_yaml_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_yaml_strict(path: Path) -> dict[str, Any]:
    """An absent configuration may be created. An unreadable one must survive."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("xiaor.yaml 指向的文件不存在")
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("xiaor.yaml 的 YAML 语法无效") from exc
    if not isinstance(data, dict):
        raise ValueError("xiaor.yaml 的根节点必须是映射")
    return data


@dataclass(frozen=True)
class Settings:
    xiaor_home: Path
    xiaor_config: Path
    workbench_hosts: tuple[str, ...]
    workbench_port: int
    allow_public: bool
    static_dir: Path
    workbench_state_dir: Path
    upload_dir: Path
    board_dir: Path
    router_dir: Path
    router_db_path: Path
    jobs_dir: Path
    agentctl_bin: Path | None
    mem_sync_bin: Path | None
    mem_sync_config: Path
    skills_sync_bin: Path | None
    skills_sync_config: Path
    world_state_bin: Path | None
    agy_task_bin: Path | None
    agent_mail_url: str
    agent_mail_token: str
    beszel_url_env: str
    memory_dir_override: str
    skills_hub_dir_override: str
    mode: str
    auth_token: str = ""
    allowed_origins: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    security_config_unreadable: bool = False

    @property
    def memory_dir(self) -> Path:
        if self.memory_dir_override:
            return Path(self.memory_dir_override).expanduser()
        if self.mem_sync_config.is_file():
            try:
                cfg = json.loads(self.mem_sync_config.read_text(encoding="utf-8"))
                if cfg.get("repo"):
                    return Path(cfg["repo"]).expanduser()
            except Exception:
                pass
        for cand in (
            self.xiaor_home / "ai-memory",
            self.router_dir / "memory",
            Path.home() / ".ai-memory",
        ):
            if cand.is_dir():
                return cand
        return self.xiaor_home / "ai-memory"

    @property
    def memory_trash_file(self) -> Path:
        env_v = os.environ.get("MEMORY_TRASH_FILE", "").strip()
        if env_v:
            return Path(env_v).expanduser()
        return self.workbench_state_dir / "memory-trash.jsonl"

    @property
    def skills_hub_dir(self) -> Path:
        if self.skills_hub_dir_override:
            return Path(self.skills_hub_dir_override).expanduser()
        if self.skills_sync_config.is_file():
            try:
                raw = self.skills_sync_config.read_text(encoding="utf-8")
                cfg = json.loads(raw) if self.skills_sync_config.suffix == ".json" else yaml.safe_load(raw)
                if isinstance(cfg, dict):
                    for key in ("hub", "repo", "hub_dir", "skills_hub"):
                        if cfg.get(key):
                            return Path(str(cfg[key])).expanduser()
            except Exception:
                pass
        for cand in (
            self.xiaor_home / "skills-hub",
            Path.home() / ".skills-hub",
        ):
            if cand.is_dir():
                return cand
        return self.xiaor_home / "skills-hub"

    @property
    def beszel_url(self) -> str:
        if self.beszel_url_env:
            return self.beszel_url_env
        cfg = load_yaml_safe(self.xiaor_config)
        for path_keys in (
            ("beszel", "url"),
            ("workbench", "beszel_url"),
            ("monitor", "beszel_url"),
            ("patrol", "beszel_url"),
        ):
            cur: Any = cfg
            for k in path_keys:
                cur = cur.get(k) if isinstance(cur, dict) else None
            if isinstance(cur, str) and cur.strip():
                return cur.strip()
        return ""

    @property
    def agent_mail_enabled(self) -> bool:
        return bool(self.agent_mail_url) and self.agent_mail_url.lower() not in ("none", "disabled", "false", "off")


def build_settings() -> Settings:
    xiaor_home = _default_xiaor_home()
    router_dir = Path(os.environ.get("XIAOR_ROUTER_DIR", "") or (xiaor_home / "router")).expanduser()
    xiaor_config = Path(os.environ.get("XIAOR_CONFIG", "") or (router_dir / "xiaor.yaml")).expanduser()

    try:
        workbench = load_yaml_strict(xiaor_config).get("workbench", {})
        security_config_unreadable = False
    except (OSError, ValueError):
        # A malformed configuration may contain the only authentication token.
        # Keep the health endpoint available while denying protected requests.
        workbench = {}
        security_config_unreadable = True
    if not isinstance(workbench, dict):
        raise ValueError("workbench 必须是映射")
    auth_token = os.environ.get("XIAOR_WORKBENCH_TOKEN", "").strip() or workbench.get("auth_token", "")
    if not isinstance(auth_token, str):
        raise ValueError("workbench.auth_token 必须是字符串")
    origins = os.environ.get("XIAOR_ALLOWED_ORIGINS", workbench.get("allowed_origins", []))
    if isinstance(origins, str):
        origins = origins.split(",")
    if not isinstance(origins, list) or not all(isinstance(item, str) for item in origins):
        raise ValueError("workbench.allowed_origins 必须是来源列表")
    allowed_hosts = os.environ.get("XIAOR_ALLOWED_HOSTS", "").split(",")

    raw_hosts = os.environ.get("WORKBENCH_HOST", "127.0.0.1").strip()
    hosts = tuple(h.strip() for h in raw_hosts.split(",") if h.strip()) or ("127.0.0.1",)
    port = int(os.environ.get("WORKBENCH_PORT", "8788"))
    allow_public = os.environ.get("WORKBENCH_ALLOW_PUBLIC", "").strip().lower() in ("1", "true", "yes")

    repo_static = Path(__file__).resolve().parent.parent / "static"
    static_env = os.environ.get("WORKBENCH_STATIC_DIR", "").strip()
    if static_env:
        static_dir = Path(static_env).expanduser()
    elif (xiaor_home / "workbench" / "static").is_dir():
        static_dir = xiaor_home / "workbench" / "static"
    else:
        static_dir = repo_static

    workbench_state_dir = Path(
        os.environ.get("WORKBENCH_STATE_DIR", "") or (xiaor_home / "workbench" / "state")
    ).expanduser()
    upload_dir = Path(os.environ.get("WORKBENCH_UPLOAD_DIR", "") or (xiaor_home / "upload")).expanduser()
    board_dir = Path(os.environ.get("XIAOR_BOARD_DIR", "") or (xiaor_home / "board")).expanduser()
    jobs_dir = Path(os.environ.get("XIAOR_JOBS_DIR", "") or (xiaor_home / "jobs")).expanduser()

    db_override = os.environ.get("XIAOR_ROUTER_DB", "").strip()
    router_db_path = (
        Path(db_override).expanduser()
        if db_override
        else router_dir / "core" / "state" / "router.sqlite"
    )

    bin_extras = [xiaor_home / "bin"]
    agentctl_bin = _resolve_bin("AGENTCTL_BIN", "agentctl", bin_extras)
    mem_sync_bin = _resolve_bin("MEM_SYNC_BIN", "mem-sync", bin_extras)
    skills_sync_bin = _resolve_bin("SKILLS_SYNC_BIN", "skills-sync", bin_extras)
    world_state_bin = _resolve_bin("WORLD_STATE_BIN", "world-state", bin_extras)
    agy_task_bin = _resolve_bin("AGY_TASK_BIN", "agy-task", bin_extras)

    mem_sync_config = Path(
        os.environ.get("MEM_SYNC_CONFIG", "") or (Path.home() / ".config" / "mem-sync" / "config.json")
    ).expanduser()

    skills_cfg_env = os.environ.get("SKILLS_SYNC_CONFIG", "").strip()
    if skills_cfg_env:
        skills_sync_config = Path(skills_cfg_env).expanduser()
    else:
        skills_sync_config = (
            _first_existing(
                Path.home() / ".config" / "skills-sync" / "config.json",
                Path.home() / ".config" / "skills-sync" / "config.yaml",
            )
            or (Path.home() / ".config" / "skills-sync" / "config.json")
        )

    mail_url_raw = os.environ.get("AGENT_MAIL_URL", "http://127.0.0.1:8765").strip().rstrip("/")
    mail_token = os.environ.get("AGENT_MAIL_TOKEN", "").strip()
    beszel_url_env = os.environ.get("BESZEL_URL", "").strip()
    mode_env = os.environ.get("WORKBENCH_MODE", "").strip().lower()
    if mode_env in ("cluster", "standalone"):
        mode = mode_env
    else:
        mode = "cluster" if (xiaor_home / "workers").is_dir() else "standalone"

    return Settings(
        xiaor_home=xiaor_home,
        xiaor_config=xiaor_config,
        workbench_hosts=hosts,
        workbench_port=port,
        allow_public=allow_public,
        static_dir=static_dir,
        workbench_state_dir=workbench_state_dir,
        upload_dir=upload_dir,
        board_dir=board_dir,
        router_dir=router_dir,
        router_db_path=router_db_path,
        jobs_dir=jobs_dir,
        agentctl_bin=agentctl_bin,
        mem_sync_bin=mem_sync_bin,
        mem_sync_config=mem_sync_config,
        skills_sync_bin=skills_sync_bin,
        skills_sync_config=skills_sync_config,
        world_state_bin=world_state_bin,
        agy_task_bin=agy_task_bin,
        agent_mail_url=mail_url_raw,
        agent_mail_token=mail_token,
        beszel_url_env=beszel_url_env,
        memory_dir_override=os.environ.get("MEMORY_DIR", "").strip(),
        skills_hub_dir_override=os.environ.get("SKILLS_HUB_DIR", "").strip(),
        mode=mode,
        auth_token=auth_token.strip(),
        security_config_unreadable=security_config_unreadable,
        allowed_origins=tuple(item.strip() for item in origins if item.strip()),
        allowed_hosts=tuple(item.strip() for item in allowed_hosts if item.strip()),
    )


settings = build_settings()
