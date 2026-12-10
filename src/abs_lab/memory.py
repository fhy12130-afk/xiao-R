"""记忆服务：确认门控、生命周期、删除级联。

- 抽取出的候选先是 pending_confirm，用户确认后才变成 active，才参与检索和提醒。
- 用户明确说「记住…」「提醒我…」视为已同意，直接 active，回复里会说明怎么撤销。
- 删除是真删除：记忆、提醒、Markdown 文件一起删，原始消息和决策记录里的正文改成占位符。
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from .clock import Clock, to_iso
from .extractor import Candidate
from .privacy import ambiguous_source, is_sensitive_item, memory_has_secret
from .storage import Store, new_id
from .vault import Vault

_EDITABLE = {"title", "content", "sensitivity", "due_at", "due_has_time", "counterpart", "obj", "recurrence"}
REDACTED = "[已删除]"


class MemoryService:
    def __init__(self, store: Store, vault: Vault, clock: Clock, events=None):
        self.store, self.vault, self.clock, self.events = store, vault, clock, events
        self.store.execute("CREATE INDEX IF NOT EXISTS idx_mem_source ON memories(source_context_id)")
        # Remove mirrors written by releases that classified secrets as normal.
        if self.store.get_setting("secret_memory_upgrade_v1") != "done":
            for mem in self.store.all("SELECT * FROM memories WHERE sensitivity='normal'"):
                if memory_has_secret(mem):
                    self.vault.remove(mem)
                    self.store.execute("UPDATE memories SET sensitivity='sensitive', vault_hash=NULL WHERE id=?",
                                       (mem["id"],))
            mixed = self.store.all("SELECT source_context_id FROM memories GROUP BY source_context_id "
                                   "HAVING COUNT(DISTINCT sensitivity) > 1")
            for row in mixed:
                self.protect_mixed_source(row["source_context_id"])
            self.store.set_setting("secret_memory_upgrade_v1", "done")

    def protect_mixed_source(self, context_id: str, *, archived_span: str | None = None) -> None:
        rows = self.store.all("SELECT id,content,sensitivity FROM memories WHERE source_context_id=?", (context_id,))
        normal = [r for r in rows if r["sensitivity"] == "normal"]
        protected = [r["content"] for r in rows if r["sensitivity"] == "sensitive"]
        if archived_span:
            protected.append(archived_span)
        if not normal or not protected:
            return
        source = self.store.one("SELECT content FROM context_items WHERE id=?", (context_id,))
        if ambiguous_source(source["content"] if source else "", [r["content"] for r in normal], protected):
            for row in normal:
                self.vault.remove(self.get(row["id"]))
                self.store.execute("UPDATE memories SET sensitivity='sensitive', vault_hash=NULL WHERE id=?",
                                   (row["id"],))

    def _changed(self, mem_id: str, action: str, *, sensitive: bool = False, status: str | None = None) -> None:
        if not self.events:
            return
        payload = {"memory_id": mem_id, "action": action}
        if status:
            payload["status"] = status
        self.events.publish("memory.changed", payload, sensitive=sensitive, source_id=mem_id)

    def _now(self) -> str:
        return to_iso(self.clock.now())

    def log_context(self, content: str, source_type: str = "chat", source_name: str = "local",
                    structured: dict | None = None, tags: list | None = None,
                    timestamp: str | None = None, source_ref: dict | None = None,
                    *, plugin_id: str = "builtin.chat", trust: str = "trusted",
                    author: str = "self", retain_until: str | None = None,
                    content_hash: str | None = None) -> str:
        cid, now = new_id("ctx"), self._now()
        self.store.execute(
            "INSERT INTO context_items(id, modality, source_type, source_name, timestamp, content, "
            "structured_fields, source_ref, tags, confidence, created_at, plugin_id, trust, author, "
            "retain_until, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, "text", source_type, source_name, timestamp or now, content,
             json.dumps(structured or {}, ensure_ascii=False),
             json.dumps(source_ref, ensure_ascii=False) if source_ref else None,
             json.dumps(tags or [], ensure_ascii=False), 1.0, now, plugin_id, trust, author,
             retain_until, content_hash))
        return cid

    def add(self, c: Candidate, context_id: str, active: bool) -> dict[str, Any]:
        mid, now = new_id("mem"), self._now()
        status = "active" if active else "pending_confirm"
        self.store.execute(
            "INSERT INTO memories(id, kind, category, title, content, obj, domains, sensitivity, status, "
            "counterpart, direction, due_at, due_has_time, recurrence, source_context_id, confidence, "
            "created_at, updated_at, confirmed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, c.kind, c.category, c.title, c.content, c.obj, json.dumps(c.domains),
             "sensitive" if memory_has_secret(vars(c)) else c.sensitivity,
             status, c.counterpart, c.direction, to_iso(c.due), int(c.due_has_time), c.recurrence,
             context_id, c.confidence, now, now, now if active else None))
        self.protect_mixed_source(context_id)
        mem = self.mirror(self.get(mid))
        self.store.audit(now, "memory.created", mid, status=status, kind=c.kind,
                         category=c.category, explicit=c.explicit)
        self._changed(mid, "created", sensitive=mem.get("sensitivity") == "sensitive", status=status)
        return mem

    def mirror(self, mem: dict) -> dict:
        """把记忆写到 Markdown（或删掉文件），并记下文件哈希，用来发现外部修改。"""
        digest = self.vault.write(mem)
        self.store.execute("UPDATE memories SET vault_hash = ? WHERE id = ?", (digest, mem["id"]))
        mem["vault_hash"] = digest
        return mem

    def get(self, ref: str | int | None) -> dict[str, Any] | None:
        if ref is None:
            return None
        text = str(ref).strip().lstrip("#")
        if text.isdigit():
            return self.store.one("SELECT * FROM memories WHERE handle = ?", (int(text),))
        return self.store.one("SELECT * FROM memories WHERE id = ?", (text,))

    def list(self, statuses: tuple[str, ...] = ("active",), kind: str | None = None) -> list[dict]:
        marks = ",".join("?" * len(statuses))
        sql = f"SELECT * FROM memories WHERE status IN ({marks})"
        params: tuple = tuple(statuses)
        if kind:
            sql, params = sql + " AND kind = ?", params + (kind,)
        return self.store.all(sql + " ORDER BY handle", params)

    def pending(self) -> list[dict]:
        return self.list(("pending_confirm",))

    def set_status(self, mem: dict, status: str, event: str) -> dict:
        now = self._now()
        confirmed = now if status == "active" and not mem.get("confirmed_at") else mem.get("confirmed_at")
        self.store.execute("UPDATE memories SET status = ?, updated_at = ?, confirmed_at = ? WHERE id = ?",
                           (status, now, confirmed, mem["id"]))
        mem = self.mirror(self.get(mem["id"]))
        self.store.audit(now, event, mem["id"], status=status)
        self._changed(mem["id"], event.removeprefix("memory."),
                      sensitive=mem.get("sensitivity") == "sensitive", status=status)
        return mem

    def confirm(self, mem: dict) -> dict:
        return self.set_status(mem, "active", "memory.confirmed")

    def reject(self, mem: dict) -> None:
        """拒绝还没确认的候选：删掉候选；如果原话没有被别的记忆用到，原话也改成占位符。"""
        self.store.execute("DELETE FROM memories WHERE id = ? AND status = 'pending_confirm'", (mem["id"],))
        others = self.store.one("SELECT COUNT(*) AS n FROM memories WHERE source_context_id = ?",
                                (mem["source_context_id"],))["n"]
        if not others:
            self.store.execute("UPDATE context_items SET content = ?, structured_fields = '{}' WHERE id = ?",
                               (REDACTED, mem["source_context_id"]))
        self.store.audit(self._now(), "memory.rejected", mem["id"])
        self._changed(mem["id"], "rejected", sensitive=mem.get("sensitivity") == "sensitive", status="rejected")

    def update(self, mem: dict, **fields: Any) -> dict:
        fields = {k: v for k, v in fields.items() if k in _EDITABLE}
        if not fields:
            return self.get(mem["id"])
        with self.store.lock:
            current = self.get(mem["id"])
            if current is None:
                raise ValueError("记忆不存在")
            updated = {**current, **fields}
            reclassify = "content" in fields or "title" in fields
            if memory_has_secret(updated) or (reclassify and any(
                is_sensitive_item(updated["category"], str(updated[key])) for key in ("content", "title")
            )):
                fields["sensitivity"] = "sensitive"
            elif fields.get("sensitivity", "normal") not in ("normal", "sensitive"):
                raise ValueError("sensitivity 只能是 normal 或 sensitive")
            sets = ", ".join(f"{k} = ?" for k in fields)  # 列名来自上面的白名单
            self.store.execute(f"UPDATE memories SET {sets}, updated_at = ? WHERE id = ?",
                               (*fields.values(), self._now(), mem["id"]))
            self.protect_mixed_source(current["source_context_id"])
            mem = self.mirror(self.get(mem["id"]))
        self.store.audit(self._now(), "memory.updated", mem["id"], fields=sorted(fields))
        self._changed(mem["id"], "updated", sensitive=mem.get("sensitivity") == "sensitive", status=mem.get("status"))
        return mem

    def delete(self, mem: dict) -> dict[str, Any]:
        mid = mem["id"]
        reminders = self.store.execute("DELETE FROM reminders WHERE memory_id = ?", (mid,)).rowcount
        # M5 evidence is deliberately linked by identifier only.  Deleting a
        # memory removes its signal rows and moves any now unsupported active
        # profile trait to review; no source text is copied into the learning
        # tables.  The tables are optional for old databases, so upgrades can
        # still delete memories before the learning migration has run.
        signals_deleted = 0
        traits_reviewed = 0
        try:
            signals_deleted = self.store.execute("DELETE FROM signals WHERE subject_id = ?", (mid,)).rowcount
            traits = self.store.all("SELECT id,evidence_ids,status FROM profile_traits")
            for trait in traits:
                evidence = json.loads(trait.get("evidence_ids") or "[]")
                if mid not in evidence:
                    continue
                evidence = [item for item in evidence if item != mid]
                status = "review" if not evidence and trait["status"] == "active" else trait["status"]
                self.store.execute("UPDATE profile_traits SET evidence_ids=?, status=?, last_seen=? WHERE id=?",
                                   (json.dumps(evidence, ensure_ascii=False), status, self._now(), trait["id"]))
                traits_reviewed += 1
        except Exception as exc:
            # ``no such table`` is expected while opening a legacy database;
            # do not make deletion fail solely because learning is unavailable.
            if "no such table" not in str(exc).lower():
                raise
        decisions = self.store.execute(
            "UPDATE care_decisions SET reason = ? WHERE memory_ids LIKE ?", (REDACTED, f'%"{mid}"%')).rowcount
        self.store.execute("UPDATE context_items SET content = ?, structured_fields = '{}' WHERE id = ?",
                           (REDACTED, mem["source_context_id"]))
        had_file = self.vault.path_for(mem).exists()
        self.vault.remove(mem)
        self.store.execute("DELETE FROM memories WHERE id = ?", (mid,))
        summary = {"memory": 1, "reminders": reminders, "signals_deleted": signals_deleted,
                   "traits_reviewed": traits_reviewed, "decisions_redacted": decisions,
                   "vault_file": had_file, "source_message_redacted": True}
        self.store.audit(self._now(), "memory.deleted", mid, **summary)
        self._changed(mid, "deleted", sensitive=mem.get("sensitivity") == "sensitive", status="deleted")
        return summary

    def expire_pending(self, hours: int = 72) -> int:
        """超过 72 小时没确认的候选自动丢弃，不会悄悄变成正式记忆。"""
        cutoff = to_iso(self.clock.now() - timedelta(hours=hours))
        stale = self.store.all("SELECT * FROM memories WHERE status = 'pending_confirm' AND created_at < ?",
                               (cutoff,))
        for mem in stale:
            self.reject(mem)
        return len(stale)
