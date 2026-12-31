"""Owner controls and file-based handoff to the evolution supervisor."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import xiaor_config as xc

DEFAULT_FLAGS = {
    "frozen": False, "frozen_at": "", "frozen_reason": "",
    "blind": False, "blind_at": "", "blind_reason": "",
}


def _now():
    return datetime.now().astimezone()


def _data(home, *parts):
    """Writable data directories must never redirect into a release or protected/."""
    path = Path(home).resolve().joinpath("router", *parts)
    if path.resolve() != path:
        raise ValueError(f"数据路径包含软链或越界路径：{path.name}")
    return path


def _json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _rows(path):
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except FileNotFoundError:
        return


def _atomic_bytes(path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _atomic(path, content):
    _atomic_bytes(path, content.encode("utf-8"))


def _dump(path, data):
    _atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def _lock(home, *, shared=False):
    directory = _data(home, "evolve")
    directory.mkdir(parents=True, exist_ok=True)
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    fd = os.open(directory / ".evolve.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDONLY, 0o600)
    try:
        fcntl.flock(fd, mode)
        # Older publishers and alert clients flock the directory inode. Take it
        # second so these installations can share the transition to .evolve.lock.
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(dir_fd, mode)
            yield
        finally:
            os.close(dir_fd)
    finally:
        os.close(fd)


def _release(directory):
    entry = Path(directory)
    directory = entry.resolve()
    try:
        meta = _json(directory / ".release_meta.json", {})
        if isinstance(meta, dict):
            value = meta.get("sha") or meta.get("release") or meta.get("commit")
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value.strip()):
                return value.strip()
    except (OSError, ValueError):
        pass
    if directory.parent.name == "releases" and (not entry.is_symlink() or directory.is_dir()):
        return directory.name
    if entry.name in ("current", "lkg") and entry.is_symlink() and directory.is_dir():
        return directory.name
    return None


def write_heartbeat(state_dir, source="router_core", release_dir=None):
    state_dir = Path(state_dir)
    router = state_dir.parent if state_dir.parent.name == "router" else xc.xiaor_home() / "router"
    if release_dir is not None and Path(release_dir).parent.name == "router":
        router = Path(release_dir).parent
    # A running process may have been launched before current switched.
    # Prefer its pinned directory; use current for installations with a plain core.
    release = _release(release_dir) if release_dir is not None else None
    if not release and (router / "current").is_symlink():
        release = _release(router / "current")
    if not release and release_dir is None:
        release = _release(router / "core")
    now = _now()
    data = {"ts": now.timestamp(), "iso": now.isoformat(), "release": release or "core",
            "source": source, "pid": os.getpid()}
    _dump(state_dir / "heartbeat.json", data)
    return data


def read_flags(home):
    with _lock(home, shared=True):
        return _read_flags_unlocked(home)


@contextmanager
def sensing_allowed(home):
    """Hold the flags snapshot until the sensor observation has been committed."""
    with _lock(home, shared=True):
        try:
            allowed = _read_flags_unlocked(home)["blind"] is False
        except (OSError, ValueError):
            allowed = False
        yield allowed


def _read_flags_unlocked(home):
    values = _json(_data(home, "evolve", "flags.json"), {})
    if isinstance(values, dict):
        return {**DEFAULT_FLAGS, **values}
    raise ValueError("flags.json 需为对象")


def update_flag(home, key, val, reason=""):
    if key not in ("frozen", "blind") or not isinstance(val, bool):
        raise ValueError("未知开关或无效状态")
    with _lock(home):
        flags = _read_flags_unlocked(home)
        flags[key] = val
        flags[f"{key}_at"] = _now().isoformat() if val else ""
        flags[f"{key}_reason"] = str(reason).strip() if val else ""
        _dump(_data(home, "evolve", "flags.json"), flags)
    return flags


def _append_failures(path, rows):
    """Caller holds the evolve lock."""
    with path.open("a", encoding="utf-8") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise ValueError("拒绝追加到硬链文件")
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def record_failure(home, source, summary, detail=""):
    now = _now()
    row = {"ts": now.timestamp(), "iso": now.isoformat(), "source": source,
           "summary": summary, "detail": detail}
    with _lock(home):
        _append_failures(_data(home, "evolve", "failures.jsonl"), [row])
    return row


def record_daily_failures(home, source, findings):
    """Log each finding once per rolling day, even across overlapping patrols."""
    pending = {item["fingerprint"]: item for item in findings}
    if not pending:
        return
    with _lock(home):
        path = _data(home, "evolve", "failures.jsonl")
        now = _now()
        cutoff = now.timestamp() - 86400
        for row in _rows(path):
            key = row.get("fingerprint")
            if (row.get("source") == source and isinstance(key, str)
                    and isinstance(row.get("ts"), (int, float)) and row["ts"] > cutoff):
                pending.pop(key, None)
        if pending:
            _append_failures(path, (
                {"ts": now.timestamp(), "iso": now.isoformat(), "source": source,
                 "fingerprint": key, "summary": item["summary"], "detail": item["detail"]}
                for key, item in pending.items()
            ))


def _document(meta, title, sections):
    # JSON scalars on individual YAML frontmatter lines survive punctuation/newlines.
    front = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in meta.items())
    body = "\n\n".join(f"## {caption}\n\n{value}" for caption, value in sections)
    return f"---\n{front}\n---\n\n# {title}\n\n{body}\n"


def _render(value):
    if isinstance(value, (list, tuple)):
        return "\n".join("- " + _render(x) for x in value)
    if isinstance(value, dict):
        return "\n".join(f"{k}：{_render(v)}" for k, v in value.items())
    return str(value or "").strip()


def _new_id(directory, title, now):
    slug = re.sub(r"[^a-z0-9_-]+", "-", title.lower()).strip("-_")[:40]
    if not slug:
        slug = hashlib.sha256(title.encode()).hexdigest()[:10]
    # The runner sorts filenames. Keep same-second reviews ahead of later performance proposals.
    base = f"{now:%Y%m%d-%H%M%S-%f}-{slug}"
    proposal_id = base
    suffix = 1
    while (directory / (proposal_id + ".md")).exists():
        suffix += 1
        proposal_id = f"{base}-{suffix}"
    return proposal_id


def _policy(home):
    protected = Path(home) / "router/protected"
    policy = _json(protected / "policy.json", None)
    return policy if policy is not None else _json(protected / "policy.default.json", {})


def _normalize_module(home, module):
    """Normalize home-prefixed or router/current|core/<file> module references to clean relative paths.
    Never unwraps protected paths, releases/, lkg/, core-repo/, settings, or out-of-home absolute paths.
    """
    raw = str(module or "").strip()
    if not raw:
        return raw
    root_prefix = Path(home).resolve().as_posix().rstrip("/") + "/"
    raw = raw.removeprefix(root_prefix)
    for prefix in ("router/current/", "router/core/", "current/", "core/"):
        if raw.startswith(prefix):
            leaf = raw[len(prefix):]
            if (re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:py|sh|md|json|yaml|yml)", leaf)
                    and leaf not in (".release_meta.json", "agy-router-settings.json")):
                return leaf
    return raw


def _protected_module(home, module, policy):
    path = Path(module)
    if (not path.parts or path.is_absolute() or path.as_posix() != module or not re.fullmatch(r"[\w./-]+", module)
            or module.startswith("-")
            or any(part in ("..", ".git", "protected") for part in path.parts)):
        return True
    names = {"router/protected", "router/releases", "router/current", "router/lkg", "router/core-repo",
             "router/agy-router-settings.json", "router/tunables", "workers/evolver", "worker-roles/evolver", "router/evolve",
             "router/state", ".release_meta.json", "worktrees", *policy.get("protected_paths", ())}
    root = Path(home).resolve()
    blocked = [root / name for name in names]
    # Review both installed paths and their source bundle equivalents, as in the static gate.
    relative = Path(module.removeprefix("xiaor-cluster/"))
    for candidate in {root / path, root / "router" / path, root / relative, root / "router" / relative}:
        if any(candidate.is_relative_to(base) or candidate.resolve().is_relative_to(base.resolve())
               for base in blocked):
            return True
    return False


def _proposal_text(value):
    """Keep embedded Markdown from being interpreted as another proposal field."""
    pattern = (r"^(?:[#*-]+\s*)?(?:来源|source|期望行为|expected(?: behavior)?|requirement|"
               r"涉及模块|modules|验收标准|acceptance(?: criteria)?|风险等级|risk(?: level)?)\s*(?:[:：]|$)")
    lines = []
    for line in value.splitlines():
        label = line.strip().replace("**", "").replace("_", " ")
        lines.append("> " + line if label == "---" or re.match(pattern, label, re.IGNORECASE) else line)
    return "\n".join(lines)


def _submit(home, title, source, expected, modules, acceptance, risk, plan_id="", dedupe_key=""):
    """Called with the evolve lock held."""
    if isinstance(modules, str):
        modules = [modules]
    if (not isinstance(modules, (tuple, list)) or not modules
            or not all(isinstance(m, str) and m.strip() for m in modules)):
        return {"ok": False, "error": "需要填写涉及模块"}
    modules = list(dict.fromkeys(_normalize_module(home, m) for m in modules))
    policy = _policy(home)
    if any(_protected_module(home, module, policy) for module in modules):
        return {
            "ok": False,
            "error": "涉及模块含 protected 或不允许的模块路径（请填相对路径，router 核心模块直接写文件名如 router_core.py，禁止填 protected、tunables、releases、lkg、state 等受保护路径）",
        }
    if risk not in ("low", "medium", "high"):
        return {"ok": False, "error": "风险等级须为 low、medium 或 high"}
    source = _render(source)
    title = " ".join(str(title or "").split())
    expected, acceptance = _render(expected), _render(acceptance)
    if not all((title, str(source or "").strip(), expected, acceptance, str(risk or "").strip())):
        return {"ok": False, "error": "提案缺少标题、来源、期望行为、验收标准或风险等级"}

    dedupe_key = str(dedupe_key or "").strip()
    zone = policy.get("publish_window", {}).get("timezone")
    now = datetime.now(ZoneInfo(zone)) if zone else _now()
    inbox = _data(home, "evolve", "inbox")
    day = now.strftime("%Y%m%d")
    ledger = _data(home, "evolve", ".proposal-count.json")
    history = _json(ledger, {})
    # Keep quota and nightly review IDs after the supervisor consumes the inbox.
    items = history.get("items", {}) if history.get("day") == day else {}
    deduped = dict(history.get("deduped", {})) if history.get("day") == day and isinstance(history.get("deduped"), dict) else {}
    approved = history.get("approved", {})
    if plan_id in approved:
        return {"ok": True, "id": approved[plan_id], "already_approved": True}
    for existing in inbox.glob("*.md"):
        try:
            if existing.is_symlink() or not existing.is_file():
                continue
            dated_name = re.match(r"^(\d{8})-", existing.stem)
            file_day = (dated_name[1] if dated_name else
                        datetime.fromtimestamp(existing.stat().st_mtime, now.tzinfo).strftime("%Y%m%d"))
            if file_day == day:
                items.setdefault(existing.stem, "")
            # Recover after an interrupted ledger write or prevent cross-day open duplicates.
            if plan_id or dedupe_key or source.startswith("dream-nightly/"):
                meta = _header(existing)
                if dedupe_key and meta.get("dedupe_key") == dedupe_key:
                    # Only treat as an open duplicate if evolver_runner has NOT moved it to a terminal skipped state.
                    # Corrupt plans/<id>.json blocks reopening (conservative) without crashing the batch.
                    plan_st = ""
                    plan_path = _data(home, "evolve", "plans", existing.stem + ".json")
                    try:
                        if plan_path.is_file():
                            plan_rec = _json(plan_path, None)
                            if (isinstance(plan_rec, dict)
                                    and isinstance(plan_rec.get("id"), str)
                                    and plan_rec.get("id") == existing.stem
                                    and isinstance(plan_rec.get("status"), str)):
                                plan_st = plan_rec["status"].strip().lower()
                            else:
                                plan_st = "corrupt"
                    except (OSError, ValueError):
                        plan_st = "corrupt"
                    if plan_st not in ("failed", "rejected", "abandoned", "deployed", "rolled_back"):
                        deduped[dedupe_key] = existing.stem
                        _dump(ledger, {"day": day, "items": items, "approved": approved, "deduped": deduped})
                        return {"ok": True, "id": existing.stem, "existing": True}
                if (plan_id and meta.get("plan_id") == plan_id
                        or existing.stem in items and meta.get("origin") == source and source.startswith("dream-nightly/")):
                    if plan_id:
                        approved[plan_id] = existing.stem
                    if existing.stem in items:
                        items[existing.stem] = source
                    _dump(ledger, {"day": day, "items": items, "approved": approved, "deduped": deduped})
                    return {"ok": True, "id": existing.stem, "existing": True}
        except FileNotFoundError:
            # Concurrent evolver_runner archiving may remove a processed inbox proposal mid-scan.
            continue
    if dedupe_key and dedupe_key in deduped:
        return {"ok": True, "id": deduped[dedupe_key], "existing": True}
    if source.startswith("dream-nightly/"):
        for item_id, old_source in items.items():
            if old_source == source:
                return {"ok": True, "id": item_id, "existing": True}
    if _read_flags_unlocked(home)["frozen"]:
        return {"ok": False, "error": "frozen：进化已冻结"}
    quotas = policy.get("quotas", policy)
    if not isinstance(quotas, dict):
        return {"ok": False, "error": "quotas 必须为对象"}
    limit = quotas.get("max_proposals_per_night", 0)
    if isinstance(limit, float) and limit.is_integer():
        limit = int(limit)
    if limit is not None and type(limit) is not int:
        return {"ok": False, "error": "max_proposals_per_night 必须为整数或 null"}
    if limit is not None and limit > 0 and len(items) >= limit:
        return {"ok": False, "error": "quota：当晚提案数已达上限"}
    item_id = _new_id(inbox, title, now)
    while item_id in items:
        item_id += "-2"
    meta = {"id": item_id, "title": title, "origin": source,
            "created_at": now.isoformat()}
    if plan_id:
        meta["plan_id"] = plan_id
    if dedupe_key:
        meta["dedupe_key"] = dedupe_key
    sections = [("来源", _proposal_text(source)), ("期望行为", _proposal_text(expected)),
                ("涉及模块", _render(modules)), ("验收标准", _proposal_text(acceptance)), ("风险等级", risk)]
    path = _data(home, "evolve", "inbox", item_id + ".md")
    doc = _document(meta, _proposal_text(title), sections)
    if len(doc.encode("utf-8")) > 128 * 1024:
        return {"ok": False, "error": "提案超过 128 KiB"}
    _atomic(path, doc)
    items[item_id] = source
    if plan_id:
        approved[plan_id] = item_id
    if dedupe_key:
        deduped[dedupe_key] = item_id
    _dump(ledger, {"day": day, "items": items, "approved": approved, "deduped": deduped})
    return {"ok": True, "id": item_id, "path": str(path)}


def submit_proposal(home, *, title, source, expected, modules, acceptance, risk="low", dedupe_key=""):
    with _lock(home):
        return _submit(home, title, source, expected, modules, acceptance, risk, dedupe_key=dedupe_key)


def write_skill_draft(home, name, content, trigger=""):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,48}", name):
        return {"ok": False, "error": "无效技能名"}
    if not isinstance(content, str) or not content.strip():
        return {"ok": False, "error": "技能草稿为空"}
    with _lock(home):
        path = _data(home, "skills", "_draft", name, "SKILL.md")
        meta = _data(home, "skills", "_draft", name, "_meta.json")
        _atomic(path, content.rstrip() + "\n")
        _dump(meta, {"name": name, "trigger": trigger, "updated_at": _now().isoformat()})
    return {"ok": True, "name": name, "path": str(path)}


def save_goal_plan(home, *, goal, candidates, recommended_arch, owner_actions, risks, effort_and_quota):
    import alwayson

    sections = [(caption, _render(value)) for caption, value in (
        ("目标", goal), ("候选项目对比", candidates), ("推荐架构", recommended_arch),
        (f"需要{alwayson.owner_callname()}做的事", owner_actions), ("风险", risks), ("工作量与额度", effort_and_quota))]
    if not all(value for _, value in sections):
        return {"ok": False, "error": "目标方案六段均需填写"}
    title = " ".join(sections[0][1].split())
    with _lock(home):
        now = _now()
        plans = _data(home, "evolve", "plans")
        item_id = _new_id(plans, title, now)
        meta = {"id": item_id, "title": title, "created_at": now.isoformat()}
        if isinstance(recommended_arch, dict) and "modules" in recommended_arch:
            raw_mods = recommended_arch["modules"]
            meta["plan_modules"] = (
                list(dict.fromkeys(_normalize_module(home, m) for m in raw_mods if isinstance(m, str) and m.strip()))
                if isinstance(raw_mods, (list, tuple)) else raw_mods
            )
        else:
            # Only names in the recommended architecture describe the intended scope.
            extracted = re.findall(
                r"(?<![\w./-])([A-Za-z0-9_/-]+\.(?:py|sh|md|json|yaml))(?![\w./-])", sections[2][1])
            meta["plan_modules"] = list(dict.fromkeys(_normalize_module(home, m) for m in extracted))
        path = _data(home, "evolve", "plans", item_id + ".md")
        _atomic(path, _document(meta, title, sections))
    return {"ok": True, "id": item_id, "path": str(path)}


def approve_goal_plan(home, plan_id):
    import alwayson

    if not isinstance(plan_id, str) or not re.fullmatch(r"[\w-]{1,120}", plan_id):
        return {"ok": False, "error": "无效方案 ID"}
    with _lock(home):
        path = _data(home, "evolve", "plans", plan_id + ".md")
        if not path.is_file():
            return {"ok": False, "error": "未找到方案"}
        plan = path.read_text(encoding="utf-8")
        body = plan.split("---\n", 2)[-1].strip()
        title = next((s[2:].strip() for s in body.splitlines() if s.startswith("# ")), plan_id)
        modules = _header(path).get("plan_modules")
        return _submit(home, title, f"{alwayson.owner_callname()}批准目标方案 {plan_id}", body,
                       modules or ["待明确涉及模块"], f"按已批准方案验证目标：{title}", "high", plan_id)


def _header(path):
    meta = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        if stream.readline().strip() != "---":
            return meta
        for line in stream:
            if line.strip() == "---":
                break
            key, _, raw = line.partition(":")
            try:
                meta[key] = json.loads(raw)
            except ValueError:
                meta[key] = raw.strip()
    return meta


def unread_alerts(home, *, exclude_kinds=(), levels=None, limit=20, truncate=True) -> list[dict]:
    """Return the last matching alerts. Patrol needs whole fields to redact before clipping."""
    with _lock(home, shared=True):
        alerts = _iter_unread_alerts(home, exclude_kinds, levels)
        recent = deque(alerts, maxlen=None if limit is None else max(0, limit))
    return [
        {"id": row.get("id") or row.get("alert_id", ""), "ts": row.get("ts", ""), "level": row.get("level", ""),
         "kind": row.get("kind", ""), "title": str(row.get("title") or "")[:160 if truncate else None],
         "body": str(row.get("body") or "")[:240 if truncate else None]}
        for row in recent
    ]


def unread_alert_count(home, *, exclude_kinds=(), levels=None):
    with _lock(home, shared=True):
        return _unread_alert_count_unlocked(home, exclude_kinds=exclude_kinds, levels=levels)


def _is_unread_alert(row, excluded):
    if not isinstance(row, dict):
        return False
    if any(row.get(k) for k in ("read", "read_at", "acked", "acknowledged_at")):
        return False
    if row.get("status") in ("read", "acked", "resolved"):
        return False
    if excluded:
        kind = row.get("kind")
        if isinstance(kind, str) and kind in excluded:
            return False
    return True


def _iter_unread_alerts(home, exclude_kinds, levels):
    excluded = {exclude_kinds} if isinstance(exclude_kinds, str) else set(exclude_kinds or ())
    if levels is not None:
        levels = {levels} if isinstance(levels, str) else set(levels)
    for row in _rows(_data(home, "evolve", "alerts.jsonl")):
        if levels is not None and str(row.get("level", "")) not in levels:
            continue
        if _is_unread_alert(row, excluded):
            yield row


def _unread_alert_count_unlocked(home, *, exclude_kinds=(), levels=None):
    return sum(1 for _ in _iter_unread_alerts(home, exclude_kinds, levels))


def new_alert_id():
    return f"alrt-{time.time_ns()}-{uuid.uuid4().hex[:6]}"


def emit_alert(home, level, kind, title, body, *, alert_id=None):
    """Append an alert to evolve/alerts.jsonl under the shared evolve lock, preserving existing raw bytes."""
    from alwayson import _redact_preserve_format

    if level not in ("critical", "warning", "error", "info"):
        raise ValueError(f"invalid alert level: {level}")
    kind_s = str(kind or "").strip()
    if not kind_s or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", kind_s):
        raise ValueError(f"invalid alert kind: {kind}")
    alert = {
        "id": alert_id or new_alert_id(),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "level": level,
        "kind": kind_s,
        "title": _redact_preserve_format(title).strip()[:160],
        "body": _redact_preserve_format(body).strip()[:1000],
        "acked": False,
        "acked_at": "",
    }
    encoded = (json.dumps(alert, ensure_ascii=False) + "\n").encode("utf-8")
    with _lock(home):
        path = _data(home, "evolve", "alerts.jsonl")
        existing = path.read_bytes() if path.exists() else b""
        sep = b"\n" if existing and not existing.endswith(b"\n") else b""
        _atomic_bytes(path, existing + sep + encoded)
    return alert


def ack_alerts_by_kind(home, kind, *, alert_ids=None):
    """Acknowledge a kind, optionally limited to explicit IDs. An empty filter matches nothing."""
    kind_s = str(kind or "").strip()
    if not kind_s:
        return 0
    if alert_ids is not None:
        if isinstance(alert_ids, str):
            alert_ids = (alert_ids,)
        alert_ids = {value for value in alert_ids if isinstance(value, str) and value}
        if not alert_ids:
            return 0
    return _ack_alerts(home, kind=kind_s, alert_ids=alert_ids)


def ack_evolve_alert(home, alert_id):
    """Owner command and Router tool share the same single-ID or explicit all operation."""
    if not isinstance(alert_id, str) or not re.fullmatch(r"\S+", alert_id.strip()):
        raise ValueError("请指定一条告警 ID 或 all")
    target = alert_id.strip()
    return _ack_alerts(home, kind=None, alert_ids=None if target == "all" else {target})


def _ack_alerts(home, *, kind, alert_ids):
    with _lock(home):
        path = _data(home, "evolve", "alerts.jsonl")
        if not path.exists():
            return 0
        raw_bytes = path.read_bytes()
        if not raw_bytes:
            return 0
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # Split strictly on LF (0x0A) so Unicode line separators (U+2028/U+2029) and raw bytes stay intact.
        parts = raw_bytes.split(b"\n")
        trailing_lf = raw_bytes.endswith(b"\n")
        if trailing_lf:
            parts = parts[:-1]
        out_chunks = []
        count = 0
        for idx, line_bytes in enumerate(parts):
            row = None
            if line_bytes.strip():
                try:
                    decoded = line_bytes.decode("utf-8")
                    parsed = json.loads(decoded)
                    if isinstance(parsed, dict):
                        row = parsed
                except (UnicodeDecodeError, ValueError):
                    row = None
            row_id = (row.get("id") or row.get("alert_id")) if row else None
            if (row is not None and (kind is None or row.get("kind") == kind)
                    and (alert_ids is None or (isinstance(row_id, str) and row_id in alert_ids))
                    and _is_unread_alert(row, set())):
                row["acked"] = True
                row["acked_at"] = stamp
                out_chunks.append((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
                count += 1
            else:
                has_lf = trailing_lf or idx < len(parts) - 1
                out_chunks.append(line_bytes + (b"\n" if has_lf else b""))
        if count:
            _atomic_bytes(path, b"".join(out_chunks))
        return count


def _release_line(row):
    action = row.get("action") or row.get("event") or row.get("type") or "发布记录"
    version = row.get("sha") or row.get("release") or row.get("to") or row.get("version") or ""
    if action == "rollback" and row.get("lkg"):
        version = f"{version} → {row['lkg']}"
    pid = str(row.get("proposal_id") or "")
    auto = bool(row.get("auto_evolved")) or (
        action in ("deploy", "promote") and bool(pid) and not pid.startswith("manual-")
    )
    tag = "[小r自主迭代]" if auto else ""
    return " ".join(str(x) for x in (tag, action, version, row.get("reason")) if x)


def format_evolve_status(home):
    with _lock(home, shared=True):
        return _format_evolve_status_unlocked(home)


def _format_evolve_status_unlocked(home):
    from alwayson import _brief_evidence

    router = Path(home) / "router"
    flags = _read_flags_unlocked(home)
    evolve = _data(home, "evolve")
    versions = [f"{k}={_release(router / k) or '未设置'}" for k in ("current", "lkg")]
    observe = _json(evolve / "observe.json", {})
    recent = list(_rows(evolve / "releases.jsonl"))[-3:]
    observation = "未开启"
    if observe.get("active"):
        observation = f"观察中 {observe.get('sha') or ''}，已检查 {observe.get('checks', 0)} 次"
    pending = sum(not (evolve / "plans" / (p.stem + ".json")).exists() for p in (evolve / "inbox").glob("*.md"))
    lines = ["进化状态 " + "  ".join(versions)]
    for key, label in (("frozen", "冻结"), ("blind", "盲模式")):
        reason = flags.get(key + "_reason", "") if flags[key] else ""
        lines.append(f"{label} ({key}) {'开启' if flags[key] else '关闭'} {reason}".rstrip())
    alerts = deque(maxlen=5)
    unread = 0
    for unread, alert in enumerate(_iter_unread_alerts(home, (), None), 1):
        alerts.append(alert)
    lines += ["观察期 " + observation,
              f"待处理提案 {pending}",
              f"待审技能草稿 {len(list(_data(home, 'skills', '_draft').glob('*/SKILL.md')))}",
              f"未读告警 {unread}"]
    if alerts:
        lines.append("确认告警用 /evolve ack <alert_id|all>")
        for alert in reversed(alerts):
            alert_id = alert.get("id") or alert.get("alert_id") or "无编号"
            lines.append(_brief_evidence(f"{alert_id}  {alert.get('title') or alert.get('kind') or ''}", 120))
    lines.append("最近发布/回滚 " + ("\n" + "\n".join(_release_line(r) for r in recent) if recent else "无"))
    groups = {"pending_user": [], "deferred_unapproved": []}
    for path in sorted(_data(home, "evolve", "plans").glob("*.json"), reverse=True):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            plan = _json(path, {})
        except (OSError, ValueError):
            continue
        status = plan.get("status") if isinstance(plan, dict) else None
        if isinstance(status, str) and status in groups:
            plan_id = plan.get("id") or path.stem
            groups[status].append(_brief_evidence(f"{plan_id}  {plan.get('title') or ''}", 120))
    for status, label in (("pending_user", "待确认提案"), ("deferred_unapproved", "未获批准已暂缓提案")):
        if entries := groups[status]:
            lines.append(f"{label} {len(entries)}（{status}）")
            lines.extend(entries[:5])
    approved = _json(evolve / ".proposal-count.json", {}).get("approved", {})
    plans = [p for p in sorted((evolve / "plans").glob("*.md"), reverse=True)
             if p.stem not in approved and not p.is_symlink()]
    if plans:
        lines.append(f"待拍板方案 {len(plans)}（/evolve approve-plan <id>）")
        for p in plans[:5]:
            title = " ".join(str(_header(p).get("title", "")).split())[:48]
            lines.append(f"{p.stem}  {title}".rstrip())
    return "\n".join(lines)


def _timestamp(row):
    for key in ("ts", "iso", "timestamp", "created_at", "at", "time"):
        raw = row.get(key)
        if raw is None:
            continue
        try:
            return float(raw)
        except (ValueError, TypeError):
            try:
                return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return 0


def format_morning_diff(home):
    with _lock(home, shared=True):
        return _format_morning_diff_unlocked(home)


def _format_morning_diff_unlocked(home):
    now = time.time()
    cutoff = now - 86400
    sections = []
    evolve = _data(home, "evolve")

    def recent_files(directory, pattern):
        return sorted(p for p in directory.glob(pattern)
                      if not p.is_symlink() and p.is_file() and cutoff <= p.stat().st_mtime <= now)

    def summarize(label, items, limit=60):
        if items:
            sample = "、".join(" ".join(item.split()) for item in items)
            sections.append(f"{label}（{len(items)}） " + (sample[:limit-1] + "…" if len(sample) > limit else sample))

    import person_store
    changes = []
    for p in recent_files(_data(home, "person", "diffs"), "*.md"):
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip() and not line.startswith("#") and not person_store.is_vetoed(home, line):
                changes.append(line.strip().removeprefix("- "))
    summarize("画像变化", changes)
    skills = _data(home, "skills")
    for path, pattern, title in ((skills, "*/SKILL.md", "新技能"), (skills / "_draft", "*/SKILL.md", "技能草稿")):
        summarize(title, [p.parent.name for p in recent_files(path, pattern)], 30)
    summarize("发布/回滚", [_release_line(row) for row in _rows(evolve / "releases.jsonl")
                          if cutoff <= _timestamp(row) <= now], 50)
    approved = _json(evolve / ".proposal-count.json", {}).get("approved", {})
    plans = [p for p in recent_files(evolve / "plans", "*.md") if p.stem not in approved]
    summarize("待拍板方案", [str(_header(p).get("title", p.stem)) for p in plans], 50)
    try:
        reports = recent_files(_data(home, "evolve", "reports"), "nightly-review-*.json")
        if reports:
            latest = max(reports, key=lambda p: (p.stat().st_mtime_ns, p.name))
            review = _json(latest, {})
            digest = review.get("morning_digest") if isinstance(review, dict) else None
            if isinstance(digest, str) and digest.strip():
                digest = " ".join(digest.split())
                sections.append(f"自我复盘 {digest[:160]}")
    except (OSError, ValueError):
        pass  # A missing or damaged optional review must not suppress the other sections.
    return "\n".join(sections)


def _rollback(home, reason):
    import alwayson

    base = Path(home).resolve()
    protected = base / "router/protected"
    script = protected / "rollback.sh"
    if script.is_file():
        argv = ["/bin/bash", str(script)]
    else:
        manager = protected / "release_mgr.py"
        if not manager.is_file():
            return "未安装 rollback.sh 或 release_mgr.py，无法执行回滚。"
        argv = [sys.executable, str(manager), "rollback"]
    reason = f"{alwayson.owner_callname()}手动 /rollback" + (" " + reason if reason else "")
    result = subprocess.run(argv + ["--reason", reason], cwd=base, env={**os.environ, "XIAOR_HOME": str(base)},
                            capture_output=True, text=True, timeout=120, check=False)
    output = (result.stdout if result.returncode == 0 else result.stderr or result.stdout).strip()
    # The supervisor also exits successfully for an in-flight or debounced rollback.
    if result.returncode == 0:
        return output[-1500:] or "已执行回滚命令。"
    return f"回滚失败 ({result.returncode})" + ("\n" + output[-1500:] if output else "")


def handle_owner_command(cmd, args, home, state_dir=None, core_dir=None):
    args = str(args or "").strip()
    switches = {"/freeze": ("frozen", True), "/unfreeze": ("frozen", False),
                "/blind": ("blind", True), "/unblind": ("blind", False)}
    try:
        if cmd == "/ping":
            router = Path(home) / "router"
            core_dir = core_dir or router / "core"
            if state_dir is None:
                state_dir = xc.resolve_state_dir(core_dir=core_dir, home=home)
            heartbeat = write_heartbeat(state_dir, release_dir=core_dir)
            return f"pong {heartbeat['release']} {heartbeat['iso']}"
        if cmd in switches:
            key, val = switches[cmd]
            update_flag(home, key, val, args)
            label = "进化冻结" if key == "frozen" else "盲模式"
            return label + ("已开启" if val else "已关闭") + (f"（{args}）" if val and args else "")
        if cmd == "/rollback":
            return _rollback(home, args)
        if cmd == "/不对":
            if not args:
                return "用法：/不对 <画像条目>"
            import person_store
            result = person_store.veto_entry(home, args)
            return result.get("message") or result.get("error") or f"已否决，移除 {result.get('removed', 0)} 条画像。"
        if cmd == "/evolve":
            if not args:
                return format_evolve_status(home)
            words = args.split()
            if len(words) == 2 and words[0] == "ack":
                count = ack_evolve_alert(home, words[1])
                return f"已确认 {count} 条演进告警。" if count else "没有匹配的未读演进告警。"
            if len(words) == 2 and words[0] == "approve-plan":
                result = approve_goal_plan(home, words[1])
                return ("方案已转为提案 " + result["id"]) if result["ok"] else result["error"]
            return "用法：/evolve、/evolve ack <alert_id|all> 或 /evolve approve-plan <id>"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"{cmd} 失败：{exc}"
    return None
