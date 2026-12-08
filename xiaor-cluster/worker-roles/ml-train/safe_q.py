#!/usr/bin/env python3
"""safe_q.py：ml-train 向 AutoDL 投卡的确定性硬门禁（Pre-Queue Gate，2026-12-03 建立）。

解决「执行方不改 Python 代码、直接换参数或跳步一锅炖绕过闸门 A」和「同组种子参数漂移」问题。
用法：
  python3 roles/safe_q.py status
  python3 roles/safe_q.py approve-from-review <review_id>
  python3 roles/safe_q.py add <机器> <实验名> <卡数> [--review <review_id>] -- <train.py 参数...>

规则（0 token 秒判）：
  1. 静态防呆：10 GB 卡（autodl1x10 / autodl2x10）跑 10 mm（无 --coarse）必须带 --crop-r；
     禁止混入 sched/banned_flags.json 里的已淘汰参数（除非明确带已批准的 --review）。
  2. 同组参数漂移硬拦截：去掉末尾 _s0/_s1/... 得到组名，去掉 --seed/--out 得到规范参数指纹；
     如果该组已记录指纹且本次不一致，直接拒绝入队并打印 diff。
  3. 体检红灯软冻结（sched/HOLD_NEW_AUTODL）：存在时只允许「已批准参数指纹的补种子」，
     拒绝任何全新实验组，直到回应体检红灯工单并解冻。
  4. 新实验组 / 代码改动闸门 A 硬拦截：全新参数指纹或 r0_peng/ 存在未审改动时，
     必须带有已 approved 的 --review <id> 才放行；同组同参数补种子直接秒放行。
"""
import argparse, hashlib, json, os, re, subprocess, sys, time

W = "/data/agents/workers/ml-train"
T = f"{W}/tree"
S = f"{W}/sched"
REV = f"{S}/review"
SIG_FILE = f"{S}/approved_sigs.json"
HOLD_FILE = f"{S}/HOLD_NEW_AUTODL"
BANNED_FILE = f"{S}/banned_flags.json"
TEN_GB_HOSTS = {"autodl1x10", "autodl2x10"}


def load_json(p, default):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return default


def save_json(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def group_of(exp_name):
    return re.sub(r"_s\d+(?:_fix\d+|_c16)?$", "", exp_name)


def normalize_args(args):
    """去掉 --seed <v> 与 --out <v>，按 flag 分组排序形成规范参数串与 sha256 指纹。"""
    tokens = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--seed", "--out"):
            i += 2
            continue
        if a.startswith("--seed=") or a.startswith("--out="):
            i += 1
            continue
        if a.startswith("--") and i + 1 < len(args) and not args[i + 1].startswith("--"):
            tokens.append(f"{a}={args[i+1]}")
            i += 2
        else:
            tokens.append(a)
            i += 1
    canon = " ".join(sorted(tokens))
    sig = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]
    return canon, sig


def code_fingerprint():
    """计算 r0_peng/ 下关键 .py 文件的内容哈希，用于判断是否改动了核心代码。"""
    h = hashlib.sha256()
    base = f"{T}/r0_peng"
    if not os.path.isdir(base):
        return ""
    for fn in sorted(os.listdir(base)):
        if fn.endswith(".py"):
            try:
                h.update(fn.encode())
                h.update(open(f"{base}/{fn}", "rb").read())
            except OSError:
                pass
    return h.hexdigest()[:16]


def check_review_approved(rid):
    if not rid:
        return False, "未提供 --review"
    p = f"{REV}/{rid}/decision.json"
    if not os.path.exists(p):
        return False, f"找不到复核 {rid}/decision.json"
    dec = load_json(p, {})
    if dec.get("status") != "approved":
        return False, f"复核 {rid} 状态是 {dec.get('status')}（需 approved）"
    return True, "ok"


def cmd_status():
    db = load_json(SIG_FILE, {"groups": {}, "sigs": {}, "code_fp": ""})
    cur_fp = code_fingerprint()
    hold = open(HOLD_FILE, encoding="utf-8").read().strip() if os.path.exists(HOLD_FILE) else ""
    print(json.dumps({
        "hold_new_autodl": hold or None,
        "code_fp_current": cur_fp,
        "code_fp_approved": db.get("code_fp") or None,
        "code_changed_since_approval": bool(db.get("code_fp") and db.get("code_fp") != cur_fp),
        "approved_groups": len(db.get("groups", {})),
        "approved_sigs": len(db.get("sigs", {})),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_approve_from_review(rid):
    ok, msg = check_review_approved(rid)
    if not ok:
        print("拒绝：", msg, file=sys.stderr)
        return 1
    db = load_json(SIG_FILE, {"groups": {}, "sigs": {}, "code_fp": ""})
    db["code_fp"] = code_fingerprint()
    db["last_review"] = rid
    db["updated"] = time.strftime("%F %T")
    save_json(SIG_FILE, db)
    print(f"已刷新已审代码指纹 code_fp={db['code_fp']}（依据 {rid}）")
    return 0


def cmd_add(a):
    raw_args = list(a.train_args)
    if raw_args and raw_args[0] == "--":
        raw_args = raw_args[1:]
    if not raw_args:
        print("错误：缺少 train.py 参数（放在 -- 后面）", file=sys.stderr)
        return 2

    db = load_json(SIG_FILE, {"groups": {}, "sigs": {}, "code_fp": ""})
    grp = group_of(a.name)
    canon, sig = normalize_args(raw_args)
    cur_fp = code_fingerprint()

    rev_ok, rev_msg = (False, "")
    if a.review:
        rev_ok, rev_msg = check_review_approved(a.review)
        if not rev_ok:
            print(f"【硬门禁拦截】--review 无效：{rev_msg}", file=sys.stderr)
            return 3

    # 1) 静态防呆：10 GB 机跑 10 mm 必带 --crop-r
    is_coarse = any(x == "--coarse" or x.startswith("--coarse=") for x in raw_args)
    has_crop = any(x == "--crop-r" or x.startswith("--crop-r=") for x in raw_args)
    if a.host in TEN_GB_HOSTS and not is_coarse and not has_crop and not rev_ok:
        print(f"【硬门禁拦截】{a.host} 为 10 GB 显存，10 mm 全图缺少 --crop-r 必 OOM；请补 --crop-r 或改投 gpu-16g。", file=sys.stderr)
        return 3

    # 禁用淘汰参数检查
    banned = load_json(BANNED_FILE, ["--prior-exp=0.63"])
    if not rev_ok:
        for bf in banned:
            if bf in canon or bf.replace("=", " ") in " ".join(raw_args):
                print(f"【硬门禁拦截】检测到已淘汰黑名单参数 `{bf}`（如需破例请先过闸门 A 复核并带 --review <id>）。", file=sys.stderr)
                return 3

    # 2) 同组参数漂移检查
    prev = db.get("groups", {}).get(grp)
    if prev and prev.get("sig") != sig and not rev_ok:
        print(
            f"【硬门禁拦截】检测到同组 `{grp}` 种子参数漂移！\n"
            f"  已记录：{prev.get('canon')}\n"
            f"  本次传：{canon}\n"
            f"请修正参数保持同组一致，或改用新实验组名并过闸门 A 复核。",
            file=sys.stderr,
        )
        return 3

    is_known_sig = sig in db.get("sigs", {})
    code_dirty = bool(db.get("code_fp") and db.get("code_fp") != cur_fp)

    # 3) 体检红灯软冻结（只放行已批准签名的补种子）
    if os.path.exists(HOLD_FILE) and not is_known_sig and not rev_ok:
        hold_txt = open(HOLD_FILE, encoding="utf-8").read().strip()
        print(
            f"【硬门禁拦截】当前处于体检红灯冻结（HOLD_NEW_AUTODL）：{hold_txt}\n"
            f"请先回应红灯体检工单并经 Claude 核验解冻（或仅补已批准同组种子）。",
            file=sys.stderr,
        )
        return 3

    # 4) 新实验组或核心代码变动 → 必须有 approved 的闸门 A 复核
    if (not is_known_sig or code_dirty) and not rev_ok:
        why = "r0_peng/ 代码自上次复核后有改动" if code_dirty else f"新实验组/新参数组合 `{grp}`（sig={sig}）首次投 AutoDL"
        print(
            f"【硬门禁拦截】{why}，必须先向 sched/review/ 提交闸门 A 复核（含 diff 与参数与 ideas.md 对齐说明），\n"
            f"通过后再带 `--review <复核目录名>` 重新调用 safe_q.py。",
            file=sys.stderr,
        )
        return 3

    # 放行并登记批准指纹
    if rev_ok or not db.get("code_fp"):
        db["code_fp"] = cur_fp
    db.setdefault("groups", {})[grp] = {"sig": sig, "canon": canon, "review": a.review or (prev or {}).get("review", ""), "at": time.strftime("%F %T")}
    db.setdefault("sigs", {})[sig] = {"group": grp, "canon": canon, "review": a.review or "", "at": time.strftime("%F %T")}
    if a.dry:
        print(f"[dry] PASS safe_q: ssh {a.host} q add {a.name} {a.cards} {' '.join(raw_args)}")
        return 0
    save_json(SIG_FILE, db)

    # 实际执行远端 q add
    import shlex
    qcmd = "/root/r0/autodl/q.sh add " + " ".join(shlex.quote(x) for x in [a.name, str(a.cards)] + raw_args)
    p = subprocess.run(["timeout", "40", "ssh", "-o", "ConnectTimeout=8", a.host, qcmd],
                       capture_output=True, text=True)
    if p.stdout:
        print(p.stdout.strip())
    if p.stderr:
        print(p.stderr.strip(), file=sys.stderr)
    return p.returncode


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p_ap = sub.add_parser("approve-from-review")
    p_ap.add_argument("review_id")
    p_ad = sub.add_parser("add")
    p_ad.add_argument("host")
    p_ad.add_argument("name")
    p_ad.add_argument("cards", type=int)
    p_ad.add_argument("--review", default="")
    p_ad.add_argument("--dry", action="store_true")
    a, train_args = ap.parse_known_args()
    if a.cmd == "add":
        a.train_args = train_args
    elif train_args:
        ap.error("无法识别参数：" + " ".join(train_args))
    if a.cmd == "status":
        return cmd_status()
    if a.cmd == "approve-from-review":
        return cmd_approve_from_review(a.review_id)
    return cmd_add(a)


if __name__ == "__main__":
    sys.exit(main())
