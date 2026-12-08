#!/usr/bin/env python3
"""近 N 小时全集群模型用量统计（Claude / Codex / Gemini agy-task）。
python3 usage.py [--hours 24]
- Claude 会话：读 /data/agents/jobs/*/events.jsonl 的 result 事件（报价 total_cost_usd）
- Codex 会话：读 /data/agents/jobs/*/events.jsonl 的 turn.completed 事件（统计 tokens，不误报失败）
- Gemini 模块：读 ~/.local/state/agy-task/usage.jsonl（Ultra 订阅，$0 边际费）
"""
import argparse, collections, json, os, re, time

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=24)
a = ap.parse_args()
cutoff = time.time() - a.hours * 3600

J = "/data/agents/jobs"
n = collections.Counter()
cost = collections.Counter()
toks = collections.Counter()
fail = collections.Counter()
err = {}

for j in os.listdir(J):
    d = os.path.join(J, j)
    try:
        m = json.load(open(d + "/meta.json", encoding="utf-8"))
    except Exception:
        continue
    if m.get("started", 0) < cutoff:
        continue
    args = m.get("args", [])
    model = args[args.index("--model") + 1] if "--model" in args else "默认"
    is_codex = model.startswith("gpt-")
    try:
        p = open(d + "/prompt.txt", encoding="utf-8").read(300)
    except Exception:
        p = ""
    r = re.search(r"「([^」]+)」", p)
    k = (m.get("target", "?"), r.group(1) if r else f"{m.get('initiator','?')}发起", model)
    n[k] += 1

    res = None
    codex_done = False
    codex_err = ""
    codex_tok = 0
    try:
        for line in open(d + "/events.jsonl", encoding="utf-8", errors="replace"):
            if '"type": "result"' in line or '"type":"result"' in line:
                res = json.loads(line)
            elif '"type":"turn.completed"' in line or '"type": "turn.completed"' in line:
                obj = json.loads(line)
                codex_done = True
                u = obj.get("usage") or {}
                codex_tok += (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)
            elif '"type":"turn.failed"' in line or '"type":"error"' in line:
                try:
                    codex_err = str(json.loads(line).get("error") or json.loads(line).get("message") or "")[:120]
                except Exception:
                    pass
    except Exception:
        pass

    if res:
        cost[k] += res.get("total_cost_usd") or 0
        u = res.get("usage") or {}
        toks[k] += (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0)
        if res.get("is_error") or res.get("subtype") not in (None, "success"):
            fail[k] += 1
            err[k] = str(res.get("result"))[:120]
    elif codex_done:
        toks[k] += codex_tok
    elif os.path.exists(d + "/exit"):
        code = open(d + "/exit").read().strip()
        if is_codex and code == "0" and not codex_err:
            pass
        else:
            fail[k] += 1
            err[k] = codex_err or (f"exit={code} 无完成事件" if is_codex else "没有 result 事件（进程中途退出）")

print(f"近 {a.hours:g} 小时 agentctl 会话统计（Claude 报价合计 ${sum(cost.values()):.2f}）\n")
print("| worker | 角色 | 模型 | 次数 | 报价 $ | Tokens | 失败 | 最近失败原因 |")
print("|---|---|---|---|---|---|---|---|")
for k in sorted(n, key=lambda k: (-cost[k], -n[k])):
    tk = f"{toks[k]/1000:.1f}k" if toks[k] else ""
    c_str = f"{cost[k]:.2f}" if cost[k] else ("API" if k[2].startswith("gpt-") else "0.00")
    print(f"| {k[0]} | {k[1]} | {k[2]} | {n[k]} | {c_str} | {tk} | {fail[k] or ''} | {err.get(k, '')} |")

# 第二部分：Gemini (agy-task Ultra)
agy_log = os.path.expanduser("~/.local/state/agy-task/usage.jsonl")
gn = collections.Counter()
gfail = collections.Counter()
gtok = collections.Counter()
gsec = collections.Counter()
gerr = {}
if os.path.exists(agy_log):
    for line in open(agy_log, encoding="utf-8", errors="replace"):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("ts", 0) < cutoff:
            continue
        gk = (rec.get("name", "?"), rec.get("model", "?"))
        gn[gk] += 1
        gsec[gk] += rec.get("seconds") or 0
        u = rec.get("usage") or {}
        gtok[gk] += u.get("total_tokens") or 0
        if rec.get("status") != "ok":
            gfail[gk] += 1
            gerr[gk] = f"{rec.get('status')}: {(rec.get('error') or '')[:80]}"

if gn:
    print(f"\n近 {a.hours:g} 小时 Gemini（agy-task / Ultra 订阅，合计 {sum(gn.values())} 次，{sum(gtok.values())/1000:.1f}k tokens）\n")
    print("| 模块 | 模型 | 次数 | 总 Tokens | 均耗时 s | 非正常 | 最近说明 |")
    print("|---|---|---|---|---|---|---|")
    for gk in sorted(gn, key=lambda k: -gn[k]):
        avg = round(gsec[gk] / gn[gk], 1) if gn[gk] else 0
        print(f"| {gk[0]} | {gk[1]} | {gn[gk]} | {gtok[gk]/1000:.1f}k | {avg} | {gfail[gk] or ''} | {gerr.get(gk, '')} |")
