#!/usr/bin/env python3
import json
import re
import subprocess
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import alwayson
import casebook
import evolve_client
import xiaor_config as xc
from decision_review import verify_choice
from mobile import brief, clip, decision_text, remember_view
from router_core import (
    CFG,
    CORE,
    ROOT,
    STATE,
    _pid_is_alive,
    db,
    dispatch,
    lock,
    read_json,
    record_event,
    save,
    setting,
    systems,
    workers,
)


def collect(c):
    first = not setting(c, "initialized")
    for p in sorted((ROOT / "router/mailbox/inbox").glob("*.msg")):
        if setting(c, "mail:" + p.name):
            continue
        content = p.read_text(errors="replace").strip().split("\t", 2)
        if len(content) == 3 and content[0] in workers():
            n = record_event(c, "mail:" + p.name, content[0], content[2])
            if first:
                c.execute("update events set sent=1 where id=?", (n,))
        save(c, "mail:" + p.name, "1")
    for s in systems():
        key = "monitor:" + s["name"]
        save(c, "monitor-sample:"+s["name"], f"{s['name']} {s['status']} · Beszel 采样 {s['updated']}")
        prev = setting(c, key)
        if prev and prev != s["status"] and not setting(c, "mute:" + key):
            record_event(
                c,
                key + ":" + s["updated"],
                "router",
                f"Beszel 主机 {s['name']} 从 {prev} 变为 {s['status']}，采样更新 {s['updated']}。",
            )
        # Keep only the current unresolved incident for this exact host.
        prefix = key + ":"
        with c:
            c.execute("""update events set status='closed' where status='open'
                        and substr(source,1,length(?))=? and
                        (? or id < (select max(id) from events where substr(source,1,length(?))=?))""",
                      (prefix, prefix, s["status"] == "up" or bool(setting(c, "mute:" + key)), prefix, prefix))
        save(c, key, s["status"])
    save(c, "initialized", "1")


JOB_SUMMARY_LIMIT = 4500
COMPLETION_TAIL_MAX_LOOKBACK = 262144
COMPLETION_MAX_LINE_BYTES = 524288

_WATCH_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
    re.DOTALL,
)
_WATCH_URL_CRED_RE = re.compile(
    r"(?i)\b((?:https?|ftps?|s?ftp|ssh|postgres(?:ql)?|mysql|rediss?|mongodb(?:\+srv)?|amqps?|socks[45]h?|wss?)://)([^/\s:@]*):([^/\s@]+)@"
)
_WATCH_PIPE_PASS_RE = re.compile(r"(?i)\b(?:echo|printf)[ \t]+[^|\r\n]{1,240}\|[ \t]*(?:[A-Za-z0-9_./-]{0,120}/)?(?:sudo|su|passwd|chpasswd|sshpass)\b")
_WATCH_COOKIE_RE = re.compile(r"""(?i)(?:"(?:set-)?cookie"[ \t]*:[ \t]*"(?:\\.|[^"\\\r\n])*"|(?:^|[\s,'"( -])(?:set-)?cookie[ \t]*[:=][ \t]*(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^,\r\n}]+))""")
_WATCH_ENV_SECRET_RE = re.compile(
    r"""(?i)\b(?:[A-Z0-9_]*_(?:PWD|PASS(?:WD|WORD)?|SECRET|TOKEN|KEY|AUTH|CRED(?:ENTIAL)?)|(?:MYSQL_PWD|PGPASSWORD|SSHPASS|PASSWORD|PASSWD|SECRET|TOKEN|APIKEY|API_KEY|ACCESS_KEY|ACCESSKEY|PRIVATE_KEY|CREDENTIAL|AUTH_TOKEN))=(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])+|'(?:\\.|[^'"\\\r\n])+|(?:\\[^\r\n]|[^\s;&|"'\\])+)"""
)
_WATCH_CLI_CMD_RE = re.compile(r"(?i)(?<![A-Za-z0-9_.-])(curl|redis-cli|mysql|mysqldump)(?![A-Za-z0-9_.-])")
_WATCH_SECRET_RE = re.compile(
    r"""(?i)(?:authorization[ \t]*[:=][ \t]*(?:bearer|basic|token)[ \t]+\S+|\b(?:bearer|basic)[ \t]+[A-Za-z0-9._~+/=-]{6,}|(?<![A-Za-z0-9_-])(?:--user|--proxy-user|--token|--api[-_]?key|--apikey|--secret|--password|--passwd|--auth|--bearer|--private[-_]?key|--access[-_]?key|--client[-_]?secret|--session[-_]?token|--cookie)(?:=|[ \t]+)(?:"[^"]*"|'[^']*'|[^\s"'\\]+)|(?:-H|--header)[ \t]+(?:"[^"]*(?:authorization|api[-_]?key|cookie|token)[^"]*"|'[^']*(?:authorization|api[-_]?key|cookie|token)[^']*'|[^\s"']*(?:authorization|api[-_]?key|cookie|token)[^\s"']*)|(?:password|passwd|token|secret|api[_-]?key|apikey|access[_-]?key|accesskey|authorization|x-api-key|client[_-]?secret|session[_-]?id|sid)["']?[ \t]*[:=][ \t]*(?:"[^"]*"|'[^']*'|[^\s,;]+)|\b(?:sk-|adm_sc_|cct_|AIza|ghp_|gho_|github_pat_|glpat-|xox[baprs]-|AKIA)[A-Za-z0-9._~+/=-]*|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+)"""
)
_WATCH_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:cookie|authorization|token|secret|passwd|password|mysql_pwd|pgpassword|sshpass|(?:^|[-_])pwd(?:$|[-_])|apikey|api[_-]?key|accesskey|access[_-]?key|session[_-]?id|sessionid|private[_-]?key|privatekey|credential|passphrase|(?:^|[-_])sid(?:$|[-_]))"
)


def _sanitize_utf8(text: str) -> str:
    return str(text or "").encode("utf-8", "replace").decode("utf-8")


def _redact_cli_auth_flags(s: str, placeholder: str = "[REDACTED]") -> str:
    low = s.lower()
    if "curl" not in low and "redis-cli" not in low and "mysql" not in low:
        return s
    n = len(s)
    spans = []
    pos = 0
    while pos < n:
        m = _WATCH_CLI_CMD_RE.search(s, pos)
        if not m:
            break
        cmd = m.group(1).lower()
        i = m.end()
        expect_val = False
        while i < n:
            while i < n and s[i] in " \t":
                i += 1
            if i >= n:
                break
            ch = s[i]
            if ch in "\r\n;|&":
                break
            if ch == '"' and (i + 1 >= n or s[i + 1] in ",}]\r\n"):
                break
            if ch == "'" and (i + 1 < n and s[i + 1] in ",}]"):
                break
            tok_start = i
            in_sq = in_dq = in_ejq = False
            while i < n:
                c = s[i]
                if in_sq:
                    if c == "'":
                        in_sq = False
                    i += 1
                    continue
                if in_dq:
                    if c == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if c == '"':
                        in_dq = False
                    i += 1
                    continue
                if in_ejq:
                    if c == "\\" and i + 1 < n and s[i + 1] == '"':
                        in_ejq = False
                        i += 2
                        continue
                    if c == "\\" and i + 1 < n:
                        i += 2
                        continue
                    i += 1
                    continue
                if c in " \t\r\n;|&":
                    break
                if c == '"' and (i + 1 >= n or s[i + 1] in ",}]\r\n"):
                    break
                if c == "'" and (i + 1 < n and s[i + 1] in ",}]"):
                    break
                if c == "'":
                    in_sq = True
                    i += 1
                elif c == '"':
                    in_dq = True
                    i += 1
                elif c == "\\" and i + 1 < n and s[i + 1] == '"':
                    in_ejq = True
                    i += 2
                elif c == "\\" and i + 1 < n:
                    i += 2
                else:
                    i += 1
            tok_end = i
            if tok_end == tok_start:
                i += 1
                continue
            tok = s[tok_start:tok_end]
            if in_sq or in_dq or in_ejq:
                end_trim = tok_end
                while end_trim > tok_start and s[end_trim - 1] in '"}]':
                    end_trim -= 1
                if expect_val or any(k in tok for k in ("-u", "-U", "--user", "--proxy-user", "-a", "--pass", "-p", "--password")):
                    spans.append((tok_start, max(tok_start, end_trim)))
                break
            if expect_val:
                spans.append((tok_start, tok_end))
                expect_val = False
                continue
            if cmd == "curl":
                if tok in ("-u", "-U", "--user", "--proxy-user"):
                    expect_val = True
                elif tok.startswith(("--user=", "--proxy-user=")):
                    spans.append((tok_start + tok.index("=") + 1, tok_end))
                elif tok.startswith(("-u", "-U")) and len(tok) > 2:
                    spans.append((tok_start + (3 if tok[2] == "=" else 2), tok_end))
                elif tok.startswith("-") and not tok.startswith("--") and len(tok) > 2:
                    for idx_f, fc in enumerate(tok[1:], 1):
                        if fc in ("u", "U"):
                            if idx_f + 1 < len(tok):
                                spans.append((tok_start + idx_f + 1, tok_end))
                            else:
                                expect_val = True
                            break
            elif cmd == "redis-cli":
                if tok in ("-a", "--pass", "--user"):
                    expect_val = True
                elif tok.startswith(("--pass=", "--user=")):
                    spans.append((tok_start + tok.index("=") + 1, tok_end))
                elif tok.startswith("-a") and len(tok) > 2:
                    spans.append((tok_start + (3 if tok[2] == "=" else 2), tok_end))
            elif cmd in ("mysql", "mysqldump"):
                if tok == "--password":
                    expect_val = True
                elif tok.startswith("--password="):
                    spans.append((tok_start + tok.index("=") + 1, tok_end))
                elif tok.startswith("-p") and len(tok) > 2:
                    spans.append((tok_start + (3 if tok[2] == "=" else 2), tok_end))
        pos = max(i, m.end())
    if not spans:
        return s
    out = []
    last = 0
    for st, ed in spans:
        if st < last:
            continue
        out.append(s[last:st])
        out.append(placeholder)
        last = ed
    out.append(s[last:])
    return "".join(out)


def _redact_watch_text(text: str) -> str:
    if not text:
        return ""
    s = _sanitize_utf8(text)
    s = _WATCH_PEM_RE.sub("[REDACTED_KEY]", s)
    s = _WATCH_PIPE_PASS_RE.sub("[REDACTED_PIPE_CMD]", s)
    s = _redact_cli_auth_flags(s, "[REDACTED]")
    s = _WATCH_URL_CRED_RE.sub(r"\1[REDACTED]@", s)
    s = _WATCH_COOKIE_RE.sub(" [REDACTED_COOKIE]", s)
    s = _WATCH_ENV_SECRET_RE.sub("[REDACTED]", s)
    s = _WATCH_SECRET_RE.sub("[REDACTED]", s)
    return s


def _redact_watch_obj(obj, _depth=0):
    if _depth > 8:
        return "[TRUNCATED]"
    if isinstance(obj, dict):
        return {
            _sanitize_utf8(k): (
                "[REDACTED]" if isinstance(k, str) and _WATCH_SENSITIVE_KEY_RE.search(k)
                else _redact_watch_obj(v, _depth + 1)
            )
            for k, v in list(obj.items())[:100]
        }
    if isinstance(obj, list):
        return [_redact_watch_obj(v, _depth + 1) for v in obj[:100]]
    if isinstance(obj, str):
        return _redact_watch_text(obj)
    return obj


def _seek_completion_tail(stream, max_lookback=COMPLETION_TAIL_MAX_LOOKBACK):
    """Seek near EOF and walk back to a record boundary with a hard lookback cap."""
    block = 65536
    end_pos = stream.seek(0, 2)
    floor = max(0, end_pos - max(block, int(max_lookback)))
    start = max(0, end_pos - block)
    truncated = False
    while start > floor:
        previous = max(floor, start - block)
        stream.seek(previous)
        newline = stream.read(start - previous).rfind(b"\n")
        if newline >= 0:
            start = previous + newline + 1
            break
        start = previous
    else:
        if start > 0:
            truncated = True
    stream.seek(start)
    return truncated


def _extract_result_event(item):
    """Return (matched, biz_ok, summary_text) for agy / Claude / legacy result events."""
    if not isinstance(item, dict):
        return False, True, ""
    if item.get("event") == "result":
        res = item.get("result")
        if not isinstance(res, dict):
            return False, True, ""
        status = str(res.get("status") or "").strip().upper()
        err = res.get("error")
        resp = res.get("response")
        if not (isinstance(resp, str) and resp.strip()):
            resp = res.get("text")
        has_resp = isinstance(resp, str) and bool(resp.strip())
        if not err and not item.get("is_error") and not status and not has_resp:
            # Malformed/empty result dict: ignore rather than clobbering a prior valid result in the same turn.
            return False, True, ""
        is_err = bool(err) or bool(item.get("is_error")) or (bool(status) and status not in ("SUCCESS", "OK"))
        if is_err:
            parts = []
            if err:
                parts.append(err if isinstance(err, str) else json.dumps(_redact_watch_obj(err), ensure_ascii=False))
            if has_resp and resp.strip() not in "".join(parts):
                parts.append(resp.strip())
            return True, False, "\n".join(parts).strip() or f"任务结果未确认成功({status or 'ERROR'})"
        return True, True, resp.strip() if isinstance(resp, str) else ""
    if item.get("type") == "result":
        subtype = str(item.get("subtype") or "").strip().lower()
        term = str(item.get("terminal_reason") or "").strip().lower()
        term_err = bool(term and term not in ("completed", "end_turn", "stop_sequence", "success"))
        is_err = (
            bool(item.get("is_error"))
            or subtype.startswith("error")
            or term_err
        )
        err = item.get("error")
        res = item.get("result")
        if not (isinstance(res, str) and res.strip()):
            res = item.get("text")
        if is_err or err:
            parts = []
            if err:
                parts.append(err if isinstance(err, str) else json.dumps(_redact_watch_obj(err), ensure_ascii=False))
            elif term_err:
                parts.append(f"terminal_reason={term}")
            if isinstance(res, str) and res.strip():
                parts.append(res.strip())
            return True, False, "\n".join(parts).strip() or "任务返回错误结果"
        clean_res = res.strip() if isinstance(res, str) else ""
        if not clean_res and subtype != "success":
            # Empty result without explicit subtype=="success": ignore so trailing empty lines don't clobber valid text,
            # while a standalone empty result leaves final_state=="none" (unconfirmed).
            return False, True, ""
        return True, True, clean_res
    if item.get("type") == "turn.completed":
        return True, True, ""
    if item.get("type") == "turn.failed":
        err = item.get("error")
        etxt = (err if isinstance(err, str) else json.dumps(_redact_watch_obj(err), ensure_ascii=False)) if err else "Codex 回合失败"
        return True, False, etxt
    if item.get("type") == "error" or item.get("event") == "error":
        err = item.get("error") or item.get("message") or item.get("detail")
        etxt = (err if isinstance(err, str) else json.dumps(_redact_watch_obj(err), ensure_ascii=False)) if err else "任务返回错误事件"
        return True, False, etxt
    return False, True, ""


def _unit_is_live(jid: str) -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", "--property=LoadState,ActiveState,Job",
             f"agentctl-job-{jid}.service"], capture_output=True, text=True, timeout=5, check=False
        )
        if r.returncode != 0:
            return True  # unreachable manager -> stay conservative
        props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        active = props.get("ActiveState", "")
        job = props.get("Job", "")
        return bool(job and job != "0") or active in ("activating", "active", "reloading", "deactivating")
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def _resolve_job_terminal_outcome(d: Path):
    """Return outcome string if job is confirmed terminated, else None (keep retrying)."""
    end = d / "exit"
    if end.exists():
        raw_code = end.read_text(encoding="utf-8", errors="replace").strip()
        # Empty or non-integer exit file indicates a concurrent write window -> retry next tick.
        if not re.fullmatch(r"-?\d+", raw_code):
            return None
        return "结束" if raw_code == "0" else "失败"
    if (d / "cancelled").exists():
        return "已取消"
    if d.exists() and time.time() - d.stat().st_mtime > 90:
        pid_file = d / "pid"
        pgid_file = d / "pgid"
        pid = pid_file.read_text(encoding="utf-8", errors="replace").strip() if pid_file.exists() else ""
        pgid = pgid_file.read_text(encoding="utf-8", errors="replace").strip() if pgid_file.exists() else ""
        if _pid_is_alive(pid) or _pid_is_alive(pgid):
            return None
        if (d / "unit").exists() and ((d / "launch-unknown").exists() or _unit_is_live(d.name)):
            return None
        return "已中断"
    return None


def _complete_one_job(c, r, outcome: str):
    d = ROOT / "jobs" / r["id"]
    if r["worker"] not in workers() and r["worker"] != "router":
        raise ValueError("未知目标")
    ok = outcome == "结束"
    summary = ""
    last_codex_msg = ""
    final_state = "none"  # "none" | "ok" | "error" | "unconfirmed"
    log = d / "events.jsonl"
    if log.exists():
        try:
            with log.open("rb") as f:
                if _seek_completion_tail(f):
                    final_state = "unconfirmed"
                    summary = ""
                    last_codex_msg = ""
                while True:
                    raw_line = f.readline(COMPLETION_MAX_LINE_BYTES + 1)
                    if not raw_line:
                        break
                    if len(raw_line) > COMPLETION_MAX_LINE_BYTES:
                        final_state = "unconfirmed"
                        summary = ""
                        last_codex_msg = ""
                        while raw_line and not raw_line.endswith(b"\n"):
                            raw_line = f.readline(65536)
                        continue
                    stripped_line = raw_line.strip()
                    if not stripped_line:
                        continue
                    try:
                        item = json.loads(stripped_line)
                    except (UnicodeError, ValueError, RecursionError):
                        if stripped_line.startswith(b"{"):
                            final_state = "unconfirmed"
                            summary = ""
                            last_codex_msg = ""
                        continue
                    if not isinstance(item, dict):
                        continue
                    ev_k = item.get("event")
                    ty_k = item.get("type")
                    if ty_k == "item.completed" and isinstance(item.get("item"), dict):
                        it_c = item["item"]
                        if it_c.get("type") == "agent_message" and isinstance(it_c.get("text"), str) and it_c["text"].strip():
                            last_codex_msg = it_c["text"].strip()
                    matched, item_ok, item_text = _extract_result_event(item)
                    if matched:
                        final_state = "ok" if item_ok else "error"
                        if ty_k == "turn.completed" and not item_text and last_codex_msg:
                            summary = last_codex_msg
                        else:
                            summary = item_text
                    elif ev_k in ("init", "step_update") or ty_k in (
                        "system", "stream_event", "thread.started", "turn.started", "assistant", "item.started",
                    ):
                        if ev_k == "init" or ty_k in ("system", "thread.started", "turn.started"):
                            final_state = "none"
                            summary = ""
                            last_codex_msg = ""
                        elif final_state in ("ok", "error"):
                            final_state = "none"
                            summary = ""
        except (OSError, ValueError, RecursionError, TypeError, OverflowError):
            final_state = "unconfirmed"
            summary = ""
            last_codex_msg = ""
    else:
        final_state = "unconfirmed"
    if ok and final_state == "error":
        ok = False
        outcome = "失败"
    elif ok and final_state != "ok":
        ok = False
        outcome = "结束（最终结果待核实）"
        summary = ""
    summary = _redact_watch_text(summary)
    if len(summary) > JOB_SUMMARY_LIMIT:
        summary = summary[:JOB_SUMMARY_LIMIT] + f"\n【摘要已截断】完整记录见 {log.absolute()}"
    elif final_state not in ("ok", "error"):
        summary = (summary + "\n" if summary else "") + f"【日志缺少有效最终结果（可能为空、过长或损坏），原事件未自动结案】完整记录见 {log.absolute()}"
    body = _sanitize_utf8(f"{r['worker']} 任务 {r['id']} {outcome}。\n" + summary)
    c.execute(
        "insert or ignore into events(source,worker,body) values(?,?,?)",
        ("job:" + r["id"], r["worker"], body),
    )
    if r["origin"].startswith("event:") and ok:
        c.execute(
            "update events set status='closed' where id=?",
            (r["origin"].split(":")[1],),
        )
    c.execute("update jobs set reported=1 where id=?", (r["id"],))
    c.commit()


def completions(c):
    for r in c.execute("select * from jobs where reported=0").fetchall():
        d = ROOT / "jobs" / r["id"]
        try:
            outcome = _resolve_job_terminal_outcome(d)
        except (OSError, ValueError, OverflowError):
            # Terminal status not confirmed (e.g. transient PID/stat read error); retry on next tick.
            continue
        if outcome is None:
            continue
        try:
            _complete_one_job(c, r, outcome)
        except ValueError:
            c.rollback()
            raise
        except Exception as exc:  # noqa: BLE001 - isolate failed jobs from their siblings
            # Confirmed-terminated job hit unexpected parse/write error: degrade safely without blocking siblings.
            c.rollback()
            body = _sanitize_utf8(
                f"{r['worker']} 任务 {r['id']} 结束（日志解析异常待核实：{type(exc).__name__}）。"
            )
            if r["worker"] in workers() or r["worker"] == "router":
                c.execute(
                    "insert or ignore into events(source,worker,body) values(?,?,?)",
                    ("job:" + r["id"], r["worker"], body),
                )
            c.execute("update jobs set reported=1 where id=?", (r["id"],))
            c.commit()


def quiet_hours():
    return xc.in_quiet_hours()


REMINDER_INTERVAL = 24 * 3600
MAX_REMINDERS = 2


def due_choices(c, now):
    if quiet_hours() or int(setting(c, "phone-reminder-retry-after","0")) > int(now.timestamp()):
        return []
    last_digest = int(setting(c, "phone-last-reminder-digest", "0"))
    if last_digest and int(now.timestamp()) < last_digest + REMINDER_INTERVAL:
        return []
    rows = c.execute("""select p.id,p.slot,b.data from phone_choices p join events e on e.id=p.event
        join phone_briefs b on b.event=p.event where e.sent=1 and e.status='open' and p.state='open'
        and not exists(select 1 from phone_followups f where f.choice=p.id and f.event=e.id and f.delivered=0)
        and coalesce((select until_at from case_receipts r where r.event=p.event and r.choice in (0,p.id)
        and action='later' order by r.id desc limit 1),0)<=?
        and (select count(*) from case_receipts r where r.event=p.event and r.choice=p.id
             and r.action='remind')<?
        and e.attempt>0 and coalesce((select delivered from phone_followups f
            where f.choice=p.id and f.event=p.event),e.attempt)<=?
        order by coalesce((select delivered from phone_followups f where f.choice=p.id and f.event=p.event),e.attempt),p.id""",(int(now.timestamp()),MAX_REMINDERS,int(now.timestamp())-REMINDER_INTERVAL))
    choices = []
    for r in rows:
        item = json.loads(r["data"])["items"][r["slot"]-1]
        facts = item["facts"]
        blocked = item.get("blocked_on_owner") is True or (
            any(w in facts for w in ("卡住","卡在","阻塞","停在","暂停"))
            and any(w in facts for w in ("等你","等用户","等待确认","待确认","等待批准")))
        choices.append((blocked,r["id"],item))
    return choices


def phone_digest(entries):
    lines, shown = [], []
    multiple = sum(len(ids) for _, _, ids in entries) > 1
    for _, data, ids in entries:
        notice = data["notice"].strip()
        if notice:
            line = clip(notice, 420)
            if line not in lines:
                lines.append(line)
        for item, choice in zip(data["items"], ids):
            shown.append(choice)
            lines.append(decision_text(item, len(shown) if multiple else None))
    return "\n\n".join(lines), shown


def select_batch(entries):
    batch = []
    for entry in entries:
        candidate = batch + [entry]
        if len(phone_digest(candidate)[0].encode()) > 1900:
            break
        batch = candidate
    message, shown = phone_digest(batch)
    return batch, message, shown


def deliver(c):
    # Worker reports go through inbox_review.py while this switch exists; host monitor
    # alerts (Beszel up/down) still go out here, otherwise nobody hears that a host dropped.
    monitor_only = (STATE / "pause-proactive-wechat").exists()
    if not setting(c, "wechat-ready") or quiet_hours():
        return
    rows = c.execute("""select * from events e where status='open' and attempt<? and (sent=0 or exists(
                        select 1 from phone_followups f join phone_choices p on p.id=f.choice and p.event=f.event
                        where f.event=e.id and f.delivered=0 and p.state='open'))
                        and (? = 0 or source like 'monitor:%')
                        order by id""", (int(time.time()) - 300, int(monitor_only))).fetchall()
    prepared = []
    brief_failed = False
    for r in rows:
        if quiet_hours():
            return not brief_failed
        if r["source"].startswith("job:") and r["body"].split("\n", 1)[0].endswith(" 结束。"):
            source = c.execute("""select e.source from jobs j join phone_choices p on j.origin='phone:'||p.id
                                  join events e on e.id=p.event where j.id=?""", (r["source"][4:],)).fetchone()
            if source and source[0].startswith("monitor:") and setting(c, "mute:" + ":".join(source[0].split(":", 2)[:2])):
                with c:
                    c.execute("update events set status='closed' where id=?", (r["id"],))
                continue
        if r["source"].startswith("mail:"):
            same = c.execute("""select 1 from events where worker=? and body=? and source like 'mail:%'
                                and id<? and ((sent=0 and status='open') or attempt>?) limit 1""",
                             (r["worker"], r["body"], r["id"], int(time.time())-86400)).fetchone()
            if same:
                with c:
                    c.execute("update events set status='closed' where id=?", (r["id"],))
                continue
        with c:
            c.execute("update events set attempt=? where id=?", (int(time.time()), r["id"]))
        try:
            data = brief(c, r)
        except Exception as e:  # noqa: BLE001 - retry just this event on the next tick
            brief_failed = True
            print("brief", r["id"], type(e).__name__, flush=True)
            continue
        if data.get("routine") is True and not data["items"] and not any(
                term in r["body"] for term in ("失败", "已中断", "已取消")):
            with c:
                c.execute("update events set status='closed' where id=?", (r["id"],))
            continue
        open_items = c.execute("select id,slot from phone_choices where event=? and state='open' order by slot",
                               (r["id"],)).fetchall()
        if r["sent"]:
            waiting = {rec[0] for rec in c.execute("select choice from phone_followups where event=? and delivered=0",(r["id"],))}
            open_items = [rec for rec in open_items if rec["id"] in waiting]
        visible = {**data, "notice": "" if r["sent"] else data["notice"], "items": [data["items"][i["slot"]-1] for i in open_items]}
        if visible["items"] or visible["notice"].strip():
            prepared.append((r["id"], visible, [i["id"] for i in open_items]))
        else:
            with c:
                c.execute("update events set status='closed' where id=?", (r["id"],))

    send_current(c, prepared)
    return not brief_failed


def send_current(c, prepared):
    current = []
    stamp = int(time.time())
    for event, data, ids in prepared:
        if not c.execute("select 1 from events where id=? and status='open'",(event,)).fetchone():
            continue
        def ready(choice, event=event):
            delay = c.execute("""select until_at from case_receipts where event=? and choice in (0,?)
                and action='later' order by id desc limit 1""",(event,choice)).fetchone()
            return not delay or delay[0]<=stamp
        if not ready(0):
            continue
        available = {row[0] for row in c.execute("select id from phone_choices where event=? and state='open'",(event,))}
        pairs = [(i,item) for i,item in zip(ids,data["items"]) if i in available and ready(i)]
        if pairs or (not ids and data["notice"]):
            current.append((event,{**data,"items":[item for _,item in pairs]},[i for i,_ in pairs]))
    entries = current
    now = datetime.now(xc.get_tz())
    reminders = [] if (STATE / "pause-proactive-wechat").exists() else due_choices(c, now)
    if reminders:
        # Give nearby four-hour deadlines one bounded window to join the same message.
        gather_until = int(setting(c, "phone-reminder-gather-until", "0"))
        if not gather_until and len(due_choices(c, now + timedelta(minutes=10))) > len(reminders):
            gather_until = int(now.timestamp()) + 600
            save(c, "phone-reminder-gather-until", str(gather_until))
        if int(now.timestamp()) < gather_until:
            reminders = []
    if reminders:
        followups = [(None, {"followup":True,"notice":"⏰ 还有待你决定的事","items":[item]}, [choice])
                     for _,choice,item in reminders]
        entries = entries + followups
    if not entries:
        return
    checked = []
    for event, data, ids in entries:
        notice = data["notice"]
        if not ids:
            checked.append((event,data,[]))
            continue
        for choice,item in zip(ids,data["items"]):
            card = verify_choice(c,choice,item)
            if card is not None:
                if event is not None and notice and len((notice+decision_text(card)).encode())>1800:
                    checked.append((event,{"notice":notice,"items":[]},[]))
                    notice=""
                checked.append((event,{**data,"notice":notice,"items":[card]},[choice]))
                notice = ""
        if event is not None and notice:
            checked.append((event,{**data,"notice":notice,"items":[]},[]))
        elif event is not None and not data.get("routine") and not any(entry[0]==event for entry in checked):
            monitor = c.execute("select body from events where id=? and sent=0 and source like 'monitor:%'",(event,)).fetchone()
            if monitor:
                checked.append((event,{"notice":monitor[0],"items":[]},[]))
    with lock("case-notify"):
        checked = [entry for entry in checked if
                   (entry[0] is None or c.execute("select 1 from events where id=? and status='open'",(entry[0],)).fetchone())
                   and all(c.execute("""select 1 from phone_choices p join events e on p.event=e.id
                       where p.id=? and p.state='open' and e.status='open'
                       and coalesce((select until_at from case_receipts where event=e.id and choice in (0,p.id)
                           and action='later' order by id desc limit 1),0)<=?""",(i,int(time.time()))).fetchone() for i in entry[2])]
        batch, message, shown = select_batch(checked)
        if batch:
            send_verified(c,batch,message,shown,now)


def send_verified(c, entries, message, shown, now):
    weclaw_dir = xc.resolve_path(None, "weclaw_dir", "~/.weclaw")
    owner = json.loads((weclaw_dir / "router-owner.json").read_text())
    if quiet_hours() or alwayson._wechat_window_blocked(c):
        return
    if any(event is None for event,_,_ in entries):
        save(c,"phone-reminder-retry-after",str(int(now.timestamp())+300))
    pre_mtime, pre_age = alwayson._wechat_context_token_info()
    try:
        result = read_json(xc.get_wechat_api(), {"Content-Type": "application/json"},
                           {"to": owner["User"], "text": message}, timeout=18)
    except urllib.error.HTTPError as err:
        detail = alwayson._read_http_error_detail(err)
        codes = re.findall(r"(?:errcode|code|ret)[^a-zA-Z0-9-]{1,8}(-?\d+)",detail,re.IGNORECASE)
        hints = [word for word in ("expired", "quota", "limit", "context_token", "too long", "rate",
                                  "过期", "条数", "频率", "限额", "长度") if word in detail.lower()]
        print("wechat delivery failed",err.code,"gateway codes",codes,"hints",hints,flush=True)
        if alwayson._is_wechat_window_error(err.code, detail, is_media=False, token_age_seconds=pre_age):
            alwayson._record_wechat_window_block(
                c, detail, expected_mtime=pre_mtime, touch_blocked_at=True
            )
            return
        raise
    if result.get("status") == "ok":
        alwayson._clear_wechat_window_block(c, ack_alert=True, expected_mtime=pre_mtime)
        with c:
            if any(event is None for event, _, _ in entries):
                c.execute("insert or replace into settings values('phone-last-reminder-digest',?)",
                          (str(int(now.timestamp())),))
                c.execute("delete from settings where k='phone-reminder-gather-until'")
            for event,data,ids in entries:
                if event is not None:
                    # Zero marks a sibling awaiting its first verified notification.
                    c.execute("""insert or ignore into phone_followups(choice,event,delivered)
                        select p.id,p.event,0 from phone_choices p join events e on e.id=p.event
                        where p.event=? and p.state='open' and e.sent=0""",(event,))
                for choice,card in zip(ids,data["items"]):
                    row=c.execute("""select p.event,p.slot,b.data from phone_choices p join phone_briefs b
                                     on b.event=p.event where p.id=?""",(choice,)).fetchone()
                    brief_data=json.loads(row["data"])
                    brief_data["items"][row["slot"]-1]=card
                    c.execute("update phone_briefs set data=? where event=?",
                              (json.dumps(brief_data,ensure_ascii=False),row["event"]))
            c.executemany("update events set sent=1 where id=?", [(e[0],) for e in entries if e[0] is not None])
            for event,data,ids in entries:
                if event is None:
                    for choice in ids:
                        owner_event = c.execute("select event from phone_choices where id=?",(choice,)).fetchone()
                        if owner_event:
                            casebook.receipt(c,owner_event[0],choice,"remind","router",str(int(now.timestamp())))
            if shown:
                delivered_at = int(time.time())
                c.executemany("""insert or replace into phone_followups(choice,event,delivered)
                              select id,event,? from phone_choices where id=?""",
                              [(delivered_at,choice) for choice in shown])
                remember_view(c, shown)
    else:
        raise RuntimeError("微信网关未确认送达")


INBOX_DEBOUNCE = 60


def _inbox_service():
    patrol = CFG.get("patrol") if isinstance(CFG, dict) else None
    checks = patrol.get("checks") if isinstance(patrol, dict) else None
    if not isinstance(checks, dict):
        checks = {}
    service = checks.get("inbox_service")
    if not isinstance(service, str) or not service.strip():
        services = checks.get("services")
        if not isinstance(services, (list, tuple)):
            services = ()
        service = next(
            (unit for unit in services if isinstance(unit, str) and "inbox" in unit),
            "xiaor-router-inbox",
        )
    return service.strip().removesuffix(".timer").removesuffix(".service") + ".service"


def wake_inbox(c):
    # Only the inbox delivery mode owns worker notifications under this switch.
    if not (STATE / "pause-proactive-wechat").exists():
        return
    import inbox_review

    inbox_review.initialize(c)
    inbox_review.collect(c)
    if quiet_hours() or not setting(c, "wechat-ready"):
        return
    now = int(time.time())
    # Anchor the window to the first queued receipt. A steady stream must not
    # postpone a batch forever. The regular inbox timer remains a fallback.
    if not c.execute(
        """select 1 from inbox_queue where batch is null and queued_at<=?
           union all select 1 from inbox_batch where state='ready' and tries<? limit 1""",
        (now - INBOX_DEBOUNCE, inbox_review.MAX_REVIEW_TRIES),
    ).fetchone():
        return
    last = int(setting(c, "inbox-last-wake", "0"))
    if 0 <= now - last < INBOX_DEBOUNCE:
        return
    # Use the same user unit as patrol. A child of the watch oneshot would
    # be killed on exit, and running model review inline would stall monitoring.
    subprocess.run(["systemctl", "--user", "--no-block", "start", "--", _inbox_service()],
                   check=True, timeout=5)
    save(c, "inbox-last-wake", str(now))


def fire_timers(c):
    # Let pending owner corrections and target changes reach Router first.
    ready = alwayson.wechat_confirmation_ready(c, STATE / "wechat-queue")
    alwayson.fire_due_timers(c, record_event, resume_confirmations=ready)


def run_watch(c):
    from session_history import sync_wechat

    failures = []
    for name, step, args in (
        ("sync_wechat", sync_wechat, (c,)),
        ("collect", collect, (c,)),
        ("fire_due_timers", fire_timers, (c,)),
        ("completions", completions, (c,)),
        ("run_handoffs", casebook.run_handoffs, (c, dispatch, record_event)),
        ("wake_inbox", wake_inbox, (c,)),
        ("deliver", deliver, (c,)),
        ("remind_wechat_window", alwayson.maybe_remind_wechat_window, (c,)),
    ):
        try:
            if step(*args) is False:
                failures.append(name)
        except Exception as e:  # noqa: BLE001 - one failure must not prevent independent watch steps
            failures.append(name)
            print(name, type(e).__name__, str(e)[:110], flush=True)
    if failures:
        print("watch skipped heartbeat:", ", ".join(failures), flush=True)
        return
    try:
        evolve_client.write_heartbeat(STATE, source="watch", release_dir=CORE)
    except (OSError, ValueError, RuntimeError) as e:
        print("heartbeat", type(e).__name__, str(e)[:110], flush=True)


if __name__ == "__main__":
    c = db()
    with lock("watch"):
        run_watch(c)
