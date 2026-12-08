"""Tab 2: Chat & Workers router — strictly wraps existing agentctl."""
from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..config import settings
from ..services.agentctl_svc import (
    call_agentctl,
    enrich_sessions,
    job_dir,
    normalize_stream_line,
    read_job_error,
    read_job_state,
    save_session_meta,
    validate_job_id,
    validate_target_name,
)
from ..services.shell_util import safe_child

router = APIRouter(prefix="/api/chat", tags=["chat"])

MAX_UPLOAD_BYTES = 30 * 1024 * 1024
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


class SendRequest(BaseModel):
    prompt: str = ""
    resume: str | None = None
    model: str | None = None
    fork: bool = False
    images: list[str] = Field(default_factory=list)
    perm: str | None = None
    effort: str | None = None


class ScheduleRequest(BaseModel):
    action: str = Field(..., pattern="^(pause|resume|toggle)$")
    reason: str = ""


class SessionPatchRequest(BaseModel):
    title: str | None = None
    pinned: bool | None = None


class InjectRequest(BaseModel):
    text: str


class TargetConfigPatch(BaseModel):
    model: str | None = None
    perm: str | None = None
    effort: str | None = None


def _err(status: int, message: str, code: str = "AGENTCTL_ERROR") -> HTTPException:
    return HTTPException(status_code=status, detail={"ok": False, "error": message, "code": code})


def _sse_pack(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/targets")
async def get_targets() -> dict[str, Any]:
    if not settings.agentctl_bin:
        return {"ok": True, "targets": [], "available": False}
    code, parsed, out, err = await call_agentctl(settings, ["targets"], timeout=25)
    if code != 0 or not isinstance(parsed, list):
        raise _err(500, (err or out or "读取目标列表失败")[:300])
    return {"ok": True, "targets": parsed, "available": True}


@router.get("/targets/{target}/overview")
async def get_target_overview(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["overview", target], timeout=35)
    if code != 0 or not isinstance(parsed, dict):
        raise _err(500, (err or out or "读取目标详情失败")[:300])
    sessions = parsed.get("sessions") or []
    if isinstance(sessions, list):
        parsed["sessions"] = enrich_sessions(settings, target, sessions)
    return {"ok": True, **parsed}


@router.get("/targets/{target}/sessions")
async def get_sessions(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["sessions", target], timeout=25)
    if code != 0 or not isinstance(parsed, list):
        raise _err(500, (err or out or "读取会话列表失败")[:300])
    return {"ok": True, "sessions": enrich_sessions(settings, target, parsed)}


@router.get("/targets/{target}/sessions/{sid}/transcript")
async def get_transcript(
    target: str,
    sid: str,
    limit: int = Query(500, ge=1, le=5000),
    job: str | None = Query(None),
) -> dict[str, Any]:
    try:
        validate_target_name(target)
        if job:
            validate_job_id(job)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_PARAM") from exc
    argv = ["transcript", target, sid, str(limit)]
    if job:
        argv += ["--job", job]
    code, parsed, out, err = await call_agentctl(settings, argv, timeout=30)
    if code != 0 or not isinstance(parsed, dict):
        raise _err(500, (err or out or "读取会话记录失败")[:300])
    if parsed.get("error"):
        raise _err(404, str(parsed["error"]), "NOT_FOUND")
    return {"ok": True, **parsed}


@router.patch("/targets/{target}/sessions/{sid}")
async def patch_session(target: str, sid: str, body: SessionPatchRequest) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    if not sid or "/" in sid or "\\" in sid:
        raise _err(400, "非法会话 ID", "INVALID_SESSION")
    saved = save_session_meta(settings, target, sid, title=body.title, pinned=body.pinned)
    return {
        "ok": True,
        "sid": sid,
        "title": saved.get("title"),
        "pinned": bool(saved.get("pinned", False)),
    }


@router.delete("/targets/{target}/sessions/{sid}")
async def delete_session(target: str, sid: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["delsession", target, sid], timeout=20)
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        msg = (parsed or {}).get("error") if isinstance(parsed, dict) else (err or out)
        raise _err(404 if code != 0 else 400, str(msg or "删除会话失败")[:300])
    # Also clear UI metadata sidecar entry if any
    save_session_meta(settings, target, sid, title="", pinned=False)
    return {"ok": True, "sid": sid}


@router.get("/targets/{target}/todos")
async def get_todos(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["todos", target], timeout=20)
    if code != 0 or not isinstance(parsed, dict):
        raise _err(500, (err or out or "读取 todos 失败")[:300])
    return {"ok": True, **parsed}


@router.get("/targets/{target}/commands")
async def get_commands(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["commands", target], timeout=20)
    if code != 0 or not isinstance(parsed, dict):
        raise _err(500, (err or out or "读取命令清单失败")[:300])
    return {"ok": True, **parsed}


@router.get("/targets/{target}/jobs")
async def get_jobs(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["jobs", target], timeout=20)
    if code != 0 or not isinstance(parsed, list):
        raise _err(500, (err or out or "读取任务列表失败")[:300])
    return {"ok": True, "jobs": parsed}


@router.get("/targets/{target}/config")
async def get_target_config(target: str) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    code, parsed, out, err = await call_agentctl(settings, ["config", "get", target], timeout=20)
    if code != 0 or not isinstance(parsed, dict):
        raise _err(500, (err or out or "读取配置失败")[:300])
    return {"ok": True, "config": parsed}


@router.patch("/targets/{target}/config")
async def patch_target_config(target: str, body: TargetConfigPatch) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    results: dict[str, Any] = {}
    if body.model is not None:
        _, parsed, out, err = await call_agentctl(settings, ["config", "model", target, body.model], timeout=20)
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise _err(400, str((parsed or {}).get("error") or err or out or "设置模型失败"))
        results["model"] = body.model
    if body.perm is not None:
        _, parsed, out, err = await call_agentctl(settings, ["config", "perm", target, body.perm], timeout=20)
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise _err(400, str((parsed or {}).get("error") or err or out or "设置权限档位失败"))
        results["perm"] = body.perm
    if body.effort is not None:
        _, parsed, out, err = await call_agentctl(settings, ["config", "effort", target, body.effort], timeout=20)
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise _err(400, str((parsed or {}).get("error") or err or out or "设置推理强度失败"))
        results["effort"] = body.effort
    return {"ok": True, "target": target, "updated": results}


@router.post("/targets/{target}/schedule")
async def post_schedule(target: str, body: ScheduleRequest) -> dict[str, Any]:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc
    argv = ["schedule", body.action, target]
    if body.reason.strip():
        argv += ["--reason", body.reason.strip()]
    _, parsed, out, err = await call_agentctl(settings, argv, timeout=20)
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        msg = (parsed or {}).get("error") if isinstance(parsed, dict) else (err or out)
        raise _err(400, str(msg or "调度切换失败")[:300])
    return parsed


async def _stream_job_sse(
    request: Request,
    jid: str,
    target: str,
    start_offset: int = 0,
    injected: bool = False,
):
    yield _sse_pack(
        "job",
        {"job_id": jid, "target": target, "injected": injected, "offset": start_offset},
    )

    events_file = job_dir(settings, jid) / "events.jsonl"
    offset = max(0, int(start_offset))
    last_sid = ""
    last_emit = time.monotonic()
    finished_grace = 0

    while True:
        if await request.is_disconnected():
            break

        read_any = False
        if events_file.is_file():
            try:
                with events_file.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(1 << 19)
            except OSError:
                chunk = b""

            if chunk:
                cut = chunk.rfind(b"\n") + 1
                if cut > 0:
                    block = chunk[:cut]
                    cursor = offset
                    for raw_b in block.split(b"\n"):
                        if not raw_b:
                            cursor += 1
                            continue
                        line_len = len(raw_b) + 1
                        cursor += line_len
                        line_str = raw_b.decode("utf-8", errors="replace")
                        for ev_name, ev_data in normalize_stream_line(line_str, cursor):
                            if ev_name == "meta" and ev_data.get("session_id"):
                                last_sid = str(ev_data["session_id"])
                            yield _sse_pack(ev_name, ev_data)
                        yield _sse_pack("raw", {"line": line_str, "offset": cursor})
                    offset += cut
                    read_any = True
                    last_emit = time.monotonic()

        state = read_job_state(settings, jid)
        if state != "running":
            if read_any:
                finished_grace = 0
                continue
            finished_grace += 1
            if finished_grace >= 2:
                sid_file = job_dir(settings, jid) / "session_id"
                if not last_sid and sid_file.is_file():
                    last_sid = sid_file.read_text(encoding="utf-8", errors="replace").strip()
                err_txt = read_job_error(settings, jid) if state != "done" else ""
                yield _sse_pack(
                    "done",
                    {
                        "job_id": jid,
                        "state": state,
                        "session_id": last_sid,
                        "error": err_txt,
                        "offset": offset,
                    },
                )
                break

        if not read_any:
            now = time.monotonic()
            if now - last_emit >= 15.0:
                yield ": keepalive\n\n"
                last_emit = now
            await asyncio.sleep(0.12)


@router.post("/targets/{target}/send")
async def send_message(target: str, body: SendRequest, request: Request) -> StreamingResponse:
    try:
        validate_target_name(target)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TARGET") from exc

    prompt = (body.prompt or "").strip()
    if not prompt and not body.images:
        raise _err(400, "消息内容和附件不能同时为空", "EMPTY_PROMPT")

    argv = ["start", target]
    if body.model:
        argv += ["--model", body.model]
    if body.resume:
        argv += ["--resume", body.resume]
        if body.fork and target != "router":
            argv += ["--fork"]
    if body.perm:
        argv += ["--perm", body.perm]
    if body.effort:
        argv += ["--effort", body.effort]

    # Router currently rejects --images directly; embed uploaded paths cleanly in prompt
    if body.images:
        if target == "router":
            attached = "\n".join(f"- {p}" for p in body.images)
            prompt = (prompt or "请查看我上传的附件") + f"\n\n【附件】以下文件已上传到本机：\n{attached}"
        else:
            argv += ["--images", ",".join(body.images)]

    _, parsed, out, err = await call_agentctl(settings, argv, stdin_text=prompt + "\n", timeout=30)
    if not isinstance(parsed, dict) or not parsed.get("ok") or not parsed.get("job"):
        msg = (parsed or {}).get("error") if isinstance(parsed, dict) else (err or out)
        raise _err(409, str(msg or "启动对话任务失败")[:300], "START_FAILED")

    jid = str(parsed["job"])
    injected = bool(parsed.get("injected", False))
    start_offset = int(parsed.get("offset") or 0)

    return StreamingResponse(
        _stream_job_sse(request, jid, target, start_offset=start_offset, injected=injected),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/jobs/{job_id}/stream")
async def stream_job(job_id: str, request: Request, offset: int = Query(0, ge=0)) -> StreamingResponse:
    try:
        validate_job_id(job_id)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_JOB") from exc
    d = job_dir(settings, job_id)
    if not d.is_dir():
        raise _err(404, f"任务 {job_id} 不存在", "JOB_NOT_FOUND")
    meta_target = ""
    meta_file = d / "meta.json"
    if meta_file.is_file():
        try:
            meta_target = json.loads(meta_file.read_text(encoding="utf-8")).get("target", "")
        except Exception:
            pass
    return StreamingResponse(
        _stream_job_sse(request, job_id, meta_target, start_offset=offset, injected=False),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/jobs/{job_id}/inject")
async def inject_job(job_id: str, body: InjectRequest) -> dict[str, Any]:
    try:
        validate_job_id(job_id)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_JOB") from exc
    text = (body.text or "").strip()
    if not text:
        raise _err(400, "插话内容不能为空", "EMPTY_TEXT")
    _, parsed, out, err = await call_agentctl(settings, ["inject", job_id], stdin_text=text + "\n", timeout=20)
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        msg = (parsed or {}).get("error") if isinstance(parsed, dict) else (err or out)
        raise _err(409, str(msg or "插话失败")[:300])
    return {"ok": True, "job_id": job_id}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, Any]:
    try:
        validate_job_id(job_id)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_JOB") from exc
    _, parsed, out, err = await call_agentctl(settings, ["cancel", job_id], timeout=20)
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        msg = (parsed or {}).get("error") if isinstance(parsed, dict) else (err or out)
        raise _err(409, str(msg or "取消任务失败")[:300])
    return {"ok": True, "job_id": job_id}


@router.post("/upload")
async def upload_files(
    file: UploadFile | None = File(default=None),
    files: list[UploadFile] | None = File(default=None),
) -> dict[str, Any]:
    incoming: list[UploadFile] = []
    if file is not None:
        incoming.append(file)
    if files:
        incoming.extend(files)
    if not incoming:
        raise _err(400, "未收到上传文件（请使用字段名 file 或 files）", "NO_FILE")

    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    saved_items: list[dict[str, Any]] = []
    ts = int(time.time())

    for idx, up in enumerate(incoming):
        orig = Path(up.filename or f"upload-{idx}").name
        safe_base = SAFE_FILENAME_RE.sub("_", orig).strip("._") or f"file-{idx}"
        stored_name = f"{ts}-{idx}-{safe_base}" if len(incoming) > 1 else f"{ts}-{safe_base}"
        dest = safe_child(settings.upload_dir, stored_name)

        size = 0
        with dest.open("wb") as fh:
            while True:
                chunk = await up.read(256 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise _err(413, f"文件 {orig} 超过 30MB 上限", "FILE_TOO_LARGE")
                fh.write(chunk)

        mime = up.content_type or mimetypes.guess_type(orig)[0] or "application/octet-stream"
        is_image = mime.startswith("image/") or dest.suffix.lower() in IMAGE_EXTS
        saved_items.append(
            {
                "name": stored_name,
                "orig_name": orig,
                "path": str(dest),
                "size": size,
                "mime": mime,
                "is_image": is_image,
                "preview_url": f"/api/chat/upload/{stored_name}",
            }
        )

    return {"ok": True, "files": saved_items}


@router.get("/upload/{filename}")
async def preview_upload(filename: str) -> FileResponse:
    try:
        path = safe_child(settings.upload_dir, filename)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_FILENAME") from exc
    if not path.is_file():
        raise _err(404, "文件不存在", "NOT_FOUND")
    return FileResponse(path)
