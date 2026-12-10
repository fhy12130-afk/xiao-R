"""统一 Approval 存储与幂等状态机（M2 E1.4.1）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable

from .clock import Clock, to_iso
from .privacy import is_sensitive_item
from .storage import Store, new_id

_STATUSES = {"pending", "approved", "rejected", "edited", "expired"}
_DECISIONS = {"approve", "reject", "edit"}


class ApprovalService:
    def __init__(self, store: Store, clock: Clock, events=None, memory=None,
                 on_resolved: Callable[[dict, str, dict], None] | None = None, scheduler=None):
        self.store, self.clock, self.events, self.memory = store, clock, events, memory
        # Approving a save card must schedule the reminder exactly like the
        # chat 「好」 and /memories/{ref}/confirm paths do.
        self.scheduler = scheduler
        # M4 task execution subscribes to plan approvals.  Keep the callback
        # optional so the M2 memory approval flow remains unchanged.
        self.on_resolved = on_resolved
        self.store.execute("""
        CREATE TABLE IF NOT EXISTS approvals (
          id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, kind TEXT NOT NULL,
          title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', risk TEXT NOT NULL,
          reason TEXT NOT NULL, evidence_ids TEXT NOT NULL DEFAULT '[]',
          reversible INTEGER NOT NULL DEFAULT 1, payload_ref TEXT, sensitivity TEXT,
          presentation TEXT NOT NULL DEFAULT 'inline', status TEXT NOT NULL DEFAULT 'pending',
          requested_by TEXT NOT NULL DEFAULT 'user', requested_at TEXT NOT NULL,
          expires_at TEXT, resolved_at TEXT, resolution TEXT, resolution_fields TEXT NOT NULL DEFAULT '{}'
        )""")
        if "sensitivity" not in {r["name"] for r in self.store.all("PRAGMA table_info(approvals)")}:
            self.store.execute("ALTER TABLE approvals ADD COLUMN sensitivity TEXT")
        self.store.execute("""CREATE TRIGGER IF NOT EXISTS protect_memory_approval
            AFTER UPDATE OF sensitivity ON memories WHEN NEW.sensitivity='sensitive'
            BEGIN UPDATE approvals SET sensitivity='sensitive'
                  WHERE kind='save' AND payload_ref=NEW.id; END""")
        self._classify_legacy_cards()
        self.store.execute("CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, requested_at)")

    def _classify_legacy_cards(self) -> None:
        # A legacy save card can outlive its subject or refer to a previous
        # revision. Only an unchanged, classified subject vouches for its text.
        for row in self.store.all("SELECT * FROM approvals WHERE sensitivity IS NULL"):
            sensitive = is_sensitive_item("", " ".join((row["title"], row["detail"], row["reason"])))
            if row["kind"] == "save":
                mem = self.store.one("SELECT sensitivity,title,content FROM memories WHERE id=?", (row["payload_ref"],))
                sensitive = (sensitive or not mem or mem["sensitivity"] != "normal" or row["risk"] == "high"
                             or mem["title"] != row["title"] or mem["content"] != row["detail"])
                if sensitive and self.memory:
                    # Older rejections could leave the whole source text on
                    # a surviving sibling after removing the sensitive row.
                    for cid in json.loads(row["evidence_ids"] or "[]"):
                        self.memory.protect_mixed_source(cid, archived_span=row["detail"])
            elif row["kind"] == "profile":
                sensitive = True  # Legacy profile cards carry no independent privacy decision.
            self.store.execute("UPDATE approvals SET sensitivity=? WHERE id=?",
                               ("sensitive" if sensitive else "normal", row["id"]))

    @staticmethod
    def _row(row: dict | None) -> dict | None:
        if not row:
            return None
        for key in ("evidence_ids", "resolution_fields", "requested_by"):
            value = row.get(key)
            row[key] = json.loads(value) if isinstance(value, str) and value else ([] if key == "evidence_ids" else {})
        row["reversible"] = bool(row.get("reversible"))
        if "created_at" not in row and row.get("requested_at"):
            row["created_at"] = row["requested_at"]
        # 内部幂等/解析字段不属于 v0.3 对外契约。
        for key in ("idempotency_key", "requested_at", "resolution", "resolution_fields"):
            row.pop(key, None)
        return row

    def _expire(self) -> None:
        now = self._now()
        self.store.execute("UPDATE approvals SET status='expired', resolved_at=? "
                           "WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?", (now, now))
        self._sync_payloads(now)

    def _sync_payloads(self, now: str) -> None:
        """Close cards whose subject was already decided elsewhere.

        A save card follows its memory: confirming in chat (「好」), on the
        memories page, or the 72 h candidate expiry all leave the card stale
        otherwise.  A plan card follows its task when the task is cancelled
        or already finished.  Only the card status changes; no side effects
        run, because the subject has already been handled.
        """
        if self.memory is not None:
            self.store.execute(
                "UPDATE approvals SET status='approved', resolution='synced', resolved_at=? "
                "WHERE status='pending' AND kind='save' AND payload_ref IN "
                "(SELECT id FROM memories WHERE status != 'pending_confirm')", (now,))
            self.store.execute(
                "UPDATE approvals SET status='rejected', resolution='synced', resolved_at=? "
                "WHERE status='pending' AND kind='save' AND payload_ref != '' AND payload_ref NOT IN "
                "(SELECT id FROM memories)", (now,))
        try:
            self.store.execute(
                "UPDATE approvals SET status='rejected', resolution='synced', resolved_at=? "
                "WHERE status='pending' AND kind='plan' AND payload_ref IN "
                "(SELECT id FROM tasks WHERE status IN ('cancelled','failed','done'))", (now,))
        except sqlite3.OperationalError:
            pass  # installations without the M4 tasks table

    def _now(self) -> str:
        return to_iso(self.clock.now())

    def create(self, *, kind: str, title: str, detail: str = "", risk: str = "low",
               reason: str, evidence_ids: list[str] | None = None, reversible: bool = True,
               payload_ref: str | None = None, presentation: str = "inline",
               requested_by: str | dict = "user", idempotency_key: str | None = None,
               expires_in: timedelta | None = None, sensitivity: str = "normal") -> dict:
        # Cards no longer expire on a timer by default: a save card lives as
        # long as its candidate (72 h, or the passive expires_at) and is
        # closed by _sync_payloads.  The old 10-minute TTL left candidates
        # pending with no card, and approving the expired card did nothing.
        self._expire()
        now = self._now()
        key = idempotency_key or (f"payload:{payload_ref}" if payload_ref else None)
        if key:
            existing = self.store.one("SELECT * FROM approvals WHERE idempotency_key = ?", (key,))
            if existing:
                return self._row(existing)
        aid = new_id("approval")
        requested = requested_by if isinstance(requested_by, dict) else {"type": "user", "id": requested_by}
        expires = to_iso(self.clock.now() + expires_in) if expires_in else None
        if kind == "save" and self.memory and payload_ref:
            mem = self.memory.get(payload_ref)
            if mem is None or mem["sensitivity"] == "sensitive":
                sensitivity = "sensitive"
        if is_sensitive_item("", " ".join((title, detail, reason))):
            sensitivity = "sensitive"
        try:
            self.store.execute(
                "INSERT INTO approvals(id,idempotency_key,kind,title,detail,risk,reason,evidence_ids,reversible,"
                "payload_ref,presentation,status,requested_by,requested_at,expires_at,resolution_fields,sensitivity) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (aid, key, kind, title, detail, risk, reason, json.dumps(evidence_ids or [], ensure_ascii=False),
                 int(reversible), payload_ref or "", presentation, "pending", json.dumps(requested, ensure_ascii=False),
                 now, expires, "{}", sensitivity))
        except sqlite3.IntegrityError:
            existing = self.store.one("SELECT * FROM approvals WHERE idempotency_key = ?", (key,)) if key else None
            if existing:
                return self._row(existing)
            raise
        row = self._row(self.store.one("SELECT * FROM approvals WHERE id = ?", (aid,)))
        self.store.audit(now, "approval.requested", aid, kind=kind, risk=risk, evidence_ids=evidence_ids or [])
        if self.events:
            self.events.publish("approval.requested", {"approval_id": aid, "kind": kind, "risk": risk,
                                                        "presentation": presentation}, source_id=aid)
        return row

    def list(self, status: str | None = "pending") -> list[dict]:
        self._expire()
        if status and status not in _STATUSES:
            raise ValueError(f"未知审批状态：{status}")
        sql, params = "SELECT * FROM approvals", ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY requested_at DESC"
        return [self._row(r) for r in self.store.all(sql, params)]

    def get(self, approval_id: str) -> dict | None:
        self._expire()
        return self._row(self.store.one("SELECT * FROM approvals WHERE id = ?", (approval_id,)))

    def resolve(self, approval_id: str, decision: str, fields: dict[str, Any] | None = None) -> dict:
        if decision not in _DECISIONS:
            raise ValueError("decision 只能是 approve / reject / edit")
        row = self.get(approval_id)
        if not row:
            raise KeyError("审批不存在")
        if row["status"] != "pending":
            return row  # 幂等：重复点击返回第一次结果
        now = self._now()
        status = {"approve": "approved", "reject": "rejected", "edit": "edited"}[decision]
        fields = fields or {}
        if decision == "edit" and not fields:
            raise ValueError("edit 需要 fields")
        if row["kind"] == "save" and fields.get("sensitivity", "normal") not in ("normal", "sensitive"):
            raise ValueError("sensitivity 只能是 normal 或 sensitive")
        self.store.execute("UPDATE approvals SET status=?, resolution=?, resolution_fields=?, resolved_at=? WHERE id=?",
                           (status, decision, json.dumps(fields, ensure_ascii=False), now, approval_id))
        if self.memory and row.get("payload_ref"):
            mem = self.memory.get(row["payload_ref"])
            confirmed = None
            if mem and decision == "approve" and mem.get("status") == "pending_confirm":
                confirmed = self.memory.confirm(mem)
            elif mem and decision == "reject" and mem.get("status") == "pending_confirm":
                self.memory.reject(mem)
            elif mem and decision == "edit" and mem.get("status") == "pending_confirm":
                self.memory.update(mem, **{k: v for k, v in fields.items() if k in {"title", "content", "sensitivity"}})
                confirmed = self.memory.confirm(self.memory.get(mem["id"]))
            if confirmed is not None and self.scheduler is not None:
                self.scheduler.plan(confirmed)
        self.store.audit(now, "approval.resolved", approval_id, decision=decision)
        if self.events:
            self.events.publish("approval.resolved", {"approval_id": approval_id, "decision": decision,
                                                       "status": status}, source_id=approval_id)
        if self.on_resolved:
            # The callback runs after the row has been committed and receives
            # the public row.  A task engine may use this to start an approved
            # plan; callback errors must not turn an already resolved click
            # into a 500 response.
            try:
                self.on_resolved(self.get(approval_id), decision, fields)
            except Exception as exc:  # pragma: no cover - defensive boundary
                self.store.audit(now, "approval.callback_failed", approval_id,
                                 error=type(exc).__name__)
        # Editing the subject can promote this card's sensitivity via the DB trigger.
        # Channel serialization needs the state after all resolution side effects.
        return self.get(approval_id)


__all__ = ["ApprovalService"]
