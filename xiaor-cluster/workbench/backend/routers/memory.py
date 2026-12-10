"""Tab 4: Shared Memory Center router — memory-manager + mem-sync integration."""
from __future__ import annotations

import sys
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import settings
from ..services.memory_parser import (
    RestoreConflict,
    add_memory_entry,
    conflict_files,
    delete_memory_entry,
    delete_memory_file,
    list_memory_state,
    load_memory_file,
    parse_conflict_file,
    resolve_md_path,
    restore_from_trash,
    trash_append,
    trash_read,
    update_memory_entry,
)
from ..services.shell_util import parse_json_output, run_cmd, write_atomic

router = APIRouter(prefix="/api/memory", tags=["memory"])


class EntryCreateRequest(BaseModel):
    text: str
    auto_date: bool = True


class EntryUpdateRequest(BaseModel):
    text: str


class FilePutRequest(BaseModel):
    content: str


class ConflictResolveRequest(BaseModel):
    action: str = Field("mark_resolved", pattern="^(mark_resolved|apply_remote|apply_custom)$")
    custom_content: str | None = None
    sync: bool = True


def _err(status: int, message: str, code: str = "MEMORY_ERROR") -> HTTPException:
    return HTTPException(status_code=status, detail={"ok": False, "error": message, "code": code})


async def _run_mem_sync(args: list[str], timeout: float = 45.0) -> tuple[int, Any, str, str]:
    if not settings.mem_sync_bin:
        return 127, None, "", "mem-sync 未安装"
    argv = [sys.executable, str(settings.mem_sync_bin)]
    if settings.mem_sync_config.is_file():
        argv += ["--config", str(settings.mem_sync_config)]
    argv += args
    code, out, err = await run_cmd(argv, timeout=timeout)
    return code, parse_json_output(out), out, err


async def get_mem_sync_status_data() -> dict[str, Any]:
    mem_dir = settings.memory_dir
    trash_cnt = len(trash_read(settings.memory_trash_file))
    if not settings.mem_sync_bin or not settings.mem_sync_config.is_file():
        conflicts = [p.name for p in conflict_files(mem_dir)]
        return {
            "available": mem_dir.is_dir(),
            "ok": mem_dir.is_dir(),
            "node": "local",
            "role": "standalone",
            "repo": str(mem_dir),
            "remote": "",
            "head": "",
            "dirty_files": 0,
            "ahead": 0,
            "behind": 0,
            "last_sync_str": "",
            "last_state": "local_only",
            "open_conflicts": conflicts,
            "index_check": {},
            "trash_count": trash_cnt,
        }

    code, status_data, out, err = await _run_mem_sync(["status", "--json"], timeout=15)
    _, idx_data, _, _ = await _run_mem_sync(["check-index"], timeout=10)
    if code != 0 or not isinstance(status_data, dict):
        return {
            "available": False,
            "ok": False,
            "error": (err or out or "mem-sync status 失败")[:240],
            "repo": str(mem_dir),
            "open_conflicts": [],
            "trash_count": trash_cnt,
        }
    return {
        "available": True,
        **status_data,
        "index_check": idx_data if isinstance(idx_data, dict) else {},
        "trash_count": trash_cnt,
    }


@router.get("/status")
async def memory_status() -> dict[str, Any]:
    data = await get_mem_sync_status_data()
    return {"ok": True, **data}


@router.get("/files")
async def memory_files(
    q: str = Query(""),
    include_entries: int = Query(1, ge=0, le=1),
) -> dict[str, Any]:
    state = list_memory_state(settings.memory_dir, query=q, include_entries=bool(include_entries))
    return {"ok": True, **state}


@router.get("/files/{name}")
async def memory_file_detail(name: str) -> dict[str, Any]:
    try:
        path = resolve_md_path(settings.memory_dir, name, must_exist=True)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_NAME") from exc
    except FileNotFoundError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    loaded = load_memory_file(path, include_entries=True)
    loaded["raw"] = path.read_text(encoding="utf-8", errors="replace")
    return {"ok": True, **loaded}


@router.post("/files/{name}/entries")
async def create_entry(name: str, body: EntryCreateRequest) -> dict[str, Any]:
    try:
        res = add_memory_entry(settings.memory_dir, name, body.text, auto_date=body.auto_date)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_ENTRY") from exc
    except FileNotFoundError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    return {"ok": True, **res}


@router.put("/files/{name}/entries/{entry_id}")
async def edit_entry(name: str, entry_id: str, body: EntryUpdateRequest) -> dict[str, Any]:
    try:
        res = update_memory_entry(settings.memory_dir, settings.memory_trash_file, name, entry_id, body.text)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_ENTRY") from exc
    except FileNotFoundError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    except LookupError as exc:
        raise _err(409, str(exc), "ENTRY_CONFLICT") from exc
    return {"ok": True, **res}


@router.delete("/files/{name}/entries/{entry_id}")
async def remove_entry(name: str, entry_id: str) -> dict[str, Any]:
    try:
        tid = delete_memory_entry(settings.memory_dir, settings.memory_trash_file, name, entry_id)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_NAME") from exc
    except FileNotFoundError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    except LookupError as exc:
        raise _err(409, str(exc), "ENTRY_CONFLICT") from exc
    return {"ok": True, "trash_id": tid}


@router.put("/files/{name}")
async def put_file(name: str, body: FilePutRequest) -> dict[str, Any]:
    try:
        path = resolve_md_path(settings.memory_dir, name, must_exist=False)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_NAME") from exc
    if path.is_file():
        trash_append(
            settings.memory_trash_file,
            {"kind": "file_edit", "file": name, "text": path.read_text(encoding="utf-8", errors="replace")},
        )
    write_atomic(path, body.content)
    loaded = load_memory_file(path, include_entries=True)
    return {"ok": True, "file": loaded}


@router.delete("/files/{name}")
async def remove_file(name: str) -> dict[str, Any]:
    try:
        tid = delete_memory_file(settings.memory_dir, settings.memory_trash_file, name)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_OP") from exc
    except FileNotFoundError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    return {"ok": True, "trash_id": tid}


@router.get("/trash")
async def get_trash() -> dict[str, Any]:
    records = list(reversed(trash_read(settings.memory_trash_file)))
    return {"ok": True, "records": records[:200]}


@router.post("/trash/{trash_id}/restore")
async def restore_trash(trash_id: str) -> dict[str, Any]:
    try:
        restore_from_trash(settings.memory_dir, settings.memory_trash_file, trash_id)
    except RestoreConflict as exc:
        raise _err(409, str(exc), "ENTRY_CONFLICT") from exc
    except ValueError as exc:
        raise _err(400, str(exc), "RESTORE_ERROR") from exc
    except LookupError as exc:
        raise _err(404, str(exc), "NOT_FOUND") from exc
    return {"ok": True}


@router.get("/conflicts")
async def list_conflicts() -> dict[str, Any]:
    items = []
    for path in conflict_files(settings.memory_dir):
        try:
            items.append(parse_conflict_file(settings.memory_dir, path))
        except (ValueError, FileNotFoundError):
            continue
    return {"ok": True, "conflicts": items}


@router.post("/conflicts/{filename}/resolve")
async def resolve_conflict(filename: str, body: ConflictResolveRequest) -> dict[str, Any]:
    snap_path = next((p for p in conflict_files(settings.memory_dir) if p.name == filename), None)
    if snap_path is None:
        raise _err(404, f"冲突快照不存在：{filename}", "NOT_FOUND")

    try:
        parsed = parse_conflict_file(settings.memory_dir, snap_path)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_FILENAME") from exc
    target_rel = parsed.get("target_file") or ""

    if body.action in ("apply_remote", "apply_custom"):
        if not target_rel:
            raise _err(400, "无法从冲突快照解析目标文件名，请先手动编辑主文件再标记解决", "NO_TARGET_FILE")
        new_content = parsed["remote_content"] if body.action == "apply_remote" else (body.custom_content or "")
        if not new_content.strip():
            raise _err(400, "要写回的内容为空", "EMPTY_CONTENT")
        try:
            target_path = resolve_md_path(settings.memory_dir, target_rel, must_exist=False, allow_subdirs=True)
        except ValueError as exc:
            raise _err(400, str(exc), "INVALID_FILENAME") from exc
        if target_path.is_file():
            trash_append(
                settings.memory_trash_file,
                {"kind": "conflict_backup", "file": target_rel, "text": target_path.read_text(encoding="utf-8", errors="replace")},
            )
        write_atomic(target_path, new_content)

    sync_res: Any = None
    if settings.mem_sync_bin and settings.mem_sync_config.is_file() and body.sync:
        code, res, out, err = await _run_mem_sync(["conflicts", "--resolve", filename], timeout=45)
        if code != 0:
            raise _err(500, (err or out or "mem-sync conflicts --resolve 失败")[:300])
        sync_res = res or {"raw": out.strip()}
    else:
        snap_path.unlink(missing_ok=True)

    return {"ok": True, "resolved": filename, "sync": sync_res}


@router.post("/sync")
async def trigger_sync() -> dict[str, Any]:
    if not settings.mem_sync_bin or not settings.mem_sync_config.is_file():
        raise _err(503, "mem-sync 未配置或未安装", "MEM_SYNC_UNAVAILABLE")
    code, res, out, err = await _run_mem_sync(["sync", "--json"], timeout=60)
    if code != 0 and not isinstance(res, dict):
        raise _err(500, (err or out or "mem-sync sync 失败")[:300])
    return {"ok": bool((res or {}).get("ok", code == 0)), "result": res or {"raw": out.strip()}}
