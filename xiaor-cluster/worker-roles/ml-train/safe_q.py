#!/usr/bin/env python3
"""safe_q.py：ml-train 向 AutoDL 投卡的确定性硬门禁（Pre-Queue Gate，2026-12-03 建立）。

解决「执行方不改 Python 代码、直接换参数或跳步一锅炖绕过闸门 A」和「同组种子参数漂移」问题。
用法：
  python3 roles/safe_q.py binding <实验名> -- <train.py 参数...>  # 将输出存入 req.json 的 binding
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
import argparse, fcntl, hashlib, json, os, re, shlex, subprocess, sys, tempfile, time
from contextlib import contextmanager
from pathlib import Path

W = os.path.join(os.environ.get("XIAOR_HOME") or os.environ.get("AGENTS") or "/data/agents", "workers/ml-train")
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


@contextmanager
def update_registry():
    # 并发复核及补种只更新自己的记录，锁住同一次读取和原子写回。
    with open(str(SIG_FILE) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db = load_json(SIG_FILE, {"groups": {}, "sigs": {}, "code_fp": ""})
        yield db
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(SIG_FILE), encoding="utf-8", delete=False) as f:
            try:
                json.dump(db, f, ensure_ascii=False, indent=2)
                f.flush()
                os.replace(f.name, SIG_FILE)
            finally:
                if os.path.exists(f.name):
                    os.unlink(f.name)


def group_of(exp_name):
    return re.sub(r"_s\d+(?:_fix\d+|_c16)?$", "", exp_name)


def normalize_args(args):
    """忽略 seed/out 的值，保留 argv 边界和重复选项的先后次序。"""
    tokens = []
    i = 0
    while i < len(args):
        flag = args[i]
        if flag.startswith("--") and "=" not in flag and i + 1 < len(args) and not args[i + 1].startswith("--"):
            flag += "=" + args[i + 1]
            i += 1
        if not flag.startswith(("--seed=", "--out=")):
            tokens.append(flag)
        i += 1
    if all(t.startswith("--") for t in tokens):
        tokens.sort(key=lambda t: t.partition("=")[0])
    canon = shlex.join(tokens)
    sig = hashlib.sha256(json.dumps(tokens, ensure_ascii=False).encode("utf-8")).hexdigest()
    return canon, sig


def code_fingerprint():
    """绑定整个 r0_peng Python 源码快照；缺失代码时不能批准。"""
    base = Path(T) / "r0_peng"
    h = hashlib.sha256()
    files = sorted(base.rglob("*.py"))
    if not files:
        return ""
    for path in files:
        h.update(os.fsencode(path.relative_to(base)) + b"\0")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def current_binding(name, args):
    return {"gate": "A", "group": group_of(name), "sig": normalize_args(args)[1],
            "code_fp": code_fingerprint()}


def review_binding(rid):
    if not rid or rid.startswith(".") or any(c in rid for c in ("/", "\\", "\x00")):
        return None, "复核目录名无效"
    directory = Path(REV) / rid
    path = directory / "decision.json"
    if directory.is_symlink() or path.is_symlink():
        return None, "复核目录或决定不能是符号链接"
    dec = load_json(path, {})
    if not isinstance(dec, dict) or dec.get("status") != "approved":
        return None, f"找不到已 approved 的复核 {rid}"
    if dec.get("gate", "A") != "A":
        return None, "投卡审批要求闸门 A"
    binding = dec.get("binding")
    fields = ("group", "sig", "code_fp")
    if not isinstance(binding, dict) or binding.get("gate") != "A" or not all(
        isinstance(binding.get(k), str) and binding[k] for k in fields
    ):
        return None, "复核缺少闸门 A、实验组、参数或代码绑定，请重新提交绑定后的复核"
    return binding, "ok"


def check_review_approved(rid, expected):
    binding, msg = review_binding(rid)
    if binding is None:
        return False, msg
    if binding != expected:
        return False, "复核绑定与本次闸门 A 实验组、参数或代码指纹不符"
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
    binding, msg = review_binding(rid)
    if binding is None or binding["code_fp"] != code_fingerprint():
        print("拒绝：", msg if binding is None else "代码与复核时不符", file=sys.stderr)
        return 1
    with update_registry() as db:
        db["code_fp"] = binding["code_fp"]
        db["last_review"] = rid
        db["updated"] = time.strftime("%F %T")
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

    expected = {"gate": "A", "group": grp, "sig": sig, "code_fp": cur_fp}
    rev_ok, rev_msg = (False, "")
    if a.review:
        rev_ok, rev_msg = check_review_approved(a.review, expected)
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

    is_known_sig = bool(prev and prev.get("sig") == sig and prev.get("code_fp") and prev.get("review"))
    code_dirty = bool(prev and prev.get("code_fp") != cur_fp)

    if is_known_sig and not code_dirty and not a.review:
        approved, msg = check_review_approved(prev["review"], expected)
        if not approved:
            print(f"【硬门禁拦截】该组原复核已失效：{msg}，请重新提交复核", file=sys.stderr)
            return 3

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

    if a.dry:
        print(f"[dry] PASS safe_q: ssh {a.host} q add {a.name} {a.cards} {' '.join(raw_args)}")
        return 0
    # 无显式审批的补种复用已核实记录，不覆盖其他进程刚登记的组审批。
    if rev_ok:
        with update_registry() as db:
            at = time.strftime("%F %T")
            db["code_fp"] = cur_fp
            db.setdefault("groups", {})[grp] = {
                "sig": sig, "canon": canon, "code_fp": cur_fp, "review": a.review, "at": at,
            }
            db.setdefault("sigs", {})[sig] = {"group": grp, "canon": canon, "review": a.review, "at": at}

    # 实际执行远端 q add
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
    p_bind = sub.add_parser("binding")
    p_bind.add_argument("name")
    p_ap = sub.add_parser("approve-from-review")
    p_ap.add_argument("review_id")
    p_ad = sub.add_parser("add")
    p_ad.add_argument("host")
    p_ad.add_argument("name")
    p_ad.add_argument("cards", type=int)
    p_ad.add_argument("--review", default="")
    p_ad.add_argument("--dry", action="store_true")
    a, train_args = ap.parse_known_args()
    if a.cmd == "binding":
        args = train_args[1:] if train_args[:1] == ["--"] else train_args
        binding = current_binding(a.name, args)
        if not args or not binding["code_fp"]:
            ap.error("需要训练参数及可读取的 r0_peng Python 源文件")
        print(json.dumps(binding, ensure_ascii=False))
        return 0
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
