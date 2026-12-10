#!/usr/bin/env python3
"""ml-train 复核闸门（2026-12-02 用户定的三权分立）。

  执行方 Codex（3_analyze / x_* 子会话）  →  写复核申请 sched/review/<id>/
  验证方 Claude（5_verify 子会话）        →  写 claude.json
  审计方 Gemini（audit-gemini，只闸门 B） →  写 gemini.json（盲审：看不到执行方结论）
  本脚本（crontab 每 5 分钟）              →  比对三方，写 decision.json

闸门 A「上大卡前」：核心代码 / 数据 / 损失改动，要投 AutoDL 正式实验之前。只要 Claude。
闸门 B「定案前」：某条 ideas 要下「采纳 / 放弃 / 改方向」这种会改变主线的结论之前。Claude + Gemini。

判定（一致直接推进，有分歧报小r）：
  - 一致 → approved：唤醒 3_analyze 去执行 req.json 里的 next_action。
  - Claude 在闸门 A 拦下（block）→ revise：退回执行方修，第 2 轮仍被拦才报小r（普通 bug 不打扰用户）。
  - 闸门 B 三方答案对不上、或任一方 block → pending_user：看板「待用户决定」+ 发小r 一张对照卡。
  - Gemini 限流/出错 → 只按 Claude 判，decision 里写明「Gemini 未参与」。
用户拍板：在复核目录写 user.txt（第一行 approve 或 reject，后面写理由），下一拍生效。

手动：review_gate.py --dry（只打印不动作）；review_gate.py --list（列出所有复核）。
"""
import fcntl, json, os, subprocess, sys, time
from contextlib import nullcontext

AGENTS = os.environ.get("XIAOR_HOME") or os.environ.get("AGENTS") or "/data/agents"
W = f"{AGENTS}/workers/ml-train"
R = f"{W}/sched/review"
S = f"{W}/sched"
BOARD = f"{AGENTS}/board/ml-train.md"
AGENTCTL = os.path.expanduser("~/opt/bin/agentctl")
AUDIT = os.path.expanduser("~/opt/bin/audit-gemini")
WMSG = os.path.expanduser("~/opt/bin/wmsg")
CLAUDE_MODEL = "claude-opus-5-5"
HOLD_FILE = f"{S}/HOLD_NEW_AUTODL"
SAFE_Q = f"{W}/tree/roles/safe_q.py"
CLAUDE_TIMEOUT = 3 * 3600
GEMINI_TIMEOUT = 45 * 60
DRY = "--dry" in sys.argv
MUTE = {"on": False}


def now():
    return time.time()


def hm(t=None):
    return time.strftime("%m-%d %H:%M", time.localtime(t or now()))


def rj(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def wj(p, obj):
    if DRY:
        print("[dry] write", p, json.dumps(obj, ensure_ascii=False)[:300]); return
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def board(line):
    if MUTE["on"]:
        return
    if DRY:
        print("[dry] board:", line); return
    with open(BOARD, "a", encoding="utf-8") as f:
        f.write(f"- {time.strftime('%m-%d %H:%M')}（review_gate）：{line}\n")


def wake_analyze(reason):
    if MUTE["on"]:
        return
    if DRY:
        print("[dry] wake 3_analyze:", reason); return
    with open(f"{S}/3_analyze.next", "w", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M')} {reason}\n")


def tell_router(text):
    if MUTE["on"]:
        return
    if DRY:
        print("[dry] router:", text); return
    subprocess.run([WMSG, "send", "ml-train", "router", text], capture_output=True, timeout=30)


def mtime(p):
    try:
        return os.path.getmtime(p)
    except OSError:
        return None


def start_claude(d, req, retry=False):
    prompt = (
        f"你是 ml-train 的「复核验证」子会话（角色 5_verify，Claude），全新独立会话。工作目录 {W}/tree。"
        "始终用中文。\n"
        f"本次复核目录：{d}（闸门 {req.get('gate')}，标题：{req.get('title', '')}）。\n"
        "先完整阅读 roles/common.md 开头的「三权分立」一节，再完整阅读 roles/5_verify.md，按它复核，"
        "闸门 A 的申请需含 safe_q.py binding 生成的 binding。核对其中 gate、group、sig、code_fp 与本轮代码及训练参数，"
        "将已核实的 binding 原样写入 claude.json；缺失或不符时退回申请。\n"
        f"最后把结论写成 {d}/claude.json。只读复核：不要改代码、不要排任务、不要 git commit、不要发手机消息、不要建定时任务。\n"
        + ("（上一次复核会话超时没写出 claude.json，这是重试。）\n" if retry else "")
    )
    if DRY:
        print("[dry] start claude for", d); return "dry"
    p = subprocess.run([AGENTCTL, "start", "ml-train", "--initiator", "cron", "--model", CLAUDE_MODEL],
                       input=prompt, capture_output=True, text=True, timeout=60)
    job = ""
    try:
        job = json.loads(p.stdout.strip().splitlines()[-1]).get("job", "")
    except (ValueError, IndexError):
        pass
    with open(f"{d}/claude.started", "w") as f:
        f.write(f"{now():.0f} {job} {'retry' if retry else ''}\n")
    return job


def start_gemini(d):
    if DRY:
        print("[dry] start gemini for", d); return
    open(f"{d}/gemini.started", "w").write(f"{now():.0f}\n")
    subprocess.Popen(["setsid", "nohup", AUDIT, d], stdin=subprocess.DEVNULL,
                     stdout=open(f"{d}/gemini.out", "w"), stderr=subprocess.STDOUT, close_fds=True)


def norm(v):
    return (v or "").strip().lower()


def decide(d, req, cj, gj):
    gate = req.get("gate")
    rnd = int(req.get("round", 1) or 1)
    cv, ca = norm(cj.get("verdict")), norm(cj.get("answer"))
    gv, ga = norm((gj or {}).get("verdict")), norm((gj or {}).get("answer"))
    pa = norm(req.get("proposed_answer"))
    gem_on = gate == "B" and gv in ("pass", "warn", "block")
    notes = []
    if gate == "B" and not gem_on:
        notes.append(f"Gemini 未参与（{(gj or {}).get('reason', '无结果')}）")
    if cv == "unavailable":
        return "pending_user", notes + ["Claude 两次都没写出复核结果"]

    if gate == "A":
        if cv in ("pass", "warn"):
            return "approved", notes
        return ("revise" if rnd < 2 else "pending_user"), notes + [f"Claude 拦下（第 {rnd} 轮）"]

    if gate == "H":
        if cv in ("pass", "warn"):
            return "approved", notes + ["Claude 核验执行方对体检红灯的回应成立，解冻新排"]
        return "pending_user", notes + ["Claude 认为执行方对体检红灯的回应不足或存在科学分歧"]

    # 闸门 B（2026-12-03 优化：三方 answer 完全一致且 Claude 未报数据/方法学 block 时自动结案，绝不拉用户走形式手续）
    answers = {"执行方": pa, "Claude": ca}
    if gem_on:
        answers["Gemini"] = ga
    definite = {k: v for k, v in answers.items() if v in ("yes", "no")}
    all_agree = len(definite) >= 2 and len(set(definite.values())) == 1 and "inconclusive" not in answers.values()
    disagree = []
    if len(set(definite.values())) > 1:
        disagree.append("答案不一致：" + "，".join(f"{k}={v}" for k, v in answers.items()))
    if cv == "block":
        disagree.append("Claude 发现硬性问题（block）")
    if gem_on and gv == "block" and not (all_agree and pa == "no"):
        # 三方已经一致判 no（否决采纳）时，Gemini 的 block 往往只是“阻断采纳”，不构成需要人工仲裁的分歧
        disagree.append("Gemini 发现硬性问题（block）")
    if disagree:
        return "pending_user", notes + disagree
    if any(v == "inconclusive" for v in answers.values()):
        notes.append("有一方认为证据不足，结论只能写「初步」")
    return "approved", notes


def card(req, cj, gj, notes):
    def one(name, j):
        if not j or norm(j.get("verdict")) in ("", "unavailable"):
            return f"{name}：没参与"
        iss = [i.get("what", "") for i in j.get("issues", []) if i.get("severity") in ("warn", "block")][:2]
        return f"{name}：{j.get('verdict')}/{j.get('answer', '-')}，{j.get('summary', '')[:120]}" + (f"（问题：{'；'.join(iss)}）" if iss else "")
    idea_tag = f"（{req.get('ideas_item')}）" if req.get("ideas_item") else ""
    next_act = (req.get("next_action") or "按执行方方案推进").strip()[:140]
    bound = req.get("binding")
    scope = ""
    if req.get("gate") == "A" and valid_binding(bound):
        scope = f"投卡范围：实验组 {bound['group']}，参数指纹 {bound['sig']}，代码指纹 {bound['code_fp']}\n"
    return (f"【ml-train 有分歧，需你拍板】{idea_tag}{req.get('title', '')}\n"
            f"{scope}要定的问题：{req.get('question', '')[:160]}\n"
            f"方案 A（按执行方 Codex={req.get('proposed_answer', '-')}）：{req.get('proposed_conclusion', '')[:140]} → 选 A 将执行：{next_act}\n"
            f"方案 B（按审核方异议）：{one('Claude', cj)}；{one('Gemini', gj)} → 选 B 将暂缓/退回不按方案 A 执行\n"
            f"分歧焦点：{'；'.join(notes)[:160]}\n"
            f"（复核号 {os.path.basename(req.get('_dir', ''))}，你直接用白话告诉我选 A 还是选 B 就行）")


def after_approval(d, gate):
    if gate == "H" and os.path.exists(HOLD_FILE):
        with open(HOLD_FILE, encoding="utf-8") as f:
            ticket = f.readline().partition(":")[0].strip()
        if ticket == os.path.basename(d):
            if DRY:
                print("[dry] remove", HOLD_FILE)
            else:
                os.remove(HOLD_FILE)
    if gate == "A" and os.path.exists(SAFE_Q):
        cmd = [sys.executable, SAFE_Q, "approve-from-review", os.path.basename(d)]
        if DRY:
            print("[dry]", *cmd)
        else:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if result.returncode:
                print(f"safe_q 拒绝刷新已审指纹：{result.stderr.strip()}", file=sys.stderr)


def valid_binding(binding):
    return (isinstance(binding, dict) and binding.get("gate") == "A"
            and all(isinstance(binding.get(k), str) and binding[k] for k in ("group", "sig", "code_fp")))


def tick(d):
    req = rj(f"{d}/req.json")
    if not req:
        return
    req["_dir"] = d
    MUTE["on"] = req.get("by") == "selftest"   # 自检：不写看板、不发小r、不唤醒 3_analyze
    if os.path.exists(f"{d}/decision.json"):
        dec = rj(f"{d}/decision.json") or {}
        if dec.get("status") == "pending_user" and os.path.exists(f"{d}/user.txt"):
            first = open(f"{d}/user.txt", encoding="utf-8").read().strip().splitlines()[:1]
            ok = bool(first) and first[0].strip().lower().startswith(("approve", "通过", "ok", "yes"))
            gate = dec.get("gate") or req.get("gate")
            if ok and gate == "A" and not valid_binding(dec.get("binding")):
                reason = "原复核缺少投卡参数与代码绑定，请重新提交闸门 A 复核"
                dec.update(status="revise", notes=[reason], at=hm())
                wj(f"{d}/decision.json", dec)
                board(reason)
                wake_analyze(reason)
                return
            dec.update(status="approved" if ok else "rejected", by="user", at=hm())
            wj(f"{d}/decision.json", dec)
            if ok:
                after_approval(d, gate)
            board(f"复核 {os.path.basename(d)}「{req.get('title', '')}」用户拍板：{'通过' if ok else '不通过'}")
            wake_analyze(f"复核 {os.path.basename(d)} 用户已拍板")
        return

    gate = req.get("gate")
    if gate == "H" and not os.path.exists(f"{d}/executor_response.json"):
        return  # 等下一轮 3_analyze 先回应体检红灯工单
    # 1) 起 Claude
    cj = rj(f"{d}/claude.json")
    st = mtime(f"{d}/claude.started")
    if cj is None:
        if st is None:
            start_claude(d, req)
        elif now() - st > CLAUDE_TIMEOUT:
            if "retry" not in open(f"{d}/claude.started").read():
                start_claude(d, req, retry=True)
            else:
                cj = {"verdict": "unavailable", "reason": "两次超时"}
    # 2) 闸门 B 起 Gemini
    gj = None
    if gate == "B":
        gj = rj(f"{d}/gemini.json")
        gs = mtime(f"{d}/gemini.started")
        if gj is None:
            if not os.path.exists(f"{d}/gemini_task.md"):
                gj = {"verdict": "unavailable", "reason": "执行方没写 gemini_task.md"}
            elif gs is None:
                start_gemini(d)
            elif now() - gs > GEMINI_TIMEOUT:
                gj = {"verdict": "unavailable", "reason": "超时"}
                wj(f"{d}/gemini.json", gj)
        if gj is None:
            return
    if cj is None:
        return
    # 3) 判定
    status, notes = decide(d, req, cj, gj)
    # 自动批准以验证方核对的快照为准；人工拍板使用对照卡中展示的冻结快照。
    binding = req.get("binding") if gate == "A" and valid_binding(req.get("binding")) else None
    if gate == "A" and status == "approved" and (not binding or binding != cj.get("binding")):
        status = "revise"
        notes.append("缺少本轮经验证方核对的参数与代码绑定，请重新提交复核")
    dec = {"status": status, "at": hm(), "notes": notes, "gate": gate,
           "claude": {k: cj.get(k) for k in ("verdict", "answer", "summary")},
           "gemini": {k: (gj or {}).get(k) for k in ("verdict", "answer", "summary", "reason")} if gate == "B" else None}
    if binding and status in ("pending_user", "approved"):
        dec["binding"] = binding
    wj(f"{d}/decision.json", dec)
    name = os.path.basename(d)
    if status == "approved":
        after_approval(d, gate)
        board(f"复核 {name}「{req.get('title', '')}」闸门 {gate} 通过{('，' + '；'.join(notes)) if notes else ''}；唤醒 3_analyze 执行：{req.get('next_action', '')[:120]}")
        wake_analyze(f"复核 {name} 通过")
    elif status == "revise":
        board(f"复核 {name}「{req.get('title', '')}」闸门 A 被 Claude 拦下，退回执行方修改（见 {d}/claude.json）")
        wake_analyze(f"复核 {name} 退回修改")
    else:
        board(f"**待用户决定**：复核 {name}「{req.get('title', '')}」有分歧：{'；'.join(notes)[:200]}（详情 {d}/decision.json）")
        tell_router(card(req, cj, gj, notes))


def main():
    if DRY or "--list" in sys.argv:
        if not os.path.isdir(R):
            return
    else:
        os.makedirs(R, exist_ok=True)
    if "--list" in sys.argv:
        for n in sorted(os.listdir(R)):
            d = f"{R}/{n}"
            if n.startswith(".") or not os.path.isdir(d):
                continue
            req, dec = rj(f"{d}/req.json") or {}, rj(f"{d}/decision.json") or {}
            print(f"{n}\t闸门{req.get('gate', '?')}\t{dec.get('status', '进行中')}\t{req.get('title', '')}")
        return
    if os.path.exists(f"{S}/PAUSE") and not DRY:
        return
    with nullcontext() if DRY else open(f"{R}/.gate.lock", "a") as lk:
        if lk is not None:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        for n in sorted(os.listdir(R)):
            d = f"{R}/{n}"
            if os.path.isdir(d) and not n.startswith("."):
                try:
                    tick(d)
                except Exception as e:  # 一个坏目录不影响别的
                    print(f"{n}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
