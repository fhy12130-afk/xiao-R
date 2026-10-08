"""Aggregate anonymized M6 beta metrics from JSONL event summaries.

Input deliberately accepts counts/statuses rather than messages. Use one line per
candidate/reminder/session summary and never put a participant name or raw text in it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

FORBIDDEN = {"content", "body", "message", "text", "prompt", "name", "email", "phone"}

def validate(value: Any) -> None:
    if isinstance(value, dict):
        bad = FORBIDDEN.intersection(value)
        if bad:
            raise ValueError(f"beta input contains forbidden fields: {sorted(bad)}")
        for item in value.values(): validate(item)
    elif isinstance(value, list):
        for item in value: validate(item)

def load(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip(): continue
        try: item = json.loads(line)
        except json.JSONDecodeError as exc: raise ValueError(f"line {line_number}: invalid JSON") from exc
        if not isinstance(item, dict): raise ValueError(f"line {line_number}: expected object")
        validate(item)
        rows.append(item)
    return rows

def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    candidates = [row for row in rows if row.get("candidate_status") in {"accepted", "rejected"}]
    reminders = [row for row in rows if row.get("reminder_reaction") in {"done", "snooze", "unused", "dismiss"}]
    participants = {str(row.get("participant")) for row in rows if row.get("participant")}
    week3 = {str(row.get("participant")) for row in rows if row.get("participant") and int(row.get("week", 0)) >= 3 and row.get("active") is True}
    unconfirmed = sum(bool(row.get("high_risk_unconfirmed")) for row in rows)
    return {
        "rows": len(rows),
        "participants": len(participants),
        "candidate_confirmation_rate": (sum(row["candidate_status"] == "accepted" for row in candidates) / len(candidates)) if candidates else None,
        "reminder_unused_rate": (sum(row["reminder_reaction"] in {"unused", "dismiss"} for row in reminders) / len(reminders)) if reminders else None,
        "high_risk_unconfirmed": unconfirmed,
        "two_week_retention_rate": (len(week3) / len(participants)) if participants else None,
        "targets": {"confirmation_rate": 0.40, "unused_rate_max": 0.20, "high_risk_unconfirmed": 0, "retention_rate": 0.50},
    }

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path, help="anonymized JSONL event summaries")
    args = parser.parse_args()
    try: result = metrics(load(args.input))
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
