"""人格包：只改说话风格，改不了策略。

人格包是一个 JSON 文件，只允许出现下面 _ALLOWED 里的键。
如果出现 proactivity（主动程度）、risk（风险）、confirm（确认规则）这类策略字段，加载时直接报错。
这样社区做的人格包再怎么「唠叨」，也不能绕过用户设定的主动程度和确认规则。
"""
from __future__ import annotations

import json
from pathlib import Path

PERSONA_DIR = Path(__file__).parent / "personas"
_ALLOWED = {"name", "display_name", "description", "style_prompt", "templates"}
_TEMPLATE_KEYS = {"greeting", "propose", "saved", "confirmed", "rejected", "suggest_prefix", "fired_prefix",
                  "no_answer", "fallback", "task_offline", "done", "snoozed", "dismissed"}


class PersonaError(ValueError):
    pass


def load(name: str, directory: Path = PERSONA_DIR) -> dict:
    path = directory / f"{name}.json"
    if not path.exists():
        raise PersonaError(f"没有这个人格包：{name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    extra = set(data) - _ALLOWED
    if extra:
        raise PersonaError(f"人格包只能改风格，不能包含这些字段：{sorted(extra)}")
    templates = data.get("templates", {})
    missing = _TEMPLATE_KEYS - set(templates)
    unknown = set(templates) - _TEMPLATE_KEYS
    if missing or unknown:
        raise PersonaError(f"模板字段不对。缺少：{sorted(missing)}；多余：{sorted(unknown)}")
    return data


def available(directory: Path = PERSONA_DIR) -> list[str]:
    return sorted(p.stem for p in directory.glob("*.json"))


def say(persona: dict, key: str, **values: str) -> str:
    return persona["templates"][key].format(**values)
