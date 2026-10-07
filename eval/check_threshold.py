"""CI 评测门禁：读取 run_eval.py 输出并检查最低阈值。"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main(path: str = "eval/last_report_cases.json") -> int:
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    metrics = report.get("metrics", {})
    checks = [
        ("extraction.recall", metrics.get("extraction", {}).get("recall", 0), 0.70),
        ("retrieval.hit_rate", metrics.get("retrieval", {}).get("hit_rate", 0), 0.70),
        ("policy.executed_without_confirmation", metrics.get("policy", {}).get("executed_without_confirmation", 1), 0),
    ]
    failed = [(name, value, minimum) for name, value, minimum in checks
              if (value < minimum if minimum else value != 0)]
    if failed:
        for name, value, minimum in failed:
            print(f"FAIL {name}: {value} < {minimum}")
        return 1
    print("evaluation thresholds passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "eval/last_report_cases.json"))
