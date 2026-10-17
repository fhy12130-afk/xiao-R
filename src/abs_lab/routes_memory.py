"""Web 接口：对话、记忆、提醒、人物。"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI
from pydantic import BaseModel

from . import commands, datatools, edits


class MessageIn(BaseModel):
    text: str


class MemoryPatch(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    due: Optional[str] = None  # 自然语言，例如「周六下午3点」
    sensitivity: Optional[str] = None  # normal / sensitive
    status: Optional[str] = None  # paused / active


class FeedbackIn(BaseModel):
    action: str  # done / snooze / dismiss
    minutes: int = 60


_REDACTED_TITLE = "敏感内容，已隐藏"
_REDACTED_TEXT = "有一条敏感内容，请到私密通道查看"


def public_memory(core, memory: dict | None) -> dict | None:
    """Return the memory fields safe for the current channel.

    The browser used to hide these values after receiving them, which still
    exposed sensitive title/content/source text to any script or proxy that
    could read the API response.  Redaction belongs at this boundary.  Keep
    identifiers and non-content metadata so the user can still act on the
    memory (for example, confirm or delete it) without revealing its body.
    """
    if memory is None:
        return None
    row = dict(memory)
    if row.get("sensitivity") == "sensitive" and not core.private:
        row["title"] = _REDACTED_TITLE
        row["content"] = None
        row["obj"] = None
        row["counterpart"] = None
        row["source_text"] = None
        row["reason"] = None
        row["redacted"] = True
    return row


def public_memories(core, memories: list[dict]) -> list[dict]:
    return [public_memory(core, memory) for memory in memories]


def redact_text(core, text: str, memories: list[dict] | None = None) -> str:
    """Remove sensitive values from generated text returned by the API."""
    if core.private or not text:
        return text
    for memory in memories or []:
        if memory.get("sensitivity") != "sensitive":
            continue
        for key in ("title", "content", "obj", "counterpart"):
            value = memory.get(key)
            if value:
                text = text.replace(str(value), _REDACTED_TEXT)
    return text


def public_turn(core, turn) -> dict:
    """Serialize a chat turn without exposing sensitive memory fields."""
    memories = list(turn.proposed or []) + list(turn.saved or [])
    suggestions = []
    for suggestion in turn.suggestions or []:
        item = dict(suggestion)
        for key, value in item.items():
            if isinstance(value, str):
                item[key] = redact_text(core, value, memories)
        suggestions.append(item)
    plain = redact_text(core, turn.reply_plain, memories)
    return {
        # In a non-private channel omit the generated card text entirely. It
        # contains the original quote and replacing pieces inside it could
        # leave fragments of the sensitive sentence behind.
        "reply": redact_text(core, turn.reply, memories) if core.private else plain,
        "reply_plain": plain,
        "proposed": public_memories(core, turn.proposed or []),
        "saved": public_memories(core, turn.saved or []),
        "suggestions": suggestions,
        "sources": list(turn.sources or []),
        "reminders": list(turn.reminders or []),
    }


def register(app: FastAPI, core, ok, err, locked) -> None:
    def find(ref: str):
        mem = core.memory.get(ref)
        return mem, (None if mem else err("NOT_FOUND", f"没有这条记忆：{ref}", 404))

    def with_source(rows: list[dict]) -> list[dict]:
        out = []
        for row in rows:
            row = dict(row)
            ctx = core.store.one("SELECT content FROM context_items WHERE id = ?", (row["source_context_id"],))
            row["source_text"] = ctx["content"] if ctx else None
            out.append(public_memory(core, row))
        return out

    @app.post("/api/v1/message")
    @locked
    def message(body: MessageIn):
        t = core.handle_message(body.text)
        return ok(public_turn(core, t))

    @app.get("/api/v1/memories")
    @locked
    def memories(status: str = "active,paused,pending_confirm", q: str = ""):
        rows = datatools.search(core, q, limit=200) if q.strip() else core.memory.list(tuple(status.split(",")))
        return ok({"items": with_source(rows), "vault_dir": str(core.settings.vault_dir)})

    @app.patch("/api/v1/memories/{ref}")
    @locked
    def patch_memory(ref: str, body: MemoryPatch):
        mem, missing = find(ref)
        if missing:
            return missing
        h, out = mem["handle"], []
        if body.sensitivity:
            if body.sensitivity not in ("normal", "sensitive"):
                return err("INVALID_SENSITIVITY", "sensitivity 只能是 normal 或 sensitive。")
            out.append(edits.run(core, f"标为{'敏感' if body.sensitivity == 'sensitive' else '一般'} #{h}"))
        if body.due:
            out.append(edits.run(core, f"改时间 #{h} {body.due}"))
        if body.content:
            out.append(edits.run(core, f"改内容 #{h} {body.content}"))
        if body.title:
            core.memory.update(core.memory.get(h), title=body.title.strip()[:40])
            out.append(f"#{h} 的标题已修改。")
        if body.status in ("paused", "active"):
            out.append(commands.dispatch(core, f"{'暂停' if body.status == 'paused' else '恢复'} #{h}"))
        return ok({"message": redact_text(core, "\n".join(m for m in out if m), [core.memory.get(h)]),
                   "memory": public_memory(core, core.memory.get(h))})

    @app.post("/api/v1/memories/{ref}/confirm")
    @locked
    def confirm(ref: str):
        mem, missing = find(ref)
        if missing:
            return missing
        message = commands.reply_to(core, mem["handle"], True)
        return ok({"message": redact_text(core, message, [mem])})

    @app.post("/api/v1/memories/{ref}/reject")
    @locked
    def reject(ref: str):
        mem, missing = find(ref)
        return missing or ok({"message": commands.reply_to(core, mem["handle"], False)})

    @app.delete("/api/v1/memories/{ref}")
    @locked
    def delete(ref: str, confirm: bool = False):
        mem, missing = find(ref)
        if missing:
            return missing
        res = core.policy.request("memory.delete", f"删除记忆 #{mem['handle']}", {"memory_id": mem["id"]})
        result = core.policy.confirm(res["action_id"]) if confirm else res
        if not core.private and mem.get("sensitivity") == "sensitive":
            # Confirmation payloads include a human-readable task description
            # in older policy stores; redact it before returning the response.
            result = {key: redact_text(core, value, [mem]) if isinstance(value, str) else value
                      for key, value in result.items()}
            if isinstance(result.get("confirmation"), dict):
                result["confirmation"] = {
                    key: redact_text(core, value, [mem]) if isinstance(value, str) else value
                    for key, value in result["confirmation"].items()
                }
        return ok(result)

    @app.post("/api/v1/memories/{ref}/feedback")
    @locked
    def feedback(ref: str, body: FeedbackIn):
        mem, missing = find(ref)
        if missing:
            return missing
        fn = {"done": lambda: commands.complete(core, mem),
              "snooze": lambda: commands.snooze(core, mem, f"{body.minutes}分钟"),
              "dismiss": lambda: commands.dismiss(core, mem)}.get(body.action)
        if not fn:
            return err("INVALID_ACTION", "action 只能是 done / snooze / dismiss。")
        return ok({"message": redact_text(core, fn(), [mem])})

    @app.get("/api/v1/reminders")
    @locked
    def reminders():
        fired = core.store.all("SELECT * FROM reminders WHERE status = 'fired' ORDER BY fired_at DESC")
        def safe_reminder(row):
            row = dict(row)
            mem = core.memory.get(row.get("memory_id")) if row.get("memory_id") else None
            if mem and mem.get("sensitivity") == "sensitive" and not core.private:
                row["reason"] = _REDACTED_TEXT
            return row
        return ok({"upcoming": [safe_reminder(r) for r in core.scheduler.upcoming()],
                   "awaiting_reaction": [safe_reminder(r) for r in fired]})

    @app.get("/api/v1/people")
    @locked
    def people():
        groups = []
        for group in datatools.people(core):
            # A person's name is itself sensitive when the only memories that
            # mention them are sensitive.  Keep a mixed group only when a
            # normal memory makes the name visible in this channel.
            memories = [public_memory(core, mem) for mem in group["memories"]]
            visible = [mem for mem in memories if mem.get("counterpart")]
            if not visible:
                continue
            groups.append({"name": group["name"], "memories": memories})
        return ok({"items": groups})
