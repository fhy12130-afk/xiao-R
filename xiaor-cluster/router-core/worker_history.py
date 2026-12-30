"""Read-only checks of worker environments and conversation archives."""
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess


_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024


# No task submission, authentication or user-provided URL. curl uses the same
# proxy / bypass environment as the worker, without loading a user curlrc.
# Any HTTPS response proves reachability, including a challenge or rejected HEAD.
# Leave curl's HTTP fail mode off. DNS, proxy CONNECT and TLS errors still fail.
CODEX_PROBES = (
    ("网络或代理", ("curl", "-q", "--head", "--silent", "--max-time", "5",
                  "--output", "/dev/null", "https://chatgpt.com/robots.txt")),
    ("宿主机用户服务", ("systemctl", "--user", "show", "--property=Version", "--value")),
)


def codex_preflight():
    """Return only failed capabilities. Never surface proxy values or tool output."""
    failures = []
    for capability, command in CODEX_PROBES:
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=6, check=False)
        except (OSError, subprocess.SubprocessError):
            failures.append(capability)
        else:
            if result.returncode:
                failures.append(capability)
    return failures


def visible_text(body):
    body = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
                  "[私钥已省略]", body, flags=re.S)
    body = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [已省略]", body)
    return re.sub(r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|password|secret[_-]?key)["']?\s*[:=]\s*["']?)[^"'\s,}]+""",
                  r"\1[已省略]", body)


def section_index(text):
    sections = []
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r"^\s*(?:#{1,6}\s+|【|\*\*|\d+[.、]\s*)(.{1,80})", line)
        if not match:
            match = re.match(r"^([^：:\n]{2,40})[：:]", line)
        if match:
            sections.append({"line": number, "title": match[1].strip("*】 ")})
            if len(sections) == 30:
                break
    return sections


_UNSEEN = r"(?:没(?:有)?(?:看到|看见|见到|拿到)|未(?:看到|看见|见到|拿到|见|读到)|看不到|看不清|不清楚|不下结论|不确定)"
_PROPOSE = r"(?<![不无])(?:建议|要不要|可以|是否|需要|再派(?:工|人)?|重新派(?:工|人)?)"
_RETEST = r"(?:重测|补测|再测|重跑)"
_DEFERRED = re.compile(
    rf"截断[^。！？!?\n]{{0,48}}{_UNSEEN}|{_UNSEEN}[^。！？!?\n]{{0,30}}截断|【摘要已截断】"
    rf"|{_PROPOSE}(?:我们|我|你|先|再|去|派工|派人|派个任务|安排|重新|进行|做|一次|一下|\s)*{_RETEST}"
)
_TRUNCATED_END = re.compile(r"截断(?:了|的)?[。！？!?；;\s]*$")
_UNSEEN_START = re.compile(rf"^\s*(?:我|目前|暂时|暂|还|尚|现在|所以|因此|仍然|仍)*{_UNSEEN}")
_PROPOSAL_END = re.compile(rf"{_PROPOSE}(?:再派工|派人)?[。！？!?；;\s]*$")
_RETEST_START = re.compile(rf"^\s*{_RETEST}(?:一次|一下|一遍|吧|吗|[。！？!?；;\s]|$)")


def strip_report_deferrals(text, *, missing_cause=False):
    """Remove unsupported deferrals while retaining factual progress in other sentences."""
    parts = re.findall(r"[^。！？!?；;\n]*[。！？!?；;\n]+\s*|[^。！？!?；;\n]+$", text)
    kept = []
    for part in parts:
        if kept and ((_TRUNCATED_END.search(kept[-1]) and _UNSEEN_START.search(part))
                     or (_PROPOSAL_END.search(kept[-1]) and _RETEST_START.search(part))):
            kept.pop()
            continue
        if _DEFERRED.search(part):
            continue
        if missing_cause and re.search(r"^\s*(?:告警)?未见报错|未见报错(?:明细|详情|原因)|原因不明|缺少报错", part):
            continue
        kept.append(part)
    return "".join(kept).strip() if len(kept) != len(parts) else text


def report_excerpt(text, question="", limit=8000):
    """Keep relevant sections and the conclusion within the tool/prompt budget."""
    if len(text) <= limit:
        return text
    from memory_index import query_tokens

    terms = ["计费", "峰值", "延迟", "超时", "报错", *query_tokens(question)]
    spans = []
    lower = text.lower()
    for term in dict.fromkeys(terms):
        pos = lower.rfind(term.lower())
        if pos < 0 or any(start <= pos < end for start, end in spans):
            continue
        spans.append((max(0, pos - 100), pos + 600))
        if len(spans) >= 6:
            break
    excerpts = [text[start:end] for start, end in sorted(spans)]
    return ("\n…\n".join([*excerpts, text[-2000:]]))[:limit]


def _job_result(path):
    # Use the same terminal events and credential filters that produced the preview.
    from watch import _extract_result_event, _redact_watch_text, _seek_completion_tail

    result = agent = ""
    with path.open("rb") as stream:
        if _seek_completion_tail(stream, max_lookback=2 * 1024 * 1024):
            stream.readline(2 * 1024 * 1024)
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                if line.lstrip().startswith(b"{"):
                    result = agent = ""
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            item = row.get("item")
            if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
                if isinstance(item.get("text"), str) and item["text"].strip():
                    agent = item["text"].strip()
            matched, _, body = _extract_result_event(row)
            if matched:
                result = agent if kind == "turn.completed" else body
            elif kind in ("system", "thread.started", "turn.started") or row.get("event") == "init":
                result = agent = ""
            elif kind in ("stream_event", "assistant", "item.started") or row.get("event") == "step_update":
                result = ""
    return _redact_watch_text(result)


def _local_record(root, relative):
    path = root.resolve() / relative
    if ".." in relative.parts or relative.is_absolute() or path.resolve() != path or not path.is_file():
        return None
    return path


def _relative_hint(root, hint):
    path = Path(hint)
    if not path.is_absolute():
        return path
    # Only the root may be aliased. Keep child symlinks and ".." visible to _local_record.
    try:
        return path.relative_to(root.absolute())
    except ValueError:
        return path.relative_to(root.resolve())


def _archive_report(root, worker, hint, summary):
    """Require both a known transcript location and a unique matching assistant prefix."""
    if not summary or not hint or not re.fullmatch(r"[\w-]+", worker):
        return None, ""
    path = _relative_hint(root, hint)
    context = path.relative_to(Path("workers") / worker / "ctx")
    if not re.fullmatch(r"(?:claude/projects/[^/]+|codex/sessions(?:/[^/]+)*)/[^/]+\.jsonl",
                        context.as_posix()):
        return None, ""
    path = _local_record(root, path)
    # A tail-only match cannot establish that the prefix is unique.
    if not path or path.stat().st_size > _MAX_ARCHIVE_BYTES:
        return None, ""
    matches = (body for role, _, body in messages(path)
               if role == "assistant" and body.startswith(summary))
    body = next(matches, "")
    return path, body if next(matches, None) is None else ""


def receipt(c, root, worker, source, preview, *, followup=False):
    """Use queue identity or a validated worker-local archive reference."""
    import alwayson

    summary, hint, truncated = preview, "", False
    if preview.lstrip().startswith("{"):
        try:
            data = json.loads(preview)
            if isinstance(data, dict):
                truncated = data.get("truncated") is True
                hint = str(data.get("report_path") or "").strip()
                summary = str(data.get("summary") or "")
        except (ValueError, RecursionError):
            pass
    summary, marker, reference = summary.partition("【摘要已截断】")
    summary = summary.rstrip()
    truncated = truncated or bool(marker)
    hint = hint or reference.strip().removeprefix("完整记录见").strip()
    path, full = None, ""
    try:
        if source.startswith("mail:"):
            name = source[5:]
            if summary and Path(name).name == name and name.endswith(".msg"):
                mail = _local_record(root, Path("router/mailbox/inbox") / name)
                if mail and mail.stat().st_size <= 2 * 1024 * 1024:
                    fields = mail.read_text(errors="replace").strip().split("\t", 2)
                    if len(fields) == 3 and fields[0] == worker and fields[2].startswith(summary):
                        path, full = mail, fields[2]
        # A later case note has its own evidence. Its stable event key may
        # still name the original job even though the note is unrelated.
        elif source.startswith(("worker:", "job:")) and (not followup or truncated or hint):
            jid = source.split(":", 2)[-1] if source.startswith("worker:") else source[4:]
            if hint and (followup or source.startswith("worker:")):
                relative = _relative_hint(root, hint)
                match = re.fullmatch(r"jobs/([\w.-]+)/events\.jsonl", relative.as_posix())
                jid = match[1] if match else ""
                if not match:
                    path, full = _archive_report(root, worker, relative, summary.strip())
            if (re.fullmatch(r"[\w-][\w.-]*", jid)
                    and c.execute("select 1 from jobs where id=? and worker=?", (jid, worker)).fetchone()):
                path = _local_record(root, Path("jobs") / jid / "events.jsonl")
                if path:
                    full = _job_result(path)
                    if followup and not hint and (not summary or not full.startswith(summary)):
                        path, full = None, ""
    except (OSError, ValueError, RuntimeError):
        full = ""
    full = alwayson._redact_preserve_format(full)
    return {"truncated": truncated or bool(full and full not in preview),
            "report_path": str(path) if path else "",
            "sections": section_index(full or alwayson._redact_preserve_format(preview)), "report": full}


def messages(path):
    import alwayson

    with path.open("rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            if kind in ("user", "assistant"):
                msg = row.get("message") or {}
            elif kind == "response_item" and isinstance(row.get("payload"), dict) and row["payload"].get("type") == "message":
                msg = row["payload"]
            else:
                continue
            if not isinstance(msg, dict):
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
                yield role, row.get("timestamp", ""), alwayson._redact_preserve_format(visible_text(body.strip()))


def history(root, worker, session=None, cursor="", *, question=""):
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
        start = count
        for pos in range(0, len(body), 1000):
            if count == stop:
                break
            page.append((start, body, {"role": role, "time": stamp, "continued": pos > 0,
                                      "text": body[pos:pos+1000]}))
            count += 1
        if count == stop:
            break
    before = count - len(page)
    reports = {}
    for start, body, item in page:
        if item["role"] != "assistant":
            continue
        item["report_start"] = start
        if start in reports:
            continue
        cut = start < before or start + (len(body) + 999) // 1000 > count
        reports[start] = {"report_start": start, "truncated": cut, "report_path": str(files[session]),
                          "sections": section_index(body),
                          "report": report_excerpt(body, question) if cut else ""}
    return {"worker": worker, "session": session, "reports": list(reports.values()),
            "messages": [item for _, _, item in page], "before": before or None}
