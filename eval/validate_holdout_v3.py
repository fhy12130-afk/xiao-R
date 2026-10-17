"""Validate the split holdout-v3 fixture without executing product code.

The public file is safe to hand to an independent evaluator: expected values
live in ``holdout_v3_key.json``.  This check verifies the split, row counts,
IDs, and that labels did not accidentally leak into the public input file.
"""
from __future__ import annotations

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "holdout_v3.json"
GOLD = ROOT / "holdout_v3_key.json"
SECTIONS = ("extraction", "time", "retrieval", "care")


def _rows(doc: dict, section: str) -> list[dict]:
    rows = doc.get(section)
    if not isinstance(rows, list):
        raise ValueError(f"{section}: expected an array")
    if not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
        raise ValueError(f"{section}: every row needs a string id")
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{section}: duplicate id")
    return rows


def validate() -> dict[str, int]:
    public = json.loads(PUBLIC.read_text(encoding="utf-8"))
    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    if public.get("set") != "holdout_v3" or gold.get("set") != "holdout_v3":
        raise ValueError("set must be holdout_v3")
    if public.get("gold_file") != GOLD.name:
        raise ValueError("public gold_file must point at holdout_v3_key.json")
    if public.get("now") != gold.get("now"):
        raise ValueError("public/gold now mismatch")

    counts: dict[str, int] = {}
    for section in SECTIONS:
        inputs = _rows(public, section)
        labels = _rows(gold, section)
        public_ids, gold_ids = {r["id"] for r in inputs}, {r["id"] for r in labels}
        if public_ids != gold_ids:
            raise ValueError(f"{section}: public/gold ids differ")
        if section == "extraction":
            for row in inputs:
                leaked = set(row) - {"id", "text"}
                if leaked:
                    raise ValueError(f"extraction/{row['id']}: label leaked ({sorted(leaked)})")
            if any("kind" in row or "category" in row or "expect" in row or "none" in row for row in inputs):
                raise ValueError("extraction labels leaked into public file")
        elif section == "time":
            if any(set(row) != {"id", "text"} for row in inputs):
                raise ValueError("time labels leaked into public file")
        elif section == "retrieval":
            if any(set(row) != {"id", "q"} for row in inputs):
                raise ValueError("retrieval labels leaked into public file")
        elif section == "care":
            allowed = {"id", "seeds", "msg", "proactivity", "private"}
            if any(set(row) - allowed for row in inputs):
                raise ValueError("care labels leaked into public file")
        counts[section] = len(inputs)
        if counts[section] < 20:
            raise ValueError(f"{section}: need at least 20 rows")

    if sum(counts.values()) != 150:
        raise ValueError(f"expected 150 rows, got {sum(counts.values())}")
    return counts


if __name__ == "__main__":
    print(json.dumps({"status": "valid", "counts": validate()}, ensure_ascii=False))
