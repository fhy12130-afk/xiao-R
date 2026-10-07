"""M3 统一摄取流水线：校验、信任边界、游标、去重和候选生成。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from core.contracts import ContextItem
from core.dedupe import can_merge, dedupe_key


@dataclass
class IngestReport:
    plugin_id: str
    accepted: int = 0
    candidates: int = 0
    duplicates: int = 0
    invalid: int = 0
    discarded_other: int = 0
    cursor: str | None = None
    context_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"plugin_id": self.plugin_id, "accepted": self.accepted, "candidates": self.candidates,
                "duplicates": self.duplicates, "invalid": self.invalid, "discarded_other": self.discarded_other,
                "cursor": self.cursor, "context_ids": self.context_ids, "errors": self.errors}


class IngestService:
    def __init__(self, core, *, max_batch: int = 500, max_content_chars: int = 20_000,
                 initial_days: int = 7, retention_days: int = 30):
        self.core = core
        self.store = core.store
        self.max_batch = max_batch
        self.max_content_chars = max_content_chars
        self.initial_days = initial_days
        self.retention_days = retention_days

    @staticmethod
    def _now(value: datetime | None = None) -> datetime:
        return value or datetime.now(timezone.utc)

    @staticmethod
    def _parse_time(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @staticmethod
    def _hash(item: ContextItem, plugin_id: str) -> str:
        ref = item.source_ref.value if item.source_ref else f"{item.timestamp}:{item.content}"
        return hashlib.sha256(f"{plugin_id}|{item.source.type}|{ref}".encode("utf-8")).hexdigest()

    def _duplicate(self, plugin_id: str, content_hash: str, item: ContextItem) -> bool:
        rows = self.store.all("SELECT source_ref FROM context_items WHERE plugin_id=? AND content_hash=?",
                              (plugin_id, content_hash))
        ref = item.source_ref.model_dump() if item.source_ref else None
        for row in rows:
            raw = row.get("source_ref")
            try:
                parsed = json.loads(raw) if isinstance(raw, str) and raw else raw
                if parsed == ref:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _normalise(self, raw: ContextItem | dict[str, Any], plugin_id: str) -> ContextItem:
        item = raw if isinstance(raw, ContextItem) else ContextItem.model_validate(raw)
        # 任何插件输入都视为不可信；插件不能通过 payload 把自己伪装成 trusted。
        trust = "trusted" if plugin_id in {"builtin.chat", "builtin.paste"} else "untrusted"
        if plugin_id not in {"builtin.chat", "builtin.paste"} and "author" not in getattr(item, "model_fields_set", set()):
            author = "other"
        else:
            author = item.author if item.author in {"self", "other", "system"} else "other"
        return item.model_copy(update={"plugin_id": plugin_id, "trust": trust, "author": author})

    def ingest(self, items: Iterable[ContextItem | dict[str, Any]], *, plugin_id: str,
               now: datetime | None = None, next_cursor: str | None = None) -> IngestReport:
        now = self._now(now)
        report = IngestReport(plugin_id=plugin_id, cursor=next_cursor)
        rows = list(items)
        if len(rows) > self.max_batch:
            report.errors.append(f"单批最多 {self.max_batch} 条，超出的已丢弃")
            rows = rows[:self.max_batch]
        for raw in rows:
            try:
                item = self._normalise(raw, plugin_id)
                if not item.content or len(item.content) > self.max_content_chars:
                    raise ValueError("正文为空或超过大小上限")
                timestamp = self._parse_time(item.timestamp)
                if timestamp < now - timedelta(days=self.initial_days):
                    raise ValueError(f"首次接入最多回填 {self.initial_days} 天")
                content_hash = self._hash(item, plugin_id)
                if self._duplicate(plugin_id, content_hash, item):
                    report.duplicates += 1
                    continue
                if item.author != "self":
                    # 他人的正文只在本次抽取上下文中存在，不写入 Core 数据库。
                    report.discarded_other += 1
                    continue
                retain_until = (now + timedelta(days=self.retention_days)).isoformat() if plugin_id != "builtin.chat" else None
                context_id = self.core.memory.log_context(
                    item.content, item.source.type, item.source.name or plugin_id,
                    item.structured_fields, item.tags, item.timestamp,
                    item.source_ref.model_dump() if item.source_ref else None,
                    plugin_id=plugin_id, trust=item.trust, author=item.author,
                    retain_until=retain_until, content_hash=content_hash)
                report.accepted += 1
                report.context_ids.append(context_id)
                candidates = self.core.candidates(item.content)
                for candidate in candidates:
                    key = dedupe_key(candidate)
                    existing = self.store.all(
                        "SELECT * FROM memories WHERE status IN ('pending_confirm','active') AND origin='passive' "
                        "AND created_at >= ? ORDER BY handle", ((now - timedelta(days=3)).isoformat(),))
                    duplicate = next((mem for mem in existing if can_merge(mem, candidate, now=now)), None)
                    if duplicate:
                        ids = json.loads(duplicate.get("evidence_ids") or "[]")
                        if context_id not in ids:
                            ids.append(context_id)
                        self.store.execute("UPDATE memories SET evidence_ids=?, dedupe_key=?, updated_at=? WHERE id=?",
                                           (json.dumps(ids), key, self.core.memory._now(), duplicate["id"]))
                        report.duplicates += 1
                        continue
                    mem = self.core.memory.add(candidate, context_id, active=candidate.explicit)
                    self.store.execute("UPDATE memories SET origin='passive', plugin_id=?, reason=?, evidence_ids=?, dedupe_key=?, expires_at=? WHERE id=?",
                                       (plugin_id, f"来自插件 {plugin_id} 的本人消息", json.dumps([context_id]), key,
                                        retain_until, mem["id"]))
                    if self.core.events:
                        self.core.events.publish("candidate.created", {"memory_id": mem["id"], "status": mem["status"],
                                                                         "origin": "passive", "plugin_id": plugin_id},
                                                 sensitive=mem.get("sensitivity") == "sensitive", source_id=context_id)
                    if not candidate.explicit:
                        self.core._candidate_approval(mem, candidate, context_id, origin="passive", plugin_id=plugin_id)
                    report.candidates += 1
            except Exception as exc:
                report.invalid += 1
                report.errors.append(str(exc))
        self._save_stats(plugin_id, report, now)
        return report

    def poll(self, plugin_id: str, poller: Callable[[str | None], tuple[Iterable[Any], str | None]],
             *, now: datetime | None = None) -> IngestReport:
        row = self.store.one("SELECT cursor FROM plugin_cursors WHERE plugin_id=?", (plugin_id,))
        cursor = row["cursor"] if row else None
        items, next_cursor = poller(cursor)
        report = self.ingest(items, plugin_id=plugin_id, now=now, next_cursor=next_cursor)
        self.store.execute("INSERT INTO plugin_cursors(plugin_id,cursor,updated_at,invalid_count,duplicate_count) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(plugin_id) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at,"
                           "invalid_count=plugin_cursors.invalid_count+excluded.invalid_count,"
                           "duplicate_count=plugin_cursors.duplicate_count+excluded.duplicate_count",
                           (plugin_id, report.cursor, self.core.memory._now(), report.invalid, report.duplicates))
        return report

    def health(self, plugin_id: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM plugin_cursors", ()
        if plugin_id:
            sql += " WHERE plugin_id=?"; params = (plugin_id,)
        return self.store.all(sql, params)

    def _save_stats(self, plugin_id: str, report: IngestReport, now: datetime) -> None:
        # push 摄取没有游标，也保留累计的坏项/重复计数供 health 查看。
        self.store.execute("INSERT INTO plugin_cursors(plugin_id,cursor,updated_at,invalid_count,duplicate_count) VALUES(?,?,?,?,?) "
                           "ON CONFLICT(plugin_id) DO UPDATE SET updated_at=excluded.updated_at,"
                           "invalid_count=plugin_cursors.invalid_count+excluded.invalid_count,"
                           "duplicate_count=plugin_cursors.duplicate_count+excluded.duplicate_count",
                           (plugin_id, report.cursor, now.isoformat(), report.invalid, report.duplicates))


__all__ = ["IngestReport", "IngestService"]
