"""Wrapper service around existing agentctl + stream-json normalizer.

Single source of truth: all target/session/job/schedule operations delegate
to `agentctl`; never creates a second task/scheduling ledger.
"""
from __future__ import annotations

import json
import os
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
    env = None
    extra = {"AGENTS": str(cfg.xiaor_home)}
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


def read_job_state(cfg: Settings, jid: str) -> str:
    d = job_dir(cfg, jid)
    if not d.is_dir():
        return "failed"
    if (d / "cancelled").exists():
        return "cancelled"
    exit_file = d / "exit"
    if exit_file.is_file():
        code = exit_file.read_text(encoding="utf-8", errors="replace").strip()
        if code != "":
            return "done" if code == "0" else "failed"
    pid_file = d / "pid"
    if pid_file.is_file():
        pid_s = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        if pid_s.isdigit():
            try:
                os.kill(int(pid_s), 0)
                return "running"
            except OSError:
                return "failed"
    meta_file = d / "meta.json"
    if meta_file.is_file():
        import time

        if time.time() - meta_file.stat().st_mtime < 10:
            return "running"
    return "failed"


def read_job_error(cfg: Settings, jid: str) -> str:
    d = job_dir(cfg, jid)
    err_file = d / "err.log"
    if err_file.is_file():
        txt = err_file.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return txt[-800:]
    return ""


# ---------------- Stream-JSON normalizer ----------------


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

    sid = obj.get("session_id") or obj.get("thread_id") or obj.get("conversation_id")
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
            if dtype == "text_delta" and delta.get("text"):
                events.append(("delta", {"kind": "text", "text": delta["text"], "append": True, "offset": offset}))
            elif dtype == "thinking_delta" and delta.get("thinking"):
                events.append(
                    ("delta", {"kind": "thinking", "text": delta["thinking"], "append": True, "offset": offset})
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
        if isinstance(content, str) and content.strip():
            events.append(("delta", {"kind": "text", "text": content, "append": False, "offset": offset}))
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text"):
                    events.append(
                        ("delta", {"kind": "text", "text": b["text"], "append": False, "complete": True, "offset": offset})
                    )
                elif bt == "thinking" and (b.get("thinking") or b.get("text")):
                    events.append(
                        (
                            "delta",
                            {
                                "kind": "thinking",
                                "text": b.get("thinking") or b.get("text") or "",
                                "append": False,
                                "complete": True,
                                "offset": offset,
                            },
                        )
                    )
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
    if agy_ev == "message" and isinstance(obj.get("content"), str):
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
        res = obj.get("result") or {}
        if res.get("status") == "ERROR" and res.get("error"):
            events.append(
                ("delta", {"kind": "result", "text": str(res["error"])[:800], "error": True, "append": False, "offset": offset})
            )
        elif res.get("text"):
            events.append(("delta", {"kind": "text", "text": str(res["text"]), "append": False, "complete": True, "offset": offset}))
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
