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


def register(app: FastAPI, core, ok, err, locked) -> None:
    def find(ref: str):
        mem = core.memory.get(ref)
        return mem, (None if mem else err("NOT_FOUND", f"没有这条记忆：{ref}", 404))

    def with_source(rows: list[dict]) -> list[dict]:
        for row in rows:
            ctx = core.store.one("SELECT content FROM context_items WHERE id = ?", (row["source_context_id"],))
            row["source_text"] = ctx["content"] if ctx else None
        return rows

    @app.post("/api/v1/message")
    @locked
    def message(body: MessageIn):
        t = core.handle_message(body.text)
        return ok({"reply": t.reply, "proposed": t.proposed, "saved": t.saved, "suggestions": t.suggestions,
                   "sources": t.sources, "reminders": t.reminders})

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
        return ok({"message": "\n".join(m for m in out if m), "memory": core.memory.get(h)})

    @app.post("/api/v1/memories/{ref}/confirm")
    @locked
    def confirm(ref: str):
        mem, missing = find(ref)
        return missing or ok({"message": commands.reply_to(core, mem["handle"], True)})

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
        return ok(core.policy.confirm(res["action_id"]) if confirm else res)

    @app.post("/api/v1/memories/{ref}/feedback")
    @locked
    def feedback(ref: str, body: FeedbackIn):
        mem, missing = find(ref)
        if missing:
            return missing
        fn = {"done": lambda: commands.complete(core, mem),
              "snooze": lambda: commands.snooze(core, mem, f"{body.minutes}分钟"),
              "dismiss": lambda: commands.dismiss(core, mem)}.get(body.action)
        return ok({"message": fn()}) if fn else err("INVALID_ACTION", "action 只能是 done / snooze / dismiss。")

    @app.get("/api/v1/reminders")
    @locked
    def reminders():
        fired = core.store.all("SELECT * FROM reminders WHERE status = 'fired' ORDER BY fired_at DESC")
        return ok({"upcoming": core.scheduler.upcoming(), "awaiting_reaction": fired})

    @app.get("/api/v1/people")
    @locked
    def people():
        return ok({"items": datatools.people(core)})
