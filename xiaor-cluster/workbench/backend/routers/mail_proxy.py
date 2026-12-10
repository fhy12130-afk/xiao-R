"""Tab 3: Same-origin reverse proxy for native mcp_agent_mail + status API."""
from __future__ import annotations

import asyncio
import html
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse

from ..config import settings
from ..security import SESSION_COOKIE

router = APIRouter(tags=["mail"])

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
}

FRAME_BLOCKING_HEADERS = {
    "x-frame-options",
}


def _upstream_headers(req_headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    upstream_parsed = urlparse(settings.agent_mail_url)
    upstream_origin = f"{upstream_parsed.scheme}://{upstream_parsed.netloc}" if upstream_parsed.netloc else ""

    for k, v in req_headers.items():
        kl = k.lower()
        if kl == "cookie":
            cookies = [pair.strip() for pair in v.split(";") if pair.partition("=")[0].strip() != SESSION_COOKIE]
            if cookies:
                out[k] = "; ".join(cookies)
            continue
        if kl == "authorization" and (settings.auth_token or settings.agent_mail_token):
            continue
        if kl in HOP_BY_HOP_HEADERS or kl in {"host", "x-xiaor-token"}:
            continue
        # WorkbenchAccess has validated these browser headers before dispatch.
        if kl == "origin" and upstream_origin:
            out[k] = upstream_origin
            continue
        if kl == "referer" and upstream_origin:
            rp = urlparse(v)
            out[k] = f"{upstream_origin}{rp.path}" + (f"?{rp.query}" if rp.query else "")
            continue
        out[k] = v
    if settings.agent_mail_token:
        out["Authorization"] = f"Bearer {settings.agent_mail_token}"
    return out


def _clean_response_headers(resp_headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    upstream_parsed = urlparse(settings.agent_mail_url)
    upstream_origin = f"{upstream_parsed.scheme}://{upstream_parsed.netloc}" if upstream_parsed.netloc else ""

    for k, v in resp_headers.items():
        kl = k.lower()
        if kl in HOP_BY_HOP_HEADERS or kl in FRAME_BLOCKING_HEADERS:
            continue
        if kl == "content-security-policy":
            # Relax frame-ancestors so same-origin workbench iframe embeds smoothly
            cleaned = re.sub(r"frame-ancestors\s+[^;]+;?", "frame-ancestors 'self';", v, flags=re.I)
            out[k] = cleaned
            continue
        if kl == "location" and upstream_origin and v.startswith(upstream_origin):
            out[k] = v[len(upstream_origin) :] or "/mail"
            continue
        out[k] = v
    return out


async def fetch_recent_mail(limit: int = 15) -> dict[str, Any]:
    if not settings.agent_mail_enabled:
        return {"available": False, "enabled": False, "ui_url": "/mail", "messages": [], "error": "模块未启用"}

    headers = {}
    if settings.agent_mail_token:
        headers["Authorization"] = f"Bearer {settings.agent_mail_token}"

    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            r = await client.get(
                f"{settings.agent_mail_url}/mail/api/unified-inbox",
                params={"limit": max(1, min(limit, 50))},
                headers=headers,
            )
            if r.status_code != 200:
                return {
                    "available": False,
                    "enabled": True,
                    "ui_url": "/mail",
                    "messages": [],
                    "error": f"上游返回 HTTP {r.status_code}",
                }
            data = r.json()
    except Exception as exc:
        return {
            "available": False,
            "enabled": True,
            "ui_url": "/mail",
            "messages": [],
            "error": f"mcp_agent_mail 暂不可达：{type(exc).__name__}",
        }

    raw_msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    normalized: list[dict[str, Any]] = []
    for m in (raw_msgs or [])[:limit]:
        if not isinstance(m, dict):
            continue
        proj_slug = m.get("project_slug") or m.get("project") or ""
        mid = m.get("id")
        body = str(m.get("body_md") or m.get("body") or m.get("excerpt") or m.get("snippet") or "")
        # Strip standard Human Overseer preamble from short preview snippet if present
        if "MESSAGE FROM HUMAN OVERSEER" in body and "---" in body:
            parts = [p.strip() for p in body.split("---") if p.strip()]
            if len(parts) >= 2:
                body = parts[-1]
        snippet = re.sub(r"\s+", " ", body).strip()[:160]
        recips_raw = m.get("recipients") or m.get("to") or []
        if isinstance(recips_raw, str):
            recips = [x.strip() for x in recips_raw.split(",") if x.strip()]
        elif isinstance(recips_raw, list):
            recips = [p.strip() for item in recips_raw for p in str(item).split(",") if p.strip()]
        else:
            recips = []
        normalized.append(
            {
                "id": mid,
                "project": m.get("project_name") or proj_slug,
                "project_slug": proj_slug,
                "thread_id": m.get("thread_id") or "",
                "subject": m.get("subject") or "(无主题)",
                "sender": m.get("sender") or m.get("from") or m.get("sender_name") or "",
                "recipients": recips,
                "importance": m.get("importance") or "normal",
                "created_ts": m.get("created_ts") or m.get("created_at") or "",
                "snippet": snippet,
                "url": f"/mail/{proj_slug}/message/{mid}" if proj_slug and mid else "/mail",
            }
        )

    return {
        "available": True,
        "enabled": True,
        "ui_url": "/mail",
        "messages": normalized,
        "projects_count": len(data.get("projects") or []) if isinstance(data, dict) else None,
        "agents_count": len(data.get("agents") or []) if isinstance(data, dict) else None,
    }


@router.get("/api/mail/status")
async def mail_status() -> dict[str, Any]:
    if not settings.agent_mail_enabled:
        return {
            "ok": True,
            "enabled": False,
            "reachable": False,
            "ui_url": "/mail",
            "mcp_url": "/mcp/",
            "projects_count": 0,
            "agents_count": 0,
            "recent_count": 0,
            "guidance": "当前未配置 AGENT_MAIL_URL。如需启用跨端 Agent 共享通信面板，请启动本地 mcp_agent_mail 服务并配置 AGENT_MAIL_URL=http://127.0.0.1:8765。",
        }

    reachable = False
    health_data: Any = {}
    guidance = ""
    try:
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
            r = await client.get(f"{settings.agent_mail_url}/health/liveness")
            reachable = r.status_code < 400
            try:
                health_data = r.json()
            except ValueError:
                health_data = {"status": "ok" if reachable else f"http_{r.status_code}"}
    except Exception as exc:
        guidance = f"无法连接本机 mcp_agent_mail（{settings.agent_mail_url}：{type(exc).__name__}）。请检查本地 agent-mail 用户级 systemd 服务状态。"

    recent = await fetch_recent_mail(limit=20) if reachable else {"messages": []}
    return {
        "ok": True,
        "enabled": True,
        "reachable": reachable,
        "ui_url": "/mail",
        "mcp_url": "/mcp/",
        "projects_count": recent.get("projects_count") or 0,
        "agents_count": recent.get("agents_count") or 0,
        "recent_count": len(recent.get("messages") or []),
        "health": health_data,
        "guidance": guidance,
    }


@router.get("/api/mail/recent")
async def mail_recent(limit: int = Query(15, ge=1, le=50)) -> dict[str, Any]:
    data = await fetch_recent_mail(limit=limit)
    return {"ok": True, **data}


@router.get("/api/mail/identities")
async def mail_identities(request: Request) -> dict[str, Any]:
    base_url = str(request.base_url).rstrip("/")
    mcp_endpoint = f"{base_url}/mcp/"
    return {
        "ok": True,
        "policy": {
            "allow_cross_read": True,
            "allow_cross_heavy_dispatch": False,
            "summary": "允许跨设备/跨装备只读互查交付与讨论，严禁重装备之间互相直接派重活（一律经小r 统筹）",
        },
        "identities": [
            {"agent": "SilverOwl", "program": "xiaor-hub", "role": "唯一主体助手与总调度", "scope": "hub", "permissions": "read/write/dispatch"},
            {"agent": "SilentLantern", "program": "hpc-ops", "role": "仿真流水线重装备", "scope": "hub-worker", "permissions": "read/report-only"},
            {"agent": "AmberFox", "program": "ml-train", "role": "模型训练重装备", "scope": "hub-worker", "permissions": "read/report-only"},
            {"agent": "JadeHawk", "program": "mac-client", "role": "Mac 本地 AI 客户端（Antigravity / Claude / Codex）", "scope": "client", "permissions": "read/collaborate"},
            {"agent": "CobaltLynx", "program": "wsl-client", "role": "Windows WSL2 本地 AI 客户端", "scope": "client", "permissions": "read/collaborate"},
        ],
        "mcp_snippet": {
            "mcpServers": {
                "mcp-agent-mail": {
                    "type": "http",
                    "url": mcp_endpoint,
                }
            }
        },
    }


async def _proxy_http(request: Request, target_path: str) -> Response:
    if not settings.agent_mail_enabled:
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem;color:#555'>"
            "<h3>共享通信面板未启用</h3><p>当前实例未配置 <code>AGENT_MAIL_URL</code>。</p></body>",
            status_code=503,
        )

    qs = request.url.query
    url = f"{settings.agent_mail_url}{target_path}" + (f"?{qs}" if qs else "")
    body = await request.body()
    headers = _upstream_headers(dict(request.headers))

    client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=None), trust_env=False, follow_redirects=False)
    try:
        upstream_req = client.build_request(request.method, url, headers=headers, content=body if body else None)
        upstream_resp = await client.send(upstream_req, stream=True)
    except Exception as exc:
        await client.aclose()
        return HTMLResponse(
            f"<!doctype html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem;color:#a33'>"
            f"<h3>无法连接本机 mcp_agent_mail 服务</h3><p>{html.escape(type(exc).__name__)}</p></body>",
            status_code=503,
        )

    resp_headers = _clean_response_headers(upstream_resp.headers)
    ctype = upstream_resp.headers.get("content-type", "")
    is_stream = "text/event-stream" in ctype.lower()

    if is_stream:
        async def _iter_sse():
            try:
                async for chunk in upstream_resp.aiter_raw():
                    yield chunk
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        resp_headers["Cache-Control"] = "no-cache"
        resp_headers["X-Accel-Buffering"] = "no"
        return StreamingResponse(
            _iter_sse(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=ctype,
        )

    try:
        content = await upstream_resp.aread()
    finally:
        await upstream_resp.aclose()
        await client.aclose()

    return Response(
        content=content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=ctype.split(";")[0] if ctype else None,
    )


@router.api_route("/mail", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def proxy_mail_root(request: Request) -> Response:
    return await _proxy_http(request, "/mail")


@router.api_route("/mail/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def proxy_mail_subpath(subpath: str, request: Request) -> Response:
    return await _proxy_http(request, f"/mail/{subpath}")


@router.api_route("/mcp", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def proxy_mcp_root(request: Request) -> Response:
    return await _proxy_http(request, "/mcp/")


@router.api_route("/mcp/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def proxy_mcp_subpath(subpath: str, request: Request) -> Response:
    return await _proxy_http(request, f"/mcp/{subpath}")


@router.websocket("/mail/{subpath:path}")
async def proxy_mail_ws(websocket: WebSocket, subpath: str) -> None:
    if not settings.agent_mail_enabled:
        await websocket.close(code=1013)
        return
    await websocket.accept()
    try:
        import websockets
    except ImportError:
        await websocket.close(code=1011)
        return

    ws_base = settings.agent_mail_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
    qs = websocket.url.query
    upstream_url = f"{ws_base}/mail/{subpath}" + (f"?{qs}" if qs else "")
    extra_headers = {"Authorization": f"Bearer {settings.agent_mail_token}"} if settings.agent_mail_token else None

    try:
        async with websockets.connect(upstream_url, additional_headers=extra_headers) as upstream:
            async def _c2u():
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])

            async def _u2c():
                async for data in upstream:
                    if isinstance(data, bytes):
                        await websocket.send_bytes(data)
                    else:
                        await websocket.send_text(data)

            done, pending = await asyncio.wait(
                [asyncio.create_task(_c2u()), asyncio.create_task(_u2c())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
    except (WebSocketDisconnect, Exception):
        try:
            await websocket.close()
        except Exception:
            pass
