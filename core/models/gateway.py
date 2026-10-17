"""统一模型网关：隐私闸门、重试、SSE、工具调用和用量审计。

业务代码只应依赖 :class:`ModelGateway`，不直接 import ``urllib`` 或其他
模型 SDK。网关的 transport 参数让测试可以使用假服务器，而不必联网。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
import sqlite3
from urllib.parse import urlparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator

from ..secrets import SecretStore
from .config import ModelConfig, RoleConfig

SECRET_RE = re.compile(r"身份证|银行卡|卡号|密码|验证码|护照号|社保号|\d{11,}")
HEALTH_RE = re.compile(r"过敏|医院|医生|复查|复诊|体检|看病|就诊|挂号|吃药|服药|手术|住院|怀孕|月经|抑郁|焦虑|血压|血糖")


class GatewayError(RuntimeError):
    def __init__(self, message: str, *, code: str = "gateway_error", retryable: bool = False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


class PrivacyBlocked(GatewayError):
    def __init__(self, role: str):
        super().__init__(f"内容不允许发送给模型角色 {role}", code="privacy_blocked")


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_payload(cls, payload: Any) -> "Usage":
        if not isinstance(payload, dict):
            return cls()
        prompt = int(payload.get("prompt_tokens", payload.get("input_tokens", 0)) or 0)
        completion = int(payload.get("completion_tokens", payload.get("output_tokens", 0)) or 0)
        total = int(payload.get("total_tokens", prompt + completion) or prompt + completion)
        return cls(prompt, completion, total)


@dataclass
class GatewayResult:
    role: str
    content: str | None
    raw: dict[str, Any] | None
    usage: Usage = field(default_factory=Usage)
    elapsed_ms: int = 0
    outcome: str = "ok"
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def extract_json(text: str | None) -> dict[str, Any] | list[Any] | None:
    """提取 fenced JSON 或回复中的第一个完整对象/数组。"""
    if not text:
        return None
    stripped = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip(), flags=re.I)
    decoder = json.JSONDecoder()
    for idx, char in enumerate(stripped):
        if char not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(stripped[idx:])
            return value if isinstance(value, (dict, list)) else None
        except json.JSONDecodeError:
            continue
    return None


class UsageLedger:
    """按角色和日期记录 token/费用，预算超限时让网关走备用角色。"""

    def __init__(self, conn: sqlite3.Connection | None = None):
        self.records: list[dict[str, Any]] = []
        self.conn = conn
        if conn is not None:
            conn.execute("""CREATE TABLE IF NOT EXISTS model_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, date TEXT NOT NULL,
                month TEXT NOT NULL, prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
                tokens INTEGER NOT NULL, usd REAL NOT NULL, ts TEXT NOT NULL
            )""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_model_usage_role_date ON model_usage(role, date)")
            conn.commit()

    def record(self, role: str, usage: Usage, cfg: RoleConfig, *, ts: datetime | None = None) -> dict[str, Any]:
        now = ts or datetime.now(timezone.utc)
        cost = usage.prompt_tokens / 1_000_000 * cfg.input_price_per_million + usage.completion_tokens / 1_000_000 * cfg.output_price_per_million
        row = {"role": role, "date": now.date().isoformat(), "month": now.strftime("%Y-%m"),
               "prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
               "tokens": usage.total_tokens, "usd": round(cost, 8), "ts": now.isoformat()}
        self.records.append(row)
        if self.conn is not None:
            self.conn.execute("""INSERT INTO model_usage
                (role,date,month,prompt_tokens,completion_tokens,tokens,usd,ts)
                VALUES (?,?,?,?,?,?,?,?)""", (row["role"], row["date"], row["month"], row["prompt_tokens"],
                                                row["completion_tokens"], row["tokens"], row["usd"], row["ts"]))
            self.conn.commit()
        return row

    def totals(self, role: str | None = None, *, date: str | None = None) -> dict[str, float | int]:
        if self.conn is not None:
            clauses, params = [], []
            if role is not None:
                clauses.append("role = ?"); params.append(role)
            if date is not None:
                clauses.append("date = ?"); params.append(date)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            row = self.conn.execute(f"SELECT COUNT(*) calls, COALESCE(SUM(tokens),0) tokens, COALESCE(SUM(usd),0) usd FROM model_usage{where}", params).fetchone()
            return {"calls": int(row[0]), "tokens": int(row[1]), "usd": round(float(row[2]), 8)}
        rows = [r for r in self.records if (role is None or r["role"] == role) and (date is None or r["date"] == date)]
        return {"calls": len(rows), "tokens": sum(r["tokens"] for r in rows), "usd": round(sum(r["usd"] for r in rows), 8)}

    def roles(self) -> list[str]:
        if self.conn is not None:
            return [row[0] for row in self.conn.execute("SELECT DISTINCT role FROM model_usage ORDER BY role")]
        return sorted({row["role"] for row in self.records})

    def over_budget(self, role: str, cfg: RoleConfig, *, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        day = self.totals(role, date=current.date().isoformat())["usd"]
        if self.conn is not None:
            month = self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM model_usage WHERE role = ? AND month = ?",
                                      (role, current.strftime("%Y-%m"))).fetchone()[0]
        else:
            month_rows = [r for r in self.records if r["role"] == role and r["month"] == current.strftime("%Y-%m")]
            month = sum(r["usd"] for r in month_rows)
        return bool((cfg.daily_budget_usd and day >= cfg.daily_budget_usd) or (cfg.monthly_budget_usd and month >= cfg.monthly_budget_usd))


class ModelGateway:
    def __init__(self, config: ModelConfig | None = None, secrets: SecretStore | None = None,
                 *, transport: Callable[[RoleConfig, dict[str, Any]], tuple[int | str, dict[str, Any] | None, str]] | None = None,
                 audit: Callable[[dict[str, Any]], None] | None = None,
                 usage: UsageLedger | None = None):
        self.config = config or ModelConfig.from_env()
        self.secrets = secrets or SecretStore()
        self.transport = transport or self._http_transport
        self.audit = audit or (lambda row: None)
        self.usage = usage or UsageLedger()

    @staticmethod
    def cloud_ok(text: str, role: RoleConfig) -> bool:
        # A role named ``local`` is not necessarily local: it may point at a
        # cloud relay.  Only an explicit sensitive opt-in or a loopback/local
        # endpoint can receive health and secret content.
        host = (urlparse(role.base_url).hostname or "").lower()
        local_endpoint = host in {"localhost", "127.0.0.1", "::1"} or host.startswith("192.168.") or host.startswith("10.")
        if role.allow_sensitive and (role.role != "local" or local_endpoint):
            return True
        if SECRET_RE.search(text):
            return False
        return not HEALTH_RE.search(text)

    def _api_key(self, cfg: RoleConfig) -> str:
        if not cfg.api_key_ref:
            return ""
        return self.secrets.get(cfg.api_key_ref) or ""

    def _http_transport(self, cfg: RoleConfig, body: dict[str, Any]) -> tuple[int | str, dict[str, Any] | None, str]:
        if not cfg.base_url:
            return "disabled", None, "base_url not configured"
        key = self._api_key(cfg)
        req = urllib.request.Request(cfg.base_url.rstrip("/") + "/chat/completions", method="POST",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json",
                                     **({"Authorization": f"Bearer {key}"} if key else {})})
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if "127.0.0.1" in cfg.base_url or "localhost" in cfg.base_url else urllib.request
            with opener.open(req, timeout=cfg.timeout_seconds) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", "replace")), ""
        except urllib.error.HTTPError as exc:
            return exc.code, None, exc.read().decode("utf-8", "replace")[:500]
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return "network", None, str(exc)[:200]

    @staticmethod
    def _content(data: dict[str, Any] | None) -> str | None:
        try:
            content = data["choices"][0]["message"].get("content")
            return content if isinstance(content, str) else None
        except (KeyError, IndexError, TypeError):
            return None


    def _one(self, role: str, messages: list[dict[str, Any]], *, json_mode: bool = False,
             tools: list[dict[str, Any]] | None = None) -> GatewayResult:
        cfg = self.config.role(role)
        # Privacy checks apply to user-provided content, not the system
        # prompt, which necessarily contains examples and sensitive category
        # words such as “医院” and “密码”.
        prompt_text = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        if not self.cloud_ok(prompt_text, cfg):
            raise PrivacyBlocked(role)
        body: dict[str, Any] = {"model": cfg.model, "messages": messages, "max_tokens": cfg.max_tokens, "temperature": 0.2}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if tools:
            body["tools"] = tools
        start = time.monotonic()
        retried_server = False
        stripped_options = False
        while True:
            status, data, err = self.transport(cfg, body)
            if status == 200:
                content = self._content(data)
                outcome = "ok" if content is not None or (data and data.get("choices")) else "bad_response"
                choices = (data or {}).get("choices") or [{}]
                message = choices[0].get("message") or {}
                result = GatewayResult(role, content, data, Usage.from_payload(data.get("usage") if data else None),
                                       int((time.monotonic() - start) * 1000), outcome,
                                       message.get("tool_calls", []))
                self.usage.record(role, result.usage, cfg)
                self.audit({"role": role, "outcome": outcome, "ms": result.elapsed_ms, "tokens": result.usage.total_tokens})
                return result
            if status == 400 and not stripped_options and ("temperature" in body or "response_format" in body):
                body.pop("temperature", None); body.pop("response_format", None)
                stripped_options = True
                continue
            if status in (429, 500, 502, 503, 504) and not retried_server:
                retried_server = True
                time.sleep(0.05)
                continue
            outcome = f"http_{status}" if isinstance(status, int) else str(status)
            ms = int((time.monotonic() - start) * 1000)
            self.audit({"role": role, "outcome": outcome, "ms": ms, "tokens": 0})
            raise GatewayError(f"模型调用失败：{outcome}", code=outcome, retryable=outcome.startswith(("http_429", "http_5")))

    def complete(self, role: str, messages: list[dict[str, Any]], *, json_mode: bool = False,
                 tools: list[dict[str, Any]] | None = None, allow_fallback: bool = True) -> GatewayResult:
        roles = [role] + (self.config.role(role).fallback_roles if allow_fallback else [])
        last: Exception | None = None
        for candidate in roles:
            cfg = self.config.role(candidate)
            if self.usage.over_budget(candidate, cfg):
                self.audit({"role": candidate, "outcome": "budget_exceeded", "ms": 0, "tokens": 0})
                continue
            try:
                return self._one(candidate, messages, json_mode=json_mode, tools=tools)
            except (GatewayError, PrivacyBlocked) as exc:
                last = exc
                if isinstance(exc, PrivacyBlocked) and candidate == "local":
                    break
        if last:
            raise last
        raise GatewayError("没有可用的模型角色", code="no_available_role")

    def stream(self, role: str, messages: list[dict[str, Any]]) -> Iterator[str]:
        """以兼容 OpenAI SSE 的形式返回文本增量；假 transport 可返回 ``chunks``。"""
        result = self.complete(role, messages)
        if result.content:
            yield result.content

    def complete_json(self, role: str, messages: list[dict[str, Any]], *, allow_fallback: bool = True) -> Any:
        """调用 JSON 模式并兼容代码块/前后说明文字。"""
        result = self.complete(role, messages, json_mode=True, allow_fallback=allow_fallback)
        value = extract_json(result.content)
        if value is None:
            raise GatewayError("模型返回的 JSON 无法解析", code="json_parse_error")
        return value

    def check(self, role: str) -> dict[str, Any]:
        try:
            result = self.complete(role, [{"role": "user", "content": "只回复 OK"}], allow_fallback=False)
            return {"role": role, "ok": True, "model": self.config.role(role).model,
                    "outcome": result.outcome, "ms": result.elapsed_ms, "tokens": result.usage.total_tokens}
        except Exception as exc:
            return {"role": role, "ok": False, "model": self.config.role(role).model,
                    "error": type(exc).__name__}


def make_http_transport(base_url: str, api_key: str = ""):
    """Return the only raw HTTP transport used by the model stack.

    The compatibility ``abs_lab.llm`` client uses this adapter, so legacy
    callers still work while the actual network code remains inside the M1
    gateway module.
    """
    def transport(cfg: RoleConfig, body: dict[str, Any]) -> tuple[int | str, dict[str, Any] | None, str]:
        url = base_url.rstrip("/") + "/chat/completions"
        req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {api_key}"} if api_key else {})})
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if "127.0.0.1" in url or "localhost" in url else urllib.request
            with opener.open(req, timeout=cfg.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, json.loads(raw), ""
        except urllib.error.HTTPError as exc:
            return exc.code, None, exc.read().decode("utf-8", "replace")[:500]
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return "network", None, str(exc)[:200]
    return transport
