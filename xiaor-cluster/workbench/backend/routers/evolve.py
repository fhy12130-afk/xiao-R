"""File-backed evolution alerts and status, independent of the Router process."""
from __future__ import annotations

import fcntl
import heapq
import ipaddress
import json
import math
import os
import re
import stat
import tempfile
import unicodedata
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..config import settings

router = APIRouter(prefix="/api/evolve", tags=["evolve"])
_ALERT_ID = re.compile(r"[A-Za-z0-9._-]{3,80}")


@contextmanager
def _evolve_lock(exclusive=False):
    directory = settings.router_dir / "evolve"
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield False
        return
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        flags = os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        lock = os.open(".evolve.lock", flags, 0o600, dir_fd=directory_fd)
        try:
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise OSError("Expected a regular .evolve.lock file")
            fcntl.flock(lock, mode)
            # Same transition order as release_mgr and evolve_client.
            fcntl.flock(directory_fd, mode)
            yield True
        finally:
            os.close(lock)
    finally:
        os.close(directory_fd)


def _object(raw: bytes) -> dict | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _open_regular(path: str, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Expected a regular file: {Path(path).name}")
        return fd
    except OSError:
        os.close(fd)
        raise


def _lines(path: Path):
    try:
        with open(path, "rb", opener=_open_regular) as stream:
            yield from stream
    except FileNotFoundError:
        return


def _alert(raw: bytes) -> dict | None:
    row = _object(raw)
    if not row or not isinstance(row.get("id"), str) or not row["id"]:
        return None
    # json.loads accepts non-finite floats and isolated UTF-16 surrogate escapes.
    # Neither can be served in a UTF-8 JSON response or written back on ACK.
    try:
        json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        return None
    return row


def _alert_time(row: dict) -> float:
    stamp = row.get("ts")
    if type(stamp) is int or (type(stamp) is float and math.isfinite(stamp)):
        return stamp
    if isinstance(stamp, str):
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return -math.inf


def _alert_rows():
    for i, line in enumerate(_lines(settings.router_dir / "evolve" / "alerts.jsonl")):
        row = _alert(line)
        if row is not None:
            yield (_alert_time(row), i), row


def _alerts(unread: bool, limit: int, after_id: str = "") -> dict:
    # Resolve the cursor before filtering: it may have been acknowledged between pages.
    cursor = next((key for key, row in _alert_rows() if row["id"] == after_id), None) if after_id else None
    unread_count = 0

    def candidates():
        nonlocal unread_count
        for key, row in _alert_rows():
            if not row.get("acked"):
                unread_count += 1
            elif unread:
                continue
            if cursor is None or key > cursor:
                yield key, row

    page = heapq.nsmallest(limit, candidates(), key=lambda item: item[0])
    return {"ok": True, "alerts": [row for _, row in page], "unread_count": unread_count}


@router.get("/alerts")
def get_alerts(unread: bool = True, limit: int = Query(30, ge=1, le=100), after_id: str = "") -> dict:
    with _evolve_lock() as exists:
        return _alerts(unread, limit, after_id) if exists else {"ok": True, "alerts": [], "unread_count": 0}


def _ack(alert_id: str | None) -> dict:
    path = settings.router_dir / "evolve" / "alerts.jsonl"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _evolve_lock(exclusive=True) as exists:
        if not exists:
            return {"ok": True, "acked": 0}
        lines = list(_lines(path))
        count = 0
        for i, line in enumerate(lines):
            row = _alert(line)
            if row is None or row.get("acked") or (alert_id is not None and row["id"] != alert_id):
                continue
            row.update(acked=True, acked_at=stamp)
            lines[i] = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            count += 1
        if count:
            fd, tmp = tempfile.mkstemp(prefix=".ack-", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.writelines(lines)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return {"ok": True, "acked": count}


def _require_ack_access(request: Request) -> None:
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    if getattr(settings, "auth_token", "") or all(host.lower() in loopback_hosts for host in settings.workbench_hosts):
        return
    peer = request.client.host if request.client else ""
    if peer.lower() == "localhost":
        return
    trust_cgnat = os.environ.get("WORKBENCH_TRUST_CGNAT_ACK", "").strip().lower() in ("1", "true", "yes")
    try:
        ip = ipaddress.ip_address(peer)
        if ip.is_loopback or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped and ip.ipv4_mapped.is_loopback):
            return
        if trust_cgnat and isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
            return
    except ValueError:
        pass
    raise HTTPException(403, "远程确认告警请先配置 XIAOR_WORKBENCH_TOKEN")


@router.post("/alerts/{alert_id}/ack", dependencies=[Depends(_require_ack_access)])
def ack_alert(alert_id: str) -> dict:
    if not _ALERT_ID.fullmatch(alert_id):
        raise HTTPException(422, "无效的告警 ID")
    return _ack(alert_id)


@router.post("/alerts/ack-all", dependencies=[Depends(_require_ack_access)])
def ack_all() -> dict:
    return _ack(None)


def _local_path(*parts: str) -> Path:
    path = settings.router_dir
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise OSError(f"Unexpected symlink: {path.name}")
    return path


def _json(*parts: str) -> dict | None:
    try:
        with open(_local_path(*parts), "rb", opener=_open_regular) as stream:
            return _object(stream.read())
    except FileNotFoundError:
        return {}
    except OSError:
        return None


def _sha(name: str) -> str | None:
    link = settings.router_dir / name
    try:
        return Path(os.readlink(link)).name if link.is_symlink() else ""
    except OSError:
        return None


def _summary(flags: dict | None) -> dict:
    return {
        "stage": (_json("protected", "policy.json") or {}).get("stage"),
        "frozen": None if flags is None else bool(flags.get("frozen")),
        "blind": None if flags is None else bool(flags.get("blind")),
        "current_sha": _sha("current"),
        "lkg_sha": _sha("lkg"),
    }


def overview_evolve() -> dict[str, Any]:
    with _evolve_lock() as exists:
        data = _alerts(True, 30) if exists else {"alerts": [], "unread_count": 0}
        return {
            **_summary(_json("evolve", "flags.json")),
            "unread_alerts": data["alerts"],
            "unread_count": data["unread_count"],
        }


_BULLET = re.compile(r"^\s*[-*+]\s+")
_DEGREE = r"(?:非常|十分|特别|比较|相当|尤其|更加|有些|有点|更|很|最|太|怎么|大)"
_PREFERENCE = re.compile(
    rf"(?:我)?{_DEGREE}{{0,2}}(?:(?P<neg>并不|并非|不是|从不|不再|不){_DEGREE}{{0,2}})?"
    r"(?P<verb>偏好|喜欢|喜爱|偏爱|倾向于|倾向|讨厌|反感|厌恶)(?=.)"
)


def _claim_key(line: str) -> str:
    # Mirror person_store's veto vocabulary without importing the active Router release.
    def canonical(match: re.Match) -> str:
        if match["verb"] in {"讨厌", "反感", "厌恶"}:
            return "不讨厌" if match["neg"] else "不喜欢"
        return "不喜欢" if match["neg"] else "喜欢"

    text = re.sub(r"^\d{4}-\d{2}-\d{2}\s+", "", _BULLET.sub("", line)).strip()
    text = re.sub(r"^【[^】]+】(?=.)", "", text)
    text = re.sub(r"\s*\[证据\d+次\s*·\s*最近\d{4}-\d{2}-\d{2}\]\s*$", "", text)
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    text = re.sub(r"^(?:观察到|观察发现)?(?:主人|用户)?", "", text)
    return _PREFERENCE.sub(canonical, "".join(text.rstrip("。.!！").split()))


def _screen_diff(diff: str, vetoes: str) -> str:
    patterns = [
        re.compile(r"(?<!不)(?<!没)(?<!非)(?<!无)" + re.escape(key))
        for line in vetoes.splitlines() if _BULLET.match(line)
        if (key := _claim_key(line.partition("（替代旧项：")[0]))
    ]
    kept = []
    for line in diff.splitlines():
        current, _, historical = line.partition("（替代旧项：")
        claims = [_claim_key(text) for text in (current, historical, *re.findall(r"【([^】]+)】", line))]
        if not any(pattern.search(claim) for pattern in patterns for claim in claims):
            kept.append(line)
    if not any(s.strip() and not s.lstrip().startswith("#") for s in kept):
        return ""
    return "\n".join(kept).strip()[:800]


def _latest_diff() -> str:
    # Read the veto ledger and diff from the same snapshot as person_store.veto_entry.
    try:
        fd = os.open(_local_path("person"), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            files = (p for p in _local_path("person", "diffs").glob("*.md")
                     if not p.is_symlink() and p.is_file())
            latest = max(files, key=lambda p: p.name, default=None)  # YYYY-MM-DD.md
            if latest is None:
                return ""
            try:
                with open(_local_path("person", "vetoed.md"), encoding="utf-8", opener=_open_regular) as ledger:
                    vetoes = ledger.read()
            except FileNotFoundError:
                vetoes = ""
            with open(latest, encoding="utf-8", opener=_open_regular) as stream:
                return _screen_diff(stream.read(), vetoes)
        finally:
            os.close(fd)
    except (OSError, UnicodeError):
        # An unreadable veto ledger must not expose an unfiltered summary.
        return ""


@router.get("/status")
def get_status() -> dict:
    with _evolve_lock():
        flags = _json("evolve", "flags.json")
        releases = deque(maxlen=10)
        for line in _lines(_local_path("evolve", "releases.jsonl")):
            row = _object(line)
            if row is not None:
                releases.append(row)
        proposals = _local_path("evolve", "inbox").glob("*.md")
        drafts = _local_path("skills", "_draft").glob("*/SKILL.md")
        profile_diff = _latest_diff()
        return {
            "ok": True, **_summary(flags), "flags": flags,
            "observe": _json("evolve", "observe.json"),
            "recent_releases": list(reversed(releases)),
            "inbox_count": sum(p.is_file() and not p.is_symlink() for p in proposals),
            "draft_count": sum(not p.parent.is_symlink() and not p.is_symlink() and p.is_file() for p in drafts),
            "profile_diff": profile_diff, "latest_diff": profile_diff,
        }
