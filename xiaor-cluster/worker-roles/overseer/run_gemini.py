#!/usr/bin/env python3
"""overseer Gemini 模块（2026-12-02 重构，取代旧 Claude 1_patrol / 2_summary）。

原则（Anthropic Always-on Pre-Check + 只读分析 + 确定性落盘）：
  - patrol（每 2 小时）：纯 Python 先做硬检查（GPU、在线 AutoDL 队列、真死锁、近 1h 连续失败）。
    完全健康则 0 token 直接静默结束；有疑似异常才唤醒 agy-task (fast / carbon-medium) 判读，
    再由 Python 执行白名单动作（清真死锁、追加 overseer.md、必要时写 2_summary.next）。
  - summary（每 12 小时，或被 patrol 提前触发）：采集全集群快照，调用 agy-task (deep / neon-high)
    按固定 7 节生成 SUMMARY.md，Python 原子写盘、保存 reports/ 快照、确有新事项才 wmsg 给 router。

用法：
  python3 run_gemini.py patrol [--dry] [--force]
  python3 run_gemini.py summary [--dry] [--force]
"""
import argparse, datetime, glob, json, os, re, shutil, sqlite3, stat, subprocess, sys, tempfile, time
from pathlib import Path

BOARD = "/data/agents/board"
WORKERS_DIR = "/data/agents/workers"
OVERSEER = f"{WORKERS_DIR}/overseer"
SCHED = f"{OVERSEER}/sched"
REPORTS = f"{OVERSEER}/tree/reports"
USAGE_PY = f"{OVERSEER}/tree/tools/usage.py"
GPU_METER = "/data/gpu_meter/gpu_meter.py"
REVIEW_GATE = f"{WORKERS_DIR}/ml-train/tree/roles/review_gate.py"
AGY_TASK = os.path.expanduser("~/opt/bin/agy-task")
WMSG = os.path.expanduser("~/opt/bin/wmsg")

PATROL_SCHEMA = {
    "type": "object",
    "properties": {
        "has_alert": {"type": "boolean"},
        "deadlocks_to_clean": {"type": "array", "items": {"type": "string"}},
        "wake_summary": {"type": "boolean"},
        "wake_reason": {"type": "string"},
        "board_line": {"type": "string"},
        "notify_worker": {"type": "string"},
        "notify_text": {"type": "string"},
    },
    "required": ["has_alert", "deadlocks_to_clean", "wake_summary", "wake_reason", "board_line", "notify_worker", "notify_text"],
}

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "changed": {"type": "boolean"},
        "headline": {"type": "string"},
        "summary_md": {"type": "string"},
        "board_line": {"type": "string"},
        "router_notice": {"type": "string"},
    },
    "required": ["changed", "headline", "summary_md", "board_line", "router_notice"],
}


def sh(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
    except subprocess.TimeoutExpired:
        return "(命令超时)"


def tail(path, n=30, max_chars=5000):
    try:
        return "".join(open(path, encoding="utf-8", errors="replace").readlines()[-n:])[-max_chars:]
    except OSError:
        return "(无)"


def head(path, n=60, max_chars=6000):
    try:
        return "".join(open(path, encoding="utf-8", errors="replace").readlines()[:n])[:max_chars]
    except OSError:
        return "(无)"


def ignore_note():
    default = "已在本地配置中标记为计划离线或停用的设备，以及 overseer.md 最近一轮已报过且情况未变的问题，都不算新异常。"
    override = os.environ.get("XIAOR_OVERSEER_IGNORE_NOTE", "").strip()
    if override:
        return override
    home = os.environ.get("XIAOR_HOME") or os.environ.get("AGENTS") or "/data/agents"
    # 与巡检核心共用 YAML 加载器，包括无 PyYAML 部署的 fallback。
    for core in (Path(__file__).resolve().parents[2] / "router-core", Path(home) / "router/core"):
        if (core / "xiaor_config.py").is_file():
            if str(core) not in sys.path:
                sys.path.insert(0, str(core))
            from xiaor_config import load_config
            settings = load_config().get("overseer")
            note = settings.get("ignore_note") if isinstance(settings, dict) else None
            return note.strip() if isinstance(note, str) and note.strip() else default
    return default


def lock_generation(path):
    def identity(p):
        st = p.lstat()
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_uid)

    lock = Path(path)
    st = lock.lstat()
    if stat.S_ISREG(st.st_mode):
        entries = []
    elif stat.S_ISDIR(st.st_mode):
        entries = [(child.name, identity(child)) for child in sorted(lock.iterdir())]
    else:
        raise ValueError("unexpected lock type")
    return identity(lock), entries


def active_job_targets():
    """检查 /data/agents/jobs 里当前确实活着的进程及其 target/prompt。"""
    live = []
    jdir = "/data/agents/jobs"
    for j in os.listdir(jdir):
        d = f"{jdir}/{j}"
        if os.path.exists(f"{d}/exit"):
            continue
        try:
            pid = int(open(f"{d}/pid").read().strip())
            os.kill(pid, 0)
            meta = json.load(open(f"{d}/meta.json"))
            prompt = open(f"{d}/prompt.txt", encoding="utf-8").read(200)
            live.append((j, pid, meta.get("target", ""), prompt))
        except Exception:
            continue
    return live


def find_deadlocks():
    """找出存在超过 30 分钟且没有对应活进程的 *.lock 目录/文件。"""
    now = time.time()
    live = active_job_targets()
    dead = []
    for p in sorted(glob.glob(f"{WORKERS_DIR}/*/sched/*.lock")):
        try:
            generation = lock_generation(p)
            age_min = (now - generation[0][2] / 1e9) / 60
        except (ValueError, OSError):
            continue
        if age_min < 30:
            continue
        worker = Path(p).relative_to(WORKERS_DIR).parts[0]
        role = os.path.basename(p).replace(".lock", "")
        if role in ("1_patrol", "2_summary") and worker == "overseer":
            continue
        alive = any(t == worker and (role in pr or not pr) for _, _, t, pr in live)
        if not alive:
            dead.append({"path": p, "worker": worker, "role": role, "age_min": round(age_min),
                         "generation": generation})
    return dead


def parse_online_autodl(gpu_report):
    """从 gpu_meter 报告里找出近窗内在线的 AutoDL 主机及是否高空闲。"""
    online = []
    idle_alerts = []
    for line in gpu_report.splitlines():
        if not line.startswith("|"):
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) < 4:
            continue
        host = cols[0].split()[0].split("/")[0]
        if not host.startswith("autodl"):
            continue
        if "离线" in line and ("100%" in line or "—" in cols[1] or "0%" in cols[1]):
            continue
        online.append(host)
        # 检查空闲百分比是否 > 15%
        m = re.search(r"\((\d+)%\)", cols[4] if len(cols) > 4 else "")
        if m and int(m.group(1)) > 15:
            idle_alerts.append(f"{host}: {line}")
    return sorted(set(online)), idle_alerts


def probe_autodl_queues(hosts):
    out = {}
    for h in hosts:
        out[h] = sh(f"timeout 20 ssh -o ConnectTimeout=6 -o BatchMode=yes {h} 'if command -v q >/dev/null 2>&1; then q ls; elif [ -x /root/r0/autodl/q.sh ]; then /root/r0/autodl/q.sh ls; fi'", timeout=25)
    return out


def check_recent_failures(usage_txt):
    fails = []
    for line in usage_txt.splitlines():
        if not line.startswith("|") or "worker" in line or "---" in line:
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) >= 7 and cols[6].isdigit() and int(cols[6]) >= 2:
            fails.append(line)
    return fails




def find_stalled_oneshots(live=None):
    """找出 20 分钟~48 小时内启动但已无活进程、且无同名 .at/.done 的 *.started 断档任务。"""
    now = time.time()
    if live is None:
        live = active_job_targets()
    stalled = []
    for p in sorted(glob.glob(f"{WORKERS_DIR}/*/sched/oneshot/*.started")):
        try:
            age_min = (now - os.path.getmtime(p)) / 60
        except OSError:
            continue
        if age_min < 20 or age_min > 48 * 60:
            continue
        base = p[:-len(".started")]
        if os.path.exists(base + ".at") or os.path.exists(base + ".done"):
            continue
        parts = p.split("/")
        worker = parts[4]
        role = os.path.basename(base)
        alive = any(t == worker and (role in pr or not pr) for _, _, t, pr in live)
        if not alive:
            stalled.append({"path": p, "worker": worker, "role": role, "age_min": round(age_min)})
    return stalled


def find_stale_inbox_msgs():
    """找出近 24h 内投递但超过 45 分钟未被读走的 worker 跨信箱消息。"""
    now = time.time()
    stale = []
    for p in sorted(glob.glob(f"{WORKERS_DIR}/*/mailbox/inbox/*.msg")):
        parts = p.split("/")
        worker = parts[4]
        if not os.path.isfile(f"{WORKERS_DIR}/{worker}/worker.env"):
            continue
        try:
            age_min = (now - os.path.getmtime(p)) / 60
        except OSError:
            continue
        if age_min < 45 or age_min > 24 * 60:
            continue
        try:
            preview = open(p, encoding="utf-8", errors="replace").read(140).strip().replace("\n", " ")
        except OSError:
            preview = ""
        stale.append({"worker": worker, "file": os.path.basename(p), "age_min": round(age_min), "preview": preview})
    return stale


def check_router_wechat_delivery():
    """检查小r微信主动推送是否处于连续失败未恢复状态。"""
    out = sh('journalctl --user -u fhy-router-inbox --since "12 hours ago" -o short-unix --no-pager', timeout=15)
    last_deliv = None
    for line in out.splitlines():
        m = re.match(r"^(\d+(?:\.\d+)?)\s+.*inbox delivery\s+(\S+)\s+(sent|failed|outbox)", line)
        if m:
            last_deliv = (float(m.group(1)), m.group(2), m.group(3))
    if not last_deliv or last_deliv[2] != "failed":
        return None
    fail_ts, batch_id, _ = last_deliv
    latest_ok_ts = 0.0
    for lf in sorted(glob.glob(os.path.expanduser("~/.weclaw/logs/20*.jsonl")))[-3:]:
        try:
            for l in open(lf, encoding="utf-8", errors="replace"):
                if not l.strip():
                    continue
                obj = json.loads(l)
                ts_s = obj.get("ts")
                if ts_s:
                    t = datetime.datetime.fromisoformat(ts_s).timestamp()
                    if t > latest_ok_ts:
                        latest_ok_ts = t
        except Exception:
            continue
    if latest_ok_ts > fail_ts:
        return None
    detail = ""
    try:
        con = sqlite3.connect("/data/agents/router/core/state/router.sqlite")
        row = con.execute("SELECT state, sends, detail FROM inbox_batch WHERE id=?", (batch_id,)).fetchone()
        con.close()
        if row:
            detail = f"state={row[0]} sends={row[1]} detail={row[2]}"
    except Exception:
        pass
    return {
        "batch_id": batch_id,
        "failed_at": time.strftime("%m-%d %H:%M", time.localtime(fail_ts)),
        "last_ok_at": time.strftime("%m-%d %H:%M", time.localtime(latest_ok_ts)) if latest_ok_ts else "未知",
        "detail": detail,
    }


def run_patrol(dry=False, force=False):
    gpu_1h = sh(f"python3 {GPU_METER} report --hours 1", timeout=25)
    online_autodl, idle_alerts = parse_online_autodl(gpu_1h)
    queues = probe_autodl_queues(online_autodl)
    live_jobs = active_job_targets()
    deadlocks = find_deadlocks()
    stalled_oneshots = find_stalled_oneshots(live_jobs)
    stale_inbox = find_stale_inbox_msgs()
    wechat_fail = check_router_wechat_delivery()
    usage_1h = sh(f"python3 {USAGE_PY} --hours 1", timeout=15)
    fail_lines = check_recent_failures(usage_1h)
    hb = head(f"{BOARD}/HEARTBEAT.md", 35, 3000)

    queue_alerts = []
    for h, q in queues.items():
        if "超时" in q or "Connection" in q or "refused" in q or "pending: 0" in q.lower():
            queue_alerts.append(f"{h}: {q[:200]}")

    suspects = bool(
        deadlocks or stalled_oneshots or stale_inbox or wechat_fail
        or idle_alerts or queue_alerts or fail_lines or "可能卡住" in hb
    )
    if not suspects and not force:
        print(f"[overseer-patrol] clean (online_autodl={online_autodl}, 0 token)")
        return 0

    snap = "\n\n".join([
        f"当前时间：{time.strftime('%Y-%m-%d %H:%M')}",
        f"=== 疑似死锁（>30min 且无活进程）===\n{json.dumps(deadlocks, ensure_ascii=False)}",
        f"=== 疑似断档一次性任务（.started 20min~48h 无活进程且无新 .at/.done）===\n{json.dumps(stalled_oneshots, ensure_ascii=False)}",
        f"=== 跨 worker 信箱未读积压（45min~24h）===\n{json.dumps(stale_inbox, ensure_ascii=False)}",
        f"=== 小r微信主动推送连续失败（未恢复）===\n{json.dumps(wechat_fail, ensure_ascii=False)}",
        f"=== gpu_meter 近 1h ===\n{gpu_1h[:4000]}",
        f"=== 在线 AutoDL 队列 ({online_autodl}) ===\n" + "\n".join(f"[{h}]\n{q[:800]}" for h, q in queues.items()),
        f"=== LIVE-STATE.md（全集群六维实时快照）===\n{head(f'{BOARD}/LIVE-STATE.md', 80, 5000)}",
        f"=== HEARTBEAT.md ===\n{hb}",
        f"=== 近 1h 会话用量 ===\n{usage_1h[:3000]}",
        f"=== board/overseer.md 最近 10 条 ===\n{tail(f'{BOARD}/overseer.md', 10, 2500)}",
        f"=== board/ml-train.md 最近 8 条 ===\n{tail(f'{BOARD}/ml-train.md', 8, 2500)}",
    ])
    prompt = (
        "你是全集群巡查员（overseer patrol，Gemini 只读模块）。\n"
        "核实下面的系统采集快照，只关心真正的异常：在线 AutoDL 卡空/runner 挂/队列空、真死锁、一次性任务(.started)断档夭折、跨 worker 信箱积压无人读、小r微信主动推送失败未恢复、会话连续失败≥2、卡住。\n"
        "若小r微信推送失败（多为超 24h 会话窗过期），仅记看板提醒用户发一句微信激活，不要再往 router 发 wmsg。\n"
        f"注意：{ignore_note()}\n"
        "deadlocks_to_clean 只能从『疑似死锁』列表里挑确实该删的路径；没有填 []。\n"
        "仅对新出现或恶化的严重异常（AutoDL 挂/卡空/连续失败）才设 wake_summary=true。\n"
        "board_line 只填简短中文正文（不要自带日期、角色前缀或开头短横线）；notify_worker/notify_text 仅当确需发消息给 ml-train/hpc-ops/router 时填，否则留空，未填时禁止在 board_line 声称「已提醒 xxx」。全部中文。\n\n" + snap
    )
    with tempfile.TemporaryDirectory(prefix="ov-patrol-") as td:
        sp = f"{td}/schema.json"
        json.dump(PATROL_SCHEMA, open(sp, "w"), ensure_ascii=False)
        p = subprocess.run([AGY_TASK, "--name", "overseer-patrol", "--tier", "fast", "--no-tools", "--cwd", td,
                            "--schema", sp, "--timeout", "420"],
                           input=prompt, capture_output=True, text=True)
        try:
            res = json.loads(p.stdout.strip().splitlines()[-1])
        except Exception:
            print("[overseer-patrol] agy-task 解析失败", p.stdout[-200:], file=sys.stderr)
            return 1
        if not res.get("ok"):
            print("[overseer-patrol] 未成功:", res.get("status"), res.get("error"), file=sys.stderr)
            return 0
        d = res["data"]
        if dry:
            print("[dry] patrol:", json.dumps(d, ensure_ascii=False, indent=2))
            return 0

        # 确定性白名单动作
        allowed_dead = {x["path"]: x for x in deadlocks}
        cleaned = []
        for lp in d.get("deadlocks_to_clean") or []:
            item = allowed_dead.get(lp)
            if not item:
                continue
            if any(t == item["worker"] and (item["role"] in pr or not pr)
                   for _, _, t, pr in active_job_targets()):
                continue
            try:
                if lock_generation(lp) != item["generation"]:
                    continue
                if os.path.isdir(lp):
                    shutil.rmtree(lp)
                else:
                    os.remove(lp)
                cleaned.append(lp)
            except (ValueError, OSError) as e:
                print(f"[overseer-patrol] 跳过锁 {lp}: {e}", file=sys.stderr)

        if d.get("has_alert") or cleaned:
            line = re.sub(r"^(?:-\s*)?(?:20\d\d-)?\d\d-\d\d\s+\d\d:\d\d[^：:]*[：:]\s*", "", (d.get("board_line") or "").strip()) or f"清理死锁 {cleaned}"
            if cleaned and "死锁" not in line:
                line += f"（已清死锁：{', '.join(os.path.basename(x) for x in cleaned)}）"
            with open(f"{BOARD}/overseer.md", "a", encoding="utf-8") as f:
                f.write(f"- {time.strftime('%m-%d %H:%M')}（overseer/patrol-Gemini）：{line}\n")
        if d.get("notify_worker") in ("ml-train", "hpc-ops", "router") and d.get("notify_text"):
            subprocess.run([WMSG, "send", "overseer", d["notify_worker"], d["notify_text"]], capture_output=True, timeout=20)
        if d.get("wake_summary"):
            with open(f"{SCHED}/2_summary.next", "w", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M')} patrol触发：{d.get('wake_reason','发现异常')}\n")
        print(f"[overseer-patrol] done alert={d.get('has_alert')} cleaned={len(cleaned)} wake={d.get('wake_summary')} ({res.get('seconds')}s)")
    return 0


def run_summary(dry=False, force=False):
    gpu_6h = sh(f"python3 {GPU_METER} report --hours 6", timeout=30)
    online_autodl, _ = parse_online_autodl(gpu_6h)
    queues = probe_autodl_queues(online_autodl)
    usage_24h = sh(f"python3 {USAGE_PY} --hours 24", timeout=20)
    rev_list = sh(f"python3 {REVIEW_GATE} --list", timeout=15)

    snap = "\n\n".join([
        f"当前时间：{time.strftime('%Y-%m-%d %H:%M')}",
        f"=== 上一版 SUMMARY.md ===\n{head(f'{BOARD}/SUMMARY.md', 120, 8000)}",
        f"=== LIVE-STATE.md（全集群六维实时快照）===\n{head(f'{BOARD}/LIVE-STATE.md', 100, 6000)}",
        f"=== board/INDEX.md ===\n{head(f'{BOARD}/INDEX.md', 40, 2000)}",
        f"=== board/OPEN-DECISIONS.md（单一待决基线）===\n{head(f'{BOARD}/OPEN-DECISIONS.md', 80, 4500)}",
        f"=== board/hpc-ops.md 头部总表（前 50 行）===\n{head(f'{BOARD}/hpc-ops.md', 50, 5000)}",
        f"=== board/hpc-ops.md 最近 15 条 ===\n{tail(f'{BOARD}/hpc-ops.md', 15, 4000)}",
        f"=== board/ml-train.md 最近 18 条 ===\n{tail(f'{BOARD}/ml-train.md', 18, 5000)}",
        f"=== ml-train results/r0_summary.md 最近 25 行 ===\n{tail(f'{WORKERS_DIR}/ml-train/tree/results/r0_summary.md', 25, 4500)}",
        f"=== ml-train results/gemini_health.md ===\n{head(f'{WORKERS_DIR}/ml-train/tree/results/gemini_health.md', 40, 3000)}",
        f"=== ml-train 复核闸门（review_gate --list）===\n{rev_list or '(无)'}",
        f"=== board/overseer.md 最近 12 条 ===\n{tail(f'{BOARD}/overseer.md', 12, 3000)}",
        f"=== 在线 AutoDL 实时队列 ({online_autodl}) ===\n" + "\n".join(f"[{h}]\n{q[:700]}" for h, q in queues.items()),
        f"=== 算力（gpu_meter report --hours 6）===\n{gpu_6h[:5000]}",
        f"=== 花费与三路用量（usage.py --hours 24）===\n{usage_24h[:4500]}",
    ])
    prompt = (
        "你是全集群总结员（overseer 2_summary，Gemini 只读模块）。\n"
        "请基于以下真实采集快照，整页重写 `/data/agents/board/SUMMARY.md`，严格遵守以下要求（全部中文，严禁编造数字）：\n"
        "标题格式：`# 全集群总结（overseer/Gemini，YYYY-MM-DD HH:MM）`，严格保留 7 节且控制在一屏半：\n"
        "## 1. 一句话现状（时间 + 最要紧的一件事，先说有没有卡在浪费钱）\n"
        "## 2. 各 worker（Markdown 表格：worker | 在做什么 | 进度 | 最近产出 | 问题；附两句实时对账：q ls 与看板是否一致）\n"
        "## 3. 算力（近 6h 在线机器利用率与空闲；在线 AutoDL 空闲>10% 标 🔴；已停租离线的一句带过）\n"
        "## 4. 花费与三路分工（Claude 报价合计、Codex 执行次数/tokens、Gemini agy-task 次数/tokens、失败情况）\n"
        "## 5. 结果（ml-train 摘两三句带种子数、hpc-ops 摘归档/算完工况；有复核闸门分歧或体检高风险一并点出）\n"
        "## 6. 待用户决定（汇总各处待决编号列表，标来源和挂了多久；已解决的划掉或删去）\n"
        "## 7. 本轮动作（本轮记录，没动写无）\n\n"
        "输出 JSON：\n"
        "- changed：与上一版 SUMMARY 相比，是否有新的结果、算力变化或待决变更（强制刷新可为 true）；\n"
        "- headline：一句话现状；\n"
        "- summary_md：完整的 SUMMARY.md Markdown 正文；\n"
        "- board_line：追加到 board/overseer.md 的一行纯正文简述（不要自带日期或角色前缀）；\n"
        "- router_notice：仅当有**新增待用户拍板事项**或**严重故障**时填一句话（供 wmsg 发给小r），否则留空字符串 \"\"。\n\n" + snap
    )
    with tempfile.TemporaryDirectory(prefix="ov-sum-") as td:
        sp = f"{td}/schema.json"
        json.dump(SUMMARY_SCHEMA, open(sp, "w"), ensure_ascii=False)
        p = subprocess.run([AGY_TASK, "--name", "overseer-summary", "--tier", "deep", "--no-tools", "--cwd", td,
                            "--schema", sp, "--timeout", "600"],
                           input=prompt, capture_output=True, text=True)
        try:
            res = json.loads(p.stdout.strip().splitlines()[-1])
        except Exception:
            print("[overseer-summary] agy-task 解析失败", p.stdout[-200:], file=sys.stderr)
            return 1
        if not res.get("ok"):
            print("[overseer-summary] 未成功:", res.get("status"), res.get("error"), file=sys.stderr)
            return 0
        d = res["data"]
        if dry:
            print("[dry] summary changed=", d.get("changed"), "router_notice=", repr(d.get("router_notice")))
            print(d.get("summary_md", "")[:2200])
            return 0
        if not d.get("changed") and not force:
            print(f"[overseer-summary] no change ({res.get('seconds')}s)")
            return 0

        os.makedirs(REPORTS, exist_ok=True)
        md = d["summary_md"].strip() + "\n"
        tmp = f"{BOARD}/SUMMARY.md.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(md)
        os.replace(tmp, f"{BOARD}/SUMMARY.md")
        snap_file = f"{REPORTS}/SUMMARY-{time.strftime('%Y%m%d-%H%M')}.md"
        shutil.copy2(f"{BOARD}/SUMMARY.md", snap_file)
        if d.get("board_line"):
            bl = re.sub(r"^(?:-\s*)?(?:20\d\d-)?\d\d-\d\d\s+\d\d:\d\d[^：:]*[：:]\s*", "", d['board_line'].strip())
            with open(f"{BOARD}/overseer.md", "a", encoding="utf-8") as f:
                f.write(f"- {time.strftime('%m-%d %H:%M')}（overseer/summary-Gemini）：{bl}\n")
        if d.get("router_notice"):
            subprocess.run([WMSG, "send", "overseer", "router",
                            f"{d['router_notice']}（详见 board/SUMMARY.md）"],
                           capture_output=True, timeout=20)
        # 重置 .next
        with open(f"{SCHED}/2_summary.next", "w", encoding="utf-8") as f:
            f.write("none 保底 12 h\n")
        print(f"[overseer-summary] updated SUMMARY.md ({res.get('seconds')}s, notice={bool(d.get('router_notice'))})")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["patrol", "summary"])
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    return run_patrol(dry=a.dry, force=a.force) if a.mode == "patrol" else run_summary(dry=a.dry, force=a.force)


if __name__ == "__main__":
    sys.exit(main())
