"""Rule-only plan validation.  It never calls a model."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from core.contracts.models import Budget, Plan
from core.policy import CATEGORY_RISK, RISK_CATEGORIES
from .model import ToolSpec

_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}

@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    errors: tuple[str, ...] = ()
    plan: Plan | None = None
    requires_approval: bool = False
    @property
    def reasons(self) -> list[str]: return list(self.errors)
    def __bool__(self) -> bool: return self.ok

class PlanValidator:
    def validate(self, plan: Plan, *, tools: Iterable[str] | Mapping[str, ToolSpec] | None = None,
                 budget: Budget | None = None, risk_ceiling: str | None = None) -> ValidationResult:
        available = set(tools.keys() if isinstance(tools, Mapping) else (tools or CATEGORY_RISK))
        errors: list[str] = []
        by_id = {st.id: st for st in plan.subtasks}
        if len(by_id) != len(plan.subtasks): errors.append("子任务 id 重复")
        # Kahn's algorithm catches missing dependency IDs and cycles.
        visiting: set[str] = set(); visited: set[str] = set()
        def visit(sid: str) -> None:
            if sid in visiting: errors.append("子任务依赖存在环"); return
            if sid in visited: return
            st = by_id.get(sid)
            if st is None: errors.append(f"依赖不存在：{sid}"); return
            visiting.add(sid)
            for dep in st.depends_on: visit(dep)
            visiting.remove(sid); visited.add(sid)
        for sid in by_id: visit(sid)
        ceiling = risk_ceiling or plan.risk_ceiling
        if ceiling not in _ORDER: errors.append(f"未知风险上限：{ceiling}")
        max_risk = 0
        for st in plan.subtasks:
            if not st.goal.strip(): errors.append(f"子任务 {st.id} 缺少目标")
            if not st.success_check.strip(): errors.append(f"子任务 {st.id} 缺少成功判定")
            if st.max_steps < 1: errors.append(f"子任务 {st.id} 最大步数必须大于 0")
            for tool in st.tools:
                category = tool if tool in RISK_CATEGORIES else None
                if isinstance(tools, Mapping) and tool in tools: category = tools[tool].category
                if tool not in available and category is None: errors.append(f"工具未授权：{tool}"); continue
                if category not in CATEGORY_RISK: errors.append(f"未知风险类别：{category or tool}"); continue
                risk = CATEGORY_RISK[category]; max_risk = max(max_risk, _ORDER[risk])
                if risk == "critical": errors.append(f"critical 工具禁止出现在计划中：{tool}")
                if _ORDER.get(ceiling, 3) < _ORDER[risk]: errors.append(f"风险超过上限：{tool} ({risk} > {ceiling})")
        if budget and (plan.est_usd > budget.usd or plan.est_seconds > budget.seconds): errors.append("计划超出预算")
        requires = max_risk >= _ORDER["medium"]
        return ValidationResult(not errors, tuple(dict.fromkeys(errors)), plan if not errors else None, requires)

    __call__ = validate

__all__ = ["PlanValidator", "ValidationResult"]
