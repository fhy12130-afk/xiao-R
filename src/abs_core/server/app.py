"""FastAPI Mock Server — M0 契约的可运行实现。

对应文档：02-Core API 契约.md / 03-Action 契约.md

所有端点走 /api/v1/ 前缀，返回 mock 数据。前端和 adapter 可据此联调，
不必等真实 Core 实现。

注意：本 server 是 mock，不做真实存储、检索或动作执行。它的职责是：
1. 用真实的 Pydantic schema 校验请求/响应（保证契约一致）。
2. 返回符合契约的 mock 响应。
3. 演示 Action 的风险裁定与确认流程。

⚠️ 安全说明：本 mock server 未实现任何鉴权。它仅用于团队本地联调，
   绝不能直接暴露到公网。真实 Core（M5）必须加上鉴权与访问控制。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from abs_core import __version__
from abs_core.mock import (
    MOCK_BRIEF_RESPONSE,
    MOCK_CONTEXT_ITEMS,
    MOCK_QUERY_RESPONSE,
    MOCK_SURFACE_RESPONSE,
)
from abs_core.schema import (
    ActionRequest,
    ActionResult,
    ApiResponse,
    BriefResponseData,
    CaptureRequest,
    CaptureItemStatus,
    CaptureResponseData,
    QueryRequest,
    QueryResponseData,
    SurfaceResponseData,
)
from abs_core.schema.action import (
    ActionConfirmation,
    ActionError,
    ActionStatus,
    RiskLevel,
)

API_PREFIX = "/api/v1"

app = FastAPI(
    title="AI 后台秘书 Core API (Mock)",
    description="M0 契约 v0.1 的 mock 实现。仅用于团队本地联调，未实现鉴权，禁止暴露公网。",
    version=__version__,
)


# ─── 辅助函数 ──────────────────────────────────────────────────

def _now() -> datetime:
    """当前 UTC 时间。"""
    return datetime.now(timezone.utc)


def _request_id() -> str:
    """生成请求 id。"""
    return f"req_{_now():%Y%m%d}_{uuid.uuid4().hex[:8]}"


def _context_id() -> str:
    """生成 ContextItem id。"""
    return f"ctx_{_now():%Y%m%d}_{uuid.uuid4().hex[:8]}"


def _action_id() -> str:
    """生成 action id。"""
    return f"act_{_now():%Y%m%d}_{uuid.uuid4().hex[:8]}"


def _ok(data) -> ApiResponse:
    """成功响应外壳。"""
    return ApiResponse(ok=True, data=data, error=None, request_id=_request_id())


# ─── Action 风险裁定（M0 安全核心）────────────────────────────

# shell.run 白名单（03-Action 契约 第 8/10 节）
SHELL_WHITELIST = {"ls", "pwd", "git status", "git log", "pytest"}


def _assess_action(req: ActionRequest) -> tuple[RiskLevel, bool]:
    """根据 action_type + params 评定风险等级与是否需要确认。

    这是 M0 安全契约的核心：风险由 Core 裁定，不信任请求方自报。
    返回 (risk_level, requires_confirmation)。
    """
    action_type = req.action_type

    if action_type == "file.read":
        return RiskLevel.LOW, False

    if action_type == "file.write":
        # 覆盖已存在文件升为 high，新建为 medium
        # mock 阶段无法判断文件是否存在，按 params.overwrite 标志判断
        if req.params.get("overwrite") is True:
            return RiskLevel.HIGH, True
        return RiskLevel.MEDIUM, True

    if action_type == "shell.run":
        command = str(req.params.get("command", "")).strip()
        # 命令需匹配白名单前缀
        allowed = any(
            command == w or command.startswith(w + " ") for w in SHELL_WHITELIST
        )
        if not allowed:
            # 不在白名单，按 high 处理（实际执行时会被拒绝）
            return RiskLevel.HIGH, True
        return RiskLevel.HIGH, True

    # 未知动作类型，保守按 high
    return RiskLevel.HIGH, True


def _handle_action(req: ActionRequest) -> ActionResult:
    """处理动作请求，演示 M0 的安全流程。

    流程：
    1. critical 风险直接拒绝（阶段 1 禁用）。
    2. shell.run 非白名单命令直接拒绝。
    3. 高风险动作返回 requires_confirmation。
    4. 低风险只读动作直接 mock 执行。
    """
    action_id = req.action_id or _action_id()
    log_ref = f"log_{action_id}"

    risk, requires_confirm = _assess_action(req)

    # critical 阶段 1 完全禁用
    if risk == RiskLevel.CRITICAL:
        return ActionResult(
            action_id=action_id,
            status=ActionStatus.REJECTED,
            error=ActionError(
                code="CRITICAL_ACTION_DISABLED",
                message="critical 风险动作在阶段 1 完全禁用。",
                retryable=False,
            ),
            log_ref=log_ref,
        )

    # shell.run 白名单校验
    if req.action_type == "shell.run":
        command = str(req.params.get("command", "")).strip()
        allowed = any(
            command == w or command.startswith(w + " ") for w in SHELL_WHITELIST
        )
        if not allowed:
            return ActionResult(
                action_id=action_id,
                status=ActionStatus.FAILED,
                error=ActionError(
                    code="COMMAND_NOT_ALLOWED",
                    message=f"命令不在白名单内：{command}",
                    retryable=False,
                ),
                log_ref=log_ref,
            )

    # 高风险需要确认
    if requires_confirm:
        return ActionResult(
            action_id=action_id,
            status=ActionStatus.REQUIRES_CONFIRMATION,
            confirmation=ActionConfirmation(
                title="确认执行动作",
                message=f"系统将执行：{req.task_desc}",
                risk_level=risk,
            ),
            log_ref=log_ref,
        )

    # 低风险只读，mock 执行
    started = _now()
    return ActionResult(
        action_id=action_id,
        status=ActionStatus.COMPLETED,
        result={
            "summary": "Mock executed successfully.",
            "output": "(mock output)",
        },
        log_ref=log_ref,
        started_at=started,
        finished_at=_now(),
    )


# ─── 端点 ──────────────────────────────────────────────────────

@app.get(f"{API_PREFIX}/health")
async def health() -> ApiResponse:
    """健康检查。"""
    return _ok({"status": "ok", "version": __version__})


@app.post(f"{API_PREFIX}/capture")
async def capture(req: CaptureRequest) -> ApiResponse:
    """Input Adapter 上报上下文。

    mock 行为：为每条 item 生成 id，全部标记为 accepted。
    真实实现（M1）会校验必填字段、去重、写入存储。
    """
    statuses = [
        CaptureItemStatus(id=_context_id(), status="accepted") for _ in req.items
    ]
    data = CaptureResponseData(
        accepted=len(statuses),
        rejected=0,
        items=statuses,
    )
    return _ok(data)


@app.post(f"{API_PREFIX}/query")
async def query(req: QueryRequest) -> ApiResponse:
    """Pull 查询。mock 返回固定的带来源回答。"""
    data = QueryResponseData(**MOCK_QUERY_RESPONSE)
    return _ok(data)


@app.get(f"{API_PREFIX}/brief")
async def brief(date: str | None = None) -> ApiResponse:
    """获取简报。mock 返回固定简报（懒生成约定）。"""
    payload = dict(MOCK_BRIEF_RESPONSE)
    if date:
        payload["date"] = date
    data = BriefResponseData(**payload)
    return _ok(data)


@app.get(f"{API_PREFIX}/surface")
async def surface(context: str | None = None, limit: int = 5) -> ApiResponse:
    """获取浮现内容。mock 返回固定浮现项。"""
    items = MOCK_SURFACE_RESPONSE["items"][:limit]
    data = SurfaceResponseData(items=items)
    return _ok(data)


@app.post(f"{API_PREFIX}/action")
async def action(req: ActionRequest) -> ApiResponse:
    """请求执行动作。演示 M0 安全裁定流程。"""
    result = _handle_action(req)
    return _ok(result)


@app.get(f"{API_PREFIX}/context-items")
async def list_context_items() -> ApiResponse:
    """[辅助端点] 列出 mock ContextItem，方便前端/记忆层联调取样。"""
    return _ok({"items": MOCK_CONTEXT_ITEMS})


@app.websocket(f"{API_PREFIX}/events")
async def events(websocket: WebSocket) -> None:
    """WebSocket 事件推送。

    mock 行为：连接后推送一条 surface_created 事件，然后保持连接回显。
    真实实现会在简报生成、浮现产生、动作状态变化时推送。
    """
    await websocket.accept()
    await websocket.send_json(
        {
            "event_id": f"evt_{_now():%Y%m%d}_{uuid.uuid4().hex[:8]}",
            "type": "surface_created",
            "created_at": _now().isoformat(),
            "payload": {
                "surface_id": "surf_20260601_000001",
                "title": "你可能需要回看 M0 契约草稿",
            },
        }
    )
    try:
        while True:
            # mock：保持连接，收到任何消息原样回显
            msg = await websocket.receive_text()
            await websocket.send_json({"type": "echo", "payload": msg})
    except WebSocketDisconnect:
        return
