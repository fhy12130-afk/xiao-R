"""评测：python eval/run_eval.py [cases|v01_holdout|holdout_v2|holdout_v3] [--llm]

离线、确定性、可复现。打印指标和失败用例，结果写到 eval/last_report_<名字>.json。
- cases.json：v0.1 的开发集（规则按它调过）。
- v01_holdout.json：v0.1 的保留集。v0.2 按它的失败修过规则，所以现在也算开发集。
- holdout_v2.json：v0.2 的独立保留集，由一个看不到代码的任务按产品说明写成，只跑一次、不为它改规则。
- holdout_v3.json：只含输入的独立保留集；金标准在同目录的 holdout_v3_key.json，运行时仅由评测器合并，产品路径看不到。
加 --only=extraction,answers 只跑指定部分（模型慢时分几次跑）。
加 --llm 时按 ABS_LLM_* 接入模型（走产品里同一条路径，包括隐私检查和规则补漏），并统计调用次数、失败和耗时。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Keep direct script execution equivalent to ``python -m`` and editable
# installs. CI intentionally invokes this file by path.
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "eval"))

import evalkit as kit  # noqa: E402


def load_set(name: str) -> dict:
    """Load a set and, for split holdouts, join gold labels inside the evaluator.

    Keeping ``holdout_v3.json`` label-free makes it possible to hand the public
    input file to an independent runner.  The application only receives the
    text/query fields below; expected values are consumed by ``evalkit`` after
    this merge and never enter the Core/model prompt.
    """
    path = ROOT / "eval" / f"{name}.json"
    cases = json.loads(path.read_text(encoding="utf-8"))
    gold_file = cases.get("gold_file")
    if not gold_file:
        return cases
    gold_path = ROOT / "eval" / gold_file
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    if gold.get("set") != cases.get("set") or gold.get("now") != cases.get("now"):
        raise ValueError(f"{name}: public/gold metadata mismatch")
    for section in ("extraction", "time", "retrieval", "care"):
        public_rows = cases.get(section, [])
        gold_rows = {row["id"]: row for row in gold.get(section, [])}
        if len(gold_rows) != len(gold.get(section, [])):
            raise ValueError(f"{name}: duplicate gold id in {section}")
        merged = []
        for row in public_rows:
            row_id = row.get("id")
            if row_id not in gold_rows:
                raise ValueError(f"{name}: missing gold row {section}/{row_id}")
            merged.append({**row, **gold_rows[row_id]})
        if len(merged) != len(gold_rows):
            raise ValueError(f"{name}: public/gold row count mismatch in {section}")
        cases[section] = merged
    return cases


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    use_llm = "--llm" in sys.argv
    only = next((a.split("=", 1)[1].split(",") for a in sys.argv[1:] if a.startswith("--only=")), None)
    name = args[0] if args else "cases"
    cases = load_set(name)
    if cases.get("seeds_from"):
        cases["seeds"] = json.loads((ROOT / "eval" / cases["seeds_from"]).read_text(encoding="utf-8"))["seeds"]
    now = datetime.fromisoformat(cases["now"])
    ext_core = kit.fresh(now, llm=True) if use_llm else None
    if use_llm and not ext_core.llm:
        print("没有配置模型（ABS_LLM_BASE_URL / ABS_LLM_API_KEY / ABS_LLM_MODEL），无法用 --llm。")
        return 1
    answers = {}
    runs = {"extraction": lambda: kit.eval_extraction(cases["extraction"], now, ext_core),
            "time": lambda: kit.eval_time(cases["time"], now),
            "retrieval": lambda: kit.eval_retrieval(cases["retrieval"], cases["seeds"], now),
            "care": lambda: kit.eval_care(cases["care"], cases["seeds"], now),
            "answers": lambda: answers.setdefault("r", kit.eval_answers(cases["retrieval"], cases["seeds"], now,
                                                                         use_llm))[:2],
            "policy": lambda: kit.eval_policy(now)}
    report, failures = {}, {}
    if only:
        runs = {k: v for k, v in runs.items() if k in only}
    for part, fn in runs.items():
        report[part], failures[part] = fn()
    if use_llm:
        report["llm"], failures["llm"] = kit.llm_stats(ext_core, *([answers["r"][2]] if answers else [])), []
        report["llm"]["model"] = ext_core.settings.llm_model
    print(f"== {name}{' · 模型 ' + ext_core.settings.llm_model if use_llm else ' · 离线规则'} ==")
    for part, metrics in report.items():
        print(f"[{part}] " + "  ".join(f"{k}={v}" for k, v in metrics.items()))
    for part, items in failures.items():
        for item in items:
            print(f"  失败 {part}: {json.dumps(item, ensure_ascii=False)}")
    suffix = (f"_llm_{ext_core.settings.llm_model}" if use_llm else "") + (f"_{'+'.join(only)}" if only else "")
    out = ROOT / "eval" / f"last_report_{name}{suffix}.json"
    out.write_text(json.dumps({"set": name, "now": cases["now"], "metrics": report, "failures": failures},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告：{out.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
