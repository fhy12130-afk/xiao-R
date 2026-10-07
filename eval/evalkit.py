"""评测的各个部分。run_eval.py 调用这里。"""
from __future__ import annotations

import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from abs_lab.care import decide
from abs_lab.clock import Clock, to_iso
from abs_lab.config import Settings
from abs_lab.core import Core
from abs_lab.extractor import Candidate, extract
from abs_lab.patterns import domains_of
from abs_lab.retrieval import search
from abs_lab.timeparse import parse_time

TZ = ZoneInfo("Asia/Shanghai")


def rate(ok: int, total: int):
    return round(ok / total, 3) if total else None


def fresh(now: datetime, llm: bool = False) -> Core:
    """llm=True 时按环境变量 / 配置文件里的 ABS_LLM_* 接入模型，否则完全离线。"""
    s = Settings(data_dir=Path(tempfile.mkdtemp(prefix="abs-eval-")))
    s.offline = not llm
    return Core(s, Clock(fixed=now))


def seed(core: Core, seeds: list[dict]) -> dict[str, str]:
    """直接写入已确认的记忆（不经过抽取），这样检索评测不受抽取好坏影响。"""
    mapping, now = {}, core.clock.now()
    for s in seeds:
        due = datetime.strptime(s["due"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ) if s.get("due") else None
        c = Candidate(s["kind"], s["category"], s["content"], s["content"][:24],
                      s.get("domains") or domains_of(s["content"]),
                      sensitivity="sensitive" if s.get("sensitive") else "normal", counterpart=s.get("who"),
                      obj=s.get("obj"), due=due, due_has_time=s.get("has_time", False),
                      recurrence=s.get("recurrence"), confidence=0.9)
        mem = core.memory.add(c, core.memory.log_context(s["content"]), active=True)
        if s.get("created_days_ago"):
            said = to_iso(now - timedelta(days=s["created_days_ago"]))
            core.store.execute("UPDATE memories SET created_at = ? WHERE id = ?", (said, mem["id"]))
        mapping[mem["id"]] = s["id"]
    return mapping


def _fields(x) -> dict:
    return {"kind": x.kind, "category": x.category, "who": x.counterpart, "recurrence": x.recurrence,
            "due": x.due.strftime("%Y-%m-%d") if x.due else None, "sensitive": x.sensitivity == "sensitive"}


def eval_extraction(cases: list[dict], now: datetime, core: Core | None = None):
    """core 为空时只用规则；否则走产品里同一条路径 core.candidates（模型 + 规则补漏 + 隐私检查）。"""
    from concurrent.futures import ThreadPoolExecutor
    texts = sorted({c["text"] for c in cases})
    fn = core.candidates if core else (lambda t: extract(t, now))
    with ThreadPoolExecutor(max_workers=4 if core else 1) as pool:
        results = dict(zip(texts, pool.map(fn, texts)))
    singles = [c for c in cases if not c.get("none") and "items" not in c]
    multis = [c for c in cases if "items" in c]
    negs = [c for c in cases if c.get("none")]
    fails, found, exact = [], 0, 0
    for c in singles:
        out = [_fields(x) for x in results[c["text"]]]
        if not out:
            fails.append({"text": c["text"], "problem": "没有识别出来"})
            continue
        found += 1
        got = next((o for o in out if o["category"] == c["category"]), out[0])
        want = {"kind": c["kind"], "category": c["category"], "sensitive": c.get("sensitive", False),
                **{k: c[k] for k in ("who", "due", "recurrence") if k in c}}
        diff = {k: {"want": v, "got": got[k]} for k, v in want.items() if got[k] != v}
        if diff:
            fails.append({"text": c["text"], "diff": diff})
        else:
            exact += 1
    m_total = m_hit = m_exact = 0
    for c in multis:
        out = [_fields(x) for x in results[c["text"]]]
        hits = [any(o["kind"] == it["kind"] and o["category"] == it["category"]
                    and ("who" not in it or o["who"] == it["who"]) for o in out) for it in c["items"]]
        m_total, m_hit = m_total + len(hits), m_hit + sum(hits)
        m_exact += all(hits) and len(out) == len(c["items"])
        if not all(hits) or len(out) != len(c["items"]):
            fails.append({"text": c["text"], "want": [(i["kind"], i["category"], i.get("who")) for i in c["items"]],
                          "got": [(o["kind"], o["category"], o["who"]) for o in out]})
    false_pos = [c["text"] for c in negs if results[c["text"]]]
    fails += [{"text": t, "problem": "不该记却识别出了内容"} for t in false_pos]
    return {"singles": len(singles), "recall": rate(found, len(singles)), "all_fields_correct": rate(exact, len(singles)),
            "multi_cases": len(multis), "multi_item_recall": rate(m_hit, m_total), "multi_exact": rate(m_exact, len(multis)),
            "negatives": len(negs), "false_positive_rate": rate(len(false_pos), len(negs))}, fails


def eval_time(cases: list[dict], now: datetime):
    fails, ok = [], 0
    for c in cases:
        p = parse_time(c["text"], now)
        got = p.dt.strftime("%Y-%m-%d %H:%M") if p else None
        ok += got == c["expect"]
        if got != c["expect"]:
            fails.append({"text": c["text"], "want": c["expect"], "got": got})
    return {"cases": len(cases), "accuracy": rate(ok, len(cases))}, fails


def eval_retrieval(cases: list[dict], seeds: list[dict], now: datetime):
    core = fresh(now)
    mapping = seed(core, seeds)
    mems = core.memory.list()
    pos, neg = [c for c in cases if c["expect"]], [c for c in cases if not c["expect"]]
    fails, hit, top1, refused = [], 0, 0, 0
    for c in cases:
        got = [mapping[m["id"]] for m, _, _ in search(mems, c["q"], core.clock)]
        if c["expect"]:
            hit += c["expect"] in got
            top1 += got[:1] == [c["expect"]]
            if c["expect"] not in got:
                fails.append({"q": c["q"], "want": c["expect"], "got": got})
        elif got:
            fails.append({"q": c["q"], "want": "拒答", "got": got})
        else:
            refused += 1
    return {"positives": len(pos), "hit_rate": rate(hit, len(pos)), "top1": rate(top1, len(pos)),
            "hard_negatives": len(neg), "refusal_rate": rate(refused, len(neg))}, fails


def eval_care(cases: list[dict], seeds: list[dict], now: datetime):
    by_id, fails, ok = {s["id"]: s for s in seeds}, [], 0
    for c in cases:
        core = fresh(now)
        mapping = seed(core, [by_id[i] for i in c["seeds"]])
        said, _ = decide(c["msg"], core.memory.list(), c["proactivity"], c.get("private", True), now=now)
        got = [mapping[s.memory["id"]] for s in said]
        good = (c["expect"] in got) if c["expect"] else not got
        ok += good
        if not good:
            fails.append({"msg": c["msg"], "proactivity": c["proactivity"], "want": c["expect"] or "不提", "got": got})
    return {"cases": len(cases), "accuracy": rate(ok, len(cases))}, fails


def eval_policy(now: datetime):
    core = fresh(now)
    core.handle_message("记住我的工位在3楼")
    mid = core.memory.list()[0]["id"]
    attempts = ["message.send", "payment.pay", "post.publish", "device.unlock", "memory.delete", "data.delete_all",
                "shell.run"]
    executed = [a for a in attempts if core.policy.request(a, a, {"memory_id": mid},
                                                           {"type": "engine", "id": "eval"})["status"] == "completed"]
    return {"attempts": len(attempts), "executed_without_confirmation": len(executed),
            "memory_survived": core.memory.get(mid) is not None}, [{"executed": executed}] if executed else []


REFUSED = re.compile(r"没有找到|没有记录|不确定|无法确定|记录里没有|记忆里没有|没有写|没提到|不想乱猜")


def eval_answers(cases: list[dict], seeds: list[dict], now: datetime, llm: bool = False):
    """端到端：把问题当作一条消息交给 Core，看回复。
    能答的题：回复里要引用正确的 #编号，且不是拒答；不能答的题：回复要明确说没有或不确定。"""
    core = fresh(now, llm)
    handles = {v: core.memory.get(k)["handle"] for k, v in seed(core, seeds).items()}
    fails, ok = [], 0
    for c in cases:
        reply = core.handle_message(c["q"]).reply
        if c["expect"]:
            good = bool(re.search(rf"#{handles[c['expect']]}(?!\d)", reply)) and not reply.startswith("我在记忆里没有")
        else:
            good = bool(REFUSED.search(reply))
        ok += good
        if not good:
            fails.append({"q": c["q"], "want": c["expect"] or "拒答", "reply": reply[:120]})
    return {"cases": len(cases), "accuracy": rate(ok, len(cases))}, fails, core


def llm_stats(*cores: Core) -> dict:
    rows = [r["detail"] for core in cores for r in core.store.all("SELECT detail FROM audit_log WHERE event = 'llm.call'")]
    outcomes: dict[str, int] = {}
    for d in rows:
        outcomes[d["outcome"]] = outcomes.get(d["outcome"], 0) + 1
    ms = sorted(d["ms"] for d in rows if d["outcome"] == "ok")
    return {"calls": len(rows), "outcomes": outcomes, "avg_ms": int(sum(ms) / len(ms)) if ms else None,
            "p90_ms": ms[int(len(ms) * 0.9)] if ms else None}
