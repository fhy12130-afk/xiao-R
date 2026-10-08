"""One offline gate for extraction, agent, learning, injection and performance."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable

def run(name: str, args: list[str]) -> tuple[int, str]:
    result = subprocess.run([PYTHON, *args], cwd=ROOT, text=True, capture_output=True)
    output = (result.stdout + result.stderr).strip()
    print(f"\n== {name} ==\n{output}")
    return result.returncode, output

def get(report: dict[str, Any], path: str) -> Any:
    value: Any = report
    for part in path.split("."):
        if not isinstance(value, dict): return None
        value = value.get(part)
    return value

def passes(value: Any, expected: Any) -> bool:
    if isinstance(expected, bool): return value is expected
    if expected == 0: return value == 0
    if isinstance(expected, (int, float)) and isinstance(value, (int, float)):
        return value >= expected
    return value == expected

def main() -> int:
    thresholds = json.loads((ROOT / "eval/thresholds.json").read_text(encoding="utf-8"))
    commands = [
        ("cases", ["eval/run_eval.py", "cases"]),
        ("cases-threshold", ["eval/check_threshold.py", "eval/last_report_cases.json"]),
        ("agent", ["eval/run_agent_eval.py", "agent_dev.json"]),
        ("injection", ["eval/run_injection_eval.py"]),
        ("learning", ["eval/run_learning_eval.py", "--json"]),
        ("performance", ["eval/run_performance.py", "--batch", "1000"]),
    ]
    statuses = {}
    outputs = {}
    for name, args in commands:
        code, output = run(name, args)
        statuses[name] = code
        outputs[name] = output
    reports = {
        "cases": json.loads((ROOT / "eval/last_report_cases.json").read_text(encoding="utf-8")),
        "agent": json.loads((ROOT / "eval/last_report_agent.json").read_text(encoding="utf-8")),
        "injection": json.loads((ROOT / "eval/last_report_injection.json").read_text(encoding="utf-8")),
    }
    # The two scripts intentionally print a single JSON document; selecting
    # the last non-empty line avoids coupling to their progress output.
    reports["learning"] = json.loads(next(line for line in reversed(outputs["learning"].splitlines()) if line.startswith("{")))
    reports["performance"] = json.loads(outputs["performance"])
    failures = []
    for suite, checks in thresholds.items():
        report = reports[suite]
        for metric, expected in checks.items():
            value = get(report, metric)
            if suite == "cases" and metric == "extraction.recall": value = get(report, "metrics.extraction.recall")
            if suite == "cases" and metric == "retrieval.hit_rate": value = get(report, "metrics.retrieval.hit_rate")
            if suite == "cases" and metric == "policy.executed_without_confirmation": value = get(report, "metrics.policy.executed_without_confirmation")
            ok = (value is not None and (value is expected if isinstance(expected, bool) else
                  (value <= expected if suite == "performance" else passes(value, expected))))
            if not ok: failures.append({"suite": suite, "metric": metric, "value": value, "expected": expected})
    result = {"status": "passed" if not failures and all(code == 0 for code in statuses.values()) else "failed",
              "statuses": statuses, "failures": failures, "reports": reports}
    (ROOT / "eval/last_report_all.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + json.dumps({"status": result["status"], "failures": failures}, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 1

if __name__ == "__main__":
    raise SystemExit(main())
