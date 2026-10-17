"""可选的大模型（OpenAI 兼容接口）。不配置就完全离线，任何失败都回落到规则。

模型只做两件事：
1. 抽取：判断一句话里有哪些值得记住的内容、各是什么类型、对应原文哪一段。
   时间、重复、敏感等级仍由 extractor.build 用本地规则计算；规则抽到而模型漏掉的，由规则补上。
2. 回答：只能根据给它的记忆回答，必须标出用了哪条（#编号），否则丢弃、改用离线回答。
调用之前，core.py 会先用 privacy.cloud_ok 在本地检查：健康、过敏、密码、证件号这类内容不发出去。

v0.2.1 按真实接口实测修正：
- Claude（经 OpenAI 兼容中转）即使要求 JSON 也会包在 ```json 代码块里：从回复里提取 JSON。
- 有的模型会自造中文类别：不合法的类别丢弃；全部不合法时视为失败，改用规则。
- 429 / 5xx 重试一次；400 时去掉 temperature 和 response_format 再试一次（有的模型不接受这些参数）。
- 每次调用都写一条审计（操作、结果、耗时），不记内容；错误信息里的 key 会被抹掉。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Callable

from .extractor import Candidate, build
from core.models.config import RoleConfig
from core.models.gateway import make_http_transport

_KINDS = {"commitment": {"i_promised", "entrusted", "appointment", "todo", "reminder"},
          "preference": {"allergy", "diet", "like", "dislike", "habit", "communication"},
          "fact": {"person_date", "note", "person_pref", "person_info"}}
_KEY = re.compile(r"sk-[A-Za-z0-9_-]{6,}")
_REFUSAL = re.compile(r"没有|不确定|无法确定|不知道|没提到|没写")

EXTRACT_PROMPT = """你负责从用户的一条消息里找出值得长期记住的内容（可能有多条）。直接输出一个 JSON 对象，不要用代码块，不要解释：
{"items":[{"text":"对应的原文片段（必须是原文的连续子串）","kind":"commitment|preference|fact","category":"<类别>",
"title":"不超过20字的短标题，不要包含时间","obj":"偏好指向的具体对象或null",
"who":"涉及的另一个人（照原文写，如 陈默、张姐、导师；用户本人或没有就写 null）","explicit":true或false}]}
category 只能是下面这些英文值之一，不要自造类别：
commitment：i_promised(我答应别人做的事) entrusted(别人托付或交代给我的事) appointment(和别人约好的见面、会议、就诊、考试，有时间)
  todo(我自己的任务或截止，比如交作业) reminder(用户明确要求提醒)
preference（用户本人）：allergy diet like dislike habit communication(怎么称呼用户、怎么回复)
fact：person_date(某人的生日纪念日) note(用户说「记住」的事实) person_pref(别人的偏好或忌口) person_info(关于别人的事实)
explicit 表示用户明确说了「记住」或「提醒我」。闲聊、提问、观点、一次性的状态（「我今天不吃了」）、
已经做完的事、没有具体安排的愿望（「好想学吉他」）都不要输出，没有就输出 {"items":[]}。不要计算日期，日期由程序处理。"""

ANSWER_PROMPT = """你是用户的私人秘书。只能根据下面提供的记忆回答，每个事实后面用 #编号 标出来源。
如果这些记忆不能回答问题（比如问的是谁、几点、哪里，但记忆里没写），就直说记忆里没有，不要猜。回答不超过三句话。"""


def parse_json(raw: str | None) -> dict | None:
    """从回复里取出 JSON 对象，兼容 ```json 代码块和前后多余的文字。"""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 30.0,
                 on_call: Callable[[str, str, int], None] | None = None,
                 gateway=None, role: str = "fast"):
        self.base_url, self.api_key, self.model, self.timeout = base_url, api_key, model, timeout
        self.on_call = on_call or (lambda op, outcome, ms: None)
        self.gateway, self.role = gateway, role
        self.last_error = ""
        # 兼容客户端仍暴露原 API，但原始 HTTP 统一委托给 M1 gateway。
        self._transport = make_http_transport(base_url, api_key)
        self._role = RoleConfig("legacy", base_url=base_url, model=model, timeout_seconds=timeout)

    def _post(self, body: dict) -> tuple[object, dict | None, str]:
        return self._transport(self._role, body)

    def _chat(self, system: str, user: str, json_mode: bool = False) -> tuple[str | None, str, int]:
        if self.gateway is not None:
            start = time.monotonic()
            try:
                result = self.gateway.complete(
                    self.role,
                    [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    json_mode=json_mode,
                    # The legacy ABS_LLM_* client has one configured endpoint;
                    # silently falling back to an unconfigured local role
                    # would hide the real transport error.
                    allow_fallback=False,
                )
                return result.content, result.outcome, result.elapsed_ms
            except Exception as exc:
                outcome = getattr(exc, "code", type(exc).__name__)
                return None, str(outcome), int((time.monotonic() - start) * 1000)
        body = {"model": self.model, "temperature": 0.2,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        start, retried, content, err = time.monotonic(), False, None, ""
        while True:
            status, data, err = self._post(body)
            if status == 200:
                try:
                    content = data["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError):
                    content = None
                outcome = "ok" if isinstance(content, str) and content.strip() else "bad_response"
                break
            if status == 400 and ("temperature" in body or "response_format" in body):
                body = {"model": body["model"], "messages": body["messages"]}  # 有的模型不接受这些参数
                continue
            if status in (429, 500, 502, 503, 504) and not retried:
                retried = True
                time.sleep(1.5)
                continue
            outcome = f"http_{status}" if isinstance(status, int) else str(status)
            break
        if outcome != "ok":
            self.last_error = _KEY.sub("sk-***", f"{outcome}: {err}")[:200]
        return content, outcome, int((time.monotonic() - start) * 1000)

    def chat(self, system: str, user: str, json_mode: bool = False) -> str | None:
        content, outcome, ms = self._chat(system, user, json_mode)
        self.on_call("chat", outcome, ms)
        return content if outcome == "ok" else None

    def extract(self, text: str, now: datetime) -> list[Candidate] | None:
        raw, outcome, ms = self._chat(EXTRACT_PROMPT, text, json_mode=True)
        data = parse_json(raw) if outcome == "ok" else None
        items = data.get("items") if data else None
        if outcome == "ok" and not isinstance(items, list):
            outcome = "parse_error"
        out = []
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                continue
            kind, cat = it.get("kind"), it.get("category")
            if kind not in _KINDS or cat not in _KINDS[kind]:
                continue
            span = it.get("text") if isinstance(it.get("text"), str) and it["text"].strip() in text else text
            c = build(kind, cat, span.strip(), now, obj=it.get("obj") or None,
                      explicit=bool(it.get("explicit")) or cat == "reminder", confidence=0.8)
            who = it.get("who")
            if kind != "preference" and isinstance(who, str) and 1 < len(who.strip()) <= 8 \
                    and who.strip() in text and who.strip() not in ("我", "用户", "自己"):
                c.counterpart = who.strip()  # 只接受原文里出现过的名字，防止模型编人名
            if isinstance(it.get("title"), str) and it["title"].strip():
                c.title = it["title"].strip()[:24]
            if kind == "commitment" and cat in ("reminder", "appointment") and not c.due:
                continue
            out.append(c)
        if outcome == "ok" and items and not out:
            outcome = "schema_error"  # 模型自造了类别，全部不合法：当作失败，改用规则
        self.on_call("extract", outcome, ms)
        return out if outcome == "ok" else None

    def answer(self, question: str, memories: list[dict]) -> str | None:
        context = "\n".join(f"#{m['handle']} [{m['category']}] {m['content']}"
                            + (f"（时间 {m['due_at']}）" if m.get("due_at") else "") for m in memories)
        reply, outcome, ms = self._chat(ANSWER_PROMPT, f"记忆：\n{context}\n\n问题：{question}")
        if outcome == "ok":
            cited = {int(x) for x in re.findall(r"#(\d+)", reply)}
            if cited and not cited <= {m["handle"] for m in memories}:
                outcome = "citation_rejected"  # 引用了不存在的编号
            elif not cited and not _REFUSAL.search(reply):
                outcome = "citation_rejected"  # 既没引用也没承认不知道
        self.on_call("answer", outcome, ms)
        return reply.strip() if outcome == "ok" else None
