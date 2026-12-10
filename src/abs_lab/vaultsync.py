"""把你在 Obsidian 里对 Markdown 文件的修改读回数据库。每次检查提醒时顺便做一次。

- 改了标题、原话、due：更新记忆；due 变了会重新安排提醒。
- 勾上「完成」：标记完成；取消勾选：恢复。
- 删掉文件：不直接删记忆，而是发起一个需要确认的删除请求（防止误删、同步冲突）。
- 文件改名会被当成删除（v0.2 的已知限制）。
"""
from __future__ import annotations

import logging

from . import commands
from .clock import to_iso
from .vault import mirrored


logger = logging.getLogger(__name__)


def _pending_delete(core, mem_id: str):
    return next((a for a in core.policy.awaiting()
                 if a["action_type"] == "memory.delete" and a["params"].get("memory_id") == mem_id), None)


def sync_from_files(core) -> list[str]:
    """返回需要告诉用户的话（比如「你删了文件，要删除这条记忆吗」）。"""
    notes: list[str] = []
    for mem in core.memory.list(("active", "done")):
        if not mirrored(mem) or not mem.get("vault_hash"):
            continue
        try:
            _sync_one(core, mem, notes)
        except (OSError, ValueError) as exc:
            logger.warning("Skipping Markdown mirror %04d-%s.md (%s)",
                           mem["handle"], mem["id"], type(exc).__name__)
            notes.append(f"#{mem['handle']} 的 Markdown 文件无法读回，请检查文件编码、日期和路径。")
    return notes


def _sync_one(core, mem: dict, notes: list[str]) -> None:
    got = core.memory.vault.read(mem)
    if got is None:
        if not _pending_delete(core, mem["id"]):
            core.policy.request("memory.delete", f"删除记忆 #{mem['handle']}（Markdown 文件被删除）",
                                {"memory_id": mem["id"]}, {"type": "engine", "id": "vault_sync"})
            notes.append(f"你在文件夹里删掉了 #{mem['handle']}「{mem['title']}」的文件。要删除这条记忆吗？"
                         f"回复「确认删除 #{mem['handle']}」删除，或「取消删除 #{mem['handle']}」保留并恢复文件。")
        return
    digest, fields = got
    if digest == mem["vault_hash"]:
        return
    changed = []
    if mem["kind"] == "commitment" and "checked" in fields:
        if fields["checked"] and mem["status"] == "active":
            commands.complete(core, mem)  # 和聊天里说「完成 #编号」走同一条路（重复的事只完成这一次）
            mem = core.memory.get(mem["id"])
            changed.append("完成")
        elif not fields["checked"] and mem["status"] == "done":
            mem = core.memory.set_status(mem, "active", "memory.resumed")
            core.scheduler.plan(mem)
            changed.append("恢复")
    edits = {k: fields[k] for k in ("title", "content") if k in fields and fields[k] != mem[k]}
    if "due" in fields:
        new_due = to_iso(fields["due"]) if fields["due"] else None
        if new_due != mem.get("due_at") or fields.get("due_has_time", mem["due_has_time"]) != mem["due_has_time"]:
            edits.update(due_at=new_due, due_has_time=int(bool(fields.get("due_has_time"))))
    if edits:
        mem = core.memory.update(mem, **edits)
        if "due_at" in edits and mem["status"] == "active":
            core.scheduler.plan(mem)
        label = {"title": "标题", "content": "原话", "due_at": "时间", "due_has_time": "时间"}
        changed += sorted({label[k] for k in edits})
    core.memory.mirror(core.memory.get(mem["id"]))  # 统一格式并更新哈希
    if changed:
        core.store.audit(to_iso(core.clock.now()), "vault.imported", mem["id"], fields=changed)
        notes.append(f"已从 Markdown 读回你对 #{mem['handle']} 的修改：{'、'.join(changed)}。")
