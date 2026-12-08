"""Read the visible conversation text in a worker's Claude and Codex archives."""
from collections import deque
from datetime import datetime, timezone
import json
import re


def visible_text(body):
    body = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
                  "[私钥已省略]", body, flags=re.S)
    body = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [已省略]", body)
    return re.sub(r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|password|secret[_-]?key)["']?\s*[:=]\s*["']?)[^"'\s,}]+""",
                  r"\1[已省略]", body)


def messages(path):
    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind in ("user", "assistant"):
                msg = row.get("message") or {}
            elif kind == "response_item" and (row.get("payload") or {}).get("type") == "message":
                msg = row["payload"]
            else:
                continue
            role = msg.get("role", kind)
            if role not in ("user", "assistant") or row.get("isMeta"):
                continue
            body = msg.get("content")
            if isinstance(body, list):
                body = "\n".join(b["text"] for b in body if isinstance(b, dict)
                                 and b.get("type") in ("text", "input_text", "output_text")
                                 and isinstance(b.get("text"), str))
            if isinstance(body, str) and body.strip():
                yield role, row.get("timestamp", ""), visible_text(body.strip())


def history(root, worker, session=None, cursor=""):
    base = root / "workers" / worker
    if not re.fullmatch(r"[\w-]+", worker) or not base.is_dir():
        raise ValueError("未知 worker")
    if cursor and not re.fullmatch(r"[0-9]{1,12}", str(cursor)):
        raise ValueError("无效翻页位置")
    files = {}
    for engine, pattern in (("claude", "ctx/claude/projects/*/*.jsonl"),
                            ("codex", "ctx/codex/sessions/**/*.jsonl")):
        for path in base.glob(pattern):
            if path.is_file() and path.resolve().is_relative_to(base.resolve()):
                files[engine + "/" + path.stem] = path
    if session is None:
        start = int(cursor or 0)
        ordered = sorted(files, key=lambda k: (-files[k].stat().st_mtime, k))
        page = []
        for key in ordered[start:start + 10]:
            path = files[key]
            title = next((t for role, _, t in messages(path) if role == "user"), "")
            page.append({"session": key, "opening": title[:100],
                         "updated": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()})
        return {"worker": worker, "sessions": page,
                "next": start + len(page) if start + len(page) < len(ordered) else None}
    if session not in files:
        raise ValueError("该 worker 没有此会话，请先列出会话")
    page = deque(maxlen=5)
    count = 0
    stop = int(cursor) if cursor else None
    for role, stamp, body in messages(files[session]):
        for pos in range(0, len(body), 1000):
            if count == stop:
                break
            page.append({"role": role, "time": stamp, "continued": pos > 0, "text": body[pos:pos+1000]})
            count += 1
        if count == stop:
            break
    return {"worker": worker, "session": session, "messages": list(page),
            "before": count - len(page) or None}
