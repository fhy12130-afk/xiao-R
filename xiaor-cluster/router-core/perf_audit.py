"""Zero-token performance & efficiency audit for Xiaor's self-evolution loop.

Scans recent agy-task usage.jsonl and WeChat latency logs to catch slowdowns,
thinking-token blowups, prompt bloat, excessive multi-step thrashing, timeout
spikes, and slow worker runs automatically — then submits deduplicated evolution
proposals to router/evolve/inbox/ so the nightly evolver fixes latency
regressions before they annoy the owner.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import statistics
import time
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_WINDOW_HOURS = 24.0
TIMEOUT_STATUSES = frozenset({"timeout", "stalled", "loop"})

# Fast-path module names that must stay snappy (never drift into slow thinking loops).
FAST_MODULES = frozenset({
    "router-chat",
    "router-chat-hop2",
    "router-chat-synth",
    "router-inbox",
    "router-brief",
    "xiaor-briefing",
    "xiaor-patrol",
    "xiaor-selfheal",
    "memory-flush",
})

INTERACTIVE_CHAT_HOPS = ("router-chat", "router-chat-hop2", "router-chat-synth")
CHAT_GUARD = "严禁降级主对话模型（必须保持 gemini-4-neon-xhigh）或移除首跳 live_state / 会话快照"


def _fast_chat_sample(row):
    """Keep legacy logs without a model, but never benchmark deep calls as helium."""
    model = str(row.get("model") or "").lower()
    return "neon" not in model and "carbon" not in model


MODULE_OWNERS: dict[str, list[str]] = {
    "router-chat": ["alwayson.py"],
    "router-chat-hop2": ["alwayson.py"],
    "router-chat-synth": ["alwayson.py"],
    "router-inbox": ["alwayson.py", "inbox_review.py"],
    "router-brief": ["alwayson.py"],
    "xiaor-briefing": ["patrol.py"],
    "xiaor-patrol": ["patrol.py"],
    "xiaor-selfheal": ["patrol.py"],
    "memory-flush": ["memory_daily.py"],
}


def _finite_nonneg(val) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return None
        return f if (math.isfinite(f) and f >= 0.0) else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except (ValueError, OverflowError):
            return None
        return f if (math.isfinite(f) and f >= 0.0) else None
    return None


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * pct)))
    return float(ordered[idx])


def _parse_record_epoch(rec: dict, tz: dt.tzinfo | None = None) -> float | None:
    ts = rec.get("ts")
    if ts is not None:
        return _finite_nonneg(ts)
    tstr = rec.get("time")
    if not isinstance(tstr, str) or len(tstr) < 19:
        return None
    try:
        parsed = dt.datetime.strptime(tstr[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    # Legacy logs without Unix `ts` were formatted with host local datetime.now();
    # parse in host local time unless an explicit tz override was provided by a caller.
    if tz is not None:
        return parsed.replace(tzinfo=tz).timestamp()
    return parsed.timestamp()


def _read_jsonl_window(
    path: Path,
    since_ts: float,
    now_ts: float,
    *,
    tz: dt.tzinfo | None = None,
) -> tuple[list[dict], int]:
    if not path.is_file():
        return [], 0
    rows: list[dict] = []
    invalid = 0
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    invalid += 1
                    continue
                if not isinstance(rec, dict):
                    invalid += 1
                    continue
                epoch = _parse_record_epoch(rec, tz=tz)
                if epoch is None:
                    invalid += 1
                    continue
                if not (since_ts <= epoch <= now_ts + 300.0):
                    continue
                rec = dict(rec)
                rec["_epoch"] = epoch
                rows.append(rec)
    except OSError:
        return [], invalid
    return rows, invalid


def _sample_prompt_bytes(records: list[dict], *, limit: int = 20) -> list[int]:
    sizes: list[int] = []
    for rec in records[-limit:]:
        pb = _finite_nonneg(rec.get("prompt_bytes"))
        if pb is not None and pb > 0:
            sizes.append(int(pb))
            continue
        log_pref = rec.get("log")
        if isinstance(log_pref, str) and log_pref:
            pfile = Path(log_pref + ".prompt.txt")
            try:
                if pfile.is_file():
                    sizes.append(pfile.stat().st_size)
            except OSError:
                continue
    return sizes


def _extract_wechat_e2e_samples(
    wechat_log_path: Path | None,
    since_ts: float,
    now_ts: float,
    *,
    tz: dt.tzinfo | None = None,
) -> tuple[list[float], int]:
    if wechat_log_path is None or not wechat_log_path.is_file():
        return [], 0
    # Look back slightly before since_ts so queued/start records pair with done events inside window.
    raw_rows, invalid = _read_jsonl_window(wechat_log_path, since_ts - 7200.0, now_ts, tz=tz)
    queued_ts: dict[str, float] = {}
    start_waited: dict[str, float] = {}
    e2e_secs: list[float] = []

    for rec in raw_rows:
        ev = rec.get("event")
        mid = str(rec.get("id") or "").strip()
        epoch = rec["_epoch"]
        if ev == "queued" and mid:
            queued_ts.setdefault(mid, epoch)
        elif ev == "start" and mid:
            w = _finite_nonneg(rec.get("waited"))
            if w is not None:
                start_waited[mid] = w
        elif ev == "done" and epoch >= since_ts:
            explicit = _finite_nonneg(rec.get("e2e_seconds"))
            if explicit is not None:
                e2e_secs.append(explicit)
                continue
            if mid and mid in queued_ts and epoch >= queued_ts[mid]:
                e2e_secs.append(round(epoch - queued_ts[mid], 1))
                continue
            proc_s = _finite_nonneg(rec.get("seconds"))
            if proc_s is not None:
                if mid and mid in start_waited:
                    e2e_secs.append(round(start_waited[mid] + proc_s, 1))
                else:
                    e2e_secs.append(proc_s)
            else:
                invalid += 1
    return e2e_secs, invalid


def analyze_performance(
    usage_path: Path,
    wechat_log_path: Path | None = None,
    *,
    now: float | None = None,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    tz: dt.tzinfo | None = None,
) -> dict:
    """Analyze last `window_hours` of agy-task & wechat logs and return structured findings."""
    now_ts = float(now if now is not None else time.time())
    since_ts = now_ts - max(1.0, float(window_hours)) * 3600.0

    all_usage, invalid_samples = _read_jsonl_window(usage_path, since_ts, now_ts, tz=tz)
    wx_secs, wx_invalid = _extract_wechat_e2e_samples(wechat_log_path, since_ts, now_ts, tz=tz)
    invalid_samples += wx_invalid

    ok_by_name: dict[str, list[dict]] = defaultdict(list)
    timeouts_by_name: dict[str, list[dict]] = defaultdict(list)
    errors_by_name: dict[str, list[dict]] = defaultdict(list)
    ok_total = 0
    timeout_total = 0

    for rec in all_usage:
        name = str(rec.get("name") or "unknown")
        status = str(rec.get("status") or "").strip().lower()
        sec = _finite_nonneg(rec.get("seconds"))
        if status == "ok":
            if sec is None:
                invalid_samples += 1
                continue
            rec = dict(rec)
            rec["_seconds"] = sec
            ok_by_name[name].append(rec)
            ok_total += 1
        elif status in TIMEOUT_STATUSES:
            timeouts_by_name[name].append(rec)
            timeout_total += 1
        elif status and status not in ("cooldown", "rate_limited", "busy", "quota_low", "interrupted", "force_interrupted"):
            errors_by_name[name].append(rec)

    findings: list[dict] = []

    # 1. WeChat end-to-end latency regression (includes queueing, debounce, retries)
    if len(wx_secs) >= 3:
        wx_med = statistics.median(wx_secs)
        wx_p90 = _percentile(wx_secs, 0.9)
        if wx_med > 150.0 or wx_p90 > 300.0:
            findings.append({
                "code": "wechat_e2e_slow",
                "severity": "high",
                "propose": True,
                "modules": ["alwayson.py", "router_core.py"],
                "title": f"优化微信端到端回复延迟（近24h 中位 {wx_med:.1f}s / P90 {wx_p90:.1f}s）",
                "summary": f"微信 {len(wx_secs)} 次端到端回复中位 {wx_med:.1f}s、P90 {wx_p90:.1f}s（阈值 150s/300s）",
                "detail": (
                    f"近 {int(window_hours)}h 微信共 {len(wx_secs)} 轮端到端回复（含排队/防抖/重投），中位 {wx_med:.1f}s、"
                    f"P90 {wx_p90:.1f}s、最慢 {max(wx_secs):.1f}s。请检查 alwayson.py 与 router_core.py 的上下文拼装体积、"
                    "多跳(hop2/synth)触发条件、队列串行阻塞与防抖参数，压低交互延迟。"
                ),
            })

    # 2. Timeout / stall / loop spikes on any fast or interactive module (exclude deep selftask lane from interactive hops)
    for mod in sorted(FAST_MODULES):
        t_rows = timeouts_by_name.get(mod, [])
        if mod in INTERACTIVE_CHAT_HOPS:
            t_rows = [r for r in t_rows if str(r.get("lane") or "interactive") != "selftask"]
        if len(t_rows) >= 2:
            t_secs = [s for s in (_finite_nonneg(r.get("seconds")) for r in t_rows) if s is not None]
            t_med = statistics.median(t_secs) if t_secs else 0.0
            statuses = sorted({str(r.get("status") or "timeout") for r in t_rows})
            owners = list(MODULE_OWNERS.get(mod, ["alwayson.py"]))
            findings.append({
                "code": f"module_timeouts_{mod.replace('-', '_')}",
                "severity": "high",
                "propose": True,
                "modules": owners,
                "title": f"排查 {mod} 频繁超时/卡死（近24h {len(t_rows)} 次 {', '.join(statuses)}）",
                "summary": f"{mod} 近24h 出现 {len(t_rows)} 次 {'/'.join(statuses)}（中位 {t_med:.1f}s）",
                "detail": (
                    f"模块 {mod} 近 {int(window_hours)}h 出现 {len(t_rows)} 次异常中止（状态：{', '.join(statuses)}，"
                    f"中位耗时 {t_med:.1f}s）。请检查 {', '.join(owners)} 的工具调用链、超时参数与 Prompt 长度，"
                    "避免静默超时拖慢响应或丢失回复。"
                ),
            })

    # 3. router-chat step thrashing, latency, thinking bloat, and prompt bloat (interactive lane only)
    chat_rows = [r for r in ok_by_name.get("router-chat", []) if str(r.get("lane") or "interactive") != "selftask"]
    if len(chat_rows) >= 3:
        chat_secs = [r["_seconds"] for r in chat_rows]
        chat_med = statistics.median(chat_secs)
        chat_p90 = _percentile(chat_secs, 0.9)
        fast_secs = [r["_seconds"] for r in chat_rows if _fast_chat_sample(r)]
        fast_med = statistics.median(fast_secs) if fast_secs else 0.0
        fast_p90 = _percentile(fast_secs, 0.9)
        chat_thks: list[float] = []
        for r in chat_rows:
            usage = r.get("usage")
            if isinstance(usage, dict) and "thinking_tokens" in usage and usage.get("thinking_tokens") is not None:
                val = _finite_nonneg(usage.get("thinking_tokens"))
                if val is None:
                    invalid_samples += 1
                elif _fast_chat_sample(r):
                    chat_thks.append(val)
        chat_avg_thk = statistics.mean(chat_thks) if chat_thks else 0.0
        heavy_steps = []
        for r in chat_rows:
            st_val = _finite_nonneg(r.get("steps"))
            if st_val is None and r.get("steps") is not None:
                invalid_samples += 1
            elif st_val is not None and st_val >= 7:
                heavy_steps.append(r)
        if len(heavy_steps) >= 2:
            findings.append({
                "code": "router_chat_step_thrashing",
                "severity": "high",
                "propose": True,
                "modules": ["alwayson.py"],
                "title": f"减少小r聊天多轮串行工具试探（近24h {len(heavy_steps)} 次 ≥7 步）",
                "summary": f"router-chat 出现 {len(heavy_steps)} 次 ≥7 步串行调用（中位 {chat_med:.1f}s）",
                "detail": (
                    f"近 {int(window_hours)}h router-chat 共 {len(chat_rows)} 次，其中 {len(heavy_steps)} 次超过 7 步 LLM 往返，"
                    f"中位 {chat_med:.1f}s、P90 {chat_p90:.1f}s。请核查 alwayson.py 预注入上下文与快捷查询引导，"
                    "减少重复读文件或拆碎命令的多轮往返。"
                ),
            })
        elif len(fast_secs) >= 3 and (fast_med > 45.0 or fast_p90 > 95.0):
            findings.append({
                "code": "router_chat_slow",
                "severity": "high",
                "propose": True,
                "modules": ["alwayson.py"],
                "title": f"优化 router-chat 快速档耗时（中位 {fast_med:.1f}s / P90 {fast_p90:.1f}s）",
                "summary": f"router-chat 快速档 {len(fast_secs)} 次中位 {fast_med:.1f}s、P90 {fast_p90:.1f}s",
                "detail": (
                    f"近 {int(window_hours)}h router-chat 快速档 {len(fast_secs)} 次中位 {fast_med:.1f}s、P90 {fast_p90:.1f}s、"
                    f"最慢 {max(fast_secs):.1f}s。请检查 alwayson.py 的 Prompt 体积与 hop 链路。"
                ),
            })
        elif len(fast_secs) >= 3 and chat_avg_thk > 3500.0:
            findings.append({
                "code": "router_chat_thinking_bloat",
                "severity": "high",
                "propose": True,
                "modules": ["alwayson.py"],
                "title": f"压低 router-chat 首跳思考开销（均 {chat_avg_thk:.0f} thinking tokens）",
                "summary": f"router-chat 快速档 {len(chat_thks)} 次首跳均思考 {chat_avg_thk:.0f} tok（阈值 3500）",
                "detail": (
                    f"近 {int(window_hours)}h router-chat 快速档 {len(chat_thks)} 次首跳平均 thinking_tokens={chat_avg_thk:.0f}，"
                    "请检查快速档调用中是否重复检索工具或重复注入相同内容。"
                ),
            })

        p_sizes = _sample_prompt_bytes(chat_rows, limit=15)
        if p_sizes:
            avg_kb = statistics.mean(p_sizes) / 1024.0
            if avg_kb > 56.0:
                findings.append({
                    "code": "router_chat_prompt_bloat",
                    "severity": "medium",
                    "propose": True,
                    "modules": ["router_core.py", "alwayson.py"],
                    "title": f"瘦身小r聊天 Prompt（近24h 均值 {avg_kb:.1f} KB）",
                    "summary": f"router-chat Prompt 均值 {avg_kb:.1f} KB（阈值 56 KB）",
                    "detail": (
                        f"抽样 {len(p_sizes)} 次 router-chat Prompt 均值 {avg_kb:.1f} KB（最大 {max(p_sizes)/1024:.1f} KB）。"
                        "请检查 router_core.py 与 alwayson.py 中共享记忆目录、画像、历史消息与工具说明的截断上限。"
                    ),
                })

    # 4. Subsequent interactive chat hops (hop2 / synth) regression check
    for hop_mod in ("router-chat-hop2", "router-chat-synth"):
        rows = [r for r in ok_by_name.get(hop_mod, [])
                if str(r.get("lane") or "interactive") != "selftask" and _fast_chat_sample(r)]
        if len(rows) < 2:
            continue
        secs = [r["_seconds"] for r in rows]
        thks: list[float] = []
        for r in rows:
            usage = r.get("usage")
            if isinstance(usage, dict) and "thinking_tokens" in usage and usage.get("thinking_tokens") is not None:
                val = _finite_nonneg(usage.get("thinking_tokens"))
                if val is None:
                    invalid_samples += 1
                else:
                    thks.append(val)
        med_s = statistics.median(secs)
        p90_s = _percentile(secs, 0.9)
        avg_thk = statistics.mean(thks) if thks else 0.0
        models_used = sorted({str(r.get("model") or "?") for r in rows})
        if med_s > 40.0 or p90_s > 85.0 or avg_thk > 3000.0:
            findings.append({
                "code": f"{hop_mod.replace('-', '_')}_slow",
                "severity": "high",
                "propose": True,
                "modules": ["alwayson.py"],
                "title": f"优化交互后续跳 {hop_mod} 延迟（中位 {med_s:.1f}s / 思考 {avg_thk:.0f} tok）",
                "summary": f"{hop_mod}({','.join(models_used)}) {len(rows)} 次中位 {med_s:.1f}s、P90 {p90_s:.1f}s，均思考 {avg_thk:.0f} tok",
                "detail": (
                    f"交互后续跳 {hop_mod} 近 {int(window_hours)}h 共 {len(rows)} 次（模型：{', '.join(models_used)}），"
                    f"中位 {med_s:.1f}s、P90 {p90_s:.1f}s、平均 thinking_tokens={avg_thk:.0f}。"
                    "请检查 alwayson.py 的工具回执是否重复回传，避免第二跳/汇总跳拖慢回复。"
                ),
            })

    # 5. Fast background module latency or thinking-token blowup
    for mod in sorted(FAST_MODULES - set(INTERACTIVE_CHAT_HOPS)):
        rows = ok_by_name.get(mod, [])
        if len(rows) < 2:
            continue
        secs = [r["_seconds"] for r in rows]
        thks = []
        for r in rows:
            usage = r.get("usage")
            if isinstance(usage, dict) and "thinking_tokens" in usage and usage.get("thinking_tokens") is not None:
                val = _finite_nonneg(usage.get("thinking_tokens"))
                if val is None:
                    invalid_samples += 1
                else:
                    thks.append(val)
        med_s = statistics.median(secs)
        avg_thk = statistics.mean(thks) if thks else 0.0
        models_used = sorted({str(r.get("model") or "?") for r in rows})
        if med_s > 45.0 or avg_thk > 3500.0:
            owners = list(MODULE_OWNERS.get(mod, ["alwayson.py"]))
            findings.append({
                "code": f"fast_module_slow_{mod.replace('-', '_')}",
                "severity": "high",
                "propose": True,
                "modules": owners,
                "title": f"优化快速模块 {mod} 延迟与思考开销（中位 {med_s:.1f}s / 思考 {avg_thk:.0f} tok）",
                "summary": f"{mod}({','.join(models_used)}) {len(rows)} 次中位 {med_s:.1f}s，均思考 {avg_thk:.0f} tok",
                "detail": (
                    f"快速模块 {mod} 近 {int(window_hours)}h 共运行 {len(rows)} 次（模型：{', '.join(models_used)}），"
                    f"中位耗时 {med_s:.1f}s、最慢 {max(secs):.1f}s、平均 thinking_tokens={avg_thk:.0f}。"
                    f"请检查 {', '.join(owners)} 的模型档位、Prompt 长度与输出约束，确保快速档稳定在低延迟模型（如 helium）。"
                ),
            })

    # 6. Heavy worker chronic slowness (report-only; external workers not auto-edited by evolver)
    for name, rows in sorted(ok_by_name.items()):
        if not name.startswith("agentctl:"):
            continue
        secs = [r["_seconds"] for r in rows]
        over_20m = [s for s in secs if s >= 1200.0]
        if len(over_20m) >= 2 or (len(rows) >= 3 and statistics.median(secs) >= 900.0):
            findings.append({
                "code": f"worker_slow_{name.split(':', 1)[1].replace('-', '_')}",
                "severity": "medium",
                "propose": False,
                "modules": ["patrol.py"],
                "title": f"Worker {name} 运行偏慢（{len(rows)} 次，中位 {statistics.median(secs)/60:.1f}m，≥20m 共 {len(over_20m)} 次）",
                "summary": f"[PERF-WORKER] {name} 近24h {len(rows)} 次，中位 {statistics.median(secs)/60:.1f}m，最慢 {max(secs)/60:.1f}m",
                "detail": (
                    f"{name} 近 {int(window_hours)}h 共 {len(rows)} 次，中位 {statistics.median(secs)/60:.1f} 分钟，"
                    f"其中 {len(over_20m)} 次超过 20 分钟。建议核查该 worker 的模型分级、开工读文件轮次与下游工具并发。"
                ),
            })

    for finding in findings:
        if finding["code"].startswith(("wechat_e2e_", "router_chat_", "module_timeouts_router_chat")):
            finding["detail"] += CHAT_GUARD + "。"

    return {
        "window_hours": window_hours,
        "usage_count": ok_total,
        "timeout_count": timeout_total,
        "invalid_samples": invalid_samples,
        "wechat_count": len(wx_secs),
        "wechat_median_s": round(statistics.median(wx_secs), 1) if wx_secs else None,
        "chat_median_s": round(statistics.median([r["_seconds"] for r in chat_rows]), 1) if chat_rows else None,
        "findings": findings,
    }


def _resolve_audit_tz(home: Path):
    try:
        import evolve_client
        policy = evolve_client._policy(home)
        zone = (policy.get("publish_window") or {}).get("timezone")
        if zone:
            return ZoneInfo(zone)
    except Exception:
        pass
    try:
        import xiaor_config as xc
        return xc.get_tz()
    except Exception:
        return dt.datetime.now().astimezone().tzinfo


def _resolve_wechat_log_path(home: Path) -> Path:
    try:
        import xiaor_config as xc
        cfg = xc.load_config()
        if home.resolve() == xc.xiaor_home().resolve():
            return xc.resolve_path(cfg, "router_logs_dir", "router/logs") / "wechat.log"
    except (ImportError, OSError, KeyError, ValueError):
        pass
    return home / "router/logs/wechat.log"


def run_nightly_perf_audit(
    root: Path,
    *,
    usage_path: Path | None = None,
    wechat_log_path: Path | None = None,
    dry: bool = False,
    now: float | None = None,
) -> dict:
    """Run 24h performance audit and submit deduplicated evolution proposals for core regressions."""
    import evolve_client

    home = Path(root)
    audit_tz = _resolve_audit_tz(home)
    u_path = usage_path or Path(os.path.expanduser("~/.local/state/agy-task/usage.jsonl"))
    w_path = wechat_log_path or _resolve_wechat_log_path(home)
    # Pass tz=None so legacy local-time strings without `ts` use host local timezone rather than shifting under UTC host + Shanghai policy.
    report = analyze_performance(u_path, w_path, now=now, tz=None)
    core_dir = home / "router/core"
    now_dt = dt.datetime.fromtimestamp(now, tz=audit_tz) if now is not None else dt.datetime.now(audit_tz)
    today = now_dt.strftime("%Y-%m-%d")

    extra_stats = []
    if report["timeout_count"]:
        extra_stats.append(f"超时/卡死 {report['timeout_count']} 次")
    if report["invalid_samples"]:
        extra_stats.append(f"跳过异常样本 {report['invalid_samples']} 条")
    lines = [
        f"近 24h 性能自检：agy 成功 {report['usage_count']} 次"
        + (f"（{'，'.join(extra_stats)}）" if extra_stats else "")
        + (f"，router-chat 中位 {report['chat_median_s']}s" if report["chat_median_s"] is not None else "")
        + (f"，微信端到端中位 {report['wechat_median_s']}s（{report['wechat_count']} 轮）"
           if report["wechat_median_s"] is not None else "")
        + f"，检出 {len(report['findings'])} 项效率异常"
    ]
    submitted: list[dict] = []

    for f in report["findings"]:
        lines.append(f"性能 · {f['summary']}")
        if not f.get("propose") or dry:
            continue
        raw_mods = f.get("modules") or [f.get("module") or "alwayson.py"]
        mods = [str(m) for m in raw_mods if isinstance(m, str) and (core_dir / m).is_file()]
        if not mods:
            mods = ["alwayson.py"]
        sig = hashlib.sha256(f["code"].encode("utf-8")).hexdigest()[:12]
        mod_list_str = "、".join(mods)
        prop = evolve_client.submit_proposal(
            home,
            title=f["title"],
            source=f"dream-nightly/perf/{today}/{sig}",
            expected=f["detail"] + "（纯代码与默认配置优化，不依赖写入运行态日志。）",
            modules=mods,
            acceptance=(
                f"1) 在 {mod_list_str} 落地针对「{f['code']}」的性能优化并遵守上述约束；"
                "2) 在 tests/ 补充可离线复现与防回归的单元测试且全量通过，不破坏现有行为。"
            ),
            dedupe_key=f"perf:{f['code']}",
        )
        submitted.append({"code": f["code"], **prop})
        if prop.get("existing"):
            lines.append(f"性能提案沿用 {prop['id']}")
        elif prop.get("ok"):
            lines.append(f"性能提案 {prop['id']}")
        else:
            lines.append(f"性能提案未提交：{prop.get('error', '未知原因')}")

    report["lines"] = lines
    report["submitted"] = submitted
    return report
