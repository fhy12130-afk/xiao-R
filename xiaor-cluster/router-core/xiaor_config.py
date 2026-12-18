"""Unified external configuration loader for Xiaor router core.

Reads XIAOR_HOME (fallback: AGENTS -> repo/deploy parent) and XIAOR_CONFIG
(fallback: ${XIAOR_HOME}/router/xiaor.yaml). Zero hardcoded personal names,
device names, or fixed schedules; safe defaults keep optional cluster patrol
disabled unless explicitly enabled in xiaor.yaml.
"""

from __future__ import annotations

import copy
import json
import os
import re
import socket
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None


DEFAULT_CONFIG: dict = {
    "version": 2,
    "identity": {
        "name": "小r",
        "node": "",
        "timezone": "Asia/Shanghai",
        "persona_path": "router/core/persona.md",
        "instructions_path": "router/core/instructions.md",
    },
    "paths": {
        "workspace": "router/workspace",
        "skills_dir": "router/skills",
        "reports_dir": "router/reports",
        "logs_dir": "router/logs",
        "board_dir": "board",
        "workers_dir": "workers",
        "jobs_dir": "jobs",
        "secrets_dir": "secrets",
        "memory_dir": "router/memory",
        "state_dir": "router/state",
        "person_dir": "router/person",
        "evolve_dir": "router/evolve",
        "protected_dir": "router/protected",
        "skills_draft_dir": "router/skills/_draft",
        "session_dir": "router/sessions",
        "stickers_dir": "router/stickers",
        "exec_settings": "router/agy-router-settings.json",
        "bin_dir": "~/opt/bin",
        "conf_dir": "~/.config/xiaor",
        "weclaw_dir": "~/.weclaw",
    },
    "channels": {
        "wechat_enabled": False,
        "wechat_window_remind_enabled": True,
        "wechat_window_remind_hours": 20.0,
        "wechat_window_max_hours": 23.8,
        "wechat_window_pre_quiet_lead_minutes": 90,
        "wechat_api": "http://127.0.0.1:18012/api/send",
        "sticker_base_url": "http://127.0.0.1:8788/stickers",
        "wechat_coalesce": True,
        "wechat_debounce_seconds": 8.0,
        "wechat_media_debounce_seconds": 15.0,
        "wechat_debounce_max_wait_seconds": 40.0,
        "wechat_interject_enabled": True,
        "wechat_interject_debounce_seconds": 4.0,
        "wechat_interject_max_rounds": 3,
    },
    "quiet_hours": {
        "start": "00:00",
        "end": "09:00",
    },
    "patrol": {
        "enabled": False,
        "interval_minutes": 20,
        "briefing_enabled": True,
        "briefing_times": ["11:50", "23:00"],
        "briefing_window_minutes": 12,
        "update_summary_md": True,
        "max_wechat_bytes": 1500,
        "quiet_hours": {
            "start": "00:00",
            "end": "09:00",
        },
        "alert_levels": {
            "auto_heal": "silent",
            "high": "wechat",
            "decision": "wechat",
        },
        "checks": {
            "deadlock_minutes": 30,
            "stalled_oneshot_min_minutes": 20,
            "stalled_oneshot_max_hours": 48,
            "stale_inbox_min_minutes": 45,
            "stale_inbox_max_hours": 24,
            "disk_warn_percent": 88,
            "check_wechat_delivery": True,
            "check_mem_sync": True,
            "check_backups": True,
            "backup_status_path": "/data/backups/status.json",
            "backup_max_age_hours": 30,
            "check_world_state": True,
            "world_state_max_age_minutes": 15,
            "check_gpu_idle": False,
            "gpu_meter_path": "",
            "services": [],
            "system_services": [],
        },
        "auto_remediate": {
            "enabled": True,
            "model": "gemini-4-neon-medium",
            "lane": "xiaor-bg",
            "cooldown_minutes": 30,
            "max_per_24h": 6,
            "timeout_seconds": 300,
            "tool_stall_seconds": 120,
        },
        "llm": {
            "patrol_tier": "fast",
            "briefing_tier": "fast",
            "timeout_seconds": 240,
        },
    },
    "skills": {
        "core": [],
        "equip": [],
    },
    "heavy_workers": {},
    "beszel": {
        "url": "",
        "api_url": "http://127.0.0.1:8090",
        "db_path": "",
        "embed_allowed": False,
    },
}


def xiaor_home() -> Path:
    """Resolve XIAOR_HOME without hardcoding any machine-specific directory."""
    env_home = (os.environ.get("XIAOR_HOME") or os.environ.get("AGENTS") or "").strip()
    if env_home:
        return Path(os.path.expanduser(env_home)).resolve()
    here = Path(__file__).resolve()
    if here.parent.name == "core" and here.parent.parent.name == "router":
        return here.parent.parent.parent
    if here.parent.parent.name == "releases" and here.parent.parent.parent.name == "router":
        return here.parent.parent.parent.parent
    abs_here = Path(os.path.abspath(__file__))
    if abs_here.parent.name in ("core", "current") and abs_here.parent.parent.name == "router":
        return abs_here.parent.parent.parent
    return Path.home() / ".xiaor"


def resolve_state_dir(cfg=None, core_dir=None, *, home=None) -> Path:
    """Select the migrated state or the legacy one without creating either."""
    override = os.environ.get("XIAOR_STATE_DIR")
    if override:
        return Path(override).expanduser()
    shared = (Path(home) if home is not None else xiaor_home()) / "router" / "state"
    legacy = (Path(core_dir) if core_dir else Path(__file__).resolve().parent) / "state"
    shared_db = shared / "router.sqlite"
    legacy_db = legacy / "router.sqlite"
    if shared_db.is_file():
        if not legacy_db.exists() or shared_db.samefile(legacy_db):
            return shared
        if legacy_db.is_file():
            shared_size = shared_db.stat().st_size
            legacy_size = legacy_db.stat().st_size
            if shared_size and legacy_size:
                raise RuntimeError(f"检测到两份独立的非空 Router 数据库：{shared_db} 与 {legacy_db}。"
                                   "请核对后设置 XIAOR_STATE_DIR。")
            if shared_size and not legacy_size:
                return shared
    if (shared / ".state_ready").is_file():
        return shared
    return legacy


def config_path(override: str | os.PathLike | None = None) -> Path:
    if override:
        return Path(os.path.expanduser(str(override))).resolve()
    env_cfg = (os.environ.get("XIAOR_CONFIG") or "").strip()
    if env_cfg:
        return Path(os.path.expanduser(env_cfg)).resolve()
    return xiaor_home() / "router" / "xiaor.yaml"


def _deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _parse_scalar(val: str):
    s = val.strip()
    if not s or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(x) for x in inner.split(",")]
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _fallback_yaml_load(text: str) -> dict:
    """Minimal zero-dependency YAML loader for standard indented mappings/lists."""
    raw = text.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    lines = []
    for ln in text.splitlines():
        cleaned = _strip_yaml_comment(ln).rstrip()
        if cleaned.strip():
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            lines.append((indent, cleaned.lstrip(" ")))

    def parse_block(idx: int, min_indent: int):
        if idx >= len(lines):
            return {}, idx
        if lines[idx][1].startswith("- "):
            arr = []
            list_indent = lines[idx][0]
            while idx < len(lines) and lines[idx][0] == list_indent and lines[idx][1].startswith("- "):
                item_txt = lines[idx][1][2:].strip()
                idx += 1
                if item_txt:
                    arr.append(_parse_scalar(item_txt))
                elif idx < len(lines) and lines[idx][0] > list_indent:
                    sub, idx = parse_block(idx, lines[idx][0])
                    arr.append(sub)
            return arr, idx

        obj = {}
        while idx < len(lines):
            ind, content = lines[idx]
            if ind < min_indent:
                break
            if ind > min_indent or ":" not in content:
                idx += 1
                continue
            key, _, rest = content.partition(":")
            key = key.strip().strip('"').strip("'")
            rest = rest.strip()
            idx += 1
            if rest:
                obj[key] = _parse_scalar(rest)
            elif idx < len(lines) and lines[idx][0] > ind:
                sub, idx = parse_block(idx, lines[idx][0])
                obj[key] = sub
            else:
                obj[key] = {}
        return obj, idx

    parsed, _ = parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def load_config(override: str | os.PathLike | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    p = config_path(override)
    if p.is_file():
        text = p.read_text(encoding="utf-8", errors="replace")
        loaded = yaml.safe_load(text) if yaml is not None else _fallback_yaml_load(text)
        if isinstance(loaded, dict):
            cfg = _deep_merge(cfg, loaded)
    p_qh = (cfg.get("patrol") or {}).get("quiet_hours")
    if isinstance(p_qh, dict) and p_qh.get("start") and p_qh.get("end"):
        cfg["quiet_hours"] = dict(p_qh)
    return cfg


def resolve_path(cfg: dict | None, key: str, default_rel: str = "") -> Path:
    cfg = cfg or load_config()
    raw = (cfg.get("paths") or {}).get(key) or default_rel
    if not raw:
        return xiaor_home()
    raw = os.path.expandvars(str(raw))
    if raw.startswith("~"):
        return Path(os.path.expanduser(raw))
    p = Path(raw)
    if p.is_absolute():
        return p
    return xiaor_home() / p


def resolve_identity_file(cfg: dict | None, key: str, fallback_name: str) -> Path:
    cfg = cfg or load_config()
    raw = (cfg.get("identity") or {}).get(key)
    if raw:
        raw = os.path.expandvars(str(raw))
        p = Path(os.path.expanduser(raw)) if raw.startswith("~") else Path(raw)
        if not p.is_absolute():
            p = xiaor_home() / p
        if p.is_file():
            return p
    return Path(__file__).resolve().with_name(fallback_name)


def get_tz(cfg: dict | None = None) -> ZoneInfo:
    cfg = cfg or load_config()
    tz_name = (cfg.get("identity") or {}).get("timezone") or os.environ.get("XIAOR_TZ") or "Asia/Shanghai"
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def node_name(cfg: dict | None = None) -> str:
    cfg = cfg or load_config()
    return (cfg.get("identity") or {}).get("node") or socket.gethostname()


def assistant_name(cfg: dict | None = None) -> str:
    cfg = cfg or load_config()
    return (cfg.get("identity") or {}).get("name") or "小r"


def _parse_hhmm(val: str | int, default_min: int) -> int:
    if isinstance(val, int):
        return (val % 24) * 60
    s = str(val or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return default_min
    h, mn = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mn <= 59:
        return h * 60 + mn
    return default_min


def _quiet_minutes(cfg: dict) -> tuple[int, int] | None:
    qh = (cfg.get("patrol") or {}).get("quiet_hours") or cfg.get("quiet_hours") or {}
    start_s = qh.get("start")
    end_s = qh.get("end")
    if start_s is None or end_s is None:
        return None
    start_m = _parse_hhmm(start_s, 0)
    end_m = _parse_hhmm(end_s, 9 * 60)
    return (start_m, end_m) if start_m != end_m else None


def in_quiet_hours(cfg: dict | None = None, now: datetime | None = None) -> bool:
    cfg = cfg or load_config()
    minutes = _quiet_minutes(cfg)
    if minutes is None:
        return False
    start_m, end_m = minutes
    dt = now or datetime.now(get_tz(cfg))
    cur_m = dt.hour * 60 + dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def next_quiet_hours(cfg: dict, now: datetime) -> tuple[datetime, datetime] | None:
    """Return the next quiet interval starting after now, in the same local timezone."""
    minutes = _quiet_minutes(cfg)
    if minutes is None:
        return None
    start_m, end_m = minutes
    start = now.replace(hour=start_m // 60, minute=start_m % 60, second=0, microsecond=0)
    if start <= now:
        start += timedelta(days=1)
    end = start + timedelta(minutes=(end_m - start_m) % (24 * 60))
    return start, end


def is_patrol_enabled(cfg: dict | None = None) -> bool:
    cfg = cfg or load_config()
    return bool((cfg.get("patrol") or {}).get("enabled", False))


def get_briefing_times(cfg: dict | None = None) -> list[str]:
    cfg = cfg or load_config()
    times = (cfg.get("patrol") or {}).get("briefing_times") or []
    out = []
    for item in times:
        s = str(item).strip()
        if re.fullmatch(r"\d{1,2}:\d{2}", s):
            h, mn = map(int, s.split(":"))
            if 0 <= h <= 23 and 0 <= mn <= 59:
                out.append(f"{h:02d}:{mn:02d}")
    return out


def get_wechat_api(cfg: dict | None = None) -> str:
    cfg = cfg or load_config()
    return (cfg.get("channels") or {}).get("wechat_api") or "http://127.0.0.1:18012/api/send"


def _parse_skill_frontmatter(path: Path) -> tuple[str, str]:
    name = path.parent.name
    desc = ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return name, desc
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].splitlines():
                if ":" not in line:
                    continue
                k, _, v = line.partition(":")
                k = k.strip().lower()
                v = v.strip().strip('"').strip("'")
                if k == "name" and v:
                    name = v
                elif k == "description" and v:
                    desc = v
    return name, desc


def list_mounted_skills(cfg: dict | None = None) -> list[dict]:
    cfg = cfg or load_config()
    skills_dir = resolve_path(cfg, "skills_dir", "router/skills")
    if not skills_dir.is_dir():
        return []
    out = []
    root = skills_dir.resolve()
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        try:
            if entry.name.startswith(("_", ".")) or not entry.is_dir():
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            # A public alias pointing back into the local draft/archive tree
            # must not activate it. External mounted skill libraries still work.
            target = skill_md.resolve()
            if target.is_relative_to(root) and any(
                part.startswith(("_", ".")) for part in target.relative_to(root).parts[:-1]
            ):
                continue
            name, desc = _parse_skill_frontmatter(skill_md)
            layer = "equip" if name.startswith("equip-") else "core"
            out.append({
                "name": name,
                "layer": layer,
                "description": desc,
                "path": str(skill_md),
            })
        except OSError:
            continue
    return out
