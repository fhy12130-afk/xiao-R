"""Shared AGY admission, usage ledger and weekly quota for agy-task and agentctl."""

import importlib.util
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


def _load_tunables():
    path = Path(__file__).resolve().parent / "xiaor_tunables.py"
    spec = importlib.util.spec_from_file_location("xiaor_tunables", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tunables = _load_tunables()
DEFAULTS = tunables.DEFAULTS["agy-task"]
LANES = ("batch", "interactive", "selftask", "xiaor-bg")
SKIP_STATUSES = ("cooldown", "rate_limited", "busy", "quota_low")
_CLEANUP_SEC = 5.0
_DEFAULT = object()


def prepare_prompt_files(prompt, cleanup):
    """Keep the legacy plain file and supply one user event for stream-json stdin."""
    event = {"event": "user", "message": {"role": "user", "content": prompt}}
    paths = {}
    for key, suffix, content in (
        ("AGY_PROMPT_FILE", ".txt", prompt),
        ("AGY_PROMPT_NDJSON_FILE", ".ndjson", json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"),
    ):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix="agy-prompt-", suffix=suffix, delete=False) as f:
            cleanup.callback(Path(f.name).unlink, missing_ok=True)
            f.write(content)
            paths[key] = f.name
    return paths


def env_number(name, default, *, invalid=_DEFAULT):
    """Read legacy non-tunable knobs without crashing during import or echoing their contents."""
    if name not in os.environ:
        return default
    try:
        value = type(default)(os.environ[name])
        if math.isfinite(value) and value >= 0 and (name != "AGY_WEEKLY_MIN_FRAC" or value <= 1):
            return value
    except (ValueError, OverflowError):
        pass
    print(f"warning: invalid {name}, using default", file=sys.stderr)
    return default if invalid is _DEFAULT else invalid


def load_agy_config(state_dir=None, *, deadline=None):
    cfg = tunables.load_config("agy-task", state_dir=state_dir or tunables.state_dir("agy-task"), deadline=deadline)
    limits = [lane_limits(cfg, lane) for lane in LANES]
    # A partial sum would silently cap lanes without a 5h limit.
    cfg["aggregate_max_5h"] = sum(pair[0] for pair in limits) if all(pair[0] > 0 for pair in limits) else 0
    cfg["aggregate_max_day"] = sum(pair[1] for pair in limits)
    return cfg


def lane_limits(cfg, lane):
    if lane == "xiaor_bg":
        lane = "xiaor-bg"
    if lane not in LANES:
        raise ValueError("invalid AGY lane")
    prefix = "" if lane == "batch" else lane.replace("-", "_") + "_"
    return cfg[prefix + "max_5h"], cfg[prefix + "max_day"]


def lane_of(rec):
    lane = rec.get("lane")
    if lane == "xiaor_bg":
        return "xiaor-bg"
    return lane if lane in LANES else "batch"


def read_usage_records(path, since_sec=None, now=None):
    now = time.time() if now is None else now
    records = []
    try:
        with tunables.open_state_file(path, "rb") as usage:
            for line in usage:
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, dict):
                        continue
                    ts = rec.get("ts")
                    if type(ts) not in (int, float) or not math.isfinite(ts):
                        continue
                    if since_sec is None or now - ts <= since_sec:
                        records.append(rec)
                except (ValueError, OverflowError, RecursionError):
                    continue
    except FileNotFoundError:
        pass
    return records


def _require_writable(stream):
    # An elevated process can open a 0400 file for writing. Reject it even then.
    if not os.fstat(stream.fileno()).st_mode & 0o200:
        raise tunables.ConfigError("read-only AGY accounting file")


def _check_writable(path, mode):
    try:
        with tunables.open_state_file(path, mode) as stream:
            _require_writable(stream)
    except FileNotFoundError:
        if mode != "r+":
            raise
    except (OSError, tunables.ConfigError):
        raise tunables.ConfigError("unwritable or unsafe AGY accounting file") from None


def check_cooldown_files(path):
    """Check the provider's lock and any existing cooldown without truncation."""
    _check_writable(Path(str(path) + ".lock"), "a")
    _check_writable(path, "r+")


def _check_accounting_files(state):
    _check_writable(state / "usage.jsonl.lock", "a")
    _check_writable(state / "usage.jsonl", "a+")
    check_cooldown_files(state / "cooldown.json")


def cleanup_deadline(deadline=None):
    """Bound finalization even when execution was unlimited or already timed out."""
    now = time.monotonic()
    limit = now + _CLEANUP_SEC
    return min(limit, deadline) if deadline is not None and deadline > now else limit


def append_usage(path, rec, *, deadline=None):
    path = Path(path)
    line = (json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8", errors="replace")
    if deadline is None:
        deadline = cleanup_deadline()
    with tunables.file_lock(path.with_suffix(".jsonl.lock"), private=False, deadline=deadline), \
            tunables.open_state_file(path, "a+") as f:
        _require_writable(f)
        fd = f.fileno()
        end = os.fstat(fd).st_size
        if end and os.pread(fd, 1, end - 1) != b"\n":
            line = b"\n" + line
        if os.write(fd, line) != len(line):
            raise OSError("incomplete AGY usage append")
        os.fsync(fd)


def _save_receipt(state, record, reason):
    # Neither the ledger lock nor the admission lock is required here.
    try:
        tunables.atomic_json(state / f".pending-usage-{record['admission_id']}.json", record)
    except (OSError, ValueError):
        print(f"warning: AGY {reason}，待记账记录保存失败，请检查状态目录", file=sys.stderr)
    else:
        print(f"warning: AGY {reason}，已保留待记账记录", file=sys.stderr)


def append_unreserved(path, rec, *, deadline=None):
    """Assign the ID before writing: even a failed fsync may leave a complete line."""
    record = {**rec, "admission_id": uuid.uuid4().hex}
    try:
        append_usage(path, record, deadline=cleanup_deadline(deadline))
    except (OSError, tunables.ConfigError) as exc:
        _save_receipt(Path(path).parent, record, "记账锁超时" if isinstance(exc, TimeoutError) else "记账失败")


def _chargeable(rec):
    return rec.get("engine") != "opencode" and rec.get("status") not in SKIP_STATUSES


def usage_counts(records, now=None):
    """Count completed runs. Active reservations are reported separately."""
    now = time.time() if now is None else now
    counts = {lane: [0, 0] for lane in LANES}
    for rec in records:
        if _chargeable(rec) and now - rec["ts"] <= 86400:
            pair = counts[lane_of(rec)]
            pair[1] += 1
            if now - rec["ts"] <= 18000:
                pair[0] += 1
    return counts


def recent_batch_errors(records, since):
    n = 0
    # Replayed records can be physically newer than the failures they predate.
    for _, rec in sorted(enumerate(records), key=lambda item: (item[1]["ts"], item[0]), reverse=True):
        if rec["ts"] <= since or lane_of(rec) != "batch" or not _chargeable(rec):
            continue
        if rec.get("status") in ("interrupted", "force_interrupted"):
            continue
        if rec.get("status") != "error":
            break
        n += 1
        if n >= 3:
            break
    return n


def _read_json(path):
    try:
        return tunables.read_state_json(path)
    except FileNotFoundError:
        return None


def cooldown_record(path):
    try:
        value = _read_json(path)
        if isinstance(value, dict) and type(value.get("until")) in (float, int):
            return value
    except (json.JSONDecodeError, UnicodeError):
        pass
    return {}


def parse_reset_seconds(err_text):
    m = re.search(r"Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", err_text or "", re.IGNORECASE)
    if m and any(m.groups()):
        h, mi, s = (int(part or 0) for part in m.groups())
        return max(120, min(h * 3600 + mi * 60 + s + 30, 6 * 3600))
    return 1800


def set_cooldown(path, model, err_text, *, deadline=None, min_seconds=0):
    until = time.time() + max(parse_reset_seconds(err_text), min_seconds)
    record = {"until": until, "until_str": time.strftime("%F %T", time.localtime(until)),
              "model": model, "reason": (err_text or "")[:240]}
    if deadline is None:
        deadline = cleanup_deadline()
    check_cooldown_files(path)
    with tunables.file_lock(Path(str(path) + ".lock"), private=False, deadline=deadline):
        old = cooldown_record(path)
        if old.get("until", 0) >= until:
            return old
        tunables.atomic_json(Path(path), record)
    return record


WEEKLY_MIN_FRAC = env_number("AGY_WEEKLY_MIN_FRAC", 0.01)
QUOTA_TTL_SEC = env_number("AGY_QUOTA_TTL_SEC", 600)
QUOTA_LOW_RECHECK_SEC = env_number("AGY_QUOTA_LOW_RECHECK_SEC", 3600)


def _kill_proc(proc):
    """start_new_session 保证 pgid == pid。组长可能先退出，必须检查整个组。"""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
        deadline = time.monotonic() + 1.5
        while True:
            proc.poll()  # 回收组长，避免单个僵尸进程让 killpg(0) 误报存活
            # macOS 在组长退出至 poll 回收之间可能短暂返回 EPERM，下一轮继续检查。
            with suppress(PermissionError):
                os.killpg(pgid, 0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.killpg(pgid, signal.SIGKILL)
                break
            time.sleep(min(remaining, 0.05))
    except ProcessLookupError:
        pass
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1)


def _parse_iso_ts(iso_str):
    if not iso_str:
        return 0.0
    try:
        s = iso_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return 0.0


def _fmt_local_ts(ts):
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _remaining(deadline):
    if deadline is None:
        return math.inf
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("AGY admission deadline exceeded")
    return remaining


def fetch_quota(path, agy_bin, *, deadline=None):
    """调用 0-token `agy usage --json` 采集真实订阅剩余周额度，仅对 Gemini 组触发保护，绝不碰 agy Claude 组。"""
    with subprocess.Popen(
        [agy_bin, "usage", "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    ) as p:
        try:
            stdout, _ = p.communicate(timeout=min(20, _remaining(deadline)))
        except BaseException:
            _kill_proc(p)
            raise
    if p.returncode != 0:
        raise RuntimeError("agy usage failed")
    raw = None
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                raw = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(raw, dict):
        raise TypeError("agy usage json parse failed")
    groups = ((raw.get("command") or {}).get("data") or {}).get("groups") or []
    buckets = {}
    for g in groups:
        for b in (g.get("buckets") or []):
            bid = b.get("id")
            if bid:
                buckets[bid] = b
    gw = buckets.get("gemini-weekly")
    if not gw or "remaining_fraction" not in gw:
        raise RuntimeError("gemini-weekly bucket missing in agy usage output")
    g5 = buckets.get("gemini-5h") or {}
    tpw = buckets.get("3p-weekly") or {}
    tp5 = buckets.get("3p-5h") or {}
    gw_frac = float(gw["remaining_fraction"])
    if not 0 <= gw_frac <= 1:
        raise ValueError("invalid quota")
    gw_reset_iso = gw.get("reset_time") or ""
    gw_reset_ts = _parse_iso_ts(gw_reset_iso)
    now = time.time()
    q = {
        "checked_ts": now,
        "checked_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "min_frac": WEEKLY_MIN_FRAC,
        "gemini_weekly_fraction": gw_frac,
        "gemini_weekly_pct": round(gw_frac * 100.0, 2),
        "gemini_weekly_reset_iso": gw_reset_iso,
        "gemini_weekly_reset_ts": gw_reset_ts,
        "gemini_weekly_reset_str": _fmt_local_ts(gw_reset_ts),
        "gemini_5h_fraction": float(g5.get("remaining_fraction", 1.0)),
        "gemini_5h_pct": round(float(g5.get("remaining_fraction", 1.0)) * 100.0, 1),
        "gemini_5h_reset_str": _fmt_local_ts(_parse_iso_ts(g5.get("reset_time") or "")),
        "claude_3p_weekly_pct": round(float(tpw.get("remaining_fraction", 0.0)) * 100.0, 1) if tpw else None,
        "claude_3p_5h_pct": round(float(tp5.get("remaining_fraction", 0.0)) * 100.0, 1) if tp5 else None,
        "quota_guard_active": gw_frac <= WEEKLY_MIN_FRAC,
    }
    tunables.atomic_json(path, q)
    return q


def _cached_quota(path, *, cached_only=False):
    try:
        cached = _read_json(path)
        if not isinstance(cached, dict):
            return {}
        for key in ("checked_ts", "gemini_weekly_reset_ts"):
            cached[key] = float(cached.get(key) or 0)
            if not math.isfinite(cached[key]):
                return {}
        if cached_only and "gemini_weekly_fraction" not in cached:
            return cached
        frac = float(cached["gemini_weekly_fraction"])
        if not 0 <= frac <= 1:
            return {}
        cached.update(min_frac=WEEKLY_MIN_FRAC, gemini_weekly_pct=round(frac * 100, 2),
                      quota_guard_active=frac <= WEEKLY_MIN_FRAC)
        return cached
    except tunables.ConfigError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}


def _quota_needs_fetch(cached, now):
    if not cached:
        return True
    age = now - cached["checked_ts"]
    reset = cached["gemini_weekly_reset_ts"]
    if cached["quota_guard_active"]:
        return bool((reset and now >= reset + 30) or age >= QUOTA_LOW_RECHECK_SEC)
    return age >= QUOTA_TTL_SEC


def get_quota(state, agy_bin, *, force=False, cached_only=False, deadline=None):
    """Quota refresh has its own lock. Never hold .admit.lock across network calls."""
    path = Path(state) / "quota.json"
    if cached_only:
        return _cached_quota(path, cached_only=True)
    if not force and os.environ.get("AGY_QUOTA_GUARD_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return {"disabled": True, "quota_guard_active": False, "min_frac": WEEKLY_MIN_FRAC}
    cached = _cached_quota(path)
    if not force and not _quota_needs_fetch(cached, time.time()):
        return cached
    with tunables.file_lock(path.with_suffix(".json.lock"), private=False, deadline=deadline):
        cached = _cached_quota(path)
        now = time.time()
        if not force and not _quota_needs_fetch(cached, now):
            return cached
        try:
            return fetch_quota(path, agy_bin, deadline=deadline)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError, AttributeError, OverflowError):
            _remaining(deadline)
            if cached and ((cached["quota_guard_active"] and now < cached["gemini_weekly_reset_ts"])
                           or now - cached["checked_ts"] < 3600):
                cached["stale_error"] = "agy usage failed"
                return cached
            return {"error": "agy usage failed", "quota_guard_active": False, "min_frac": WEEKLY_MIN_FRAC}


def quota_guard_message(q):
    if not q.get("quota_guard_active"):
        return ""
    pct = q["gemini_weekly_pct"]
    thr = round(q["min_frac"] * 100, 2)
    rst = q.get("gemini_weekly_reset_str") or "未知"
    return f"Gemini 周额度剩余 {pct:g}%（≤{thr:g}% 阈值，预计 {rst} 重置），全集群主动切换至备用通道"


def _proc_starttime(pid):
    """Field 22 after the final ')' delimiting the Linux process name."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return 0 if fields[0] in (b"Z", b"X") else int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _pid_alive(pid, starttime, ts, now):
    if type(pid) is not int or pid < 1:
        return False
    current = _proc_starttime(pid)
    if current == 0:
        return False
    if current is not None and starttime is not None:
        return str(current) == str(starttime)
    # No /proc identity (e.g. macOS). Never expire a one-hour task on age alone.
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except (ProcessLookupError, OverflowError):
        return False
    return now - ts < 86400


def _alive(info, now):
    return any(_pid_alive(info.get(prefix + "pid"), info.get(prefix + "starttime"), info.get("ts", now), now)
               for prefix in ("", "child_"))


def _inflight(state):
    saved = _read_json(state / "inflight.json")
    if saved is None:
        return {}
    if not isinstance(saved, dict) or not all(isinstance(info, dict) for info in saved.values()):
        raise tunables.ConfigError("invalid AGY inflight ledger")
    return saved


def _last_batch_start(state):
    # Legacy in-place updates sometimes left an empty file after a crash.
    try:
        ts = _read_json(state / ".last-batch-ts")
    except (json.JSONDecodeError, UnicodeError):
        return 0
    return ts if type(ts) in (int, float) and math.isfinite(ts) and ts > 0 else 0


def _protect_batch_start(state, started, now):
    tunables.atomic_json(state / ".last-batch-ts", max(_last_batch_start(state), started, now))


def _reconcile(state, now, *, deadline=None):
    """Under .admit.lock, replay unfinished appends exactly once by admission ID."""
    saved = _inflight(state)
    active, pending = {}, {}
    for token, info in saved.items():
        if "pending" in info:
            pending[token] = info["pending"]
        elif _alive(info, now):
            active[token] = info
        elif info.get("child_pid") or info.get("phase") == "launching":
            # A dead wrapper can no longer confirm whether Popen succeeded.
            # Charge once even if it died before persisting the child identity.
            pending[token] = {"admission_id": token, "lane": lane_of(info), "ts": now, "status": "interrupted"}
            if not info.get("child_pid"):
                pending[token]["launch_unconfirmed"] = True
                if lane_of(info) == "batch":
                    # Recovery time is a conservative upper bound on the start.
                    _protect_batch_start(state, info.get("launch_started_at", now), now)
    # A wrapper can publish a receipt and exit while we hold .admit.lock.
    # Check after liveness so the actual result supersedes a presumed interruption.
    receipts = []
    for path in state.glob(".pending-usage-*.json"):
        token = path.stem.removeprefix(".pending-usage-")
        if re.fullmatch("[0-9a-f]{32}", token):
            pending[token] = tunables.read_state_json(path)
            active.pop(token, None)
            receipts.append(path)
    for token, rec in pending.items():
        if (not isinstance(rec, dict) or rec.get("admission_id") != token
                or type(rec.get("ts")) not in (int, float) or not math.isfinite(rec["ts"])):
            raise tunables.ConfigError("invalid pending AGY record")
    path = state / "usage.jsonl"
    records = read_usage_records(path, None if pending else 86400, now)
    if pending:
        if deadline is None:
            deadline = cleanup_deadline()
        # A previous append may have reached the file before fsync or cleanup failed.
        recorded = {r["admission_id"] for r in records if isinstance(r.get("admission_id"), str)}
        for token, rec in list(pending.items()):
            if token in recorded:
                del pending[token]
                continue
            records.append(rec)
            try:
                append_usage(path, rec, deadline=deadline)
            except (OSError, ValueError):
                continue  # Remains durable and counted until the ledger is writable.
            del pending[token]
        records = sorted((r for r in records if now - r["ts"] <= 86400), key=lambda r: r["ts"])
    updated = {**active, **{token: {"pending": rec} for token, rec in pending.items()}}
    if receipts or updated != saved:
        tunables.atomic_json(state / "inflight.json", updated)
    for path in receipts:
        path.unlink()
    return records, active, len(pending)


def _snapshot(state, cfg, now, *, deadline=None):
    records, active, pending = _reconcile(state, now, deadline=deadline)
    counts = usage_counts(records, now)
    by_lane = dict.fromkeys(LANES, 0)
    for info in active.values():
        by_lane[lane_of(info)] += 1
    remaining = max(0, _last_batch_start(state) + cfg["batch_pacing_sec"] - now)
    stats = {"inflight_by_lane": by_lane, "pending_usage_count": pending, "batch_pacing_remaining_sec": remaining,
             "aggregate_5h": sum(pair[0] for pair in counts.values()),
             "aggregate_24h": sum(pair[1] for pair in counts.values())}
    for lane, (c5, c24) in counts.items():
        prefix = "last" if lane == "batch" else lane.replace("-", "_")
        stats[prefix + "_5h"] = c5
        stats[prefix + "_24h"] = c24
    return records, active, counts, stats


def status(state):
    state = Path(state)
    deadline = cleanup_deadline()
    with tunables.file_lock(state / ".admit.lock", deadline=deadline):
        cfg = load_agy_config(state, deadline=deadline)
        records, _, _, stats = _snapshot(state, cfg, time.time(), deadline=deadline)
        return {**cfg, **stats}, [r for r in records if r.get("status") not in SKIP_STATUSES]


def _interrupted(ticket, interrupt):
    if interrupt and (reason := interrupt()):
        ticket.status, ticket.message = reason
        return True
    return False


def _reserve_once(state, lane, model, ticket, warned, deadline, *, launching, interrupt=None):
    with tunables.file_lock(state / ".admit.lock", deadline=deadline):
        # A cancellation during either lock wait takes precedence over fallback.
        if _interrupted(ticket, interrupt):
            return
        cfg = load_agy_config(state, deadline=deadline)
        for warning in cfg["tunables"]["warnings"]:
            if warning not in warned:
                print(f"warning: {warning}", file=sys.stderr)
                warned.add(warning)
        # A quota refusal may itself launch OpenCode, which shares this ledger.
        _check_accounting_files(state)
        if ticket.quota and ticket.quota.get("quota_guard_active"):
            ticket.status, ticket.message = "quota_low", quota_guard_message(ticket.quota)
            return
        now = time.time()
        records, active, counts, stats = _snapshot(state, cfg, now, deadline=deadline)
        _remaining(deadline)
        cd = cooldown_record(state / "cooldown.json")
        if (cd.get("until", 0) <= now and lane == "batch"
                and recent_batch_errors(records, cd.get("until", 0)) >= 3):
            cd = set_cooldown(state / "cooldown.json", model, "连续 3 次异常，自动熔断冷却 30 分钟",
                              deadline=deadline)
        if cd.get("until", 0) > now:
            ticket.status = "cooldown"
            ticket.message = f"冷却至 {cd.get('until_str', '?')}：{cd.get('reason', '')[:120]}"
            return
        n = stats["inflight_by_lane"][lane]
        c5, c24 = counts[lane]
        for scope, used5, used24, cap5, capd in (
            (lane, c5 + n, c24 + n, *lane_limits(cfg, lane)),
            ("aggregate", stats["aggregate_5h"] + len(active), stats["aggregate_24h"] + len(active),
             cfg["aggregate_max_5h"], cfg["aggregate_max_day"]),
        ):
            if (cap5 > 0 and used5 >= cap5) or (capd > 0 and used24 >= capd):
                ticket.status = "rate_limited"
                limit5 = "不限" if cap5 == 0 else cap5
                ticket.message = f"本地配额上限（{scope}）：5h {used5}/{limit5}，24h {used24}/{capd}"
                return
        wait = stats["batch_pacing_remaining_sec"] if lane == "batch" else 0
        if not wait:
            if stats["pending_usage_count"]:
                raise tunables.ConfigError("AGY usage recovery incomplete")
            # Reading live settings and replaying receipts can also wait on locks.
            if _interrupted(ticket, interrupt):
                return
            _remaining(deadline)
            ticket.started = time.time()
            token = uuid.uuid4().hex
            active[token] = {"pid": os.getpid(), "starttime": _proc_starttime(os.getpid()),
                             "ts": ticket.started, "lane": lane}
            if launching:
                active[token].update(phase="launching", launch_started_at=ticket.started)
            tunables.atomic_json(state / "inflight.json", active)
            # The fsync itself can take time. Undo a cancelled reservation
            # under the same lock before anyone can observe it as launching.
            if _interrupted(ticket, interrupt):
                del active[token]
                tunables.atomic_json(state / "inflight.json", active)
                return
            ticket.token = token
        return wait


def _start_child(state, lane, ticket, launch, deadline):
    """For batch, publish pacing before releasing the caller's launch lock."""
    _remaining(deadline)
    # A raising SIGTERM handler can lose the child between fork and Popen's
    # return. Defer it only around launch, without passing a blocked mask to exec.
    terminated = False

    def defer_term(_signum, _frame):
        nonlocal terminated
        terminated = True

    defer = threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) != signal.SIG_IGN
    if defer:
        previous = signal.signal(signal.SIGTERM, defer_term)
    try:
        ticket.process = launch()
        ticket.launched = True
    finally:
        if defer:
            signal.signal(signal.SIGTERM, previous)
    if terminated:
        _kill_proc(ticket.process)
        raise SystemExit(128 + signal.SIGTERM)
    _remaining(deadline)
    started = time.time()
    child = ticket.process.pid
    identity = _proc_starttime(child)
    ticket.handoff_deadline = cleanup_deadline(deadline)
    with tunables.file_lock(state / ".admit.lock", deadline=ticket.handoff_deadline):
        saved = _inflight(state)
        if lane == "batch":
            tunables.atomic_json(state / ".last-batch-ts", started)
        saved[ticket.token].update(phase="running", child_pid=child, child_starttime=identity, ts=started)
        tunables.atomic_json(state / "inflight.json", saved)
    ticket.started = started
    ticket.handoff_deadline = None
    _remaining(deadline)


def _reserve(state, lane, model, agy_bin, ticket, interrupt, launch, deadline):
    warned = set()
    _remaining(deadline)
    if model.startswith("gemini-"):
        ticket.quota = get_quota(state, agy_bin, deadline=deadline)
    while True:
        _remaining(deadline)
        if _interrupted(ticket, interrupt):
            return
        # Serialize only the batch recheck and launch. Other lanes and status can
        # still use .admit.lock while Popen starts, and neither lock spans a sleep.
        with tunables.file_lock(state / ".batch-launch.lock", deadline=deadline) if lane == "batch" else nullcontext():
            try:
                wait = _reserve_once(state, lane, model, ticket, warned, deadline,
                                     launching=launch is not None, interrupt=interrupt)
                if not wait:
                    if ticket.token and launch is not None and not _interrupted(ticket, interrupt):
                        _start_child(state, lane, ticket, launch, deadline)
                    return
            except (SystemExit, KeyboardInterrupt, TimeoutError) as exc:
                # Preserve pacing if a raising handler interrupted Popen before
                # it returned a PID. A known pre-launch timeout costs no slot.
                if (lane == "batch" and ticket.token and launch is not None
                        and (ticket.launched or not isinstance(exc, TimeoutError))):
                    _protect_batch_start(state, ticket.started, time.time())
                raise
        # Recheck quotas, cooldown and live settings on waking. Other lanes never wait here.
        if wait >= _remaining(deadline):
            raise TimeoutError("batch pacing exceeds remaining time")
        time.sleep(min(wait, 1.0))
        if ticket.quota and not ticket.quota.get("disabled"):
            # Honor newer evidence while queued without polling the provider every second.
            latest = _cached_quota(state / "quota.json")
            if latest.get("checked_ts", 0) > ticket.quota.get("checked_ts", 0):
                ticket.quota = latest


def _finish(state, ticket, deadline):
    charge = ticket.launched or ticket.status not in ("timeout", "interrupted", "force_interrupted")
    if charge:
        # Capture completion time before any lock wait, including on timeout.
        record = ticket.record
        record["admission_id"] = ticket.token
        record.setdefault("ts", time.time())
        record.setdefault("seconds", round(record["ts"] - ticket.started, 1))
    with tunables.file_lock(state / ".admit.lock", deadline=deadline):
        saved = _inflight(state)
        if charge:
            # Persist the handoff first. Even a crash between the append and
            # clearing this entry is recoverable by matching admission_id.
            saved[ticket.token] = {"pending": record}
            tunables.atomic_json(state / "inflight.json", saved)
            try:
                append_usage(state / "usage.jsonl", record, deadline=deadline)
            except TimeoutError:
                print("warning: AGY 收尾锁超时，已保留待记账记录", file=sys.stderr)
                return
        saved.pop(ticket.token, None)
        tunables.atomic_json(state / "inflight.json", saved)


@contextmanager
def admit(state, lane, model, name, tier, agy_bin, *, interrupt=None, launch=None, deadline=None):
    """Pass only Popen as launch, after all preparation. Release and charge in one lock."""
    if lane == "xiaor_bg":
        lane = "xiaor-bg"
    if lane not in LANES:
        raise ValueError("invalid AGY lane")
    state = Path(state)
    ticket = SimpleNamespace(status="", message="", token=None, quota=None, process=None, launched=False, handoff_deadline=None,
                             record={"name": name, "model": model, "lane": lane, "tier": tier, "status": "error"})
    try:
        try:
            _reserve(state, lane, model, agy_bin, ticket, interrupt, launch, deadline)
        except TimeoutError:
            if ticket.launched:
                _kill_proc(ticket.process)
                ticket.record["status"] = "timeout"
                ticket.status, ticket.message = "timeout", "AGY 启动登记超时"
            else:
                ticket.status, ticket.message = "timeout", "AGY 排队超出任务总时限"
        yield ticket
    except (SystemExit, KeyboardInterrupt):
        ticket.record["status"] = "interrupted"
        raise
    finally:
        # A signal or failed timestamp write can interrupt the handoff to the caller.
        if ticket.process is not None and ticket.process.poll() is None:
            with suppress(OSError):
                _kill_proc(ticket.process)
        if ticket.token:
            try:
                _finish(state, ticket, ticket.handoff_deadline or cleanup_deadline(deadline))
            except TimeoutError:
                if "admission_id" in ticket.record:
                    _save_receipt(state, ticket.record, "收尾锁超时")
