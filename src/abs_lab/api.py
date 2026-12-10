"""Web 通道（FastAPI）。所有接口在 /api/v1 下，响应外壳沿用 M0：{ok, data, error, request_id}。

安全：
- 默认只监听 127.0.0.1。要监听其他地址必须设置 ABS_API_TOKEN，请求带 Authorization: Bearer <token>。
- 所有写操作（非 GET/OPTIONS）必须带请求头 X-ABS-Client。普通网页不会获得跨域权限；
  仅打包桌面壳使用的固定 Tauri 本地 origin 被精确列入 CORS allowlist。
并发：每个接口都在内核的锁里执行；后台线程每 ABS_TICK_SECONDS 秒检查一次提醒，放进 outbox，
网页轮询 /surface 取走。
"""
from __future__ import annotations

import functools
import os
import re
import threading
import uuid
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import __version__, pending, routes_memory, routes_system
from .core import Core
from .extractor import extract
try:
    from core.router import route
except ImportError:  # pragma: no cover - minimal v0.2 installation
    route = None

WEB = Path(__file__).parent / "web"
# Flat files only: the route segment cannot contain "/", and the name must be
# a plain file name with one of these extensions that exists in web/.
_STATIC_TYPES = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png"}
_STATIC_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*\.(?:js|css|svg|png)$")
_HANDLE_REF = re.compile(r"#\d+")


def _memory_turn(core: Core, text: str) -> bool:
    """True when the text belongs to the memory flow, not the task engine.

    The router treats words like 发给 / 提醒我 / 帮我 as task triggers, but
    「我答应小王周五前把报告发给他」 is a commitment and 「提醒我明天交作业」 is
    an explicit reminder.  Commands that reference a handle (完成 #3),
    replies to a pending card (好 / 不用 / 改成…), and anything the local rule
    extractor turns into a candidate stay on the memory path.
    """
    if _HANDLE_REF.search(text) or pending.YES.match(text) or pending.NO.match(text) \
            or pending.EDIT.match(text) or pending.SENS.match(text):
        return True
    try:
        return bool(extract(text, core.clock.now()))
    except Exception:  # pragma: no cover - routing must never fail the turn
        return False


def ok(data: Any) -> dict:
    return {"ok": True, "data": data, "error": None, "request_id": f"req_{uuid.uuid4().hex[:12]}"}


def err(code: str, message: str, status: int = 400) -> JSONResponse:
    body = {"ok": False, "data": None, "request_id": f"req_{uuid.uuid4().hex[:12]}",
            "error": {"code": code, "message": message, "retryable": False}}
    return JSONResponse(body, status_code=status)


class Outbox:
    """后台线程发出的提醒先放这里，网页轮询时取走。"""

    def __init__(self):
        self._items: list[dict] = []
        self._lock = threading.Lock()

    def put(self, items: list[dict]) -> None:
        with self._lock:
            self._items.extend(items)

    def drain(self) -> list[dict]:
        with self._lock:
            items, self._items = self._items, []
        return items


def create_app(core: Core | None = None, background: bool = True) -> FastAPI:
    core = core or Core()
    outbox, stop = Outbox(), threading.Event()
    token = os.environ.get("ABS_API_TOKEN", "")

    def loop() -> None:
        while not stop.wait(core.settings.tick_seconds):
            try:
                outbox.put(core.tick())
            except Exception as exc:  # 后台线程不能因为一次异常就停掉
                core.store.audit("", "scheduler.error", None, error=type(exc).__name__)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        thread = threading.Thread(target=loop, name="abs-scheduler", daemon=True) if background else None
        if thread:
            thread.start()
        yield
        stop.set()

    app = FastAPI(title="abs-lab", version=__version__, lifespan=lifespan)
    # Tauri loads the bundled UI from its own local protocol while the Core
    # remains on loopback.  Allow only the two Tauri local origins; ordinary
    # browser callers continue to use same-origin requests.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["tauri://localhost", "http://tauri.localhost", "https://tauri.localhost"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )
    @app.websocket("/api/v1/events")
    async def events_socket(websocket: WebSocket):
        """事件实时通道：先补发 since 之后的事件，再推送新事件和心跳。"""
        origin = websocket.headers.get("origin", "")
        allowed_origins = {
            "tauri://localhost", "http://tauri.localhost", "https://tauri.localhost",
            "http://127.0.0.1:8765", "http://localhost:8765",
        }
        supplied_token = websocket.headers.get("authorization") or websocket.query_params.get("token")
        if token and supplied_token not in (f"Bearer {token}", token):
            await websocket.close(code=4401)
            return
        # Browser WebSocket cannot set X-ABS-Client. Same-origin local clients
        # are authenticated by Origin; non-browser callers can keep using the
        # explicit header. Never accept a cross-site handshake without it.
        if not websocket.headers.get("x-abs-client") and origin not in allowed_origins:
            await websocket.close(code=4403)
            return
        await websocket.accept()
        bus = getattr(core, "events", None)
        if bus is None:
            await websocket.close(code=1011)
            return
        private = core.private
        since = websocket.query_params.get("since")
        for event in bus.replay(since, private=private):
            await websocket.send_json(event)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        def on_event(event: dict):
            loop.call_soon_threadsafe(queue.put_nowait, event)
        unsubscribe = bus.subscribe(on_event, private=private)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20)
                    await websocket.send_json(event)
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "heartbeat", "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
        except WebSocketDisconnect:
            pass
        finally:
            unsubscribe()

    def locked(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with core.lock:
                return fn(*args, **kwargs)
        return wrapper

    @app.post("/api/v1/message/stream")
    async def message_stream(request: Request):
        """主动聊天闭环的 SSE：先返回完整 turn，再以 done 结束。

        Core 仍是同步单写入者；这里在创建响应前完成一次处理，避免并发修改 SQLite。
        """
        try:
            body = await request.json()
            text = str(body.get("text") or body.get("message") or "").strip()
        except Exception:
            return err("INVALID_JSON", "请求体必须是 JSON。", 400)
        if not text:
            return err("EMPTY_MESSAGE", "消息不能为空。", 400)
        try:
            with core.lock:
                # M4 task requests are planned by the task engine.  Routing is
                # deliberately checked here as well as inside the engine so a
                # passive/plugin source can never reach this active endpoint
                # by smuggling task words into data.  Existing memory/chat
                # messages continue through the M2 Core path unchanged.
                engine = getattr(core, "tasks", None) or getattr(core, "task_engine", None)
                intents = route(text, source_type="web", trusted=True) if route else []
                task = None
                if engine and any(item.can_execute_task for item in intents) and not _memory_turn(core, text):
                    handler = getattr(core, "handle_task_message", None) or getattr(engine, "handle_message", None)
                    if callable(handler):
                        task = handler(text)
                if task is not None:
                    task_data = routes_system._public(task)
                    status = task_data.get("status", "planning") if isinstance(task_data, dict) else "planning"
                    reply = {"planning": ("需要补充信息：" + "；".join((task_data.get("plan") or {}).get("questions") or [])) if status == "planning" and task_data.get("complexity") == "clarify" else "已拆解任务，等待计划确认。",
                             "awaiting_approval": "任务计划已生成，等待确认后执行。",
                             "running": "任务已开始执行。"}.get(status, "任务已接收。")
                    payload = {"reply": reply, "proposed": [], "saved": [], "suggestions": [],
                               "sources": [], "reminders": [], "task": task_data}
                    approvals = getattr(core, "approvals", None)
                    if approvals and isinstance(task_data, dict):
                        payload["approval"] = next((routes_system._public_approval(core, item) for item in approvals.list("pending")
                                                    if item.get("payload_ref") == task_data.get("id")), None)
                else:
                    turn = core.handle_message(text)
                    payload = routes_memory.public_turn(core, turn)
        except Exception as exc:
            return err("MESSAGE_FAILED", str(exc), 500)
        async def stream():
            yield "event: message\ndata: " + json.dumps(ok(payload), ensure_ascii=False) + "\n\n"
            yield "event: done\ndata: {}\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path == "/api/health" and request.method == "GET":
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            if token and request.headers.get("authorization") != f"Bearer {token}":
                return err("UNAUTHORIZED", "缺少或错误的令牌。", 401)
            if request.method not in ("GET", "OPTIONS") and not request.headers.get("x-abs-client"):
                return err("MISSING_CLIENT_HEADER", "写操作需要请求头 X-ABS-Client。", 403)
        return await call_next(request)

    @app.get("/api/health")
    def desktop_probe():
        return {"service": "abs-lab-core", "status": "ok"}

    routes_memory.register(app, core, ok, err, locked)
    routes_system.register(app, core, ok, err, locked, outbox)

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/favicon.ico")
    def favicon():
        icon = WEB / "icon.svg"
        if not icon.is_file():
            return err("NOT_FOUND", "没有这个文件。", 404)
        return FileResponse(icon, media_type="image/svg+xml")

    @app.get("/static/{name}")
    def static(name: str):
        # 只提供 web/ 目录下的扁平文件：名字必须匹配白名单格式并且真实存在，避免路径穿越。
        path = WEB / name
        if not _STATIC_NAME.match(name) or not path.is_file():
            return err("NOT_FOUND", "没有这个文件。", 404)
        # no-cache + ETag：更新后不会用到旧脚本，没变化时仍然只回 304。
        return FileResponse(path, media_type=_STATIC_TYPES[path.suffix],
                            headers={"Cache-Control": "no-cache"})

    return app
