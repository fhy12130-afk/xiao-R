"""ContextItem schema — M0 契约核心数据结构。

对应文档：01-ContextItem Schema.md
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class Source(BaseModel):
    """数据来源（系统级）。回答"这条信息从哪类系统来"。"""

    type: str = Field(
        ...,
        description="来源类型，例如 git / calendar / obsidian / manual",
    )
    name: str | None = Field(
        None,
        description="来源名称，方便人类识别，例如 local_repo / personal_calendar",
    )
    uri: str | None = Field(
        None,
        description="来源地址（可选），例如 file:///C:/projects/demo",
    )


class SourceRef(BaseModel):
    """具体原始对象引用。回答"这条信息具体对应外部的哪个对象"。

    Pull RAG 来源追溯的关键字段。
    """

    type: str = Field(
        ...,
        description="引用类型，例如 git_commit / calendar_event / obsidian_note",
    )
    value: str = Field(
        ...,
        description="引用值，例如 commit hash / event id / note path",
    )


class ContextItem(BaseModel):
    """系统记住的一条上下文。所有模块共同遵守的数据协议。

    任何信息进入 Core 前都要被转换为此格式。
    """

    id: str | None = Field(
        None,
        description="唯一标识。adapter 可临时生成，Core 最终统一生成并保证全局唯一。",
    )
    modality: str = Field(
        ...,
        description="主要模态：text / image / audio / video / mixed。MVP 阶段主要处理 text。",
    )
    source: Source = Field(
        ...,
        description="数据来源（系统级）。source.type 为最小必填。",
    )
    timestamp: datetime = Field(
        ...,
        description="事件在真实世界中发生的时间（UTC，ISO 8601）。",
    )
    content: str = Field(
        ...,
        description="给人和模型看的主要文本内容。必须是可读文本，不能只有 ID。",
    )
    structured_fields: dict[str, Any] | None = Field(
        None,
        description="特定来源的结构化字段，适合程序过滤/排序/统计。v0.1 不限制内部 schema。",
    )
    source_ref: SourceRef | None = Field(
        None,
        description="指向外部世界的具体原始对象。来源追溯的关键。强烈建议必填。",
    )
    embedding_ref: str | None = Field(
        None,
        description="指向向量索引中的 embedding。由记忆层写入后补。",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="标签列表，便于过滤和简报。adapter 至少填来源标签。",
    )
    confidence: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description="可信度 0-1。结构化来源默认 1.0，LLM 抽取结果由引擎填（0.6-0.9）。",
    )
    created_at: datetime | None = Field(
        None,
        description="系统记录时间（UTC）。由 Core 写入，adapter 不需要传。",
    )
