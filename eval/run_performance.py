#!/usr/bin/env python3
"""Offline M5/M4 performance budget smoke test.

This is a repeatable benchmark rather than a claim about every production
machine. It emits measurements and exits non-zero when a stated budget fails.
"""
from __future__ import annotations

import argparse
import json
import resource
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from abs_lab.clock import Clock
from abs_lab.config import Settings
from abs_lab.core import Core
from core.tasks.planner import Planner


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p))]


def run(batch: int = 1000) -> dict:
    root = Path(tempfile.mkdtemp(prefix="abs-perf-"))
    now = datetime.now(timezone.utc)
    core = Core(Settings(data_dir=root, offline=True), Clock(fixed=now))
    single = []
    for idx in range(20):
        begin = time.perf_counter()
        core.handle_message(f"记得明天提醒我处理第{idx}件事")
        single.append(time.perf_counter() - begin)
    planner = Planner()
    plan_times = []
    for _ in range(20):
        begin = time.perf_counter()
        planner.plan("整理承诺并写进笔记，再提前明天的提醒")
        plan_times.append(time.perf_counter() - begin)
    items = [{"modality": "text", "source": {"type": "paste", "name": "benchmark"},
              "timestamp": now.isoformat(), "content": f"我会在周五前处理第{idx}件事",
              "author": "self", "plugin_id": "builtin.paste", "trust": "trusted"}
             for idx in range(batch)]
    begin = time.perf_counter()
    reports = []
    for start in range(0, len(items), core.ingest.max_batch):
        reports.append(core.ingest.ingest(items[start:start + core.ingest.max_batch], plugin_id="builtin.paste", now=now))
    ingest_seconds = time.perf_counter() - begin
    class Aggregate:
        context_ids = [item for report in reports for item in report.context_ids]
        def as_dict(self):
            return {"plugin_id": "builtin.paste", "accepted": sum(r.accepted for r in reports),
                    "candidates": sum(r.candidates for r in reports), "duplicates": sum(r.duplicates for r in reports),
                    "invalid": sum(r.invalid for r in reports), "discarded_other": sum(r.discarded_other for r in reports),
                    "errors": [error for r in reports for error in r.errors]}
    report = Aggregate()
    raw_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss = raw_rss / (1024 if sys.platform == "darwin" else 1)
    ingest_summary = {key: value for key, value in report.as_dict().items() if key != "context_ids"}
    ingest_summary["context_count"] = len(report.context_ids)
    result = {"batch": batch, "offline_first_response_p50_ms": round(statistics.median(single) * 1000, 2),
              "offline_first_response_p95_ms": round(percentile(single, .95) * 1000, 2),
              "planner_p90_ms": round(percentile(plan_times, .9) * 1000, 2),
              "ingest_seconds": round(ingest_seconds, 3), "rss_max_kb": round(rss, 2),
              "ingest": ingest_summary,
              "budgets": {"offline_p95_ms": 300, "planner_p90_ms": 30000, "ingest_seconds": 60}}
    result["pass"] = (result["offline_first_response_p95_ms"] <= 300 and
                       result["planner_p90_ms"] <= 30000 and result["ingest_seconds"] <= 60)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", type=int, default=1000)
    args = parser.parse_args()
    result = run(args.batch)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["pass"] else 1)


if __name__ == "__main__":
    main()
