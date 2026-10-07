"""数据工具：搜索、人物视图、导出全部数据、清空全部数据。

导出和清空对应个人信息保护法里的查阅复制权和删除权。清空是高风险动作，要确认；
清空后审计日志保留（只有编号和动作，没有正文），用来证明「删过」。
"""
from __future__ import annotations

import json
from collections import OrderedDict

from .clock import to_iso
from .retrieval import search as rank
from .textutil import normalize

_ORDER = {"active": 0, "pending_confirm": 1, "paused": 2, "done": 3, "dismissed": 4}


def search(core, query: str, limit: int = 30) -> list[dict]:
    """先按关键词匹配（所有词都要出现）；一条都没有时，再用检索打分兜底。"""
    words = [w for w in normalize(query).lower().split() if w]
    rows = core.memory.list(tuple(_ORDER))
    hits = [m for m in rows if words and all(
        w in " ".join(str(m.get(k) or "") for k in ("title", "content", "obj", "counterpart")).lower() for w in words)]
    if not hits and query.strip():
        hits = [m for m, _, _ in rank([m for m in rows if m["status"] == "active"], query, core.clock, top_k=limit)]
    return sorted(hits, key=lambda m: (_ORDER.get(m["status"], 9), m["handle"]))[:limit]


def people(core) -> list[dict]:
    groups: "OrderedDict[str, list[dict]]" = OrderedDict()
    for mem in core.memory.list(("active", "paused")):
        if mem.get("counterpart"):
            groups.setdefault(mem["counterpart"], []).append(mem)
    return sorted(({"name": k, "memories": v} for k, v in groups.items()), key=lambda g: -len(g["memories"]))


def export_all(core, params: dict | None = None) -> dict:
    """导出全部数据到一个 JSON 文件（包括敏感记忆，所以文件要自己保管好）。"""
    data = {
        "exported_at": to_iso(core.clock.now()), "schema_version": core.store.get_setting("schema_version"),
        "warning": "这个文件包含你的全部记忆，包括敏感内容，请妥善保管。",
        "memories": core.store.all("SELECT * FROM memories ORDER BY handle"),
        "reminders": core.store.all("SELECT * FROM reminders ORDER BY fire_at"),
        "context_items": core.store.all("SELECT * FROM context_items ORDER BY created_at"),
        "care_decisions": core.store.all("SELECT * FROM care_decisions ORDER BY created_at"),
        "settings": core.store.all("SELECT * FROM settings"),
    }
    core.settings.export_dir.mkdir(parents=True, exist_ok=True)
    path = core.settings.export_dir / f"abs-export-{core.clock.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(path), "memories": len(data["memories"])}


def delete_all(core, params: dict | None = None) -> dict:
    mems = core.store.all("SELECT * FROM memories")
    for mem in mems:
        core.memory.vault.remove(mem)
    counts = {}
    for table in ("memories", "reminders", "care_decisions", "context_items", "actions"):
        counts[table] = core.store.execute(f"DELETE FROM {table}").rowcount  # 表名是上面的固定列表
    core.store.execute("DELETE FROM sqlite_sequence WHERE name = 'memories'")
    core.store.audit(to_iso(core.clock.now()), "data.deleted_all", None, **counts)
    return counts
