"""Tab 5: Skills & MCP Center router."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..config import settings
from ..services.agentctl_svc import call_agentctl, validate_target_name
from ..services.shell_util import backup_file, parse_json_output, run_cmd, safe_child, write_atomic

router = APIRouter(tags=["skills-mcp"])

SKILL_CATEGORIES = ("core", "equip", "academic", "tools", "_archive")
VALID_SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


class MatrixToggleRequest(BaseModel):
    target_id: str
    skill_id: str
    enabled: bool
    apply: bool = True


class SkillsSyncRequest(BaseModel):
    action: str = Field("both", pattern="^(both|sync|apply)$")


class SkillDocUpdateRequest(BaseModel):
    content: str
    sync: bool = False


class McpToggleRequest(BaseModel):
    name: str
    enabled: bool


class McpSaveRequest(BaseModel):
    name: str
    old: str = ""
    type: str = Field("stdio", pattern="^(stdio|http|sse|streamable-http)$")
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)


def _err(status: int, message: str, code: str = "SKILLS_ERROR") -> HTTPException:
    return HTTPException(status_code=status, detail={"ok": False, "error": message, "code": code})


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    if not m:
        return {}
    try:
        parsed = yaml.safe_load(m.group(1))
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if v is not None}
    except Exception:
        pass
    meta: dict[str, str] = {}
    for ln in m.group(1).splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta


async def _run_skills_sync(args: list[str], timeout: float = 35.0) -> tuple[int, Any, str, str]:
    if not settings.skills_sync_bin:
        return 127, None, "", "skills-sync 未安装"
    argv = [sys.executable, str(settings.skills_sync_bin), *args]
    code, out, err = await run_cmd(argv, timeout=timeout)
    return code, parse_json_output(out), out, err


def _scan_hub_skills(hub_dir: Path) -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    if not hub_dir.is_dir():
        return skills
    for cat in SKILL_CATEGORIES:
        cat_dir = hub_dir / cat
        if not cat_dir.is_dir():
            continue
        for sub in sorted(cat_dir.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            md = sub / "SKILL.md"
            if not md.is_file():
                continue
            txt = md.read_text(encoding="utf-8", errors="replace")
            fm = _parse_frontmatter(txt)
            skills.append(
                {
                    "id": f"{cat}/{sub.name}",
                    "name": fm.get("name") or sub.name,
                    "dir_name": sub.name,
                    "category": cat,
                    "description": fm.get("description") or "",
                    "rel_path": f"{cat}/{sub.name}/SKILL.md",
                    "archived": cat == "_archive",
                }
            )
    return skills


def _load_manifest(hub_dir: Path) -> tuple[Path, dict[str, Any]]:
    manifest_path = hub_dir / "manifest.yaml"
    if not manifest_path.is_file():
        return manifest_path, {}
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8", errors="replace"))
        return manifest_path, data if isinstance(data, dict) else {}
    except Exception:
        return manifest_path, {}


def _expand_skill_refs(refs: list[str], all_skills: list[dict[str, Any]], groups: dict[str, Any]) -> list[str]:
    """Expand category/group shorthands (e.g., `core/*`, `@academic`, or bare skill names) to canonical `cat/name` IDs."""
    by_id = {s["id"] for s in all_skills}
    by_name: dict[str, str] = {}
    for s in all_skills:
        if not s["archived"]:
            by_name.setdefault(s["dir_name"], s["id"])
            by_name.setdefault(s["name"], s["id"])

    resolved: list[str] = []

    def _add(item: str) -> None:
        if item in by_id and item not in resolved:
            resolved.append(item)

    def _walk(token: str, depth: int = 0) -> None:
        if depth > 4 or not isinstance(token, str):
            return
        t = token.strip()
        if not t:
            return
        if t.startswith("@") and t[1:] in groups:
            gval = groups[t[1:]]
            if isinstance(gval, list):
                for sub in gval:
                    _walk(str(sub), depth + 1)
            return
        if t in groups and isinstance(groups[t], list):
            for sub in groups[t]:
                _walk(str(sub), depth + 1)
            return
        if t.endswith("/*"):
            prefix = t[:-2]
            for s in all_skills:
                if s["category"] == prefix:
                    _add(s["id"])
            return
        if t in SKILL_CATEGORIES:
            for s in all_skills:
                if s["category"] == t:
                    _add(s["id"])
            return
        if t in by_id:
            _add(t)
        elif t in by_name:
            _add(by_name[t])

    for ref in refs:
        _walk(str(ref))
    return resolved


def _extract_manifest_targets(
    manifest: dict[str, Any], all_skills: list[dict[str, Any]], status_raw: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Support common manifest.yaml layouts (`nodes -> targets` or flat `targets`)."""
    groups = manifest.get("groups") if isinstance(manifest.get("groups"), dict) else {}
    targets_out: list[dict[str, Any]] = []

    status_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(status_raw, dict):
        for t in status_raw.get("targets") or []:
            if isinstance(t, dict):
                tid = t.get("id") or f"{t.get('node', '')}/{t.get('target') or t.get('cli') or t.get('name', '')}".strip("/")
                if tid:
                    status_by_id[tid] = t

    def _push_target(node: str, cli: str, entry: dict[str, Any]) -> None:
        tid = entry.get("id") or f"{node}/{cli}"
        raw_refs: list[str] = []
        for g in entry.get("groups") or []:
            raw_refs.append(f"@{g}" if not str(g).startswith("@") else str(g))
        s_refs = entry.get("skills") or entry.get("enable") or entry.get("enabled") or []
        if isinstance(s_refs, str):
            s_refs = [s_refs]
        raw_refs.extend(str(x) for x in s_refs)
        enabled = _expand_skill_refs(raw_refs, all_skills, groups)
        # Apply exclude/disable/disabled list if present
        excludes = set(
            _expand_skill_refs(
                list(entry.get("exclude") or entry.get("disable") or entry.get("disabled") or []),
                all_skills,
                groups,
            )
        )
        enabled = [s for s in enabled if s not in excludes]
        st = status_by_id.get(tid) or {}
        dir_str = str(entry.get("dir") or entry.get("path") or entry.get("target_dir") or st.get("dir") or "")
        active_links = st.get("active_links") or st.get("linked") or []
        broken_links = st.get("broken_links") or st.get("broken") or []
        targets_out.append(
            {
                "id": tid,
                "node": node,
                "cli": cli,
                "label": entry.get("label") or f"{node} · {cli}",
                "dir": dir_str,
                "enabled_skills": enabled,
                "active_links": active_links if isinstance(active_links, list) else [],
                "broken_links": broken_links if isinstance(broken_links, list) else [],
            }
        )

    nodes = manifest.get("nodes")
    if isinstance(nodes, dict):
        for node_name, node_val in nodes.items():
            if not isinstance(node_val, dict):
                continue
            sub_targets = node_val.get("targets") if isinstance(node_val.get("targets"), dict) else node_val
            for cli_name, cli_val in sub_targets.items():
                if cli_name in ("label", "description", "host"):
                    continue
                if isinstance(cli_val, dict):
                    _push_target(str(node_name), str(cli_name), cli_val)
                elif isinstance(cli_val, list):
                    _push_target(str(node_name), str(cli_name), {"skills": cli_val})

    flat_targets = manifest.get("targets")
    if isinstance(flat_targets, dict):
        for tid, entry in flat_targets.items():
            if isinstance(entry, dict):
                node = str(entry.get("node") or (tid.split("/", 1)[0] if "/" in tid else "local"))
                cli = str(entry.get("cli") or entry.get("target") or (tid.split("/", 1)[1] if "/" in tid else tid))
                _push_target(node, cli, {**entry, "id": tid})
    elif isinstance(flat_targets, list):
        for entry in flat_targets:
            if isinstance(entry, dict):
                node = str(entry.get("node") or "local")
                cli = str(entry.get("cli") or entry.get("target") or entry.get("name") or "default")
                _push_target(node, cli, entry)

    if not targets_out and status_by_id:
        for tid, st in status_by_id.items():
            parts = tid.split("/", 1)
            _push_target(parts[0], parts[1] if len(parts) > 1 else tid, st)

    return targets_out


async def get_skills_status_data() -> dict[str, Any]:
    hub_dir = settings.skills_hub_dir
    raw: dict[str, Any] = {}
    cli_ok = False
    if settings.skills_sync_bin:
        code, parsed, out, err = await _run_skills_sync(["status", "--json"], timeout=15)
        if code == 0 and isinstance(parsed, dict):
            raw = parsed
            cli_ok = True
            for key in ("hub", "repo", "hub_dir", "skills_hub"):
                if parsed.get(key) and Path(str(parsed[key])).expanduser().is_dir():
                    hub_dir = Path(str(parsed[key])).expanduser()
                    break

    skills = _scan_hub_skills(hub_dir)
    _, manifest = _load_manifest(hub_dir)
    targets = _extract_manifest_targets(manifest, skills, raw if cli_ok else None)

    broken = raw.get("broken_links")
    if isinstance(broken, list):
        broken_count = len(broken)
    elif isinstance(broken, int):
        broken_count = broken
    else:
        broken_count = sum(len(t.get("broken_links") or []) for t in targets)

    available = cli_ok or hub_dir.is_dir()
    return {
        "available": available,
        "ok": available and broken_count == 0,
        "hub_dir": str(hub_dir),
        "remote": raw.get("remote") or "",
        "head": raw.get("head") or "",
        "broken_links": broken_count,
        "targets_count": len(targets),
        "skills_count": len(skills),
        "targets": targets,
        "raw": raw,
    }


@router.get("/api/skills/status")
async def skills_status() -> dict[str, Any]:
    data = await get_skills_status_data()
    return {"ok": True, **data}


@router.get("/api/skills/matrix")
async def skills_matrix() -> dict[str, Any]:
    if settings.skills_sync_bin:
        code, parsed, _, _ = await _run_skills_sync(["list", "--json"], timeout=20)
        if code == 0 and isinstance(parsed, dict) and isinstance(parsed.get("skills"), list):
            return {
                "ok": True,
                "available": True,
                "categories": parsed.get("categories") or list(SKILL_CATEGORIES),
                "skills": parsed["skills"],
                "targets": parsed.get("targets") or [],
                "groups": parsed.get("groups") or {},
                "manifest_path": parsed.get("manifest_path") or str(settings.skills_hub_dir / "manifest.yaml"),
            }

    status_data = await get_skills_status_data()
    hub_dir = Path(status_data["hub_dir"])
    skills = _scan_hub_skills(hub_dir)
    manifest_path, manifest = _load_manifest(hub_dir)
    targets = _extract_manifest_targets(manifest, skills, status_data.get("raw") or None)
    return {
        "ok": True,
        "available": status_data["available"],
        "categories": list(SKILL_CATEGORIES),
        "skills": skills,
        "targets": targets,
        "groups": manifest.get("groups") if isinstance(manifest.get("groups"), dict) else {},
        "manifest_path": str(manifest_path),
    }


def _mutate_manifest_target(manifest_path: Path, target_id: str, skill_id: str, enabled: bool) -> bool:
    if not manifest_path.is_file():
        return False
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8", errors="replace"))
    if not isinstance(data, dict):
        return False

    node, cli = (target_id.split("/", 1) + [""])[:2]
    target_obj: dict[str, Any] | None = None

    nodes = data.get("nodes")
    if isinstance(nodes, dict) and node in nodes and isinstance(nodes[node], dict):
        node_dict = nodes[node]
        container = node_dict.get("targets") if isinstance(node_dict.get("targets"), dict) else node_dict
        if cli in container and isinstance(container[cli], dict):
            target_obj = container[cli]
    flat = data.get("targets")
    if target_obj is None and isinstance(flat, dict) and target_id in flat and isinstance(flat[target_id], dict):
        target_obj = flat[target_id]
    if target_obj is None and isinstance(flat, list):
        for entry in flat:
            if isinstance(entry, dict) and (
                entry.get("id") == target_id
                or f"{entry.get('node', '')}/{entry.get('cli') or entry.get('target') or entry.get('name', '')}" == target_id
            ):
                target_obj = entry
                break

    if target_obj is None:
        return False

    skills_key = "skills" if "skills" in target_obj else ("enable" if "enable" in target_obj else "skills")
    cur = list(target_obj.get(skills_key) or [])
    bare = skill_id.split("/", 1)[-1]
    if enabled:
        if skill_id not in cur and bare not in cur:
            cur.append(skill_id)
        for ex_key in ("exclude", "disable"):
            if isinstance(target_obj.get(ex_key), list):
                target_obj[ex_key] = [x for x in target_obj[ex_key] if x not in (skill_id, bare)]
    else:
        if skill_id in cur or bare in cur:
            cur = [x for x in cur if x not in (skill_id, bare)]
        else:
            # Skill may be included via a group/wildcard: record explicit exclude
            ex = list(target_obj.get("exclude") or [])
            if skill_id not in ex:
                ex.append(skill_id)
            target_obj["exclude"] = ex
    target_obj[skills_key] = cur

    backup_file(manifest_path, "bak")
    write_atomic(manifest_path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    return True


@router.post("/api/skills/matrix/toggle")
async def skills_matrix_toggle(body: MatrixToggleRequest) -> dict[str, Any]:
    status_data = await get_skills_status_data()
    hub_dir = Path(status_data["hub_dir"])
    manifest_path = hub_dir / "manifest.yaml"

    output = ""
    cli_handled = False
    applied = False
    if settings.skills_sync_bin:
        sub = "enable" if body.enabled else "disable"
        argv = [sub, body.target_id, body.skill_id, "--json"]
        if body.apply:
            argv.append("--apply")
        code, parsed, out, err = await _run_skills_sync(argv, timeout=30)
        if code == 0:
            cli_handled = True
            output = (out or "").strip()
            applied = bool((parsed or {}).get("applied", body.apply)) if isinstance(parsed, dict) else body.apply

    if not cli_handled:
        ok = _mutate_manifest_target(manifest_path, body.target_id, body.skill_id, body.enabled)
        if not ok:
            raise _err(404, f"未在 manifest.yaml 中找到目标 {body.target_id}", "TARGET_NOT_FOUND")
        if body.apply and settings.skills_sync_bin:
            code, _, out, err = await _run_skills_sync(["apply", "--json"], timeout=35)
            applied = code == 0
            if out or err:
                output = (output + "\n" + (out or err)).strip()

    refreshed = await skills_matrix()
    target = next((t for t in refreshed["targets"] if t["id"] == body.target_id), None)
    return {"ok": True, "target": target, "applied": applied, "output": output[:600]}


@router.post("/api/skills/sync")
async def skills_sync_trigger(body: SkillsSyncRequest) -> dict[str, Any]:
    if not settings.skills_sync_bin:
        raise _err(503, "skills-sync 未安装或未配置", "SKILLS_SYNC_UNAVAILABLE")

    sync_res: Any = None
    apply_res: Any = None
    ok = True
    if body.action in ("sync", "both"):
        code, parsed, out, err = await _run_skills_sync(["sync", "--json"], timeout=45)
        sync_res = parsed if parsed is not None else {"code": code, "out": out.strip(), "err": err.strip()}
        if code != 0:
            ok = False
    if body.action in ("apply", "both"):
        code, parsed, out, err = await _run_skills_sync(["apply", "--json"], timeout=45)
        apply_res = parsed if parsed is not None else {"code": code, "out": out.strip(), "err": err.strip()}
        if code != 0:
            ok = False
    return {"ok": ok, "sync_result": sync_res, "apply_result": apply_res}


def _resolve_skill_md(hub_dir: Path, category: str, name: str) -> Path:
    if category not in SKILL_CATEGORIES:
        raise ValueError(f"非法的技能分类：{category}")
    if not VALID_SKILL_RE.match(name):
        raise ValueError(f"非法的技能名称：{name}")
    return safe_child(hub_dir, category, name, "SKILL.md")


@router.get("/api/skills/doc/{category}/{name}")
async def get_skill_doc(category: str, name: str) -> dict[str, Any]:
    status_data = await get_skills_status_data()
    hub_dir = Path(status_data["hub_dir"])
    try:
        md = _resolve_skill_md(hub_dir, category, name)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_SKILL") from exc
    if not md.is_file():
        raise _err(404, f"找不到技能文档 {category}/{name}/SKILL.md", "NOT_FOUND")
    content = md.read_text(encoding="utf-8", errors="replace")
    return {
        "ok": True,
        "id": f"{category}/{name}",
        "category": category,
        "name": name,
        "content": content,
        "frontmatter": _parse_frontmatter(content),
    }


@router.put("/api/skills/doc/{category}/{name}")
async def put_skill_doc(category: str, name: str, body: SkillDocUpdateRequest) -> dict[str, Any]:
    status_data = await get_skills_status_data()
    hub_dir = Path(status_data["hub_dir"])
    try:
        md = _resolve_skill_md(hub_dir, category, name)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_SKILL") from exc
    if not body.content.lstrip().startswith("---"):
        raise _err(400, "SKILL.md 必须以 --- YAML frontmatter 开头", "INVALID_FRONTMATTER")
    if md.is_file():
        backup_file(md, "bak")
    write_atomic(md, body.content)

    synced = False
    if body.sync and settings.skills_sync_bin:
        code, _, _, _ = await _run_skills_sync(["sync", "--json"], timeout=45)
        synced = code == 0
    return {"ok": True, "id": f"{category}/{name}", "synced": synced}


# ---------------- MCP Servers Management ----------------


def _claude_json_path(cfg_dir: Path) -> Path:
    return cfg_dir / ".claude.json"


def _disabled_mcp_path(cfg_dir: Path) -> Path:
    return cfg_dir / "mcp-disabled.json"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_600(path: Path, data: dict[str, Any]) -> None:
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)


async def _get_target_cfg_dir(target: str) -> tuple[str, Path]:
    validate_target_name(target)
    code, parsed, out, err = await call_agentctl(settings, ["config", "get", target], timeout=20)
    if code == 0 and isinstance(parsed, dict) and parsed.get("cfg"):
        return str(parsed.get("kind") or "claude"), Path(parsed["cfg"])
    if target == "router":
        return "claude", settings.router_dir / "ctx" / "claude"
    cand = settings.xiaor_home / "workers" / target / "ctx" / "claude"
    if cand.is_dir():
        return "claude", cand
    raise FileNotFoundError(f"找不到目标 {target} 的配置目录")


def _format_mcp_server(name: str, spec: Any, enabled: bool) -> dict[str, Any]:
    d = spec if isinstance(spec, dict) else {}
    return {
        "name": name,
        "type": d.get("type") or ("http" if d.get("url") else "stdio"),
        "command": d.get("command") or "",
        "args": d.get("args") if isinstance(d.get("args"), list) else [],
        "url": d.get("url") or "",
        "enabled": enabled,
    }


@router.get("/api/mcp/targets")
async def get_mcp_targets() -> dict[str, Any]:
    target_names: list[str] = []
    if settings.agentctl_bin:
        code, parsed, _, _ = await call_agentctl(settings, ["targets"], timeout=20)
        if code == 0 and isinstance(parsed, list):
            target_names = [str(t["name"]) for t in parsed if isinstance(t, dict) and t.get("name")]
    if not target_names:
        target_names = ["router"]

    results: list[dict[str, Any]] = []
    for tname in target_names:
        try:
            kind, cfg_dir = await _get_target_cfg_dir(tname)
        except Exception:
            continue
        cj = _read_json_dict(_claude_json_path(cfg_dir))
        active = cj.get("mcpServers") if isinstance(cj.get("mcpServers"), dict) else {}
        disabled = _read_json_dict(_disabled_mcp_path(cfg_dir))
        servers: list[dict[str, Any]] = []
        for sname, spec in sorted(active.items()):
            servers.append(_format_mcp_server(sname, spec, enabled=True))
        for sname, spec in sorted(disabled.items()):
            if sname not in active:
                servers.append(_format_mcp_server(sname, spec, enabled=False))
        results.append({"target": tname, "kind": kind, "servers": servers})

    return {"ok": True, "targets": results}


@router.post("/api/mcp/targets/{target}/toggle")
async def toggle_mcp_server(target: str, body: McpToggleRequest) -> dict[str, Any]:
    try:
        _, cfg_dir = await _get_target_cfg_dir(target)
    except (ValueError, FileNotFoundError) as exc:
        raise _err(404, str(exc), "TARGET_NOT_FOUND") from exc

    cj_path = _claude_json_path(cfg_dir)
    dis_path = _disabled_mcp_path(cfg_dir)
    cj = _read_json_dict(cj_path)
    servers = cj.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        cj["mcpServers"] = servers
    disabled = _read_json_dict(dis_path)

    if body.enabled:
        if body.name in servers:
            return {"ok": True, "target": target, "name": body.name, "enabled": True}
        if body.name not in disabled:
            raise _err(404, f"目标 {target} 下未找到已禁用的 MCP：{body.name}", "MCP_NOT_FOUND")
        servers[body.name] = disabled.pop(body.name)
    else:
        if body.name in disabled and body.name not in servers:
            return {"ok": True, "target": target, "name": body.name, "enabled": False}
        if body.name not in servers:
            raise _err(404, f"目标 {target} 下未找到已启用的 MCP：{body.name}", "MCP_NOT_FOUND")
        disabled[body.name] = servers.pop(body.name)

    _write_json_600(cj_path, cj)
    _write_json_600(dis_path, disabled)
    return {"ok": True, "target": target, "name": body.name, "enabled": body.enabled}


@router.post("/api/mcp/targets/{target}/servers")
async def save_mcp_server(target: str, body: McpSaveRequest) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    payload = body.model_dump()
    if settings.agentctl_bin:
        _, parsed, out, err = await call_agentctl(
            settings, ["config", "mcp-save", target], stdin_text=json.dumps(payload, ensure_ascii=False), timeout=25
        )
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise _err(400, str((parsed or {}).get("error") or err or out or "保存 MCP 失败")[:300])
        return parsed

    # Standalone fallback when agentctl is absent
    _, cfg_dir = await _get_target_cfg_dir(target)
    cj_path = _claude_json_path(cfg_dir)
    cj = _read_json_dict(cj_path)
    servers = cj.setdefault("mcpServers", {})
    if body.old and body.old != body.name:
        servers.pop(body.old, None)
    entry: dict[str, Any] = {"type": body.type}
    if body.type == "stdio":
        entry["command"] = body.command
        if body.args:
            entry["args"] = body.args
        if body.env:
            entry["env"] = body.env
    else:
        entry["url"] = body.url
        if body.headers:
            entry["headers"] = body.headers
    servers[body.name] = entry
    _write_json_600(cj_path, cj)
    return {"ok": True, "name": body.name, "entry": entry}


@router.delete("/api/mcp/targets/{target}/servers/{name}")
async def delete_mcp_server(target: str, name: str) -> dict[str, Any]:
    try:
        _, cfg_dir = await _get_target_cfg_dir(target)
    except (ValueError, FileNotFoundError) as exc:
        raise _err(404, str(exc), "TARGET_NOT_FOUND") from exc

    if settings.agentctl_bin:
        await call_agentctl(settings, ["config", "mcp-del", target, name], timeout=20)
    else:
        cj_path = _claude_json_path(cfg_dir)
        cj = _read_json_dict(cj_path)
        if isinstance(cj.get("mcpServers"), dict):
            cj["mcpServers"].pop(name, None)
            _write_json_600(cj_path, cj)

    dis_path = _disabled_mcp_path(cfg_dir)
    disabled = _read_json_dict(dis_path)
    if name in disabled:
        disabled.pop(name, None)
        _write_json_600(dis_path, disabled)
    return {"ok": True, "target": target, "name": name}


@router.post("/api/mcp/targets/{target}/check")
async def check_mcp_servers(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    if not settings.agentctl_bin:
        raise _err(503, "agentctl 未安装，无法执行 MCP 探测", "AGENTCTL_UNAVAILABLE")
    _, parsed, out, err = await call_agentctl(settings, ["config", "mcp-check", target], timeout=125)
    if not isinstance(parsed, dict):
        raise _err(500, (err or out or "MCP 探测失败")[:300])
    return parsed
