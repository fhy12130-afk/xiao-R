#!/usr/bin/env python3
"""Deterministic M5 learning evaluation: five users over four simulated weeks.

The evaluator feeds only structured signals into the six statistical rules and
reports proposal precision, recall and adaptation delay.  It is intentionally
small enough to run in CI without a model or network.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from core.learning import RuleEngine, SignalService  # noqa: E402


def run(users: int = 5, weeks: int = 4) -> dict:
    expected = {"reply_style", "reminder_timing"}
    rows = []
    for user in range(users):
        signals = SignalService(":memory:")
        start = datetime(2026, 1, 5, tzinfo=timezone.utc)
        # One evidence per week gives the rule the required >=3 observations.
        for week in range(weeks):
            ts = start + timedelta(days=week * 7)
            signals.record("reply_style", {"request": "short"}, ts=ts.isoformat())
            signals.record("reminder_reaction", {"category": "work", "reaction": "snooze",
                                                   "minutes": 60, "preferred_hour": 9},
                           ts=ts.isoformat())
            # Structured noise tests that unsupported patterns are not proposed.
            if week == 0:
                signals.record("device_event", {"device": "lamp", "action": "off"},
                               ts=ts.isoformat())
        first = None
        ids: set[str] = set()
        for elapsed in range(7, weeks * 7 + 1, 7):
            current = RuleEngine(signals).propose(now=start + timedelta(days=elapsed))
            ids |= {item["rule_id"] for item in current}
            if ids and first is None:
                first = elapsed
        adaptation_days = first if first is not None else weeks * 7
        rows.append({"user": user + 1, "proposals": sorted(ids),
                     "adaptation_days": adaptation_days if ids else None})

    predicted = sum(len(set(row["proposals"]) & expected) for row in rows)
    false_positive = sum(len(set(row["proposals"]) - expected) for row in rows)
    true_positive = predicted
    precision = true_positive / max(1, true_positive + false_positive)
    recall = true_positive / max(1, users * len(expected))
    adaptation = sum(row["adaptation_days"] or weeks * 7 for row in rows) / max(1, users)
    return {"users": users, "weeks": weeks, "precision": round(precision, 3),
            "recall": round(recall, 3), "adaptation_days": round(adaptation, 2),
            "pass": precision >= 0.8 and recall >= 0.6, "details": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--users", type=int, default=5)
    parser.add_argument("--weeks", type=int, default=4)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = run(args.users, args.weeks)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    raise SystemExit(0 if result["pass"] else 1)


if __name__ == "__main__":
    main()
