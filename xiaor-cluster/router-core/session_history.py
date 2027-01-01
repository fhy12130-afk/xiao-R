"""Publish WeChat exchanges and Router model work in the agentctl transcript format."""

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import sqlite3
import time
import urllib.error
import uuid
from pathlib import Path

import xiaor_config as xc

NAMESPACE = uuid.UUID("767f7496-5a36-48b4-af31-babd059de7ba")


def stable(key):
    return str(uuid.uuid5(NAMESPACE, key))


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def message(role, content, stamp, key, model=None, usage=None):
    msg = {"role": role, "content": content}
    if model:
        msg.update(model=model, usage=usage or {})
    return {"type": role, "timestamp": stamp, "uuid": key, "message": msg}


def append(sid, title, rows, *, historical=False):
    from router_core import SESSION_DIR

    if not rows:
        return
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    path = SESSION_DIR / (sid + ".jsonl")
    with path.open("a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        ids = set()
        for line in f:
            try:
                ids.add(json.loads(line).get("uuid"))
            except ValueError:
                continue
        additions = [row for row in rows if row["uuid"] not in ids]
        if not additions:
            return
        if not ids:
            f.write(
                json.dumps({"type": "router_title", "title": title}, ensure_ascii=False)
                + "\n"
            )
        previous = path.stat().st_mtime if ids else 0
        for row in additions:
            row["sessionId"] = sid
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
        if historical:
            stamp = max(
                previous,
                *(
                    dt.datetime.fromisoformat(r["timestamp"]).timestamp()
                    for r in additions
                ),
            )
            os.utime(f.fileno(), (stamp, stamp))


def label_auto(sid):
    from router_core import SESSION_DIR

    file = SESSION_DIR.parent.parent / "session-initiators.json"
    with Path(str(file) + ".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        src = json.loads(file.read_text()) if file.exists() else {}
        if sid in src:
            return
        src[sid] = "router"
        tmp = file.with_suffix(".history.tmp")
        tmp.write_text(json.dumps(src, ensure_ascii=False))
        os.replace(tmp, file)


def _call_id(event):
    return str(event.get("tool_call_id") or event.get("tool_use_id")
               or event.get("tool_id") or event.get("call_id") or event.get("id") or "")


def _exit_code(event):
    for field in ("exit_code", "returncode", "exitCode", "rc"):
        code = event.get(field)
        if re.fullmatch(r"-?\d{1,9}", str(code)):
            return int(code)
    return None


def _native_calls(path):
    """Read call metadata in issue order, never looking for calls in tool output."""
    calls = []
    pending = {}
    if not path:
        return calls
    with contextlib.suppress(OSError), open(path, "rb") as stream:
        # Avoid decoding arbitrarily large stdout records, but keep later calls.
        while line := stream.readline(1024 * 1024):
            if not line.endswith(b"\n") and len(line) == 1024 * 1024:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(1024 * 1024)
                continue
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type")).lower().replace("_", "")
            key = _call_id(event)
            name = event.get("tool_name") or event.get("name") or event.get("tool")
            if kind in ("tooluse", "toolcall"):
                args = event.get("parameters") or event.get("args") or event.get("input")
                args = args if isinstance(args, dict) else {}
                command = (args.get("CommandLine") or args.get("command") or args.get("cmd")
                           or event.get("command") or event.get("detail") or event.get("cmd"))
                call = {"name": name, "detail": command, "id": key, "status": "unknown",
                        "step": event.get("step"), "timestamp": event.get("timestamp") or event.get("ts")}
                calls.append(call)
                if key:
                    pending[key] = call
            elif kind == "toolresult":
                call = pending.pop(key, None)
                if not key:
                    matches = [x for x in calls if not x["id"] and x["status"] == "unknown"
                               and (not name or name == x["name"])]
                    if len(matches) == 1:
                        call = matches[0]
                if call is not None:
                    call.update(status=event.get("status"), exit_code=_exit_code(event),
                                timestamp=event.get("timestamp") or event.get("ts") or call["timestamp"])
    return calls


def _agy_steps(result, path):
    # The envelope may hold only the last few receipts. Keep earlier log calls,
    # and fill in richer metadata from receipts with matching IDs.
    calls = _native_calls(path)
    by_id = {x["id"]: x for x in calls if x["id"]}
    unmatched = list(calls)
    finished = result.get("completed_tools")
    for item in finished if isinstance(finished, list) else ():
        if isinstance(item, str):
            item = {"detail": item}
        if not isinstance(item, dict):
            continue
        key = _call_id(item)
        call = by_id.get(key)
        detail = item.get("command") or item.get("detail")
        name = item.get("name") or item.get("tool_name")
        if not key and detail:
            call = next((x for x in unmatched if x["detail"] == detail and x["name"] == name), None)
        if call is None:
            call = {}
            calls.append(call)
        elif call in unmatched:
            unmatched.remove(call)
        # Never replace a logged failure or a complete command with a clipped
        # envelope detail. Missing exit codes remain unknown, even for DONE.
        if call.get("status") in (None, "unknown"):
            call["status"] = item.get("status")
        if call.get("exit_code") is None:
            call["exit_code"] = _exit_code(item)
        if not call.get("detail"):
            call["detail"] = detail
        for field in ("step", "timestamp", "ts", "name", "tool_name"):
            if not call.get(field) and item.get(field):
                call[field] = item[field]
    if result.get("status") == "stalled":
        detail = result.get("active_tool_detail") or result.get("last_command")
        if calls and calls[-1].get("status") == "unknown":
            calls[-1]["status"] = "stalled"
        elif detail or result.get("last_tool"):
            name = result.get("last_tool") or ("run_command" if str(detail).startswith("run_command ") else None)
            if name == "run_command" and isinstance(detail, str):
                detail = detail.removeprefix("run_command ")
            calls.append({"name": name, "step": result.get("step"),
                          "detail": detail, "status": "stalled"})
    return calls


_WRITE_COMMAND = re.compile(r"\b(?:scancel|bkill|qdel|sbatch|bsub|bmod|qsub|touch|rm|mv|cp|mkdir|tee|chmod)\b|>", re.I)
_READ_COMMAND = re.compile(r"(?:ssh [\w.@-]+ )?(?:squeue|sacct|bjobs|qstat|ls|cat|pwd|date|stat)(?: [\w./@=-]+)*")
REMOTE_REFERENCE = re.compile(r"ssh|hpc|超算|远端|远程|队列|作业|撤单|scancel|bkill|bmod|sbatch|bsub|qdel|qsub", re.I)
_SCHEDULERS = {
    "slurm": ({"scancel", "sbatch"}, {"squeue", "sacct"}),
    "lsf": ({"bkill", "bmod", "bsub"}, {"bjobs"}),
    "pbs": ({"qdel", "qsub"}, {"qstat"}),
}
_SUCCESS_STATUSES = {"done", "success", "ok", "completed"}
_STALL_TTL_SECONDS = 3600
_UNKNOWN_RECOVERY_TURNS = 3
_SSH_COMMAND = re.compile(
    r"ssh[ \t]+(?:(?:-[46nqTx]+|-o[ \t]*(?:ConnectTimeout|ServerAliveInterval|ServerAliveCountMax|"
    r"BatchMode|StrictHostKeyChecking|ConnectionAttempts|LogLevel)=[\w-]+)[ \t]+)*"
    r"(?P<host>[\w][\w.@-]{0,127})[ \t]+(?P<body>.+)"
)
_DISPLAY_PIPE = re.compile(r"(?:head|tail)(?:\s+-(?:n\s*)?\d+)?|wc\s+-l|sort")


def _remote_target(command, *, read):
    """Match one remote queue or one literal marker path, before log clipping."""
    from alwayson import _brief_evidence

    # A final display filter can mask a failed SSH/query unless pipefail is set
    # in the shell running that pipeline. Never accept arbitrary shell tails.
    pipefail = "set -o pipefail && "
    local_pipefail = command.startswith(pipefail)
    match = _SSH_COMMAND.fullmatch(command.removeprefix(pipefail))
    if not match:
        return None
    host, body = match.groups()
    if _brief_evidence(host) != host:
        return None
    quoted = body[0] in ("'", '"') and body.endswith(body[0]) and body.count(body[0]) == 2
    if quoted:
        body = body[1:-1]
    if "|" in body:
        if not read or not (body.startswith(pipefail) if quoted else local_pipefail):
            return None
        body, display = body.removeprefix(pipefail).split("|", 1)
        if not _DISPLAY_PIPE.fullmatch(display.strip()):
            return None
    try:
        words = shlex.split(body)
    except ValueError:
        return None
    if not words or any(not re.fullmatch(r"[\w./@=,%+~: -]+|\$USER|--user=\$USER", w) for w in words):
        return None
    program, *args = words
    if any(w.startswith(("--help", "--usage", "--version", "--clusters", "--autocomplete", "-V", "-M"))
           for w in args):
        return None
    for scheduler, (writes, queries) in _SCHEDULERS.items():
        if program in (queries if read else writes):
            return scheduler + ":" + host
    if read and program == "test" and args[:1] in (["-f"], ["-e"]):
        args = args[1:]
    elif read and program in {"stat", "ls", "cat"}:
        if args[:1] in (["-l"], ["-la"], ["--"]):
            args = args[1:]
    elif not read and program in {"touch", "rm"}:
        if args[:1] in (["-f"], ["--"]):
            args = args[1:]
    else:
        return None
    if len(args) == 1 and re.fullmatch(r"(?!-)[\w./~-]+", args[0]):
        # Do not persist the raw path as a second, unredacted command field.
        return "file:" + host + ":" + stable(args[0])
    return None


def _effect_target(command):
    target = _remote_target(command, read=False)
    if target:
        return target
    # A local file named hpc-notes or ssh.log does not identify a remote host.
    if re.search(r"(?<![\w.-])(?:ssh|scp|sftp|scancel|bkill|bmod|sbatch|bsub|qdel|qsub)(?=\s|$)"
                 r"|超算|远端|远程|队列|作业|撤单", command, re.I):
        return "?"
    return None


def stall_targets(snapshot):
    """An unknown remote effect must not be cleared by an unrelated queue read."""
    if "targets" in snapshot:
        return set(snapshot["targets"])
    targets = {"?"} if snapshot.get("omitted") else set()
    for step in snapshot["steps"]:
        target = step.get("target") or _effect_target(step["command"])
        if target:
            targets.add(target)
    return targets


def _tool_step(number, item, read_only=None):
    from alwayson import _brief_evidence

    name = _brief_evidence(item.get("name") or item.get("tool_name"), 64) or "unknown"
    command = item.get("command") or item.get("detail") or ""
    if read_only is None:
        if name.lower() in {"read_file", "view_file", "list_dir", "grep_search", "find_by_name"}:
            kind = "read"
        elif name.lower() in {"write_to_file", "replace_file_content", "edit_file", "write_file"} or _WRITE_COMMAND.search(str(command)):
            kind = "write"
        elif _READ_COMMAND.fullmatch(str(command).strip()) or _remote_target(str(command).strip(), read=True):
            kind = "read"
        else:
            kind = "unknown"
    else:
        kind = "read" if read_only else "write"
    code = _exit_code(item)
    status = str(item.get("status")).lower()
    if code or status in {"error", "failed", "failure", "timeout", "cancelled", "canceled", "interrupted"}:
        status = "error"
    elif status in _SUCCESS_STATUSES or (code == 0 and status in {"none", "unknown"}):
        status = "done"
    elif status != "stalled":
        status = "unknown"
    stamp = item.get("timestamp") or item.get("ts")
    try:
        stamp = (dt.datetime.fromtimestamp(stamp, dt.timezone.utc) if isinstance(stamp, (int, float))
                 else dt.datetime.fromisoformat(stamp)).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        stamp = now()
    step = {"step": number, "tool": name, "command_type": kind, "command": _brief_evidence(command, 180),
            "possible_side_effect": kind != "read", "exit_code": code, "timestamp": stamp, "status": status}
    if kind != "read" and (target := _effect_target(str(command).strip())):
        step["target"] = target
    return step


class ToolTrace:
    """Keep the same sanitized receipts for the transcript and in-process recovery."""

    def __init__(self, trace_id, title):
        self.trace_id = trace_id
        self.title = title
        self.steps = []
        self.verified_targets = set()

    def _record(self, steps):
        if not steps:
            return
        self.steps.extend(steps)
        rows = [dict(step, type="router_tool_step", uuid=stable(f"{self.trace_id}:tool:{step['step']}"))
                for step in steps]
        # Losing the audit file must never cause a write to be replayed.
        with contextlib.suppress(Exception):
            append(self.trace_id, self.title, rows)

    def native(self, result, path, *, tools_enabled=True):
        number = self.steps[-1]["step"] if self.steps else 0
        steps = []
        for item in _agy_steps(result, path):
            supplied = item.get("step")
            number = max(number + 1, supplied) if type(supplied) is int else number + 1
            step = _tool_step(number, item)
            steps.append(step)
            if step["possible_side_effect"]:
                self.verified_targets.clear()
            elif (tools_enabled and step["tool"].lower() in {"run_command", "bash"}
                  and str(item.get("status")).lower() in _SUCCESS_STATUSES and step["exit_code"] == 0):
                # Check the full command, before redaction or clipping can hide
                # a second operation. Never retain unsanitized command text.
                raw = item.get("command") or item.get("detail")
                if isinstance(raw, str):
                    target = _remote_target(raw.strip(), read=True)
                    if target:
                        self.verified_targets.add(target)
        self._record(steps)

    def verifies(self, snapshot):
        targets = stall_targets(snapshot)
        return bool(targets) and targets <= self.verified_targets

    def router_call(self, fn, c, name, args, origin, sid, text):
        from alwayson import _READ_ONLY_TOOLS

        status = "error"
        try:
            response = fn(c, name, args, origin, sid, text)
            if not isinstance(response, dict) or response.get("ok") is not False:
                status = "done"
            return response
        finally:
            if name not in _READ_ONLY_TOOLS:
                self.verified_targets.clear()
            number = self.steps[-1]["step"] + 1 if self.steps else 1
            self._record([_tool_step(number, {"name": name, "status": status}, name in _READ_ONLY_TOOLS)])

    def stalled(self, c, origin, sid, *, previous=None):
        effects = [step for step in self.steps if step["possible_side_effect"]]
        targets = stall_targets({"steps": effects})
        omitted = 0
        if previous and not self.verifies(previous):
            # Always merge the original preceding turn, never an intermediate
            # snapshot of this same trace (the recovery hop can also stall).
            effects = previous["steps"] + effects
            omitted = previous.get("omitted", 0)
            targets.update(stall_targets(previous))
        # Bound the prompt without losing the first writes on a long trace.
        snapshot = {"trace_id": self.trace_id, "status": "stalled",
                    "expires_at": int(time.time()) + _STALL_TTL_SECONDS,
                    "steps": effects if len(effects) <= 24 else effects[:12] + effects[-12:],
                    "targets": sorted(targets) if len(targets) <= 24 else ["?"],
                    "omitted": omitted + max(0, len(effects) - 24)}
        with contextlib.suppress(sqlite3.Error):
            standalone = not c.in_transaction
            c.execute("insert or replace into settings(k,v) values(?,?)",
                      (_stall_key(origin, sid), json.dumps(snapshot, ensure_ascii=False)))
            if standalone:
                c.commit()
        return snapshot


def _stall_key(origin, sid):
    return "stalled-turn:" + stable(json.dumps([origin, sid]))


def previous_stall(c, origin, sid):
    with contextlib.suppress(sqlite3.Error, ValueError, RecursionError):
        row = c.execute("select v from settings where k=?", (_stall_key(origin, sid),)).fetchone()
        if row:
            data = json.loads(row[0])
            if (isinstance(data, dict) and data.get("status") == "stalled"
                    and isinstance(data.get("steps"), list)
                    and all(isinstance(s, dict) and type(s.get("step")) is int
                            and isinstance(s.get("command"), str)
                            and isinstance(s.get("target", ""), str)
                            and isinstance(s.get("status"), str) for s in data["steps"])
                    and type(data.get("omitted", 0)) is int
                    and type(data.get("expires_at", 0)) is int
                    and type(data.get("recoveries", 0)) is int
                    and isinstance(data.get("targets", []), list)
                    and all(isinstance(target, str) for target in data.get("targets", []))):
                if "expires_at" in data and data["expires_at"] <= time.time():
                    clear_stall(c, origin, sid, data)
                    return None
                return data
    return None


def finish_recovery(c, origin, sid, snapshot, *, verified):
    """Expire unresolved context without treating expiry as verification."""
    targets = stall_targets(snapshot)
    attempts = snapshot.get("recoveries", 0) + 1
    if verified or not targets or ("?" in targets and attempts >= _UNKNOWN_RECOVERY_TURNS):
        clear_stall(c, origin, sid, snapshot)
    elif "?" in targets or "expires_at" not in snapshot:
        # Older snapshots have no deadline. Start one on the first recovery.
        updated = dict(snapshot, recoveries=attempts)
        updated.setdefault("expires_at", int(time.time()) + _STALL_TTL_SECONDS)
        _replace_stall(c, origin, sid, snapshot, updated)


def clear_stall(c, origin, sid, snapshot):
    _replace_stall(c, origin, sid, snapshot, None)


def _replace_stall(c, origin, sid, snapshot, replacement):
    # A concurrent turn may have published a different stall since we read this one.
    with contextlib.suppress(sqlite3.Error):
        standalone = not c.in_transaction
        expected = (_stall_key(origin, sid), json.dumps(snapshot, ensure_ascii=False))
        if replacement is None:
            c.execute("delete from settings where k=? and v=?", expected)
        else:
            c.execute("update settings set v=? where k=? and v=?",
                      (json.dumps(replacement, ensure_ascii=False), *expected))
        if standalone:
            c.commit()


def owner_messages(record, owner):
    if record.get("wechat_user") != owner["User"]:
        return []
    direction = record.get("direction")
    if direction == "inbound" and record.get("account_id") == owner["Account"]:
        fields = [("user", "message"), ("assistant", "response")]
    elif direction == "proactive" and record.get("account_id", owner["Account"]) == owner["Account"]:
        fields = [("assistant", "message")]
    else:
        return []
    return [(role, record[key]) for role, key in fields
            if isinstance(record.get(key), str) and record[key].strip()]


_NOT_DELIVERED = {"failed", "error", "pending", "queued", "outbox", "unknown", "partial_queued",
                  "deferred_retry", "deferred_window"}


def proactive_wechat(cfg, since, until):
    """Stream owner deliveries without the conversation prompt's size and turn limits."""
    from alwayson import parse_ts_epoch

    directory = xc.resolve_path(cfg, "weclaw_dir", "~/.weclaw")
    try:
        owner = json.loads((directory / "router-owner.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return
    if not isinstance(owner, dict) or not owner.get("User") or not owner.get("Account"):
        return

    tz = xc.get_tz(cfg)
    # Allow the gateway to rotate logs in a different timezone. Filter by event time.
    day = dt.datetime.fromtimestamp(since, tz).date() - dt.timedelta(days=1)
    last = dt.datetime.fromtimestamp(until, tz).date() + dt.timedelta(days=1)
    while day <= last:
        path = directory / "logs" / f"{day}.jsonl"
        day += dt.timedelta(days=1)
        try:
            with path.open("rb") as stream:
                for line in stream:
                    if not line.endswith(b"\n"):
                        continue
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(record, dict) or record.get("direction") != "proactive":
                        continue
                    if str(record.get("status")).casefold() in _NOT_DELIVERED:
                        continue
                    stamp = parse_ts_epoch(record.get("ts"), tz=tz)
                    if stamp is not None and since <= stamp <= until:
                        for _, content in owner_messages(record, owner):
                            yield stamp, content
        except OSError:
            continue


ALERT_WINDOW = 600
_ALERT = re.compile(r"告警|警报|预警|报错|异常|离线|断连|宕机|空队列|队列为空|余额不足|超时|失败|gpu_idle:|disk:|service:", re.I)
_REFERENCE = re.compile(r"(?:#|(?<![a-zA-Z0-9])E)\d+(?!\d)")
_SETTLED = re.compile(r"先(?:不动|观察|别动)|观察不动|不用管|已(?:经)?(?:处理|解决|修复)|不再提醒")


def initialize_notices(c):
    c.execute("""create table if not exists wechat_notices(
        body text not null, created_at integer not null, delivered_at integer not null,
        resolved_at integer, primary key(delivered_at,body))""")


def strip_alert_bullets(body):
    """Ignore list prefixes while keeping hyphens inside host and worker names."""
    return re.sub(r"(?m)^[ \t]*[-*•][ \t]+", "", body)


def alert_key(body):
    """Keep measurements, account numbers and failure details in the identity."""
    if not isinstance(body, str) or not _ALERT.search(body):
        return ""
    key = re.sub(r"\s+", "", strip_alert_bullets(body).casefold()).strip("⚠️！!。")
    key = re.sub(r"^(?:【?(?:高优先级|高优|紧急|告警|预警)】?[:：]?)+", "", key)
    # The shop gateway and worker use different introductory labels.
    key = re.sub(r"^(?:shop-ops|小店)(?:那边)?(?:刚才|刚刚)?(?:报了|上报)?[:：]?(?=#)", "", key)
    return key if len(key) >= 5 else ""


def _record_notices(c, text, stamp, created_at=None):
    for line in text.splitlines():
        if alert_key(line):
            c.execute("""insert or ignore into wechat_notices(body,created_at,delivered_at)
                         values(?,?,?)""", (line.strip(), created_at or stamp, stamp))


def notice_keys(c, now, cfg=None, history=()):
    """Only confirmed deliveries count. The gateway may lead or lag SQLite."""
    from alwayson import parse_ts_epoch

    since = now - ALERT_WINDOW
    tz = xc.get_tz(cfg)
    recent = {alert_key(line) for _, body in proactive_wechat(cfg, since, now)
              for line in body.splitlines()}
    for item in history:
        if (item.get("_proactive") and item.get("role") != "user" and not item.get("_pending")
                and since <= (parse_ts_epoch(item.get("_ts"), tz=tz) or 0) <= now):
            recent.update(alert_key(line) for line in item["content"].splitlines())
    resolved = {}
    if c is not None:
        with contextlib.suppress(sqlite3.Error):
            for body, delivered, closed in c.execute(
                    """select body,delivered_at,resolved_at from wechat_notices
                       where delivered_at between ? and ?""", (now - 3 * 86400, now)):
                key = alert_key(body)
                if delivered >= since:
                    recent.add(key)
                if closed and closed <= now:
                    resolved[key] = max(closed, resolved.get(key, 0))
        with contextlib.suppress(sqlite3.Error):
            for (body,) in c.execute("select message from inbox_batch where state='sent' and sent_at between ? and ?",
                                     (since, now)):
                if not body:
                    continue
                recent.update(alert_key(line) for line in body.splitlines())
    recent.discard("")
    return recent, resolved


def notice_history(c, messages, question, received_ts, tz=None):
    """Reconcile an owner decision with a single alert, preserving the raw transcript."""
    from alwayson import parse_ts_epoch

    since = received_ts - 3 * 86400
    previous = None
    with contextlib.nullcontext() if c.in_transaction else c:
        for item in [*messages, {"role": "user", "content": question, "_ts": received_ts}]:
            stamp = parse_ts_epoch(item.get("_ts"), tz=tz)
            if not stamp or not since <= stamp <= received_ts:
                previous = None
                continue
            body = item["content"].strip()
            if item.get("_proactive") and item.get("role") == "assistant":
                if not item.get("_pending"):
                    created = parse_ts_epoch(item.get("_created_at"), tz=tz)
                    # Delivery keys use whole seconds. Keep the decision's precision
                    # so it cannot predate its own turn in the history filter below.
                    _record_notices(c, body, int(stamp), int(created) if created and created <= stamp else None)
            elif (item["role"] == "user" and _SETTLED.search(body)
                  and not re.search(r"吗|[?？]|是否|还没|未解决|如果|不是", body)):
                refs = set(_REFERENCE.findall(body))
                direct = (previous and previous.get("role") == "assistant" and not previous.get("_pending")
                          and re.fullmatch(r"(?:好[的吧]?[,，]?)?(?:先|就|不动|别动|观察|不用管|了|吧|[ 、，。！!])+", body))
                if direct and not previous.get("_proactive"):
                    refs = set(_REFERENCE.findall(previous["content"]))
                    direct = False
                if len(refs) == 1 or direct:
                    candidates = []
                    for line, delivered in c.execute(
                            """select body,delivered_at from wechat_notices
                               where resolved_at is null and delivered_at between ? and ? order by delivered_at desc""",
                            (since, stamp)):
                        if refs:
                            if refs != set(_REFERENCE.findall(line)):
                                continue
                        elif (line != previous["content"].strip() or stamp - delivered > ALERT_WINDOW
                              or len(_REFERENCE.findall(line)) > 1):
                            continue
                        candidates.append((line, delivered))
                    if len({alert_key(line) for line, _ in candidates}) == 1:
                        c.executemany("""update wechat_notices set resolved_at=?
                                         where body=? and delivered_at=? and resolved_at is null""",
                                      [(stamp, *row) for row in candidates])
            previous = item
        records = c.execute("""select body,created_at,delivered_at,resolved_at from wechat_notices
                               where delivered_at between ? and ? order by delivered_at""",
                            (since, received_ts)).fetchall()

    closed = {(line, delivered): created for line, created, delivered, resolved in records
              if resolved and resolved < received_ts}
    history = []
    for item in messages:
        if item.get("_proactive") and item.get("role") == "assistant" and closed:
            stamp = int(parse_ts_epoch(item.get("_ts"), tz=tz) or 0)
            lines = []
            for line in item["content"].splitlines():
                created = closed.get((line.strip(), stamp))
                if created:
                    when = dt.datetime.fromtimestamp(created, tz).strftime("%m-%d %H:%M")
                    related = set(_REFERENCE.findall(question)).intersection(_REFERENCE.findall(line))
                    line = f"（{when} 提醒已闭环）" + (line if related else "")
                lines.append(line)
            item = dict(item, content="\n".join(lines))
        history.append(item)
    return history, records


_ALERT_RECENCY = re.compile(
    r"(?:刚才|刚刚)(?=\s*(?:小店(?:那边)?|shop-ops|系统)?\s*"
    r"(?:上报|报了|发来|触发|收到|推送|出现|发生|升级|[#E]\d+|" + _ALERT.pattern + r"))", re.I
)


def date_old_alerts(reply, records, now, tz=None):
    """Correct false recency in a generated reply without dropping any of its content."""
    if not records or not re.search("刚才|刚刚", reply):
        return reply
    latest = {}
    for body, created, delivered, resolved in records:
        for ref in _REFERENCE.findall(body):
            latest[ref] = (created, resolved)

    def correct(match):
        sentence = match.group()
        refs = set(_REFERENCE.findall(sentence))
        if len(refs) == 1 and _ALERT.search(sentence):
            created, closed = latest.get(next(iter(refs)), (now, None))
            if closed and now - created > ALERT_WINDOW:
                when = dt.datetime.fromtimestamp(created, tz).strftime("%m-%d %H:%M")
                return _ALERT_RECENCY.sub(when, sentence)
        return sentence

    return re.sub(r"[^，,；;。！？\n]+", correct, reply)


def record_proactive_turn(c, text, *, now=None, delivered=True, created_at=None):
    """Record acceptance once, independently of later pending-message retries."""
    if not isinstance(text, str) or not (body := text.strip()) or body.startswith("[SILENT]"):
        return
    with contextlib.suppress(Exception):
        stamp = int(time.time() if now is None else now)
        # Never commit or roll back an enclosing outbox transaction.
        with contextlib.nullcontext() if c.in_transaction else c:
            if delivered and alert_key(body):
                # An inbox push can be delayed. Only inherit a single unambiguous
                # origin, never assign the oldest event time to an entire digest.
                if created_at is None:
                    with contextlib.suppress(sqlite3.Error):
                        row = c.execute(
                            """select min(q.created_at) from inbox_batch b join inbox_queue q on q.batch=b.id
                               where b.state='sent' and b.sent_at between ? and ? and b.message=?
                               and q.suppressed=0 having count(*)=1""", (stamp - 1, stamp, body)).fetchone()
                        if row:
                            created_at = row[0]
                with contextlib.suppress(sqlite3.Error):
                    _record_notices(c, body, stamp, created_at)
            row = c.execute(
                """insert into turns(sid,role,text,ts)
                   select 'wechat-owner','assistant',?,?
                   where not exists (
                       select 1 from (select role,text,ts from turns where sid='wechat-owner'
                                      order by rowid desc limit 1)
                       where role='assistant' and text=? and ts>? and ts<=?
                   )""",
                (body, stamp, body, stamp - 300, stamp),
            )
            if row.rowcount:
                with contextlib.suppress(sqlite3.Error):
                    from alwayson import record_wechat_event

                    record_wechat_event(c, "notice" if delivered else "pending_notice", body)


def supplement_wechat_notices(c, messages, *, wechat_log, received_ts):
    """Bridge delayed gateway logs without treating queued alerts as delivered offers."""
    from alwayson import _wechat_text_parts, parse_ts_epoch

    with contextlib.suppress(sqlite3.Error):
        notices = dict(c.execute(
            "select body,kind from wechat_chat_events where kind in ('notice','pending_notice') order by seq"
        ))
        if not notices:
            return
        if not wechat_log:
            for msg in messages:
                if msg["role"] == "assistant" and msg["content"] in notices:
                    msg["_proactive"] = True
                    if notices[msg["content"]] == "pending_notice":
                        msg["_pending"] = True
            return
        latest = parse_ts_epoch(messages[-1].get("_ts")) if messages else None
        logged = {m["content"].strip() for m in messages if m["role"] == "assistant"}
        rows = c.execute(
            """select role,text,ts from turns where sid='wechat-owner'
               order by rowid desc limit 6"""
        ).fetchall()
        added = []
        for role, body, stamp in rows:
            if role != "assistant" or body not in notices:
                break
            if not stamp or stamp < (latest or 0) or stamp > received_ts or notices[body] != "notice":
                continue
            if body not in logged and not any(part in logged for _, part in _wechat_text_parts(body)):
                added.append({"role": "assistant", "content": body, "_ts": stamp, "_proactive": True})
        messages.extend(reversed(added))


def recent_wechat(max_items=32, max_chars=32000, cfg=None, *, redact=None):
    """Read owner exchanges in append order. Prompt callers can redact before clipping.

    Leave content untouched by default so exact-quote checks still see the user's words.
    """
    if max_items <= 0 or max_chars <= 0:
        return []
    directory = xc.resolve_path(cfg, "weclaw_dir", "~/.weclaw")
    recent = []
    remaining = max_chars
    try:
        owner = json.loads((directory / "router-owner.json").read_text())
        if not isinstance(owner, dict) or not owner.get("User") or not owner.get("Account"):
            return []
        for path in sorted((directory / "logs").glob("????-??-??.jsonl"), reverse=True)[:3]:
            with path.open("rb") as stream:
                offset = max(0, stream.seek(0, os.SEEK_END) - 512 * 1024)
                stream.seek(offset)
                if offset:
                    stream.readline()
                lines = stream.readlines()
            for line in reversed(lines):
                if not line.endswith(b"\n"):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                stamp = record.get("ts")
                if isinstance(stamp, str):
                    stamp = stamp.strip()
                elif not isinstance(stamp, (float, int)) or isinstance(stamp, bool):
                    stamp = ""
                is_proactive = record.get("direction") == "proactive"
                if is_proactive and str(record.get("status")).casefold() in _NOT_DELIVERED:
                    continue
                for role, content in reversed(owner_messages(record, owner)):
                    if redact is not None:
                        content = redact(content)
                    item = {"role": role, "content": content[:min(remaining, 9000)]}
                    if stamp:
                        item["_ts"] = stamp
                    if is_proactive and role == "assistant":
                        item["_proactive"] = True
                        if record.get("created_at"):
                            item["_created_at"] = record["created_at"]
                    recent.append(item)
                    remaining -= len(recent[-1]["content"])
                    if len(recent) >= max_items or not remaining:
                        return recent[::-1]
    except (OSError, ValueError, KeyError):
        pass
    return recent[::-1]


def wechat_turn_updates(previous, deliveries, inbound):
    """Refresh assistant receipts. Only claimed queue records can supply user text."""
    from alwayson import _wechat_text_parts, parse_ts_epoch

    seen = {(m.get("_ts"), m["content"]) for m in previous
            if m["role"] == "assistant" and "_seq" not in m}
    fresh = []
    for m in reversed(recent_wechat()):
        if m["role"] == "assistant" and (m.get("_ts"), m["content"]) in seen:
            break
        fresh.append(m)
    fresh.reverse()

    # Match backwards so repeated approvals use distinct, recent log entries.
    # Log entries locate the claimed messages, never supply new user text.
    def locate(role, matches, end, received=None):
        for i in range(end - 1, -1, -1):
            if fresh[i]["role"] == role and fresh[i]["content"].strip() in matches:
                return i
        if received:
            # Intake can precede the matching inbound log line.
            for i in range(end):
                if "_ts" in fresh[i] and (parse_ts_epoch(fresh[i]["_ts"]) or 0) > received:
                    return i
        return end

    # A local push may appear in multiple chunks or only on a later hop.
    def copies(body):
        return {body.strip()} | {part.strip() for _, part in _wechat_text_parts(body)}

    logged_parts = set()
    for m in previous:
        if "_seq" in m:
            logged_parts.update(copies(m["content"]))
    reports = []
    end = len(fresh)
    for seq, _, body in sorted(deliveries, key=lambda row: row[0], reverse=True):
        parts = copies(body)
        logged_parts.update(parts)
        end = locate("assistant", parts, end)
        reports.append((seq, end, {"role": "assistant", "content": body, "_proactive": True, "_seq": seq}))

    # For an unindexed queue file, use log order to find the next report.
    # Keep it before the next claimed user message even if both logs are late.
    users = []
    end = len(fresh)
    next_seq = float("inf")
    for seq, text, *received in reversed(inbound):
        end = locate("user", {text[:9000].strip()}, end, received[0] if received else None)
        if seq is None:
            seq = min((s for s, pos, _ in reports if end < pos < len(fresh) and s < next_seq),
                      default=next_seq)
        next_seq = seq
        users.append((seq, end, {"role": "user", "content": text}))

    # Sequence order wins over gateway latency. Insert each local message at
    # its log position or immediately before the next local event, whichever
    # comes first. Stable sorting preserves queued users on equal fallback keys.
    slots = [[] for _ in range(len(fresh) + 1)]
    limit = len(fresh)
    for _, position, message in sorted(reports + users, key=lambda row: row[0], reverse=True):
        limit = min(limit, position)
        slots[limit].append(message)

    result = []
    for i, m in enumerate(fresh):
        result.extend(reversed(slots[i]))
        if m["role"] == "assistant" and m["content"].strip() not in logged_parts:
            result.append(m)
    result.extend(reversed(slots[-1]))
    return result


def sync_wechat(c):
    from router_core import lock

    directory = xc.resolve_path(None, "weclaw_dir", "~/.weclaw")
    owner = json.loads((directory / "router-owner.json").read_text())
    with lock("wechat-history"):
        for path in sorted((directory / "logs").glob("????-??-??.jsonl")):
            stat = path.stat()
            cursor_key = f"wx-cursor:{path.name}:{stat.st_ino}"
            offset = c.execute(
                "select v from settings where k=?", (cursor_key,)
            ).fetchone()
            pos = int(offset[0]) if offset else 0
            if pos == stat.st_size:
                continue
            if pos > stat.st_size:
                pos = 0
            groups = {}
            with path.open("rb") as f:
                f.seek(pos)
                while line := f.readline():
                    if not line.endswith(b"\n"):
                        break
                    try:
                        r = json.loads(line)
                        stamp = r["ts"]
                        day = (
                            dt.datetime.fromisoformat(stamp)
                            .astimezone(xc.get_tz())
                            .date()
                            .isoformat()
                        )
                    except (KeyError, ValueError):
                        pos = f.tell()
                        continue
                    for role, content in owner_messages(r, owner):
                        key = stable(f"{path.name}:{pos}:{role}:{stamp}")
                        groups.setdefault(day, []).append(message(role, content, stamp, key))
                    pos = f.tell()
            for day, rows in groups.items():
                append(stable("wx:" + day), "微信对话 · " + day, rows, historical=True)
            with c:
                c.execute(
                    "insert or replace into settings values(?,?)",
                    (cursor_key, str(pos)),
                )


def model_request(cfg, headers, body, *, title, prompt, timeout, sid=None):
    # Persist the visible request before calling the provider, including failed calls.
    sid = sid or str(uuid.uuid4())
    stamp = now()
    append(sid, title, [message("user", prompt, stamp, str(uuid.uuid4()))])
    label_auto(sid)
    try:
        try:
            response = _model_post(cfg["url"], headers, body, timeout)
        except urllib.error.HTTPError as first:
            response = _backup_key(headers, body, timeout, first)
    except Exception as error:
        detail = f"模型调用失败 · {type(error).__name__}"
        append(
            sid,
            title,
            [message("assistant", detail, now(), str(uuid.uuid4()), cfg["model"])],
        )
        raise
    visible = [
        b for b in response.get("content", []) if b.get("type") in {"text", "tool_use"}
    ]
    if not any(b["type"] == "tool_use" or b.get("text", "").strip() for b in visible):
        visible = "模型未返回可显示的正文。"
    row = message("assistant", visible, now(), str(uuid.uuid4()),
                  response.get("model") or cfg["model"], response.get("usage"))
    row["message"]["stop_reason"] = response.get("stop_reason")
    append(sid, title, [row])
    return response


def import_briefs(c):
    for r in c.execute("""select e.id,e.body,e.attempt,b.data from phone_briefs b
                          join events e on e.id=b.event where e.attempt>0"""):
        sid = stable("historical-brief:" + str(r["id"]))
        stamp = dt.datetime.fromtimestamp(r["attempt"], tz=dt.timezone.utc).isoformat()
        from mobile import format_brief

        append(
            sid,
            f"历史通知整理 · 事件 {r['id']}",
            [
                message("user", r["body"], stamp, stable(sid + ":input")),
                message(
                    "assistant",
                    format_brief(json.loads(r["data"])),
                    stamp,
                    stable(sid + ":output"),
                ),
            ],
            historical=True,
        )
        label_auto(sid)

    for row in c.execute("""select p.id,p.slot,p.reply,p.state,b.data,j.id as job
        from phone_choices p join phone_briefs b on b.event=p.event
        left join jobs j on j.origin='phone:'||p.id where p.reply is not null"""):
        if not row["job"]:
            continue
        from router_core import ROOT

        meta = ROOT / "jobs" / row["job"] / "meta.json"
        if not meta.is_file():
            continue
        start = json.loads(meta.read_text()).get("started")
        if not isinstance(start, (int, float)):
            continue
        stamp = dt.datetime.fromtimestamp(start, tz=dt.timezone.utc).isoformat()
        title = json.loads(row["data"])["items"][row["slot"] - 1]["title"]
        sid = stable("historical-choice:" + str(row["id"]))
        reply = f"匹配事项：{title}\n派工记录：{row['job']}\n依据已保存的决定和任务记录回填。"
        append(
            sid,
            "历史微信决定 · " + title,
            [
                message("user", row["reply"], stamp, stable(sid + ":input")),
                message("assistant", reply, stamp, stable(sid + ":output")),
            ],
            historical=True,
        )
        label_auto(sid)


if __name__ == "__main__":
    import sys

    from router_core import db

    conn = db()
    sync_wechat(conn)
    if "--backfill" in sys.argv:
        import_briefs(conn)


# 2026-11-29 主会话：主 key 报错（上游中转返回 502 Upstream access forbidden / 400 Upstream rejected）时，
#   主 key 报错时用 ${XIAOR_HOME}/secrets/backup_settings.json 的备用 key 重试一次。
#   还原：session_history.py.bak-20261129-failover。
_SECRETS = xc.resolve_path(None, "secrets_dir", "secrets")
_BACKUP = _SECRETS / "backup_settings.json"
_FAILLOG = _SECRETS / "key_failover.log"


def _backup_key(headers, body, timeout, first):
    code = getattr(first, "code", None)
    if not isinstance(first, urllib.error.HTTPError) or code not in (400, 401, 402, 403, 404, 429, 502, 503) or not _BACKUP.exists():
        raise first
    env = json.loads(_BACKUP.read_text())["env"]
    url = env["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1/messages"
    h = dict(headers)
    h["Authorization"] = "Bearer " + env["ANTHROPIC_AUTH_TOKEN"]
    try:
        with open(_FAILLOG, "a") as f:
            f.write(f"{dt.datetime.now(xc.get_tz()):%Y-%m-%d %H:%M:%S} router {code} 主 key 失败，换备用 key 重试\n")
    except OSError:
        pass
    return _model_post(url, h, body, timeout)


# 模型请求可通过 ROUTER_MODEL_PROXY 走本机代理；代理连不上（非 HTTP 错误）时回退直连一次。
_MODEL_PROXY = os.environ.get("ROUTER_MODEL_PROXY", "http://127.0.0.1:7890")


def _model_post(url, headers, body, timeout):
    import urllib.request
    req = urllib.request.Request(url, headers=headers or {}, data=json.dumps(body).encode())
    if _MODEL_PROXY:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": _MODEL_PROXY, "https": _MODEL_PROXY}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, ConnectionError) as e:
            if not isinstance(getattr(e, "reason", e), (ConnectionRefusedError, ConnectionResetError, OSError)):
                raise
    from router_core import read_json
    return read_json(url, headers, body, timeout=timeout)
