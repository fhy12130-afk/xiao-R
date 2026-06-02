"""Action 契约模型 — M0。

对应文档：03-Action 契约.md

设计原则：默认保守、高风险必须确认、模型不能直接执行、全流程记日志。
v0.1 仅支持 file.read / file.write / shell.run 三类动作。
critical 风险阶段 1 完全禁用。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class RiskLevel(str, Enum):
    """风险分级。"""

    LOW = "low"          # 只读或无副作用，无需确认
    MEDIUM = "medium"    # 可逆写入或本地小范围修改，建议确认
    HIGH = "high"        # 可能覆盖/删除/执行命令，必须确认
    CRITICAL = "critical"  # 外部发送/付款/不可逆，阶段 1 完全禁用


class ActionStatus(str, Enum):
    """动作执行状态。"""

    COMPLETED = "completed"
    REQUIRES_CONFIRMATION = "requires_confirmation"
    FAILED = "failed"
    REJECTED = "rejected"


class RequestedBy(BaseModel):
    """动作请求方。区分用户主动请求还是系统建议。"""

    type: str = Field(..., description="user / engine")
    id: str = Field(..., description="请求方标识，例如 fhy / daily_brief_agent")


class ActionRequest(BaseModel):
    """动作请求。

    Core 根据 action_type 决定交给哪个 Action Adapter。
    """

    action_id: str | None = Field(
        None,
        description="唯一标识，由 Core 生成",
    )
    action_type: str = Field(
        ...,
        description="格式 adapter.operation，例如 shell.run / file.write / file.read",
    )
    task_desc: str = Field(
        ...,
        description="自然语言描述用户想做什么，用于日志和确认界面",
    )
    params: dict[str, Any] = Field(
        ...,
        description="具体动作参数。不同 action_type 有不同 schema。",
    )
    context_ids: list[str] = Field(
        default_factory=list,
        description="这个动作基于哪些上下文产生，用于追溯",
    )
    requested_by: RequestedBy | None = Field(
        None,
        description="请求方。Core 接收时若缺省则按当前会话用户补齐。",
    )
    risk_level: RiskLevel | None = Field(
        None,
        description="风险等级。可由 Core 根据 action_type + params 重新评定。",
    )
    requires_confirmation: bool | None = Field(
        None,
        description="是否需要确认。high/critical 必须为 true，由 Core 最终裁定。",
    )
    created_at: datetime | None = Field(
        None,
        description="创建时间 UTC，由 Core 写入",
    )


class ActionConfirmation(BaseModel):
    """等待确认时返回给前端的确认信息。"""

    title: str = Field(..., description="确认弹窗标题")
    message: str = Field(..., description="向用户说明将要执行什么")
    risk_level: RiskLevel = Field(..., description="风险等级")


class ActionError(BaseModel):
    """动作执行错误。"""

    code: str = Field(..., description="错误码，例如 COMMAND_NOT_ALLOWED")
    message: str = Field(..., description="错误描述")
    retryable: bool = Field(False, description="是否可重试")


class ActionResult(BaseModel):
    """动作执行结果。

    三种状态都有：completed / requires_confirmation / failed。
    """

    action_id: str = Field(..., description="对应的 action_id")
    status: ActionStatus = Field(..., description="执行状态")
    result: dict[str, Any] | None = Field(
        None,
        description="成功时的结果，例如 {summary, output}",
    )
    confirmation: ActionConfirmation | None = Field(
        None,
        description="status=requires_confirmation 时的确认信息",
    )
    error: ActionError | None = Field(
        None,
        description="status=failed 时的错误信息",
    )
    log_ref: str = Field(
        ...,
        description="日志引用。所有 Action 都必须有，用于审计追溯。",
    )
    started_at: datetime | None = Field(None, description="开始执行时间 UTC")
    finished_at: datetime | None = Field(None, description="完成时间 UTC")
