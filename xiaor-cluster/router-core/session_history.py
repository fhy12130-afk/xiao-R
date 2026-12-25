"""Publish WeChat exchanges and Router model work in the agentctl transcript format."""

import datetime as dt
import fcntl
import json
import os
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
                    if record.get("status") in ("failed", "error", "pending", "queued", "outbox"):
                        continue
                    stamp = parse_ts_epoch(record.get("ts"), tz=tz)
                    if stamp is not None and since <= stamp <= until:
                        for _, content in owner_messages(record, owner):
                            yield stamp, content
        except OSError:
            continue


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
                stamp = stamp.strip() if isinstance(stamp, str) and stamp.strip() else ""
                is_proactive = record.get("direction") == "proactive"
                for role, content in reversed(owner_messages(record, owner)):
                    if redact is not None:
                        content = redact(content)
                    item = {"role": role, "content": content[:min(remaining, 9000)]}
                    if stamp:
                        item["_ts"] = stamp
                    if is_proactive and role == "assistant":
                        item["_proactive"] = True
                    recent.append(item)
                    remaining -= len(recent[-1]["content"])
                    if len(recent) >= max_items or not remaining:
                        return recent[::-1]
    except (OSError, ValueError, KeyError):
        pass
    return recent[::-1]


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
