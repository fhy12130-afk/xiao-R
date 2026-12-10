"""Tab 6: Wakeup, Patrol & Briefing Center router."""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..config import load_yaml_safe, load_yaml_strict, settings
from ..services.shell_util import backup_file, now_iso, run_cmd, write_atomic

router = APIRouter(prefix="/api/patrol", tags=["patrol"])

TZ = ZoneInfo("Asia/Shanghai")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class QuietHoursModel(BaseModel):
    start: str = "00:00"
    end: str = "09:00"


class PatrolPatchModel(BaseModel):
    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=720)
    briefing_times: list[str] | None = None
    quiet_hours: QuietHoursModel | None = None
    alert_levels: dict[str, str] | None = None


class BeszelPatchModel(BaseModel):
    url: str | None = None
    embed_allowed: bool | None = None


class PatrolConfigUpdateRequest(BaseModel):
    patrol: PatrolPatchModel | None = None
    beszel: BeszelPatchModel | None = None


class PatrolRunRequest(BaseModel):
    mode: str = Field("check", pattern="^(check|briefing)$")
    dry_run: bool = True


class TimerCreateRequest(BaseModel):
    when: str
    note: str
    kind: str = Field("remind", pattern="^(remind|self|selftask)$")


def _err(status: int, message: str, code: str = "PATROL_ERROR") -> HTTPException:
    return HTTPException(status_code=status, detail={"ok": False, "error": message, "code": code})


def _extract_patrol_config(raw: dict[str, Any]) -> dict[str, Any]:
    p = raw.get("patrol") if isinstance(raw.get("patrol"), dict) else {}
    qh = p.get("quiet_hours") if isinstance(p.get("quiet_hours"), dict) else {}
    if not qh and isinstance(raw.get("quiet_hours"), dict):
        qh = raw["quiet_hours"]
    briefings = p.get("briefing_times")
    if briefings is None and isinstance(p.get("briefings"), list):
        briefings = p["briefings"]
    if not isinstance(briefings, list):
        briefings = ["11:50", "23:00"]

    beszel_cfg = raw.get("beszel") if isinstance(raw.get("beszel"), dict) else {}
    beszel_url = (
        settings.beszel_url
        or str(beszel_cfg.get("url") or "")
        or str((raw.get("workbench") or {}).get("beszel_url") if isinstance(raw.get("workbench"), dict) else "")
    )

    return {
        "patrol": {
            "enabled": bool(p.get("enabled", False)),
            "interval_minutes": int(p.get("interval_minutes") or p.get("interval_min") or 20),
            "briefing_times": [str(x) for x in briefings],
            "quiet_hours": {
                "start": str(qh.get("start") or "00:00"),
                "end": str(qh.get("end") or "09:00"),
            },
            "alert_levels": p.get("alert_levels")
            if isinstance(p.get("alert_levels"), dict)
            else {"auto_heal": "silent", "high": "wechat", "decision": "wechat"},
        },
        "beszel": {
            "url": beszel_url,
            "embed_allowed": bool(beszel_cfg.get("embed_allowed", False)),
        },
    }


@router.get("/config")
async def get_patrol_config() -> dict[str, Any]:
    cfg_path = settings.xiaor_config
    exists = cfg_path.is_file()
    raw = load_yaml_safe(cfg_path)
    extracted = _extract_patrol_config(raw)
    return {
        "ok": True,
        "config_path": str(cfg_path),
        "exists": exists,
        **extracted,
    }


@router.put("/config")
async def put_patrol_config(body: PatrolConfigUpdateRequest) -> dict[str, Any]:
    cfg_path = settings.xiaor_config
    try:
        raw = load_yaml_strict(cfg_path)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_CONFIG") from exc

    if body.patrol is not None:
        p = dict(raw.get("patrol") or {}) if isinstance(raw.get("patrol"), dict) else {}
        if body.patrol.enabled is not None:
            p["enabled"] = bool(body.patrol.enabled)
        if body.patrol.interval_minutes is not None:
            p["interval_minutes"] = int(body.patrol.interval_minutes)
        if body.patrol.briefing_times is not None:
            cleaned_times: list[str] = []
            for t in body.patrol.briefing_times:
                ts = t.strip()
                if not ts:
                    continue
                if not HHMM_RE.match(ts):
                    raise _err(400, f"简报时间格式非法（请用 HH:MM，如 11:50）：{ts}", "INVALID_TIME")
                if ts not in cleaned_times:
                    cleaned_times.append(ts)
            p["briefing_times"] = cleaned_times
        if body.patrol.quiet_hours is not None:
            for k, v in (("start", body.patrol.quiet_hours.start), ("end", body.patrol.quiet_hours.end)):
                if not HHMM_RE.match(v.strip()):
                    raise _err(400, f"免打扰时间格式非法（请用 HH:MM）：{k}={v}", "INVALID_TIME")
            qh_dict = {
                "start": body.patrol.quiet_hours.start.strip(),
                "end": body.patrol.quiet_hours.end.strip(),
            }
            p["quiet_hours"] = qh_dict
            if "quiet_hours" in raw:
                raw["quiet_hours"] = dict(qh_dict)
        if body.patrol.alert_levels is not None:
            p["alert_levels"] = body.patrol.alert_levels
        raw["patrol"] = p

    if body.beszel is not None:
        b = dict(raw.get("beszel") or {}) if isinstance(raw.get("beszel"), dict) else {}
        if body.beszel.url is not None:
            url = body.beszel.url.strip()
            if url and not (url.startswith("http://") or url.startswith("https://")):
                raise _err(400, "Beszel URL 必须以 http:// 或 https:// 开头", "INVALID_URL")
            b["url"] = url
        if body.beszel.embed_allowed is not None:
            b["embed_allowed"] = bool(body.beszel.embed_allowed)
        raw["beszel"] = b

    if cfg_path.is_file():
        backup_file(cfg_path, "bak")
    write_atomic(cfg_path, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
    extracted = _extract_patrol_config(raw)
    return {
        "ok": True,
        "config_path": str(cfg_path),
        "exists": True,
        **extracted,
    }


@router.post("/run")
async def run_patrol(body: PatrolRunRequest) -> dict[str, Any]:
    patrol_py = settings.router_dir / "core" / "patrol.py"
    if not patrol_py.is_file():
        raise _err(503, f"巡检脚本尚未就绪：{patrol_py}", "PATROL_SCRIPT_MISSING")

    # Safety: default dry_run=True; matches M1 patrol.py positional CLI:
    # patrol.py {patrol,check,briefing,status} [--dry-run] [--force] [--config ...]
    argv = [sys.executable, str(patrol_py), body.mode, "--force", "--config", str(settings.xiaor_config)]
    if body.dry_run:
        argv.append("--dry-run")

    code, out, err = await run_cmd(argv, timeout=60, cwd=patrol_py.parent)

    combined = "\n".join(x for x in (out.strip(), err.strip()) if x).strip()
    return {
        "ok": code == 0,
        "mode": body.mode,
        "dry_run": body.dry_run,
        "exit_code": code,
        "output": combined[:8000],
        "ran_at": now_iso(),
    }


# ---------------- Timers (router_timers in router.sqlite) ----------------


def _parse_when(raw: str) -> int:
    s = (raw or "").strip()
    now = dt.datetime.now(TZ)
    m = re.fullmatch(r"\+(\d+)\s*([mhdMHD分钟小时天])", s)
    if m:
        val, unit = int(m.group(1)), m.group(2).lower()
        if unit in ("m", "分", "钟"):
            return int((now + dt.timedelta(minutes=val)).timestamp())
        if unit in ("h", "小", "时"):
            return int((now + dt.timedelta(hours=val)).timestamp())
        return int((now + dt.timedelta(days=val)).timestamp())
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%m-%d %H:%M", "%H:%M"):
        try:
            parsed = dt.datetime.strptime(s, fmt)
            if fmt == "%H:%M":
                parsed = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
                if parsed <= now:
                    parsed += dt.timedelta(days=1)
            elif fmt == "%m-%d %H:%M":
                parsed = parsed.replace(year=now.year, tzinfo=TZ)
            else:
                parsed = parsed.replace(tzinfo=TZ)
            return int(parsed.timestamp())
        except ValueError:
            continue
    raise ValueError("时间格式请用 +30m、+2h、HH:MM 或 YYYY-MM-DD HH:MM")


def _open_router_db(*, create_if_missing: bool = False) -> sqlite3.Connection | None:
    db_path = settings.router_db_path
    if not db_path.is_file():
        if not create_if_missing:
            return None
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.execute(
        """create table if not exists router_timers(
            id integer primary key,
            due_at integer not null,
            note text not null,
            kind text default 'remind',
            status text default 'open',
            created_at integer not null
        )"""
    )
    return conn


@router.get("/timers")
async def list_timers(status: str = Query("open", pattern="^(open|all)$")) -> dict[str, Any]:
    conn = _open_router_db(create_if_missing=False)
    if conn is None:
        return {"ok": True, "timers": []}
    try:
        if status == "open":
            rows = conn.execute(
                "select id, due_at, note, kind, status, created_at from router_timers "
                "where status in ('open', 'running') order by due_at asc"
            ).fetchall()
        else:
            rows = conn.execute(
                "select id, due_at, note, kind, status, created_at from router_timers "
                "order by id desc limit 100"
            ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        due_ts = int(r[1] or 0)
        cre_ts = int(r[5] or 0)
        items.append(
            {
                "id": r[0],
                "due_at": dt.datetime.fromtimestamp(due_ts, TZ).strftime("%Y-%m-%d %H:%M") if due_ts else "",
                "due_ts": due_ts,
                "note": r[2] or "",
                "kind": r[3] or "remind",
                "status": r[4] or "open",
                "created_at": dt.datetime.fromtimestamp(cre_ts, TZ).strftime("%Y-%m-%d %H:%M") if cre_ts else "",
            }
        )
    return {"ok": True, "timers": items}


@router.post("/timers")
async def create_timer(body: TimerCreateRequest) -> dict[str, Any]:
    note = (body.note or "").strip()
    if not note:
        raise _err(400, "请填写提醒/任务内容", "EMPTY_NOTE")
    try:
        due = _parse_when(body.when)
    except ValueError as exc:
        raise _err(400, str(exc), "INVALID_TIME") from exc

    now_ts = int(time.time())
    conn = _open_router_db(create_if_missing=True)
    assert conn is not None
    try:
        if body.kind == "self":
            if due < now_ts + 600:
                raise _err(400, "自唤醒闹钟间隔至少 10 分钟，避免频繁循环", "TOO_SOON")
            cnt = conn.execute("select count(*) from router_timers where status='open' and kind='self'").fetchone()[0]
            if cnt >= 5:
                raise _err(409, "待触发的自唤醒闹钟已达 5 个上限，请先取消旧的", "LIMIT_REACHED")
        elif body.kind == "selftask":
            cnt = conn.execute(
                "select count(*) from router_timers where status in ('open','running') and kind='selftask'"
            ).fetchone()[0]
            if cnt >= 3:
                raise _err(409, "同时排队或运行中的后台慢活已达 3 个上限", "LIMIT_REACHED")

        clipped_note = note[: 2000 if body.kind == "selftask" else 300]
        with conn:
            cur = conn.execute(
                "insert into router_timers(due_at, note, kind, status, created_at) values(?,?,?,'open',?)",
                (due, clipped_note, body.kind, now_ts),
            )
            tid = cur.lastrowid
    finally:
        conn.close()

    return {
        "ok": True,
        "timer": {
            "id": tid,
            "due_at": dt.datetime.fromtimestamp(due, TZ).strftime("%Y-%m-%d %H:%M"),
            "due_ts": due,
            "note": clipped_note,
            "kind": body.kind,
            "status": "open",
            "created_at": dt.datetime.fromtimestamp(now_ts, TZ).strftime("%Y-%m-%d %H:%M"),
        },
    }


@router.delete("/timers/{timer_id}")
async def cancel_timer(timer_id: int) -> dict[str, Any]:
    conn = _open_router_db(create_if_missing=False)
    if conn is None:
        raise _err(404, "闹钟数据库不存在", "NOT_FOUND")
    try:
        with conn:
            cur = conn.execute(
                "update router_timers set status='cancelled' where id=? and status='open'",
                (timer_id,),
            )
            changed = cur.rowcount
    finally:
        conn.close()
    if not changed:
        raise _err(404, f"找不到可取消的待触发闹钟 #{timer_id}", "NOT_FOUND")
    return {"ok": True, "id": timer_id}


# ---------------- Patrol & Briefing History Timeline ----------------


@router.get("/history")
async def patrol_history(limit: int = Query(30, ge=1, le=100)) -> dict[str, Any]:
    items: list[dict[str, Any]] = []

    # 1. M1 patrol log / jsonl if present
    log_dir = settings.router_dir / "logs"
    for fname, kind, label in (
        ("patrol.jsonl", "patrol", "守护巡检"),
        ("patrol.log", "patrol", "守护巡检"),
        ("briefing.log", "briefing", "定时简报"),
        ("selfrun.log", "selfrun", "自唤醒执行"),
    ):
        p = log_dir / fname
        if not p.is_file():
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        for idx, ln in enumerate(reversed(lines)):
            ls = ln.strip()
            if not ls:
                continue
            if fname.endswith(".jsonl"):
                try:
                    obj = __import__("json").loads(ls)
                    items.append(
                        {
                            "id": f"{fname}-{idx}",
                            "ts": obj.get("ts") or obj.get("time") or "",
                            "kind": obj.get("kind") or kind,
                            "level": obj.get("level") or ("warn" if obj.get("alerts") else "info"),
                            "title": obj.get("title") or label,
                            "summary": str(obj.get("summary") or obj.get("message") or ls)[:400],
                            "source": fname,
                        }
                    )
                    continue
                except Exception:
                    pass
            ts_m = re.search(r"(20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)", ls)
            lvl = "error" if any(k in ls.lower() for k in ("error", "fail", "异常", "失败")) else (
                "warn" if any(k in ls.lower() for k in ("warn", "告警", "alert")) else "info"
            )
            items.append(
                {
                    "id": f"{fname}-{idx}",
                    "ts": ts_m.group(1) if ts_m else "",
                    "kind": kind,
                    "level": lvl,
                    "title": label,
                    "summary": ls[:400],
                    "source": fname,
                }
            )

    # 1b. M1 patrol reports under router/reports/
    reports_dir = settings.router_dir / "reports"
    if reports_dir.is_dir():
        for rp in sorted(reports_dir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:12]:
            st = rp.stat()
            head = rp.read_text(encoding="utf-8", errors="replace")[:500].strip()
            rkind = "briefing" if "brief" in rp.name.lower() else "patrol"
            items.append(
                {
                    "id": f"report-{rp.name}",
                    "ts": dt.datetime.fromtimestamp(st.st_mtime, TZ).isoformat(timespec="seconds"),
                    "kind": rkind,
                    "level": "info",
                    "title": f"{'定时简报' if rkind == 'briefing' else '巡检报告'} · {rp.name}",
                    "summary": head,
                    "source": f"reports/{rp.name}",
                }
            )

    # 2. Recent fired/done timers from router.sqlite
    conn = _open_router_db(create_if_missing=False)
    if conn is not None:
        try:
            rows = conn.execute(
                "select id, due_at, note, kind, status from router_timers "
                "where status in ('fired', 'done', 'failed') order by due_at desc limit 20"
            ).fetchall()
            for r in rows:
                due_ts = int(r[1] or 0)
                items.append(
                    {
                        "id": f"timer-{r[0]}",
                        "ts": dt.datetime.fromtimestamp(due_ts, TZ).isoformat(timespec="seconds") if due_ts else "",
                        "kind": "timer",
                        "level": "error" if r[4] == "failed" else "info",
                        "title": f"闹钟 T{r[0]} ({r[3]}) · {r[4]}",
                        "summary": str(r[2] or "")[:300],
                        "source": "router_timers",
                    }
                )
        finally:
            conn.close()

    # 3. DAILY-DIGEST.md top summary entry
    digest = settings.board_dir / "DAILY-DIGEST.md"
    if digest.is_file():
        st = digest.stat()
        head = digest.read_text(encoding="utf-8", errors="replace")[:600].strip()
        items.append(
            {
                "id": f"digest-{int(st.st_mtime)}",
                "ts": dt.datetime.fromtimestamp(st.st_mtime, TZ).isoformat(timespec="seconds"),
                "kind": "digest",
                "level": "info",
                "title": "夜间整理与摘要（DAILY-DIGEST.md）",
                "summary": head,
                "source": "DAILY-DIGEST.md",
            }
        )

    items.sort(key=lambda x: x.get("ts") or "", reverse=True)
    return {"ok": True, "items": items[:limit]}
