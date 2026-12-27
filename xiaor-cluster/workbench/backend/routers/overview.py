"""Tab 1: Overview Cockpit router — aggregates all cluster / standalone truth sources."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from fastapi import APIRouter, Query

from ..config import settings
from ..services.agentctl_svc import call_agentctl
from ..services.memory_parser import resolve_md_path
from ..services.shell_util import cli_env, now_iso, parse_json_output, run_cmd
from .evolve import overview_evolve
from .mail_proxy import fetch_recent_mail
from .memory import get_mem_sync_status_data
from .skills import get_skills_status_data

router = APIRouter(prefix="/api/overview", tags=["overview"])


def _read_live_state() -> dict[str, Any]:
    path = settings.board_dir / "LIVE-STATE.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else None
    except (OSError, ValueError, RecursionError):
        raw = None
    if not isinstance(raw, dict):
        return {"available": False, "updated_str": "", "gpu": {"cards": []}, "hpc": {}, "infra": {}, "research": {}, "raw": {}}

    infra = raw.get("infra") if isinstance(raw.get("infra"), dict) else {}
    hpc = raw.get("hpc") if isinstance(raw.get("hpc"), dict) else {}
    # Normalize workstation key without hardcoding hostnames
    workstation: dict[str, Any] = {}
    for k, v in hpc.items():
        if k not in ("nas", "recent_hpc_board") and isinstance(v, dict):
            workstation[k] = v

    disks = {}
    mem_str = ""
    for k, v in infra.items():
        if k.endswith("_disks") and isinstance(v, dict):
            disks = v
        elif k.endswith("_mem") and isinstance(v, str):
            mem_str = v

    return {
        "available": True,
        "updated_str": raw.get("updated_str") or "",
        "gpu": raw.get("gpu") or {"cards": []},
        "hpc": {
            "nas": hpc.get("nas") or {},
            "workstation": workstation,
            "recent_hpc_board": hpc.get("recent_hpc_board") or [],
        },
        "infra": {
            "beszel_hosts": infra.get("beszel_hosts") or [],
            "disks": disks,
            "mem": mem_str,
            "services": infra.get("services") or {},
        },
        "research": raw.get("research") or {},
        "raw": raw,
    }


async def _read_ultra_quota() -> dict[str, Any]:
    if not settings.agy_task_bin:
        return {"available": False}
    try:
        status = [str(settings.agy_task_bin), "--status"]
        code, out, err = await run_cmd([*status, "--cached-only"], timeout=10)
        # A legacy --status normally runs a network quota probe. Disable it only for this child.
        if code == 2 and (not err or "--cached-only" in err):
            code, out, _ = await run_cmd(status, timeout=10, env=cli_env({"AGY_QUOTA_GUARD_DISABLE": "1"}))
    except OSError:
        return {"available": False}
    data = parse_json_output(out)
    if code != 0 or not isinstance(data, dict):
        return {"available": False}
    quota = {
        "available": True,
        "batch_5h": data.get("last_5h"),
        "batch_max_5h": data.get("max_5h"),
        "batch_24h": data.get("last_24h"),
        "batch_max_day": data.get("max_day"),
        "batch_pacing_sec": data.get("batch_pacing_sec"),
        "execution_lock_enabled": data.get("execution_lock_enabled"),
        "inflight_by_lane": data.get("inflight_by_lane"),
        "cache_age_sec": data.get("cache_age_sec"),
        "tunables": data.get("tunables"),
        "cooldown": data.get("cooldown"),
        "by_module_24h": data.get("by_module_24h") or {},
    }
    for lane in ("interactive", "selftask", "xiaor_bg", "aggregate"):
        for field in ("5h", "max_5h", "24h", "max_day"):
            key = f"{lane}_{field}"
            quota[key] = data.get(key)
    return quota


def _read_agents_registry() -> dict[str, Any]:
    try:
        path = resolve_md_path(settings.memory_dir, "AGENTS-REGISTRY.md")
    except (ValueError, FileNotFoundError):
        return {"available": False, "path": "AGENTS-REGISTRY.md", "entries": [], "raw_md": ""}
    raw = path.read_text(encoding="utf-8", errors="replace")
    entries: list[dict[str, str]] = []
    in_table = False
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [re.sub(r"\*\*|`", "", c.strip()) for c in s.strip("|").split("|")]
            if all(set(c) <= {"-", ":", " "} for c in cells):
                in_table = True
                continue
            if not in_table:
                continue
            if len(cells) >= 6:
                entries.append(
                    {
                        "node": cells[0],
                        "agent": cells[1],
                        "entry": cells[2],
                        "model": cells[3],
                        "role": cells[4],
                        "status": cells[5],
                    }
                )
        elif in_table:
            break
    return {"available": True, "path": "AGENTS-REGISTRY.md", "entries": entries, "raw_md": raw}


def _read_open_decisions(live_state: dict[str, Any]) -> dict[str, Any]:
    path = settings.board_dir / "OPEN-DECISIONS.md"
    pending_reviews = (live_state.get("research") or {}).get("open_reviews") or []
    if not path.is_file():
        return {
            "available": bool(pending_reviews),
            "count": len(pending_reviews),
            "items": [],
            "pending_reviews": pending_reviews,
            "raw_md": "",
        }
    raw = path.read_text(encoding="utf-8", errors="replace")
    items: list[dict[str, Any]] = []
    blocks = re.split(r"(?m)^(?=\d+\.\s+)", raw)
    for blk in blocks:
        m = re.match(r"^(\d+)\.\s+\*{0,2}(.+?)\*{0,2}\s*$", blk.splitlines()[0] if blk.splitlines() else "")
        if not m:
            continue
        idx = int(m.group(1))
        title = m.group(2).strip()
        src_m = re.search(r"\*\*来源\*\*[：:]\s*(.+)", blk)
        age_m = re.search(r"\*\*挂了多久\*\*[：:]\s*(.+)", blk)
        q_m = re.search(r"\*\*要拍板的具体问题\*\*[：:]\s*(.+)", blk)
        opt_m = re.search(r"\*\*建议选项\*\*[：:]\s*(.+)", blk)
        items.append(
            {
                "index": idx,
                "title": title,
                "source": src_m.group(1).strip() if src_m else "",
                "age": age_m.group(1).strip() if age_m else "",
                "question": q_m.group(1).strip() if q_m else "",
                "options": opt_m.group(1).strip() if opt_m else "",
            }
        )
    return {
        "available": True,
        "count": len(items),
        "updated_at": path.stat().st_mtime,
        "items": items,
        "pending_reviews": pending_reviews,
        "raw_md": raw,
    }


async def _read_targets_summary() -> list[dict[str, Any]]:
    if not settings.agentctl_bin:
        return []
    code, parsed, _, _ = await call_agentctl(settings, ["targets"], timeout=20)
    if code != 0 or not isinstance(parsed, list):
        return []
    return [
        {
            "name": t.get("name"),
            "kind": t.get("kind"),
            "running": bool(t.get("running")),
            "sched": bool(t.get("sched")),
            "paused": bool(t.get("paused")),
            "pause_note": t.get("pause_note") or "",
            "sessions": int(t.get("sessions") or 0),
            "activity": t.get("activity") or 0,
        }
        for t in parsed
        if isinstance(t, dict)
    ]


async def _build_overview(fresh: bool = False) -> dict[str, Any]:
    if fresh and settings.world_state_bin:
        await run_cmd([str(settings.world_state_bin)], timeout=25)

    live_state = _read_live_state()
    agents_registry = _read_agents_registry()
    open_decisions = _read_open_decisions(live_state)

    ultra_quota, mem_sync, skills_sync, recent_mail, targets_summary, evolve = await asyncio.gather(
        _read_ultra_quota(),
        get_mem_sync_status_data(),
        get_skills_status_data(),
        fetch_recent_mail(limit=8),
        _read_targets_summary(),
        asyncio.to_thread(_read_evolve),
        return_exceptions=False,
    )

    return {
        "ok": True,
        "updated_at": now_iso(),
        "mode": settings.mode,
        "live_state": live_state,
        "ultra_quota": ultra_quota,
        "agents_registry": agents_registry,
        "mem_sync": mem_sync,
        "skills_sync": {
            "available": skills_sync.get("available", False),
            "ok": skills_sync.get("ok", False),
            "head": skills_sync.get("head", ""),
            "broken_links": skills_sync.get("broken_links", 0),
            "targets_count": skills_sync.get("targets_count", 0),
            "skills_count": skills_sync.get("skills_count", 0),
            "raw": skills_sync.get("raw", {}),
        },
        "open_decisions": open_decisions,
        "recent_mail": recent_mail,
        "targets_summary": targets_summary,
        "evolve": evolve,
    }


def _read_evolve() -> dict[str, Any]:
    try:
        return overview_evolve()
    except OSError:
        return {"unread_alerts": [], "unread_count": None, "stage": None, "frozen": None,
                "blind": None, "current_sha": None, "lkg_sha": None, "error": "无法读取自迭代状态"}


@router.get("")
async def get_overview(fresh: int = Query(0, ge=0, le=1)) -> dict[str, Any]:
    return await _build_overview(fresh=bool(fresh))


@router.post("/refresh")
async def refresh_overview() -> dict[str, Any]:
    return await _build_overview(fresh=True)
