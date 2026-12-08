#!/usr/bin/env python3
"""ml-train 科研全局定时体检模块（agy-task deep，每天 09:40 / 21:40，4_digest 前 20 分钟）。

只读扫描 ideas.md / findings.md / r0_summary.md / plan.md / sched/review/，
发现有内容变化才调用 Gemini（Pre-Check 0 消耗跳过无变化轮次），专查：
  1. single_seed：只有 1 个种子就下结论或漏补种子；
  2. spinning：同一变体/方向连续打平或输掉基线仍在原地打转；
  3. misaligned：队列/plan 与 ideas.md 优先级脱节；
  4. methodology：数据泄漏、测试集反调参、口径漂移或样本缺口风险。
产出写入 tree/results/gemini_health.md；有 high 风险时追加一条提醒到 board/ml-train.md。
"""
import argparse, hashlib, json, os, subprocess, sys, tempfile, time

W = "/data/agents/workers/ml-train"
RES = f"{W}/tree/results"
OUT_MD = f"{RES}/gemini_health.md"
HASH_FILE = f"{W}/sched/research_audit.sha256"
BOARD = "/data/agents/board/ml-train.md"
AGY_TASK = os.path.expanduser("~/opt/bin/agy-task")

SCHEMA = {
    "type": "object",
    "properties": {
        "has_high_risk": {"type": "boolean"},
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                    "category": {"type": "string", "enum": ["single_seed", "spinning", "misaligned", "methodology", "other"]},
                    "what": {"type": "string"},
                    "evidence": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["severity", "category", "what", "evidence", "suggestion"],
            },
        },
        "priority_alignment": {"type": "string"},
        "digest_oneliner": {"type": "string"},
        "summary_md": {"type": "string"},
    },
    "required": ["has_high_risk", "risks", "priority_alignment", "digest_oneliner", "summary_md"],
}


def read_clip(path, head=0, tail=0, max_chars=12000):
    try:
        lines = open(path, encoding="utf-8", errors="replace").readlines()
    except OSError:
        return "(文件不存在)"
    if head and tail and len(lines) > head + tail:
        txt = "".join(lines[:head]) + "\n...（中间省略）...\n" + "".join(lines[-tail:])
    elif head:
        txt = "".join(lines[:head])
    elif tail:
        txt = "".join(lines[-tail:])
    else:
        txt = "".join(lines)
    return txt[:max_chars]


def build_snapshot():
    parts = [
        "=== ideas.md（用户意图与优先级）===\n" + read_clip(f"{RES}/ideas.md", head=40, tail=120, max_chars=16000),
        "=== findings.md（当前结论）===\n" + read_clip(f"{RES}/findings.md", head=120, max_chars=12000),
        "=== r0_summary.md（最近 70 行实验汇总）===\n" + read_clip(f"{RES}/r0_summary.md", head=5, tail=70, max_chars=14000),
        "=== plan.md（最近 70 行待跑/排队）===\n" + read_clip(f"{RES}/plan.md", head=10, tail=70, max_chars=12000),
    ]
    rdir = f"{W}/sched/review"
    revs = []
    if os.path.isdir(rdir):
        for n in sorted(os.listdir(rdir)):
            if n.startswith(".") or "selftest" in n:
                continue
            d = f"{rdir}/{n}"
            if os.path.isdir(d) and os.path.exists(f"{d}/req.json"):
                try:
                    req = json.load(open(f"{d}/req.json", encoding="utf-8"))
                    dec = json.load(open(f"{d}/decision.json", encoding="utf-8")) if os.path.exists(f"{d}/decision.json") else {}
                    revs.append(f"- {n} 闸门{req.get('gate')} {dec.get('status','进行中')}：{req.get('title','')}")
                except Exception:
                    pass
    parts.append("=== 当前复核闸门 ===\n" + ("\n".join(revs) if revs else "(无)"))
    return "\n\n".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略哈希去重，强制运行")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    if not a.force and os.path.exists(f"{W}/sched/PAUSE"):
        print("[research_audit] PAUSE 存在，跳过")
        return 0

    snap = build_snapshot()
    h = hashlib.sha256(snap.encode("utf-8")).hexdigest()
    prev = open(HASH_FILE).read().strip() if os.path.exists(HASH_FILE) else ""
    if not a.force and h == prev:
        print("[research_audit] 无新变化，跳过（0 token）")
        return 0

    prompt = (
        "你是独立科研审计员（Gemini），对 ml-train（桥墩爆炸侵蚀感知 GNN 实验）做全局体检。\n"
        "请严格基于以下原始文件（不要编造数字）排查四类问题：\n"
        "1. single_seed：只有 1 个种子就下正式结论，或漏排第 2/3 个种子；\n"
        "2. spinning：同一方向连续多组打平/输掉基线却仍在耗卡原地打转；\n"
        "3. misaligned：plan.md 当前在排的实验和 ideas.md 里的最新优先级/停止条件不一致；\n"
        "4. methodology：测试集混进调参/数据泄漏、口径漂移、或明显样本缺口却还在死调模型结构。\n"
        "输出中文 JSON：risks 按严重度排序，每条带文件名和具体数字证据；digest_oneliner 写给 4_digest 手机版引用（≤60 字白话）；"
        "summary_md 写完整的体检报告（≤25 行）。没发现大问题也如实写。\n\n" + snap
    )
    with tempfile.TemporaryDirectory(prefix="raudit-") as td:
        sp = f"{td}/schema.json"
        json.dump(SCHEMA, open(sp, "w"), ensure_ascii=False)
        p = subprocess.run([AGY_TASK, "--name", "research-audit", "--tier", "deep", "--no-tools", "--cwd", td,
                            "--add-dir", RES, "--schema", sp, "--timeout", "600"],
                           input=prompt, capture_output=True, text=True)
        try:
            res = json.loads(p.stdout.strip().splitlines()[-1])
        except Exception:
            print("[research_audit] 输出解析失败:", p.stdout[-300:], file=sys.stderr)
            return 1
        if not res.get("ok"):
            print("[research_audit] 未成功:", res.get("status"), res.get("error"), file=sys.stderr)
            return 0
        d = res["data"]
        stamp = time.strftime("%Y-%m-%d %H:%M")
        md = [
            f"# ml-train 科研独立体检（Gemini，{stamp}，模型 {res.get('model')}，耗时 {res.get('seconds')}s）\n",
            f"> 一句话结论：{d['digest_oneliner']}\n",
            f"**优先级对齐**：{d['priority_alignment']}\n",
            "## 体检摘要\n",
            d["summary_md"].strip() + "\n",
        ]
        if d["risks"]:
            md.append("## 风险明细\n")
            for r in d["risks"]:
                md.append(f"- **[{r['severity']}/{r['category']}]** {r['what']}（证据：{r['evidence']}；建议：{r['suggestion']}）")
        out_txt = "\n".join(md) + "\n"
        if a.dry:
            print(out_txt)
            return 0
        tmp = OUT_MD + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(out_txt)
        os.replace(tmp, OUT_MD)
        open(HASH_FILE, "w").write(h + "\n")
        if d.get("has_high_risk"):
            hi = [r["what"] for r in d["risks"] if r["severity"] == "high"]
            # 若当前还没有未结的 Gate H 红灯工单，自动建单 + 写软冻结 HOLD_NEW_AUTODL + 唤醒 3_analyze 回应
            rev_root = f"{W}/sched/review"
            os.makedirs(rev_root, exist_ok=True)
            open_h = False
            for rn in os.listdir(rev_root):
                rd = f"{rev_root}/{rn}"
                if not os.path.isdir(rd) or rn.startswith("."):
                    continue
                try:
                    rq = json.load(open(f"{rd}/req.json", encoding="utf-8"))
                    dc = json.load(open(f"{rd}/decision.json", encoding="utf-8")) if os.path.exists(f"{rd}/decision.json") else {}
                    if rq.get("gate") == "H" and dc.get("status") not in ("approved", "rejected"):
                        open_h = True
                        break
                except Exception:
                    pass
            ticket_note = ""
            if not open_h:
                tid = time.strftime("%Y%m%d-%H%M") + "-health-audit"
                tdir = f"{rev_root}/{tid}"
                os.makedirs(f"{tdir}/evidence", exist_ok=True)
                open(f"{tdir}/evidence/gemini_health.md", "w", encoding="utf-8").write(out_txt)
                req_obj = {
                    "gate": "H",
                    "round": 1,
                    "title": f"科研体检红灯（{len(hi)} 项高危）",
                    "question": "执行方对本次 Gemini 体检高危项的整改/反驳是否成立且可执行",
                    "proposed_answer": "no",
                    "proposed_conclusion": d["digest_oneliner"],
                    "high_risks": [r for r in d["risks"] if r["severity"] == "high"],
                    "next_action": "解除 HOLD_NEW_AUTODL 并按核验后的口径继续推进",
                    "by": "research_audit/Gemini",
                }
                json.dump(req_obj, open(f"{tdir}/req.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                open(f"{W}/sched/HOLD_NEW_AUTODL", "w", encoding="utf-8").write(f"{tid}: {d['digest_oneliner']}\n")
                open(f"{W}/sched/3_analyze.next", "w", encoding="utf-8").write(f"{time.strftime('%Y-%m-%d %H:%M')} 体检红灯工单 {tid} 待回应\n")
                ticket_note = f"；已建红灯工单 {tid} 并软冻结新 AutoDL 组（等 3_analyze 回应经 Claude 核验解冻）"
            with open(BOARD, "a", encoding="utf-8") as bf:
                bf.write(f"- {time.strftime('%m-%d %H:%M')}（research_audit/Gemini）：高风险体检提醒：{'；'.join(hi[:2])}{ticket_note}（详见 results/gemini_health.md）\n")
        print(f"[research_audit] ok high_risk={d.get('has_high_risk')} risks={len(d['risks'])} in {res.get('seconds')}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
