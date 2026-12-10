"""Access controls shared by the HTTP routes and WebSocket handshake."""
from __future__ import annotations

import hmac
import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

from starlette._utils import get_route_path
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import config

SESSION_COOKIE = "xiaor_workbench_session"
_SECRET = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|AUTH|COOKIE", re.I)
_AUTHORITY = re.compile(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?")


def redact_mcp_secrets(value: Any, sensitive_section: bool = False) -> Any:
    if isinstance(value, list):
        return [redact_mcp_secrets(item, sensitive_section) for item in value]
    if isinstance(value, dict):
        return {
            key: "***" if sensitive_section and _SECRET.search(key)
            else redact_mcp_secrets(item, sensitive_section or key.lower() in {"env", "headers"})
            for key, item in value.items()
        }
    return value


def _hostname(value: str) -> str:
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return value.lower()


def _origin(value: str, *, referer: bool = False) -> tuple[str, str, int] | None:
    if not value or any(ch.isspace() or ch in "\\\x00" for ch in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not _AUTHORITY.fullmatch(url.netloc) or not url.hostname:
            return None
        if not referer and (url.path not in ("", "/") or url.query or url.fragment):
            return None
        port = url.port
        return url.scheme, _hostname(url.hostname), port if port is not None else (443 if url.scheme == "https" else 80)
    except ValueError:
        return None


def _trusted_request_origin(conn: HTTPConnection, cfg: config.Settings) -> tuple[str, str, int] | None:
    scheme = {"ws": "http", "wss": "https"}.get(conn.scope["scheme"], conn.scope["scheme"])
    hosts = conn.headers.getlist("host")
    if len(hosts) != 1 or not _AUTHORITY.fullmatch(hosts[0]):
        return None
    own = _origin(f"{scheme}://{hosts[0]}")
    if own is None:
        return None
    trusted = {"127.0.0.1", "localhost", "::1"}
    bind_hosts = {_hostname(host) for host in cfg.workbench_hosts}
    trusted.update(bind_hosts - {"*", "0.0.0.0", "::"})
    trusted.update(_hostname(host) for host in cfg.allowed_hosts)
    trusted.update(origin[1] for item in cfg.allowed_origins if (origin := _origin(item)))
    # TestClient supplies a synthetic peer and omits the ASGI server metadata.
    # A proxy may override the peer on uvicorn requests, but not that metadata.
    if "asgi" not in conn.scope and conn.client and conn.client.host == "testclient":
        trusted.update(("testserver", "testclient"))
    return own if own[1] in trusted else None


def _origin_allowed(conn: HTTPConnection, own: tuple[str, str, int], allowed_origins: tuple[str, ...]) -> bool:
    allowed = {own}
    allowed.update(origin for item in allowed_origins if (origin := _origin(item)) is not None)
    present = False
    for key in ("origin", "referer"):
        values = conn.headers.getlist(key)
        if values:
            present = True
            if len(values) != 1 or _origin(values[0], referer=key == "referer") not in allowed:
                return False
    return present or conn.headers.get("sec-fetch-site") not in ("cross-site", "same-site")


def token_matches(candidate: str, token: str) -> bool:
    return bool(candidate and token) and hmac.compare_digest(candidate.encode(), token.encode())


def session_cookie(token: str) -> str:
    return hmac.digest(token.encode(), b"xiaor-workbench/session/v1", "sha256").hex()


def _authenticated(conn: HTTPConnection, token: str) -> bool:
    scheme, _, bearer = conn.headers.get("authorization", "").partition(" ")
    return (
        (scheme.lower() == "bearer" and token_matches(bearer, token))
        or token_matches(conn.headers.get("x-xiaor-token", ""), token)
        or token_matches(conn.cookies.get(SESSION_COOKIE, ""), session_cookie(token))
    )


class WorkbenchAccess:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        ws = scope["type"] == "websocket"
        route = get_route_path(scope)
        proxy = route.startswith(("/mail", "/mcp"))
        method = scope.get("method")
        cfg = config.settings
        protected = ws or proxy or route == "/api" or route.startswith("/api/")
        check_origin = protected or method in ("POST", "PUT", "PATCH", "DELETE")
        public = (route == "/api/health" and method == "GET") or (route == "/api/auth/login" and method == "POST")
        own = _trusted_request_origin(conn, cfg) if check_origin else None
        if check_origin and own is None:
            status, message = 403, "请求 Host 未获工作台允许"
        elif own and not _origin_allowed(conn, own, () if proxy and not cfg.auth_token else cfg.allowed_origins):
            status, message = 403, "请求来源与工作台不匹配"
        elif protected and cfg.security_config_unreadable and not cfg.auth_token and route != "/api/health":
            status, message = 500, "无法读取工作台鉴权配置，请修复 xiaor.yaml 并重启"
        elif protected and not public and cfg.auth_token and not _authenticated(conn, cfg.auth_token):
            status, message = 401, "请先登录工作台"
        else:
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            {"ok": False, "error": message, "code": f"HTTP_{status}"},
            status_code=status, headers={"Cache-Control": "no-store"},
        )
        if ws and "websocket.http.response" not in scope.get("extensions", {}):
            await send({"type": "websocket.close", "code": 1008, "reason": message})
        else:
            await response(scope, receive, send)
