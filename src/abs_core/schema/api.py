"""Core API 请求/响应模型 — M0 契约。

对应文档：02-Core API 契约.md
所有端点统一走 /api/v1/ 前缀。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from abs_core.schema.context_item import SourceRef


# ─── 通用响应外壳 ──────────────────────────────────────────────

class ApiError(BaseModel):
    """结构化错误信息。"""

    code: str = Field(..., description="错误码，例如 INVALID_CONTEXT_ITEM")
    message: str = Field(..., description="人可读的错误描述")
    retryable: bool = Field(False, description="是否可重试")


class ApiResponse(BaseModel):
    """所有 REST 接口的统一响应外壳。"""

    ok: bool = Field(..., description="请求是否成功")
    data: Any | None = Field(None, description="成功时的业务数据")
    error: ApiError | None = Field(None, description="失败时的错误信息")
    request_id: str = Field(..., description="请求唯一标识，用于日志追踪")


# ─── POST /capture ─────────────────────────────────────────────

class CaptureRequest(BaseModel):
    """Input Adapter 上报上下文的请求体。

    adapter 可不传 id 和 created_at，由 Core 补齐。
    adapter 必须传 content、timestamp、source.type。
    """

    items: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        description="待上报的 ContextItem 列表（允许部分字段缺省，Core 补齐）",
    )


class CaptureItemStatus(BaseModel):
    """单条上报结果。"""

    id: str = Field(..., description="Core 生成的唯一 id")
    status: str = Field(..., description="accepted / rejected")


class CaptureResponseData(BaseModel):
    """POST /capture 的响应 data。"""

    accepted: int = Field(..., description="成功接收数量")
    rejected: int = Field(..., description="拒绝数量")
    items: list[CaptureItemStatus] = Field(default_factory=list)


# ─── POST /query ───────────────────────────────────────────────

class QueryFilters(BaseModel):
    """查询过滤条件。"""

    source_types: list[str] | None = Field(None, description="按来源类型过滤")
    time_range: dict[str, str] | None = Field(
        None,
        description="时间范围 {start, end}，ISO 8601 UTC",
    )


class QueryRequest(BaseModel):
    """Pull 查询请求。"""

    question: str = Field(..., description="用户自然语言问题")
    top_k: int = Field(5, ge=1, le=50, description="召回 top-k 条相关上下文")
    filters: QueryFilters | None = Field(None, description="可选过滤条件")


class QuerySource(BaseModel):
    """查询结果的来源项。"""

    context_id: str = Field(..., description="关联的 ContextItem.id")
    source_ref: SourceRef | None = Field(None, description="外部原始对象引用")
    snippet: str = Field(..., description="相关片段文本")
    score: float = Field(..., ge=0.0, le=1.0, description="相关性分数")


class QueryResponseData(BaseModel):
    """POST /query 的响应 data。"""

    answer: str = Field(..., description="系统生成的回答")
    confidence: float = Field(..., ge=0.0, le=1.0, description="回答置信度")
    sources: list[QuerySource] = Field(
        default_factory=list,
        description="来源列表。所有生成型回答都必须带来源。",
    )


# ─── GET /brief ────────────────────────────────────────────────

class BriefSectionItem(BaseModel):
    """简报条目。"""

    text: str = Field(..., description="摘要文本")
    sources: list[str] = Field(default_factory=list, description="关联 context_id 列表")


class BriefSection(BaseModel):
    """简报分区。"""

    title: str = Field(..., description="分区标题")
    items: list[BriefSectionItem] = Field(default_factory=list)


class BriefResponseData(BaseModel):
    """GET /brief 的响应 data。"""

    date: str = Field(..., description="简报日期 YYYY-MM-DD")
    title: str = Field(..., description="简报标题")
    summary: str = Field(..., description="总结摘要")
    sections: list[BriefSection] = Field(default_factory=list)


# ─── GET /surface ──────────────────────────────────────────────

class SurfaceItem(BaseModel):
    """浮现条目。"""

    surface_id: str = Field(..., description="浮现项唯一标识")
    title: str = Field(..., description="浮现标题")
    reason: str = Field(..., description="浮现原因，必须解释")
    context_ids: list[str] = Field(default_factory=list, description="关联来源")
    priority: str = Field("medium", description="优先级：low / medium / high")


class SurfaceResponseData(BaseModel):
    """GET /surface 的响应 data。"""

    items: list[SurfaceItem] = Field(default_factory=list)


# ─── WS /events ───────────────────────────────────────────────

class EventMessage(BaseModel):
    """WebSocket 推送事件消息。

    事件类型枚举：
    - brief_ready
    - surface_created
    - action_requires_confirmation
    - action_completed
    - action_failed
    """

    event_id: str = Field(..., description="事件唯一标识")
    type: str = Field(..., description="事件类型（枚举）")
    created_at: datetime = Field(..., description="事件创建时间 UTC")
    payload: dict[str, Any] = Field(default_factory=dict, description="事件负载")
