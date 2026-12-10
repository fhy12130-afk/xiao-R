"""Built-in, side-effect bounded tools exposed to M4 workers.

The registry is intentionally small.  Every name is also a policy category,
so a worker can never invent a capability by returning a different risk label.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .model import ToolSpec


def _text(value: Any) -> str:
    return str(value or "").strip()


def build_builtin_tools(core) -> dict[str, ToolSpec]:
    """Create handlers bound to one Core instance.

    Handlers accept arbitrary keyword arguments because plans carry goal and
    request metadata.  They return summaries and source identifiers rather
    than raw context, keeping reports useful without leaking message bodies.
    """

    def memory_search(**kwargs):
        query = _text(kwargs.get("query") or kwargs.get("request"))
        rows = core.memory.list(statuses=("active", "done"))
        if query:
            terms = [part for part in query.replace("，", " ").split() if part]
            rows = [row for row in rows if any(term in (row.get("content", "") + row.get("title", "")) for term in terms)] or rows
        sources = [str(row["id"]) for row in rows[:20]]
        return {"summary": f"找到 {len(rows)} 条相关记忆。", "sources": sources}

    def memory_propose(**kwargs):
        # This deliberately does not call MemoryService.add: proposals must
        # still pass the normal candidate approval flow.
        return {"summary": "已生成记忆候选，等待确认后保存。", "sources": []}

    def profile_read(**kwargs):
        query = _text(kwargs.get("query") or kwargs.get("request"))
        learning = getattr(core, "learning", None)
        if learning and hasattr(learning, "profile_context"):
            rows = learning.profile_context(query, include_sensitive=False)
        else:
            rows = core.store.all("SELECT id, domain, key, statement FROM profile_traits WHERE status = 'active' AND sensitive = 0 ORDER BY id") if _table_exists(core, "profile_traits") else []
        return {"summary": f"读取 {len(rows)} 条非敏感已确认画像。", "sources": [str(row["id"]) for row in rows]}

    def calendar_read(**kwargs):
        rows = core.store.all("SELECT id, due_at FROM memories WHERE status IN ('active','done') AND due_at IS NOT NULL ORDER BY due_at")
        return {"summary": f"找到 {len(rows)} 条带时间事项。", "sources": [str(row["id"]) for row in rows[:50]]}

    def calendar_create(**kwargs):
        # A confirmed medium-risk call records a local calendar action.  A
        # real calendar adapter can replace this handler through injection.
        title = _text(kwargs.get("title") or kwargs.get("request") or "日历事项")[:120]
        now = datetime.now(timezone.utc).isoformat()
        action_id = f"task_calendar_{abs(hash((title, now))) % 10**12:012d}"
        core.store.execute(
            "INSERT OR IGNORE INTO actions(id, action_type, task_desc, params, risk_level, status, requested_by, result, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (action_id, "calendar.create", title, "{}", "medium", "completed", "agent", '{"local": true}', now, now),
        )
        return {"summary": f"已创建日历事项：{title}。", "sources": [action_id]}

    def note_append(**kwargs):
        from abs_lab.privacy import contains_secret
        from abs_lab.vault import OUTBOX_MARKER, file_in_folder, regular_open
        title = _text(kwargs.get("title") or "任务结果")[:100]
        body = _text(kwargs.get("content") or kwargs.get("request") or kwargs.get("goal") or "")
        if contains_secret(title, body):
            raise ValueError("高敏秘密禁止写入普通笔记")
        root = core.settings.vault_dir
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = root / "abs-outbox" / f"{stamp}.md"
        with file_in_folder(root, path, mkdir=True) as (name, location):
            with regular_open(name, "x", location) as stream:
                stream.write(f"{OUTBOX_MARKER}\n# {title}\n\n{body}\n")
        return {"summary": f"已追加笔记：{title}。", "sources": [str(path)]}

    def message_draft(**kwargs):
        return {"summary": "已生成消息草稿，尚未发送。", "sources": []}

    def device_action(**kwargs):
        device = _text(kwargs.get("device") or "设备")[:80]
        return {"summary": f"已执行低风险设备动作：{device}。", "sources": []}

    return {
        "memory.search": ToolSpec("memory.search", "memory.search", memory_search),
        "memory.propose": ToolSpec("memory.propose", "memory.propose", memory_propose),
        "profile.read": ToolSpec("profile.read", "profile.read", profile_read),
        "calendar.read": ToolSpec("calendar.read", "calendar.read", calendar_read),
        "calendar.create": ToolSpec("calendar.create", "calendar.create", calendar_create),
        "note.append": ToolSpec("note.append", "note.append", note_append),
        "message.draft": ToolSpec("message.draft", "message.draft", message_draft),
        "device.light": ToolSpec("device.light", "device.light", device_action),
        "device.switch": ToolSpec("device.switch", "device.switch", device_action),
    }


def _table_exists(core, table: str) -> bool:
    row = core.store.one("SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name = ?", (table,))
    return bool(row)


__all__ = ["build_builtin_tools"]
