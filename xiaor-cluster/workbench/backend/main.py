"""Main entry point for the unified 6-tab Router Web Workbench backend.

Binds strictly to the IP addresses listed in WORKBENCH_HOST (comma-separated,
default 127.0.0.1). Refuses 0.0.0.0 / :: unless WORKBENCH_ALLOW_PUBLIC=1.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, SecretStr
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import __version__
from .config import load_yaml_safe, settings
from .routers import chat, evolve, mail_proxy, memory, overview, patrol, skills
from .security import SESSION_COOKIE, WorkbenchAccess, session_cookie, token_matches
from .services.shell_util import now_iso

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.security_config_unreadable:
        logging.getLogger("uvicorn.error").error("无法解析 xiaor.yaml。请修复配置并重启工作台。")
    elif not settings.auth_token and any(
        host.lower() not in ("127.0.0.1", "localhost", "::1") for host in settings.workbench_hosts
    ):
        logging.getLogger("uvicorn.error").warning(
            "安全警告：工作台监听非回环地址且未启用鉴权。请配置 XIAOR_WORKBENCH_TOKEN 或 workbench.auth_token。"
        )
    yield


app = FastAPI(
    lifespan=lifespan,
    title="Router Web Workbench",
    version=__version__,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)


@app.exception_handler(HTTPException)
async def _http_exc_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict) and "ok" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": str(exc.detail), "code": f"HTTP_{exc.status_code}"},
    )


@app.exception_handler(Exception)
async def _unhandled_exc_handler(_request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={"ok": False, "error": f"{type(exc).__name__}: {exc}", "code": "INTERNAL_ERROR"},
    )


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith(("/mail", "/mcp")) and (settings.auth_token or settings.agent_mail_token):
        resp.headers["Cache-Control"] = "no-store"
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    return resp


app.add_middleware(WorkbenchAccess)


class LoginRequest(BaseModel):
    token: SecretStr


@app.post("/api/auth/login")
async def login(body: LoginRequest, request: Request) -> JSONResponse:
    token = settings.auth_token
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    if token:
        if not token_matches(body.token.get_secret_value(), token):
            raise HTTPException(401, "工作台令牌无效")
        response.set_cookie(
            SESSION_COOKIE, session_cookie(token), httponly=True, samesite="strict",
            secure=request.url.scheme == "https", path="/",
        )
    return response


@app.get("/api/health")
async def health() -> dict[str, Any]:
    patrol_cfg = load_yaml_safe(settings.xiaor_config).get("patrol")
    patrol_enabled = bool(patrol_cfg.get("enabled", False)) if isinstance(patrol_cfg, dict) else False
    beszel_url = settings.beszel_url
    return {
        "ok": True,
        "version": __version__,
        "mode": settings.mode,
        "ts": now_iso(),
        "features": {
            "agentctl": settings.agentctl_bin is not None,
            "mem_sync": settings.mem_sync_bin is not None or settings.memory_dir.is_dir(),
            "skills_sync": settings.skills_sync_bin is not None or settings.skills_hub_dir.is_dir(),
            "agent_mail": settings.agent_mail_enabled,
            "patrol": patrol_enabled,
            "beszel": bool(beszel_url),
        },
        "urls": {
            "mail_ui": "/mail",
            "mcp_endpoint": "/mcp/",
            "beszel_url": beszel_url,
        },
    }


app.include_router(overview.router)
app.include_router(evolve.router)
app.include_router(chat.router)
app.include_router(mail_proxy.router)
app.include_router(memory.router)
app.include_router(skills.router)
app.include_router(patrol.router)


def _serve_static_file(rel_path: str):
    static_root = settings.static_dir.resolve()
    if not static_root.is_dir():
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
            "<h2>Router Web Workbench 后端已就绪</h2>"
            "<p>静态前端目录尚未填充内容，API 文档位于 <a href='/api/health'>/api/health</a>。</p></body>",
            status_code=200,
        )

    cleaned = rel_path.lstrip("/")
    if not cleaned:
        cleaned = "index.html"

    candidate = (static_root / cleaned).resolve()
    try:
        candidate.relative_to(static_root)
    except ValueError:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Forbidden", "code": "FORBIDDEN"})

    if candidate.is_file():
        headers = {}
        if candidate.name in ("sw.js", "manifest.webmanifest", "index.html") or candidate.suffix.lower() in (".js", ".css", ".png", ".svg", ".ico", ".json"):
            headers["Cache-Control"] = "no-cache"
        return FileResponse(candidate, headers=headers)

    # SPA fallback for non-asset routes
    if "." not in Path(cleaned).name:
        index_html = static_root / "index.html"
        if index_html.is_file():
            return FileResponse(index_html, headers={"Cache-Control": "no-cache"})
        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
            "<h2>Router Web Workbench 后端运行中</h2>"
            "<p>等待前端静态资源部署至 <code>static/index.html</code>。</p></body>",
            status_code=200,
        )

    return JSONResponse(status_code=404, content={"ok": False, "error": "静态资源不存在", "code": "NOT_FOUND"})


@app.get("/")
async def static_root():
    return _serve_static_file("index.html")


@app.get("/{full_path:path}")
async def static_catchall(full_path: str):
    if full_path.startswith(("api/", "mail/", "mcp/")) or full_path in ("api", "mail", "mcp"):
        return JSONResponse(status_code=404, content={"ok": False, "error": "接口不存在", "code": "NOT_FOUND"})
    return _serve_static_file(full_path)


def _bind_sockets(hosts: tuple[str, ...], port: int, allow_public: bool) -> list[socket.socket]:
    sockets: list[socket.socket] = []
    seen: set[str] = set()
    for host in hosts:
        if host in seen:
            continue
        if host in ("0.0.0.0", "::", "*") and not allow_public:
            raise RuntimeError(
                f"拒绝绑定公网通配地址 {host!r}：请仅绑定 127.0.0.1 或 Headscale/Tailscale 内网 IP"
            )
        seen.add(host)
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)
        sockets.append(sock)
    return sockets


async def _serve() -> None:
    sockets = _bind_sockets(settings.workbench_hosts, settings.workbench_port, settings.allow_public)
    config = uvicorn.Config(
        app,
        host=settings.workbench_hosts[0],
        port=settings.workbench_port,
        log_level="info",
        access_log=True,
    )
    server = uvicorn.Server(config)
    print(
        f"[workbench] listening on {', '.join(f'{h}:{settings.workbench_port}' for h in settings.workbench_hosts)} "
        f"(mode={settings.mode}, xiaor_home={settings.xiaor_home})",
        flush=True,
    )
    try:
        await server.serve(sockets=sockets)
    finally:
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass


def main() -> None:
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"[workbench] fatal: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
