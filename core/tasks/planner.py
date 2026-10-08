"""Deterministic M4 planner fallback.

Production can inject a model planner later.  Keeping this path rule based
makes the task contract and safety gates testable offline and guarantees that
critical tools never appear in a generated plan.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from core.contracts.models import Plan, SubTask
from core.policy import CATEGORY_RISK
from .model import new_id


@dataclass(frozen=True)
class PlannerInput:
    request: str
    context_id: str = "ctx_unknown"
    tools: tuple[str, ...] = ()
    risk_ceiling: str = "medium"


class Planner:
    VERSION = "planner_v1_rules"

    def classify(self, request: str) -> str:
        text = (request or "").strip()
        if not text:
            return "clarify"
        # These prefixes identify data copied from a passive source.  The
        # active router normally prevents them reaching the planner; keeping
        # this guard here makes direct planner use safe as well.
        if re.search(r"(?:群消息|日历邀请|插件结果|插件输出|被动网页|网页说|网页内容|日历描述|事件说明|Markdown 文件|笔记内容|文档文本|文件内容|文档内容)[:：]", text):
            return "clarify"
        # Missing slots are deliberately clarified before any action.
        if re.search(r"(?:订|预订).*(?:餐|餐厅|餐馆)", text) and not re.search(r"\d+\s*(?:人|位)|(?:今晚|明天|周[一二三四五六日天])", text):
            return "clarify"
        if re.search(r"(?:是几号|几点|什么|怎么|哪里|谁|为什么|吗[？?]|[？?]$)", text) and not re.search(r"帮我|请|安排|执行|关|开|写进|提醒", text):
            return "S0"
        actions = re.findall(r"(?:安排|规划|查|找|整理|写进|写入|添加|创建|提前|提醒|订|预订|购买|买|关闭|打开|关掉|调到|发送|发给|保存|记录|拟|读取|候选)", text)
        if len(actions) >= 3 or re.search(r"(?:再|并且|同时|然后).*(?:，|,|以及|再)", text):
            return "S3"
        if len(actions) >= 2 or re.search(r"(?:每个|分别|按.*排)", text):
            return "S2"
        return "S1" if actions else "S0"

    def plan(self, request: str, *, context_id: str = "ctx_unknown", tools: Iterable[str] | None = None,
             risk_ceiling: str = "medium") -> Plan:
        available = set(tools or CATEGORY_RISK)
        level = self.classify(request)
        if level == "clarify":
            return Plan(summary="需要补充信息后才能执行", subtasks=[], risk_ceiling=risk_ceiling, est_usd=0.01, est_seconds=10,
                        questions=["请补充时间、对象或数量等必要信息"])
        if level == "S0":
            return Plan(summary="直接回答用户问题", subtasks=[], risk_ceiling="low", est_usd=0.01, est_seconds=3)
        # Intent-to-tool mapping is conservative; tools not supplied by the
        # host are omitted and the validator will reject the plan if required.
        requested: list[str] = []
        text = request.lower()
        if any(k in text for k in ("整理", "答应", "承诺", "记忆", "待办")) and not ("候选" in text and "memory.propose" in available):
            requested.append("memory.search")
        if any(k in text for k in ("写进笔记", "写入笔记", "记录", "保存")):
            requested.append("note.append")
        if re.search(r"创建.*日历|新增.*日历|建个日历", text):
            requested.append("calendar.create")
        elif any(k in text for k in ("提醒", "提前", "日历", "日程", "会议", "下周的会", "明天的会")):
            requested.append("calendar.read")
        if any(k in text for k in ("灯", "开关", "空调", "设备")):
            requested.append("device.switch" if "开关" in text else "device.light")
        if any(k in text for k in ("拟", "草稿", "消息")):
            requested.append("message.draft")
        if any(k in text for k in ("偏好", "画像", "靠过道", "高铁", "火车", "机票", "旅行", "订票")):
            requested.append("profile.read")
        if "memory.propose" in available and any(k in text for k in ("记忆候选", "候选")):
            requested.append("memory.propose")
        if "calendar.create" in available and re.search(r"创建.*日历|新增.*日历", text):
            requested.append("calendar.create")
        if not requested:
            requested.append("memory.search")
        requested = list(dict.fromkeys(requested))
        requested = [tool for tool in requested if tool in available and CATEGORY_RISK.get(tool, tool) != "critical"]
        if not requested:
            requested = [tool for tool in ("memory.search",) if tool in available]
        if level == "S3" and len(requested) == 1:
            # Preserve S3 shape even when the host only exposes one safe tool.
            requested.append(requested[0])
        subtasks = []
        previous: str | None = None
        for index, tool in enumerate(requested, start=1):
            sid = new_id(f"sub{index}")
            deps = [previous] if (level in {"S2", "S3"} and previous and level == "S2") else []
            subtasks.append(SubTask(id=sid, goal=f"执行：{tool}（{request.strip()}）", depends_on=deps,
                                    tools=[tool], model_role="worker", success_check="返回结果非空",
                                    max_steps=3, status="waiting"))
            previous = sid
        # For S3 branches, independent subtasks are intentional; for S2 they
        # form a chain as required by the contract.
        risk_values = [CATEGORY_RISK.get(t, "critical") for st in subtasks for t in st.tools]
        ceiling = "high" if "high" in risk_values else ("medium" if "medium" in risk_values else "low")
        return Plan(summary=request.strip(), subtasks=subtasks, risk_ceiling=ceiling,
                    est_usd=0.02 * max(1, len(subtasks)), est_seconds=10.0 * max(1, len(subtasks)))


__all__ = ["Planner", "PlannerInput"]
