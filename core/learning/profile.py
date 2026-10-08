"""User profile traits, evidence links and learning controls."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .signals import _db

PROFILE_DOMAINS = frozenset({"schedule", "reminder", "communication", "food", "travel", "work", "people", "device", "shopping", "other"})
PROFILE_STATUSES = frozenset({"proposed", "active", "paused", "rejected", "review"})
PROFILE_ORIGINS = frozenset({"explicit", "inferred"})
PROFILE_TARGETS = frozenset({"reminder_timing", "care", "style", "planner", "retrieval"})
FORBIDDEN_INFERENCE_DOMAINS = frozenset({"health", "religion", "politics", "sexual_orientation", "ethnicity", "finance", "financial"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProfileStore:
    """CRUD service for profile traits.

    ``db`` can be the legacy ``Store`` object or a sqlite connection.  Values
    and statements are explicit user-facing fields; evidence is always a list
    of signal/memory IDs, never copied source text.
    """

    def __init__(self, db, *, migrate_preferences: bool = True):
        self.conn, self.lock, self._execute, self._one, self._all = _db(db)
        self._ensure_table()
        if migrate_preferences:
            self.migrate_preferences()

    def _ensure_table(self) -> None:
        sql = """
        CREATE TABLE IF NOT EXISTS profile_traits (
          id TEXT PRIMARY KEY,
          domain TEXT NOT NULL,
          key TEXT NOT NULL,
          value TEXT NOT NULL,
          statement TEXT NOT NULL,
          origin TEXT NOT NULL,
          status TEXT NOT NULL,
          confidence REAL NOT NULL,
          evidence_ids TEXT NOT NULL DEFAULT '[]',
          applies_to TEXT NOT NULL DEFAULT '[]',
          sensitive INTEGER NOT NULL DEFAULT 0,
          first_seen TEXT NOT NULL,
          last_seen TEXT NOT NULL,
          half_life_days REAL NOT NULL DEFAULT 30
        );
        CREATE INDEX IF NOT EXISTS idx_profile_status ON profile_traits(status);
        CREATE INDEX IF NOT EXISTS idx_profile_domain ON profile_traits(domain,key);
        """
        if self.lock:
            with self.lock:
                self.conn.executescript(sql); self.conn.commit()
        else:
            self.conn.executescript(sql); self.conn.commit()

    @staticmethod
    def _row(row: dict | None) -> dict | None:
        if not row:
            return None
        row = dict(row)
        for key in ("evidence_ids", "applies_to"):
            try: row[key] = json.loads(row[key] or "[]")
            except (TypeError, json.JSONDecodeError): row[key] = []
        row["sensitive"] = bool(row.get("sensitive"))
        return row

    def list(self, *, status: str | None = None, domain: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM profile_traits WHERE 1=1", []
        if status:
            if status not in PROFILE_STATUSES: raise ValueError(f"未知画像状态：{status}")
            sql += " AND status=?"; params.append(status)
        if domain:
            sql += " AND domain=?"; params.append(domain)
        sql += " ORDER BY first_seen,id"
        return [self._row(item) for item in self._all(sql, tuple(params))]

    def get(self, trait_id: str) -> dict | None:
        return self._row(self._one("SELECT * FROM profile_traits WHERE id=?", (trait_id,)))

    def create(self, *, domain: str, key: str, value: str, statement: str,
               origin: str = "inferred", status: str = "proposed", confidence: float = 0.5,
               evidence_ids: list[str] | None = None, applies_to: list[str] | None = None,
               sensitive: bool = False, first_seen: str | None = None, last_seen: str | None = None,
               half_life_days: float = 30.0, trait_id: str | None = None) -> dict:
        if domain not in PROFILE_DOMAINS and not (origin == "explicit" and domain in FORBIDDEN_INFERENCE_DOMAINS):
            raise ValueError(f"禁止或未知画像领域：{domain}")
        if origin not in PROFILE_ORIGINS or status not in PROFILE_STATUSES:
            raise ValueError("origin/status 无效")
        if origin == "inferred" and domain in FORBIDDEN_INFERENCE_DOMAINS:
            raise ValueError("禁止从行为推断敏感类别")
        if not 0 <= float(confidence) <= 1: raise ValueError("confidence 必须在 0 到 1 之间")
        targets = list(applies_to or [])
        if any(item not in PROFILE_TARGETS for item in targets): raise ValueError("applies_to 无效")
        now = first_seen or _now()
        item = {"id": trait_id or f"profile_{uuid.uuid4().hex[:20]}", "domain": domain, "key": str(key),
                "value": str(value), "statement": str(statement), "origin": origin, "status": status,
                "confidence": float(confidence), "evidence_ids": list(evidence_ids or []), "applies_to": targets,
                "sensitive": bool(sensitive), "first_seen": now, "last_seen": last_seen or now,
                "half_life_days": float(half_life_days)}
        self._execute("INSERT INTO profile_traits(id,domain,key,value,statement,origin,status,confidence,evidence_ids,applies_to,sensitive,first_seen,last_seen,half_life_days) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (item["id"], item["domain"], item["key"], item["value"], item["statement"], item["origin"], item["status"], item["confidence"], json.dumps(item["evidence_ids"], ensure_ascii=False), json.dumps(targets, ensure_ascii=False), int(item["sensitive"]), item["first_seen"], item["last_seen"], item["half_life_days"]))
        return item

    def update(self, trait_id: str, **fields: Any) -> dict:
        row = self.get(trait_id)
        if not row: raise KeyError(trait_id)
        allowed = {"domain", "key", "value", "statement", "origin", "status", "confidence", "evidence_ids", "applies_to", "sensitive", "last_seen", "half_life_days"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if "domain" in fields and fields["domain"] not in PROFILE_DOMAINS: raise ValueError("未知画像领域")
        if fields.get("status") not in PROFILE_STATUSES and "status" in fields: raise ValueError("未知画像状态")
        if fields.get("origin") == "inferred" and fields.get("domain", row["domain"]) in FORBIDDEN_INFERENCE_DOMAINS: raise ValueError("禁止从行为推断敏感类别")
        if not fields: return row
        sets, params = [], []
        for key, value in fields.items():
            sets.append(f"{key}=?")
            params.append(json.dumps(value, ensure_ascii=False) if key in {"evidence_ids", "applies_to"} else int(value) if key == "sensitive" else value)
        if "last_seen" not in fields:
            sets.append("last_seen=?"); params.append(_now())
        params.append(trait_id)
        self._execute(f"UPDATE profile_traits SET {','.join(sets)} WHERE id=?", tuple(params))
        return self.get(trait_id)

    def pause(self, trait_id: str) -> dict: return self.update(trait_id, status="paused")

    def delete(self, trait_id: str) -> bool:
        cur = self._execute("DELETE FROM profile_traits WHERE id=?", (trait_id,))
        return bool(cur.rowcount)

    def export(self) -> dict:
        return {"traits": self.list(), "learning_paused": self.is_learning_paused()}

    def export_json(self) -> str:
        return json.dumps(self.export(), ensure_ascii=False, sort_keys=True)

    def reassess_for_evidence(self, evidence_id: str) -> list[dict]:
        changed = []
        for row in self.list():
            if evidence_id not in row["evidence_ids"]: continue
            evidence = [item for item in row["evidence_ids"] if item != evidence_id]
            status = "review" if not evidence and row["status"] == "active" else row["status"]
            changed.append(self.update(row["id"], evidence_ids=evidence, status=status))
        return changed

    def set_learning_paused(self, paused: bool) -> None:
        self._execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("learning_paused", "true" if paused else "false"))

    def is_learning_paused(self) -> bool:
        try: row = self._one("SELECT value FROM settings WHERE key=?", ("learning_paused",))
        except sqlite3.OperationalError: return False
        return bool(row and row.get("value") == "true")

    def set_source_enabled(self, plugin_id: str, enabled: bool) -> None:
        self._execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"learning_source:{plugin_id}", "true" if enabled else "false"))

    def source_enabled(self, plugin_id: str | None) -> bool:
        if not plugin_id or plugin_id.startswith("builtin"): return True
        try: row = self._one("SELECT value FROM settings WHERE key=?", (f"learning_source:{plugin_id}",))
        except sqlite3.OperationalError: return False
        return bool(row and row.get("value") == "true")

    def decay(self, *, now: str | None = None, threshold: float = 0.3) -> list[dict]:
        """Apply half-life decay to inferred traits and mark weak ones review."""
        anchor = datetime.fromisoformat((now or _now()).replace("Z", "+00:00"))
        if anchor.tzinfo is None: anchor = anchor.replace(tzinfo=timezone.utc)
        changed = []
        for row in self.list():
            if row["origin"] != "inferred" or row["status"] not in {"active", "proposed"}: continue
            last = datetime.fromisoformat(row["last_seen"].replace("Z", "+00:00"))
            if last.tzinfo is None: last = last.replace(tzinfo=timezone.utc)
            age = max(0.0, (anchor - last).total_seconds() / 86400)
            half = max(0.1, float(row.get("half_life_days") or 30.0))
            confidence = float(row["confidence"]) * (0.5 ** (age / half))
            status = "review" if confidence < threshold else row["status"]
            if abs(confidence - float(row["confidence"])) > 1e-9 or status != row["status"]:
                # Decay observes evidence; it must not refresh ``last_seen``
                # or an old trait would become young again on every tick.
                changed.append(self.update(row["id"], confidence=confidence, status=status,
                                           last_seen=row["last_seen"]))
        return changed

    def monthly_review(self, *, now: str | None = None) -> list[dict]:
        """Run the monthly confidence check and return entries needing review."""
        self.decay(now=now)
        return self.list(status="review")

    def migrate_preferences(self) -> int:
        """Convert active v0.2 preference memories into explicit traits once."""
        try: rows = self._all("SELECT id,category,content,sensitivity,confidence,created_at,updated_at FROM memories WHERE kind='preference' AND status IN ('active','done')")
        except sqlite3.OperationalError: return 0
        existing = {row["id"] for row in self.list()}
        count = 0
        for mem in rows:
            trait_id = f"profile_memory_{mem['id']}"
            if trait_id in existing: continue
            domain = mem.get("category") if mem.get("category") in PROFILE_DOMAINS else "other"
            self.create(domain=domain, key=f"memory:{mem['id']}", value=mem["content"], statement=mem["content"], origin="explicit", status="active", confidence=float(mem.get("confidence") or 0.5), evidence_ids=[mem["id"]], sensitive=mem.get("sensitivity") == "sensitive", first_seen=mem.get("created_at") or _now(), last_seen=mem.get("updated_at") or _now(), trait_id=trait_id)
            count += 1
        return count

ProfileService = ProfileStore

__all__ = ["FORBIDDEN_INFERENCE_DOMAINS", "PROFILE_DOMAINS", "PROFILE_STATUSES", "ProfileService", "ProfileStore"]
