"""Wrapper service around existing agentctl + stream-json normalizer.

Single source of truth: all target/session/job/schedule operations delegate
to `agentctl`; never creates a second task/scheduling ledger.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from ..config import Settings
from .shell_util import parse_json_output, run_cmd, write_atomic


VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_JOB_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")


def validate_target_name(name: str) -> str:
    if not name or not VALID_NAME_RE.match(name):
        raise ValueError(f"非法的目标名：{name!r}")
    return name


def validate_job_id(job_id: str) -> str:
    if not job_id or not VALID_JOB_RE.match(job_id):
        raise ValueError(f"非法的任务号：{job_id!r}")
    return job_id


async def call_agentctl(
    cfg: Settings,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = 35.0,
) -> tuple[int, Any, str, str]:
    if not cfg.agentctl_bin:
        return 127, None, "", "agentctl 未安装或未配置（当前可能处于无 worker 单机模式）"
    extra = {"AGENTS": str(cfg.xiaor_home), "XIAOR_HOME": str(cfg.xiaor_home),
             "XIAOR_CONFIG": str(cfg.xiaor_config)}
    from .shell_util import cli_env

    env = cli_env(extra)
    argv = [sys.executable, "-u", str(cfg.agentctl_bin), *args]
    code, out, err = await run_cmd(argv, stdin_text=stdin_text, timeout=timeout, env=env)
    parsed = parse_json_output(out)
    return code, parsed, out, err


# ---------------- Session UI metadata sidecar ----------------


def _session_meta_path(cfg: Settings) -> Path:
    return cfg.workbench_state_dir / "session-meta.json"


def load_session_meta(cfg: Settings) -> dict[str, dict[str, Any]]:
    p = _session_meta_path(cfg)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_session_meta(cfg: Settings, target: str, sid: str, *, title: str | None = None, pinned: bool | None = None) -> dict[str, Any]:
    data = load_session_meta(cfg)
    key = f"{target}/{sid}"
    entry = dict(data.get(key) or {})
    if title is not None:
        cleaned = title.strip()
        if cleaned:
            entry["title"] = cleaned
        else:
            entry.pop("title", None)
    if pinned is not None:
        entry["pinned"] = bool(pinned)
    if entry:
        data[key] = entry
    else:
        data.pop(key, None)
    write_atomic(_session_meta_path(cfg), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return entry


def enrich_sessions(cfg: Settings, target: str, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    meta = load_session_meta(cfg)
    out: list[dict[str, Any]] = []
    for s in sessions:
        sid = s.get("id", "")
        note = meta.get(f"{target}/{sid}") or {}
        raw_title = s.get("title", "")
        custom_title = note.get("title") or None
        item = dict(s)
        item["raw_title"] = raw_title
        item["custom_title"] = custom_title
        item["title"] = custom_title or raw_title
        item["pinned"] = bool(note.get("pinned", False))
        out.append(item)
    # Keep pinned sessions on top while preserving mtime order within each group
    out.sort(key=lambda x: (0 if x.get("pinned") else 1, -(x.get("mtime") or 0)))
    return out


# ---------------- Job state helpers (read-only over agentctl jobs dir) ----------------


def job_dir(cfg: Settings, jid: str) -> Path:
    validate_job_id(jid)
    return cfg.jobs_dir / jid


async def read_job_state(cfg: Settings, jid: str) -> str:
    d = job_dir(cfg, jid)
    if (d / "cancelled").exists():
        return "cancelled"
    exit_file = d / "exit"
    if exit_file.is_file():
        code = exit_file.read_text(encoding="utf-8", errors="replace").strip()
        if code != "":
            return "done" if code == "0" else "failed"
    # Only agentctl knows whether the transient unit is still queued or starting.
    code, result, _, err = await call_agentctl(cfg, ["job-state", jid], timeout=10)
    if code or not isinstance(result, dict) or not result.get("state"):
        raise RuntimeError(err or "agentctl 未能返回任务状态")
    return result["state"]


def read_job_error(cfg: Settings, jid: str) -> str:
    d = job_dir(cfg, jid)
    err_file = d / "err.log"
    if err_file.is_file():
        txt = err_file.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return txt[-800:]
    return ""


# ---------------- Stream-JSON normalizer ----------------


def _agy_tool_detail(params: Any) -> str:
    if isinstance(params, dict):
        for key in ("CommandLine", "command", "Path", "file_path", "path", "TargetFile",
                    "SearchPath", "Query", "query", "pattern", "prompt", "description"):
            value = params.get(key)
            if isinstance(value, str) and value:
                return value[:500]
    return json.dumps(params, ensure_ascii=False, separators=(",", ":"))[:400]


def normalize_stream_line(raw_line: str, offset: int) -> list[tuple[str, dict[str, Any]]]:
    """Normalize a raw line from Claude / Codex / Gemini / router stream-json.

    Returns a list of `(event_name, payload_dict)` pairs to emit as SSE.
    """
    events: list[tuple[str, dict[str, Any]]] = []
    try:
        obj = json.loads(raw_line)
    except ValueError:
        return events
    if not isinstance(obj, dict):
        return events

    su_obj = obj["step_update"] if isinstance(obj.get("step_update"), dict) else {}
    res_obj = obj["result"] if isinstance(obj.get("result"), dict) else {}
    sid = (obj.get("session_id") or obj.get("thread_id") or obj.get("conversation_id")
           or su_obj.get("conversation_id") or res_obj.get("conversation_id"))
    if sid:
        meta_ev: dict[str, Any] = {"session_id": sid, "offset": offset}
        if obj.get("model"):
            meta_ev["model"] = obj["model"]
        events.append(("meta", meta_ev))

    etype = obj.get("type")

    # 1. Claude partial stream events
    if etype == "stream_event":
        inner = obj.get("event") or {}
        itype = inner.get("type")
        if itype == "content_block_delta":
            delta = inner.get("delta") or {}
            dtype = delta.get("type")
            block = {"message_id": obj.get("api_message_id"), "block_index": inner.get("index")}
            if dtype == "text_delta" and delta.get("text"):
                events.append(("delta", {**block, "kind": "text", "text": delta["text"], "append": True, "offset": offset}))
            elif dtype == "thinking_delta" and delta.get("thinking"):
                events.append(
                    ("delta", {**block, "kind": "thinking", "text": delta["thinking"], "append": True, "offset": offset})
                )
        elif itype == "content_block_start":
            cb = inner.get("content_block") or {}
            if cb.get("type") == "tool_use":
                events.append(
                    (
                        "delta",
                        {
                            "kind": "tool",
                            "name": cb.get("name", "tool"),
                            "text": "",
                            "tool_id": cb.get("id", ""),
                            "append": False,
                            "offset": offset,
                        },
                    )
                )
        return events

    # 2. Claude / Router assistant full message blocks
    if etype == "assistant":
        msg = obj.get("message") or {}
        if msg.get("model") and not str(msg["model"]).startswith("<"):
            u = msg.get("usage") or {}
            tokens = sum(
                int(u.get(k) or 0)
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            )
            meta_ev = {"model": msg["model"], "offset": offset}
            if tokens:
                meta_ev["tokens"] = tokens
                meta_ev["percent"] = round(tokens * 100.0 / 1_000_000, 1)
            events.append(("meta", meta_ev))
        content = msg.get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if isinstance(content, list):
            for index, b in enumerate(content):
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt in {"text", "thinking"}:
                    text = b.get(bt) or b.get("text")
                    if text:
                        events.append(("delta", {
                            "kind": bt, "text": text, "append": False, "complete": True,
                            "message_id": msg.get("id"), "offset": offset,
                            "block_index": obj.get("apiBlockIndex", index),
                        }))
                elif bt == "tool_use":
                    inp = b.get("input") or {}
                    detail = ""
                    for k in ("command", "file_path", "path", "pattern", "query", "prompt", "description"):
                        v = inp.get(k)
                        if isinstance(v, str) and v:
                            detail = v
                            break
                    events.append(
                        (
                            "delta",
                            {
                                "kind": "tool",
                                "name": b.get("name", "?"),
                                "text": detail[:500],
                                "tool_id": b.get("id", ""),
                                "todos": inp.get("todos") if b.get("name") == "TodoWrite" else None,
                                "append": False,
                                "offset": offset,
                            },
                        )
                    )
        return events

    # 3. Claude user tool_result
    if etype == "user":
        msg = obj.get("message") or {}
        content = msg.get("content") or []
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    c = b.get("content")
                    txt = c if isinstance(c, str) else " ".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))
                    events.append(
                        (
                            "delta",
                            {
                                "kind": "result",
                                "text": txt[:1000],
                                "tool_id": b.get("tool_use_id", ""),
                                "error": bool(b.get("is_error")),
                                "append": False,
                                "offset": offset,
                            },
                        )
                    )
        return events

    # 4. Codex exec --json events
    if etype == "item.completed":
        it = obj.get("item") or {}
        it_type = it.get("type")
        if it_type == "agent_message" and it.get("text"):
            events.append(("delta", {"kind": "text", "text": it["text"], "append": False, "offset": offset}))
        elif it_type == "reasoning" and it.get("text"):
            events.append(("delta", {"kind": "thinking", "text": it["text"], "append": False, "offset": offset}))
        elif it_type == "command_execution":
            events.append(
                (
                    "delta",
                    {
                        "kind": "tool",
                        "name": "Bash",
                        "text": str(it.get("command") or "")[:400],
                        "append": False,
                        "offset": offset,
                    },
                )
            )
            if it.get("aggregated_output"):
                events.append(
                    (
                        "delta",
                        {
                            "kind": "result",
                            "text": str(it["aggregated_output"])[:1000],
                            "error": (it.get("exit_code") or 0) != 0,
                            "append": False,
                            "offset": offset,
                        },
                    )
                )
        return events

    # 5. Gemini (agy) stream-json events
    agy_ev = obj.get("event")
    if agy_ev == "step_update" and su_obj:
        # result.usage is cumulative across steps, not the current context size.
        usage = su_obj.get("usage")
        if isinstance(usage, dict):
            try:
                tokens = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_tokens") or 0)
            except (ValueError, TypeError, OverflowError):
                tokens = 0
            if tokens > 0:
                events.append(("meta", {
                    "tokens": tokens, "percent": round(tokens * 100.0 / 1_000_000, 1), "offset": offset,
                }))
        if su_obj.get("step_type") == "tool":
            si = su_obj.get("step_index")
            tool_id = f"agy-step-{si}" if si is not None else ""
            ti = su_obj["tool_info"] if isinstance(su_obj.get("tool_info"), dict) else {}
            if su_obj.get("state") == "ACTIVE":
                events.append(("delta", {
                    "kind": "tool", "name": su_obj.get("tool_name") or ti.get("name") or "tool",
                    "text": _agy_tool_detail(ti.get("parameters") or {}),
                    "tool_id": tool_id, "append": False, "offset": offset,
                }))
            elif su_obj.get("state") == "DONE":
                out = ti.get("error") or ti.get("output")
                if out:
                    out_txt = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
                    events.append(("delta", {
                        "kind": "result", "text": out_txt[:1000], "tool_id": tool_id,
                        "error": bool(ti.get("error") or ti.get("is_error")), "append": False, "offset": offset,
                    }))
        elif su_obj.get("step_type") == "agent_response":
            td = su_obj.get("text_delta")
            if isinstance(td, str) and td:
                si = su_obj.get("step_index")
                delta_ev: dict[str, Any] = {
                    "kind": "text", "text": td, "append": True, "offset": offset,
                }
                if si is not None:
                    delta_ev["message_id"] = f"agy-step-{si}"
                    delta_ev["block_index"] = si
                events.append(("delta", delta_ev))
    elif agy_ev == "status":
        events.append(("status", {
            "status": str(obj.get("status") or ""),
            "message": str(obj.get("message") or ""),
            "holder": str(obj.get("holder") or ""),
            "offset": offset,
        }))
        return events
    elif agy_ev == "error" and obj.get("error"):
        events.append(("delta", {
            "kind": "result", "text": str(obj["error"])[:800], "error": True,
            "append": False, "offset": offset,
        }))
        return events
    elif agy_ev == "message" and isinstance(obj.get("content"), str):
        events.append(("delta", {"kind": "text", "text": obj["content"], "append": True, "offset": offset}))
    elif agy_ev == "thought" and isinstance(obj.get("content"), str):
        events.append(("delta", {"kind": "thinking", "text": obj["content"], "append": True, "offset": offset}))
    elif agy_ev == "tool_use":
        events.append(
            (
                "delta",
                {
                    "kind": "tool",
                    "name": obj.get("name", "tool"),
                    "text": json.dumps(obj.get("input", ""), ensure_ascii=False)[:400],
                    "append": False,
                    "offset": offset,
                },
            )
        )
    elif agy_ev == "result":
        if res_obj.get("status") == "ERROR" and res_obj.get("error"):
            events.append(
                ("delta", {"kind": "result", "text": str(res_obj["error"])[:800], "error": True, "append": False, "offset": offset})
            )
        else:
            resp_txt = res_obj.get("response") or res_obj.get("text") or ""
            if resp_txt:
                events.append(("delta", {
                    "kind": "text", "text": str(resp_txt), "append": False, "complete": True, "offset": offset,
                }))
        return events

    # 6. Result event with error
    if etype == "result" and (obj.get("is_error") or obj.get("subtype") == "error"):
        events.append(
            (
                "delta",
                {
                    "kind": "result",
                    "text": str(obj.get("result") or obj.get("error") or "执行出错")[:800],
                    "error": True,
                    "append": False,
                    "offset": offset,
                },
            )
        )

    return events
