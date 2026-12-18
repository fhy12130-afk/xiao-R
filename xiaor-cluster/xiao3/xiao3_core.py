#!/usr/bin/env python3
"""xiao3_core.py — 独立本地无审查模型「小3」运行时（对接工位 llama-server OpenAI API）。

特性：
- 完全独立于小r（router）的记忆与模型栈，直接经内网调用工位 DELL-4080 的 llama-server。
- 会话持久化采用与 agentctl / workbench 完全兼容的 Claude-style JSONL，
  支持工作台实时流式 SSE、确定性思考标签切分、多模态视觉传图（白名单沙箱校验）、
  跨进程文件锁互斥、--fork 分叉、每槽 token 预算裁剪。
- 支持微信端直呼（/小3、小3：...）及独立多轮会话，支持远程查看/启停工位服务。
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Iterator

AGENTS_ROOT = Path(os.environ.get("AGENTS", os.environ.get("XIAOR_HOME", "/data/agents")))
XIAO3_DIR = Path(os.environ.get("XIAO3_DIR", str(AGENTS_ROOT / "xiao3")))
CFG_PATH = XIAO3_DIR / "config.json"
STATE_PATH = XIAO3_DIR / "state.json"
STATE_LOCK_PATH = XIAO3_DIR / ".state.lock"
LIFECYCLE_LOCK_PATH = XIAO3_DIR / ".lifecycle.lock"
LOCKS_DIR = XIAO3_DIR / ".locks"
LOGS_DIR = XIAO3_DIR / "logs"
CTX_DIR = XIAO3_DIR / "ctx" / "claude"
PERSONA_PATH = CTX_DIR / "CLAUDE.md"
SESSION_DIR = CTX_DIR / "projects" / "-data-agents-xiao3"

DEFAULT_CFG: dict[str, Any] = {
    "name": "小3",
    "id": "xiao3",
    "base_url": "http://127.0.0.1:18080/v1",
    "health_url": "",
    "fallback_urls": [],
    "model": "qwen4-35b-a3b-uncensored",
    "api_key": "",
    "ctx_window": 32768,
    "max_history_turns": 24,
    "default_thinking": True,
    "default_effort": "medium",
    "sampling": {
        "thinking_on": {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "presence_penalty": 0.0,
            "max_tokens": 8192,
        },
        "thinking_off": {
            "temperature": 0.7,
            "top_p": 0.8,
            "top_k": 20,
            "presence_penalty": 1.5,
            "max_tokens": 4096,
        },
    },
    "dell_ssh_host": "",
    "dell_ssh_key": "",
    "timeout_seconds": 600,
    "auto_start": True,
    "auto_start_mode": "auto",
    "idle_shutdown_minutes": 30,
    "gpu_yield_on_idle": True,
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_IMAGES_PER_TURN = 4
MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024
TOKENS_PER_IMAGE_EST = 1500

# Strict whole-line control command regexes (avoid intercepting normal Chinese questions)
_RE_STATUS = re.compile(r"^(?:/status|/状态|状态|status)$", re.I)
_RE_START = re.compile(r"^(?:/start|/启动|启动)(?:\s+(auto|gpu|cpu))?$", re.I)
_RE_STOP = re.compile(r"^(?:/stop|/停止|停止)$", re.I)
_RE_THINK = re.compile(r"^(?:/think|/思考|思考)(?:\s+(on|off|1|0|true|false|开|关|开启|关闭))?$", re.I)
_RE_IDLE = re.compile(r"^(?:/idle|/休眠|休眠)(?:\s+(\d+|off|关|关闭))?$", re.I)
_RE_NEW_WECHAT = re.compile(r"^(?:新对话|重置|清空|reset|new|/new|/clear)$", re.I)
_RE_HELP = re.compile(r"^(?:/help|/帮助|帮助)$", re.I)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _resolve_user_ts() -> str:
    """解析上游透传的 XIAO3_USER_TS（ISO 或 Unix 秒），合法则转为 UTC ISO，否则回退当前时刻。"""
    raw = (os.environ.get("XIAO3_USER_TS") or "").strip()
    if not raw:
        return utc_now()
    try:
        if re.fullmatch(r"\d+(?:\.\d+)?", raw):
            val = float(raw)
            if 946684800.0 <= val < 1e12:
                return datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc).isoformat()
        else:
            s = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            parsed = datetime.datetime.fromisoformat(s)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_get_tz())
            ts = parsed.timestamp()
            if 946684800.0 <= ts < 1e12:
                return parsed.astimezone(datetime.timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        pass
    return utc_now()


def _get_tz() -> datetime.tzinfo:
    tz_name = (os.environ.get("XIAO3_TZ") or "Asia/Shanghai").strip()
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        return datetime.timezone(datetime.timedelta(hours=8), "CST")


def _format_entry_ts(raw_ts: Any, tz: datetime.tzinfo | None = None) -> str:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return ""
    tz = tz or _get_tz()
    try:
        s = raw_ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        parsed = datetime.datetime.fromisoformat(s)
        dt_obj = parsed.astimezone(tz) if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)
        now_year = datetime.datetime.now(tz).year
        return dt_obj.strftime("%m-%d %H:%M" if dt_obj.year == now_year else "%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def build_system_prompt(persona: str) -> str:
    tz = _get_tz()
    now_str = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z %z (%A)")
    time_note = (
        f"当前时间：{now_str}\n"
        "历史用户消息开头的 [MM-DD HH:MM] 仅标明该轮发送时间，帮助你判断对话间隔；回复正文时无需模仿或输出时间前缀。"
    )
    base = (persona or "").strip()
    return f"{base}\n\n{time_note}" if base else time_note


def _safe_remote_started_ts(raw_started_at: Any, now: float, max_future_skew: float = 120.0) -> tuple[float, bool]:
    """解析工位返回的 started_at，防止远端时钟明显超前导致空闲回收永远判为 0 秒。"""
    ts = _parse_iso_ts(str(raw_started_at or ""))
    if ts <= 0:
        return 0.0, False
    if ts > now + max_future_skew:
        return 0.0, True
    return ts, False


def _resolve_effective_activity(
    st: dict[str, Any],
    dell_info: dict[str, Any] | None,
    now: float,
    *,
    persist_guard: bool = False,
) -> tuple[float, bool]:
    """综合中心机 last_activity_ts 与远端 started_at，并在远端时钟超前时按实例指纹记录中心机首次观察时间，
    既防止时钟超前导致永远不回收，又避免刚独立启动的新实例因沿用旧 last_activity_ts 被立刻误停；
    同一实例一旦触发过时钟偏差保护，后续巡检优先复用首次观察时间，不因时间推移跨入容差阈值而把空闲计时归零。
    """
    last_act = float(st.get("last_activity_ts") or 0.0)
    raw_started = str(dell_info.get("started_at") or "") if dell_info else ""
    pid_part = str(dell_info.get("pid") or "") if dell_info else ""
    inst_key = f"{pid_part}|{raw_started}" if raw_started else ""

    # 1) 优先匹配同一实例已有的有效 skew_guard，确保计时单调连续不归零
    if inst_key:
        guard = st.get("skew_guard") if isinstance(st.get("skew_guard"), dict) else {}
        if guard.get("key") == inst_key:
            try:
                obs_ts = float(guard.get("observed_ts") or 0.0)
            except (TypeError, ValueError):
                obs_ts = 0.0
            if 0.0 < obs_ts <= now + 120.0:
                return max(last_act, obs_ts), True

    # 2) 新实例（或无已有 guard）：检查远端 started_at 是否明显超前中心机
    started_ts, remote_clock_skew = _safe_remote_started_ts(raw_started, now)
    if not remote_clock_skew:
        return max(last_act, started_ts), False

    obs_ts = now
    if persist_guard and inst_key:
        def _save_guard(state: dict[str, Any]) -> None:
            state["skew_guard"] = {"key": inst_key, "observed_ts": obs_ts}
        update_state(_save_guard)
    return max(last_act, obs_ts), True


def jsonline(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False)


def validate_sid(raw_sid: str) -> str:
    """Strictly validate session ID as canonical UUID to prevent path traversal."""
    s = (raw_sid or "").strip()
    try:
        u = uuid.UUID(s)
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"非法会话 ID（必须为标准 UUID）：{s[:64]!r}") from exc
    return str(u)


def session_file_path(sid: str) -> Path:
    canonical = validate_sid(sid)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    root_resolved = SESSION_DIR.resolve()
    target = SESSION_DIR / f"{canonical}.jsonl"
    if target.is_symlink():
        raise ValueError(f"拒绝访问符号链接会话文件：{canonical}")
    if target.parent.resolve() != root_resolved:
        raise ValueError(f"会话路径越界：{canonical}")
    return target


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def session_lock(sid: str) -> Iterator[None]:
    canonical = validate_sid(sid)
    with _file_lock(LOCKS_DIR / f"{canonical}.lock"):
        yield


def load_cfg() -> dict[str, Any]:
    cfg = dict(DEFAULT_CFG)
    if CFG_PATH.is_file():
        try:
            raw = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    # Respect agentctl config model setting stored in ctx/claude/default-model
    dm = CTX_DIR / "default-model"
    if dm.is_file():
        m = dm.read_text(encoding="utf-8", errors="replace").strip()
        if m:
            cfg["model"] = m
    if os.environ.get("XIAO3_BASE_URL"):
        cfg["base_url"] = os.environ["XIAO3_BASE_URL"].rstrip("/")
        cfg["health_url"] = re.sub(r"/v1/?$", "", cfg["base_url"]) + "/health"
    if os.environ.get("XIAO3_API_KEY"):
        cfg["api_key"] = os.environ["XIAO3_API_KEY"].strip()
    if os.environ.get("XIAO3_AUTO_START") is not None:
        v = os.environ["XIAO3_AUTO_START"].strip().lower()
        cfg["auto_start"] = v not in ("0", "false", "off", "no")
    if os.environ.get("XIAO3_IDLE_MINUTES") is not None:
        try:
            cfg["idle_shutdown_minutes"] = max(0, int(os.environ["XIAO3_IDLE_MINUTES"].strip()))
        except ValueError:
            pass
    return cfg


def load_state() -> dict[str, Any]:
    with _file_lock(STATE_LOCK_PATH):
        if STATE_PATH.is_file():
            try:
                d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}


def update_state(mutator) -> dict[str, Any]:
    """Atomically read-modify-write state.json under exclusive flock."""
    XIAO3_DIR.mkdir(parents=True, exist_ok=True)
    with _file_lock(STATE_LOCK_PATH):
        st: dict[str, Any] = {}
        if STATE_PATH.is_file():
            try:
                raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    st = raw
            except Exception:
                st = {}
        mutator(st)
        tmp = XIAO3_DIR / f".state.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_PATH)
        return st


def load_persona() -> str:
    if PERSONA_PATH.is_file():
        txt = PERSONA_PATH.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            return txt
    return "你是小3，运行在用户工位服务器上的本地模型。请用简洁直率的中文直接回答用户问题。"


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _health_url_for(cfg: dict[str, Any], base: str) -> str:
    explicit = (cfg.get("health_url") or "").strip()
    if explicit and base == cfg["base_url"].rstrip("/"):
        return explicit
    return re.sub(r"/v1/?$", "", base) + "/health"


def check_health(cfg: dict[str, Any], timeout: float = 1.2, *, allow_fallback: bool = True) -> tuple[bool, str, str]:
    """Return (online, active_base_url, detail)."""
    urls = [cfg["base_url"].rstrip("/")]
    if allow_fallback:
        urls += [u.rstrip("/") for u in cfg.get("fallback_urls") or []]
    opener = _no_proxy_opener()
    last_err = ""
    for base in urls:
        hurl = _health_url_for(cfg, base)
        req = urllib.request.Request(hurl, method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                if resp.status == 200:
                    return True, base, body or "ok"
                last_err = f"HTTP {resp.status}: {body[:120]}"
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            if e.code == 503:
                return False, base, "模型正在加载中（HTTP 503），请稍候几秒再试"
            last_err = f"HTTP {e.code}: {body[:120]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    return False, cfg["base_url"].rstrip("/"), last_err or "无法连接工位 18080 端口"


def remote_dell_ps(cfg: dict[str, Any], script_path: str, extra_args: list[str] | None = None, timeout: int = 30) -> tuple[int, str, str]:
    host = (cfg.get("dell_ssh_host") or "").strip()
    if not host:
        return 1, "", "未在 config.json 配置 dell_ssh_host"
    key = os.path.expanduser(cfg.get("dell_ssh_key") or "")
    ps_cmd = f"powershell -NoProfile -ExecutionPolicy Bypass -File {script_path}"
    if extra_args:
        ps_cmd += " " + " ".join(extra_args)
    cmd = ["ssh"]
    if key:
        cmd += ["-i", key, "-o", "IdentitiesOnly=yes"]
    cmd += [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=6",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=accept-new",
        host,
        ps_cmd,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"SSH 执行超时（>{timeout}s）"
    except Exception as e:
        return 1, "", str(e)


def _effective_idle_minutes(cfg: dict[str, Any], st: dict[str, Any] | None = None) -> int:
    if os.environ.get("XIAO3_IDLE_MINUTES") is not None:
        try:
            return max(0, int(os.environ["XIAO3_IDLE_MINUTES"].strip()))
        except ValueError:
            pass
    state = st if st is not None else load_state()
    if state.get("idle_shutdown_minutes") is not None:
        try:
            return max(0, int(state["idle_shutdown_minutes"]))
        except (TypeError, ValueError):
            pass
    try:
        return max(0, int(cfg.get("idle_shutdown_minutes", 30)))
    except (TypeError, ValueError):
        return 30


def _parse_iso_ts(raw: str) -> float:
    s = (raw or "").strip()
    if not s:
        return 0.0
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Truncate >6 fractional second digits (PowerShell emits 7 digits) for Python 3.9/3.10 compat
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp()
    except ValueError:
        return 0.0


def touch_activity(extra: dict[str, Any] | None = None) -> float:
    now = time.time()

    def _mut(st: dict[str, Any]) -> None:
        st["last_activity_ts"] = now
        st["last_activity_iso"] = utc_now()
        if extra:
            st.update(extra)

    update_state(_mut)
    return now


def _append_idle_log(entry: dict[str, Any]) -> None:
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOGS_DIR / "idle-reap.log"
        rec = {"ts": utc_now(), **entry}
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(jsonline(rec) + "\n")
    except OSError:
        pass


def _remote_port_args(cfg: dict[str, Any]) -> list[str]:
    """Pass explicit -Port for start/status/stop scripts when private config uses a non-default port."""
    port = None
    base = str(cfg.get("base_url") or cfg.get("health_url") or "").strip()
    if base:
        try:
            parsed = urllib.parse.urlparse(base)
            if parsed.port:
                port = parsed.port
        except ValueError:
            pass
    if port and 1 <= int(port) <= 65535 and int(port) != 18080:
        return [f"-Port {int(port)}"]
    return []


def _remote_bind_args(cfg: dict[str, Any]) -> list[str]:
    """Pass explicit -BindHost/-Port from private config so sanitized loopback script defaults work cross-host."""
    args: list[str] = []
    bind_host = str(cfg.get("bind_host") or "").strip()
    base = str(cfg.get("base_url") or cfg.get("health_url") or "").strip()
    if not bind_host and base:
        try:
            parsed = urllib.parse.urlparse(base)
            if parsed.hostname:
                bind_host = parsed.hostname
        except ValueError:
            pass
    # Restrict to IPv4/hostname characters (no bare IPv6 colons that break unbracketed URL interpolation).
    if bind_host and re.fullmatch(r"[A-Za-z0-9.-]{1,128}", bind_host):
        args.append(f"-BindHost {bind_host}")
    args.extend(_remote_port_args(cfg))
    return args


def _query_dell_status(cfg: dict[str, Any], timeout: int = 15) -> tuple[int, dict[str, Any], str]:
    code, out, err = remote_dell_ps(
        cfg, r"C:\llm\scripts\status-xiao3.ps1", _remote_bind_args(cfg), timeout=timeout
    )
    dell_info: dict[str, Any] = {}
    if code == 0 and out:
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        dell_info = parsed
                        break
                except Exception:
                    pass
    return code, dell_info, "" if code == 0 else (err or out)[:200]


def _check_slots_busy(cfg: dict[str, Any], base: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Query llama-server /slots to ensure no slot is actively generating."""
    root = re.sub(r"/v1/?$", "", base.rstrip("/"))
    url = f"{root}/slots"
    headers: dict[str, str] = {}
    api_key = (cfg.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, method="GET", headers=headers)
    opener = _no_proxy_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            data = json.loads(raw)
            if isinstance(data, list):
                for slot in data:
                    if isinstance(slot, dict) and slot.get("is_processing"):
                        return True, f"slot {slot.get('id', '?')} processing"
            return False, "idle"
    except urllib.error.HTTPError as e:
        if e.code == 503:
            return True, "server_loading_503"
        # 404/501 means /slots disabled on server; rely on local lifecycle lock
        return False, f"http_{e.code}"
    except Exception as e:
        return False, f"unavailable:{type(e).__name__}"


@contextlib.contextmanager
def active_inference_guard(
    cfg: dict[str, Any],
    *,
    allow_auto_start: bool = True,
    on_waking=None,
) -> Iterator[dict[str, Any]]:
    """Hold lifecycle shared lock during inference and auto-wake dell-4080 on demand.

    Uses LOCK_EX during cold-start (serializing concurrent wakeups and blocking idle-reap),
    then atomically downgrades to LOCK_SH while streaming so idle-reap can never kill an
    in-flight request. Updates last_activity_ts on both entry and exit.
    """
    XIAO3_DIR.mkdir(parents=True, exist_ok=True)
    info: dict[str, Any] = {"woke": False, "wake_elapsed": 0.0}
    touch_activity()

    with LIFECYCLE_LOCK_PATH.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_SH)
        try:
            online, _base, detail = check_health(cfg, timeout=1.2)
            can_wake = bool(allow_auto_start and cfg.get("auto_start", True) and (cfg.get("dell_ssh_host") or "").strip())
            if not online and can_wake:
                # Upgrade to exclusive lock for serialized wake / double-check
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                online, _base, detail = check_health(cfg, timeout=1.2)
                if not online and "503" in detail:
                    # Another start is already loading weights; wait briefly before invoking SSH
                    wait_end = time.monotonic() + 30.0
                    while time.monotonic() < wait_end:
                        time.sleep(1.5)
                        online, _base, detail = check_health(cfg, timeout=1.5)
                        if online or "503" not in detail:
                            break
                if not online:
                    wake_mode = str(cfg.get("auto_start_mode") or "auto").strip().lower()
                    if wake_mode not in ("auto", "gpu", "cpu"):
                        wake_mode = "auto"
                    if on_waking:
                        on_waking(wake_mode)
                    t0 = time.monotonic()
                    code, out, err = remote_dell_ps(
                        cfg,
                        r"C:\llm\scripts\start-xiao3.ps1",
                        [f"-Mode {wake_mode}", "-Ensure", "-TotalTimeoutSeconds 220", *_remote_bind_args(cfg)],
                        timeout=255,
                    )
                    info["wake_elapsed"] = round(time.monotonic() - t0, 2)
                    online, _base, detail = check_health(cfg, timeout=2.0)
                    if not online:
                        msg = (err or out or detail)[-300:]
                        raise RuntimeError(
                            f"小3 按需唤醒工位服务失败（退出码 {code}，耗时 {info['wake_elapsed']}s）：{msg}"
                        )
                    info["woke"] = True
                    touch_activity({"last_wake_ts": time.time(), "last_wake_mode": wake_mode})
                # Atomically downgrade EX -> SH on the same fd (zero unlocked gap)
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH)

            yield info
        finally:
            touch_activity()
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def format_status(cfg: dict[str, Any], as_json: bool = False) -> str:
    online, active_base, detail = check_health(cfg, timeout=1.2)
    st = load_state()
    thinking = st.get("thinking", cfg.get("default_thinking", True))
    idle_mins = _effective_idle_minutes(cfg, st)
    auto_start = bool(cfg.get("auto_start", True) and (cfg.get("dell_ssh_host") or "").strip())
    gpu_yield = bool(cfg.get("gpu_yield_on_idle", True))
    code, dell_info, dell_err = _query_dell_status(cfg, timeout=15)

    now = time.time()
    last_act = float(st.get("last_activity_ts") or 0.0)
    eff_last, remote_clock_skew = _resolve_effective_activity(st, dell_info, now, persist_guard=False)
    idle_sec = max(0.0, now - eff_last) if (online and eff_last > 0) else 0.0

    payload = {
        "ok": online,
        "name": cfg.get("name", "小3"),
        "model": cfg.get("model"),
        "base_url": active_base,
        "health_detail": detail,
        "thinking": thinking,
        "auto_start": auto_start,
        "auto_start_mode": cfg.get("auto_start_mode", "auto"),
        "idle_shutdown_minutes": idle_mins,
        "gpu_yield_on_idle": gpu_yield,
        "idle_seconds": round(idle_sec, 1) if online else 0.0,
        "last_activity_ts": last_act,
        "clock_skew_ignored": remote_clock_skew,
        "dell": dell_info,
        "dell_err": dell_err,
    }
    if as_json:
        return json.dumps(payload, ensure_ascii=False, indent=2)

    lines = [f"【小3 状态】{'在线' if online else '休眠/离线'}（{cfg.get('model')}）"]
    lines.append(f"• 接口：{active_base}（{'健康' if online else detail}）")
    lines.append(f"• 思考模式：{'开启' if thinking else '关闭'}")
    idle_desc = f"闲置 {idle_mins} 分钟自动停服" if idle_mins > 0 else "自动休眠已关闭"
    wake_desc = f"按需自动唤醒（模式 {cfg.get('auto_start_mode', 'auto')}）" if auto_start else "手动启动"
    yield_desc = " | 空闲遇 4080 训练任务自动礼让" if gpu_yield else ""
    lines.append(f"• 显存策略：{wake_desc} | {idle_desc}{yield_desc}")
    if online and eff_last > 0 and idle_mins > 0:
        rem_min = max(0, int((idle_mins * 60 - idle_sec + 59) // 60))
        lines.append(f"• 活跃倒计时：已闲置 {int(idle_sec // 60)} 分钟（约 {rem_min} 分钟后自动停服释放显存）")
    if dell_info:
        mode = dell_info.get("mode") or "offline"
        gfree = dell_info.get("gpu_free_mib", -1)
        gtot = dell_info.get("gpu_total_mib", -1)
        gutil = dell_info.get("gpu_util_pct", -1)
        mbytes = dell_info.get("model_bytes", 0)
        mgb = f"{mbytes / 1e9:.2f} GB" if mbytes else "未就位"
        ext_apps = dell_info.get("external_gpu_compute_apps") or []
        ver = dell_info.get("llama_version") or ("已装" if dell_info.get("exe_exists") else "未装")
        lines.append(
            f"• 工位模式：{mode} | 模型文件：{mgb} | 视觉投影：{'有' if dell_info.get('mmproj_exists') else '无'} | llama-server：{ver[:48]}"
        )
        if gtot > 0:
            app_note = f" | 外部算力进程：{len(ext_apps)} 个" if ext_apps else ""
            lines.append(f"• 工位 4080 显存：空闲 {gfree} / {gtot} MiB（GPU 占用 {gutil}%{app_note}）")
    elif payload["dell_err"]:
        lines.append(f"• 工位探测：{payload['dell_err']}")
    if not online:
        if auto_start:
            lines.append("• 提示：当前 0 显存休眠中，直接发消息给小3 即可自动唤醒（约 15 秒），也可发 `/小3 启动` 提前拉起。")
        else:
            lines.append("• 提示：发 `/小3 启动`（或工作台 `/start`）可远程拉起工位模型服务。")
    return "\n".join(lines)


def _extract_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                parts.append(str(b["text"]))
        return "\n".join(parts)
    return ""


def _estimate_tokens(content: Any) -> int:
    if isinstance(content, str):
        # Conservative upper bound for mixed Chinese/English text
        return max(1, len(content))
    if isinstance(content, list):
        total = 0
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    total += len(str(b.get("text") or ""))
                elif b.get("type") == "image_url":
                    total += TOKENS_PER_IMAGE_EST
        return max(1, total)
    return 1


def load_session_messages(sid: str, max_turns: int = 24) -> list[dict[str, Any]]:
    path = session_file_path(sid)
    if not path.is_file():
        return []
    tz = _get_tz()
    msgs: list[dict[str, Any]] = []
    # 仅按物理换行 \n 切分，避免 JSONL 内含 U+2028/U+2029/U+0085 时被 str.splitlines() 截断丢消息
    for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        role = entry.get("type")
        if role not in ("user", "assistant"):
            continue
        txt = _extract_text_blocks((entry.get("message") or {}).get("content"))
        if txt:
            if role == "user":
                ts_lbl = _format_entry_ts(entry.get("timestamp"), tz=tz)
                if ts_lbl:
                    txt = f"[{ts_lbl}] {txt}"
            msgs.append({"role": role, "content": txt})
    if max_turns > 0 and len(msgs) > max_turns * 2:
        msgs = msgs[-(max_turns * 2):]
    return msgs


def trim_history_to_budget(
    history: list[dict[str, Any]],
    system_prompt: str,
    user_content: Any,
    ctx_window: int,
    max_tokens: int,
) -> tuple[list[dict[str, Any]], int]:
    """Drop oldest complete turns and clamp max_tokens so total fits safely within slot ctx_window."""
    fixed_cost = _estimate_tokens(system_prompt) + _estimate_tokens(user_content) + 256
    if fixed_cost >= ctx_window - 256:
        raise ValueError(
            f"当前输入（含人设/图片估算约 {fixed_cost} tokens）已超过单槽上下文上限（{ctx_window} tokens），请精简消息或减少图片后重试。"
        )
    effective_max_tokens = min(max_tokens, max(256, ctx_window - fixed_cost - 256))
    avail = max(0, ctx_window - fixed_cost - effective_max_tokens - 256)
    if avail <= 0 or not history:
        return [], effective_max_tokens

    kept_rev: list[dict[str, Any]] = []
    used = 0
    idx = len(history) - 1
    while idx >= 0:
        if idx >= 1 and history[idx]["role"] == "assistant" and history[idx - 1]["role"] == "user":
            pair = [history[idx - 1], history[idx]]
            cost = _estimate_tokens(pair[0]["content"]) + _estimate_tokens(pair[1]["content"]) + 32
            if used + cost > avail:
                break
            kept_rev.append(pair[1])
            kept_rev.append(pair[0])
            used += cost
            idx -= 2
        else:
            m = history[idx]
            cost = _estimate_tokens(m["content"]) + 16
            if used + cost > avail:
                break
            kept_rev.append(m)
            used += cost
            idx -= 1
    kept_rev.reverse()
    while kept_rev and kept_rev[0]["role"] != "user":
        kept_rev.pop(0)
    return kept_rev, effective_max_tokens


def append_session_turn(
    sid: str,
    user_text: str,
    assistant_text: str,
    thinking_text: str = "",
    model: str = "",
    usage: dict[str, Any] | None = None,
    images: list[str] | None = None,
    user_timestamp: str | None = None,
) -> str:
    path = session_file_path(sid)
    ans_uuid = str(uuid.uuid4())
    user_display = user_text
    if images:
        names = ", ".join(Path(p).name for p in images)
        user_display = (user_text + f"\n[附带图片: {names}]").strip()

    user_entry = {
        "type": "user",
        "sessionId": validate_sid(sid),
        "timestamp": user_timestamp or utc_now(),
        "uuid": str(uuid.uuid4()),
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": user_display}],
        },
    }
    asst_blocks: list[dict[str, Any]] = []
    if thinking_text.strip():
        asst_blocks.append({"type": "thinking", "thinking": thinking_text.strip()})
    asst_blocks.append({"type": "text", "text": assistant_text})
    asst_msg: dict[str, Any] = {
        "role": "assistant",
        "model": model or "qwen4-35b-a3b-uncensored",
        "content": asst_blocks,
    }
    if usage:
        asst_msg["usage"] = {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        }
    asst_entry = {
        "type": "assistant",
        "sessionId": validate_sid(sid),
        "timestamp": utc_now(),
        "uuid": ans_uuid,
        "message": asst_msg,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(jsonline(user_entry) + "\n")
        fh.write(jsonline(asst_entry) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return ans_uuid


def _allowed_image_roots() -> list[Path]:
    roots = [AGENTS_ROOT / "upload", XIAO3_DIR / "uploads"]
    extra = os.environ.get("XIAO3_IMAGE_ALLOW_DIRS", "").strip()
    if extra:
        for item in extra.split(os.pathsep):
            if item.strip():
                roots.append(Path(item.strip()))
    resolved = []
    for r in roots:
        try:
            resolved.append(r.resolve())
        except OSError:
            pass
    return resolved


def _detect_image_mime(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return None


def _open_safe_image_bytes(raw_p: str, allowed_roots: list[Path], remaining_budget: int) -> tuple[bytes, str, str]:
    """Open image via dirfd walk with O_NOFOLLOW to prevent symlink escape and TOCTOU swaps."""
    fp = Path(raw_p)
    if fp.is_symlink():
        raise ValueError(f"拒绝读取符号链接图片：{fp.name}")
    try:
        resolved = fp.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"图片文件不存在或不可读：{fp.name}") from exc
    matched_root = None
    for root in allowed_roots:
        if resolved == root or root in resolved.parents:
            matched_root = root
            break
    if matched_root is None:
        raise ValueError(f"拒绝越权读取允许目录之外的文件：{fp.name}")
    if resolved.suffix.lower() not in IMAGE_EXTS:
        raise ValueError(f"不支持的图片扩展名：{resolved.suffix}")

    rel_parts = resolved.relative_to(matched_root).parts
    if not rel_parts:
        raise ValueError(f"图片路径不是普通文件：{fp.name}")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(str(matched_root), os.O_RDONLY)
    try:
        for part in rel_parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | nofollow, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        file_fd = os.open(rel_parts[-1], os.O_RDONLY | nofollow, dir_fd=dir_fd)
    except OSError as exc:
        raise ValueError(f"安全打开图片失败（拒绝符号链接或并发替换）：{fp.name}") from exc
    finally:
        os.close(dir_fd)

    try:
        st = os.fstat(file_fd)
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode):
            raise ValueError(f"图片路径不是普通文件：{fp.name}")
        if st.st_size <= 0 or st.st_size > remaining_budget:
            raise ValueError(f"图片总大小超限（上限 {MAX_TOTAL_IMAGE_BYTES // (1024 * 1024)} MiB）")
        chunks: list[bytes] = []
        read_total = 0
        with os.fdopen(file_fd, "rb") as fh:
            file_fd = -1
            while True:
                buf = fh.read(min(1024 * 1024, remaining_budget - read_total + 1))
                if not buf:
                    break
                read_total += len(buf)
                if read_total > remaining_budget:
                    raise ValueError(f"图片总大小超限（上限 {MAX_TOTAL_IMAGE_BYTES // (1024 * 1024)} MiB）")
                chunks.append(buf)
        raw_bytes = b"".join(chunks)
    finally:
        if file_fd >= 0:
            os.close(file_fd)

    mime = _detect_image_mime(raw_bytes[:16])
    if not mime:
        raise ValueError(f"文件头不是合法图像格式：{resolved.name}")
    return raw_bytes, mime, str(resolved)


def _build_user_content(text: str, images: list[str] | None = None) -> tuple[Any, list[str]]:
    if not images:
        return text, []
    if len(images) > MAX_IMAGES_PER_TURN:
        raise ValueError(f"单次最多附带 {MAX_IMAGES_PER_TURN} 张图片（当前 {len(images)} 张）")

    allowed_roots = _allowed_image_roots()
    valid_imgs: list[dict[str, Any]] = []
    accepted_paths: list[str] = []
    total_bytes = 0

    for raw_p in images:
        raw_bytes, mime, resolved_str = _open_safe_image_bytes(
            raw_p, allowed_roots, MAX_TOTAL_IMAGE_BYTES - total_bytes
        )
        total_bytes += len(raw_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        valid_imgs.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        accepted_paths.append(resolved_str)

    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    content.extend(valid_imgs)
    return content, accepted_paths


class ThinkTagStreamSplitter:
    """Deterministic finite-state stream parser for inline <think>...</think> tags.

    Guarantees strict in-order output with no fast-path bypass and buffers only the
    minimal suffix that is an exact prefix of the next tag.
    """

    OPEN_TAG = "<think>"
    CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""

    @staticmethod
    def _trailing_prefix_len(buf: str, tag: str) -> int:
        max_k = min(len(buf), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if buf.endswith(tag[:k]):
                return k
        return 0

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        out: list[tuple[str, str]] = []
        while self._buf:
            tag = self.CLOSE_TAG if self.in_think else self.OPEN_TAG
            kind = "thinking" if self.in_think else "text"
            idx = self._buf.find(tag)
            if idx >= 0:
                if idx > 0:
                    out.append((kind, self._buf[:idx]))
                self._buf = self._buf[idx + len(tag):]
                self.in_think = not self.in_think
                continue
            keep = self._trailing_prefix_len(self._buf, tag)
            emit_len = len(self._buf) - keep
            if emit_len > 0:
                out.append((kind, self._buf[:emit_len]))
                self._buf = self._buf[emit_len:]
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self._buf:
            kind = "thinking" if self.in_think else "text"
            out.append((kind, self._buf))
            self._buf = ""
        return out


def stream_chat_completion(
    cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    thinking: bool = True,
    effort: str = "",
    model_override: str = "",
    max_tokens_override: int | None = None,
    strict: bool = False,
    allow_fallback: bool = True,
    on_thinking=None,
    on_text=None,
) -> dict[str, Any]:
    online, active_base, detail = check_health(cfg, timeout=1.2, allow_fallback=allow_fallback)
    if not online:
        raise RuntimeError(
            f"小3 当前离线（{active_base}：{detail}）。"
            "若模型已就位，可发 `/小3 启动` 或在工位运行 `C:\\llm\\scripts\\start-xiao3.ps1` 拉起服务。"
        )

    samp_key = "thinking_on" if thinking else "thinking_off"
    samp = (cfg.get("sampling") or {}).get(samp_key) or {}
    model_name = model_override or cfg.get("model") or "qwen4-35b-a3b-uncensored"
    max_toks = max_tokens_override if max_tokens_override is not None else samp.get("max_tokens", 8192 if thinking else 4096)

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": samp.get("temperature", 1.0 if thinking else 0.7),
        "top_p": samp.get("top_p", 0.95 if thinking else 0.8),
        "top_k": samp.get("top_k", 20),
        "max_tokens": max_toks,
    }
    if samp.get("presence_penalty"):
        payload["presence_penalty"] = samp["presence_penalty"]

    eff = (effort or "").strip().lower()
    if not thinking or eff == "off":
        payload["reasoning_effort"] = "none"
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    else:
        mapped = {"low": "low", "medium": "medium", "high": "high", "extra": "high", "max": "high"}.get(eff, "medium")
        payload["reasoning_effort"] = mapped
        payload["chat_template_kwargs"] = {"enable_thinking": True}

    url = f"{active_base}/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    api_key = (cfg.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    opener = _no_proxy_opener()
    timeout = int(cfg.get("timeout_seconds") or 600)

    thinking_parts: list[str] = []
    text_parts: list[str] = []
    usage: dict[str, Any] = {}
    splitter = ThinkTagStreamSplitter()
    saw_done = False
    finish_reason = ""
    actual_model = ""
    seen_models: set[str] = set()
    bad_json_lines = 0
    t0 = time.monotonic()
    first_tok_t: float | None = None

    try:
        with opener.open(req, timeout=timeout) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    saw_done = True
                    break
                try:
                    ev = json.loads(body)
                except ValueError:
                    bad_json_lines += 1
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("model"):
                    m_val = str(ev["model"]).strip()
                    if m_val:
                        seen_models.add(m_val)
                        if not actual_model:
                            actual_model = m_val
                if ev.get("error"):
                    err_obj = ev["error"]
                    msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                    raise RuntimeError(f"模型流返回错误事件：{str(msg)[:300]}")
                if isinstance(ev.get("usage"), dict) and ev["usage"]:
                    usage = ev["usage"]
                choices = ev.get("choices") or []
                if not choices:
                    continue
                c0 = choices[0] or {}
                if c0.get("error"):
                    raise RuntimeError(f"模型输出错误：{str(c0['error'])[:300]}")
                fr = c0.get("finish_reason")
                if fr:
                    finish_reason = str(fr)
                delta = c0.get("delta") or {}
                rchunk = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if rchunk:
                    if first_tok_t is None:
                        first_tok_t = time.monotonic()
                    thinking_parts.append(rchunk)
                    if on_thinking:
                        on_thinking(rchunk)
                cchunk = delta.get("content") or ""
                if cchunk:
                    if first_tok_t is None:
                        first_tok_t = time.monotonic()
                    for kind, piece in splitter.feed(cchunk):
                        if kind == "thinking":
                            thinking_parts.append(piece)
                            if on_thinking:
                                on_thinking(piece)
                        else:
                            text_parts.append(piece)
                            if on_text:
                                on_text(piece)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(f"工位模型返回 HTTP {e.code}：{err_body}") from e
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"调用工位模型失败（{type(e).__name__}）：{e}") from e

    unclosed_think = splitter.in_think
    for kind, piece in splitter.flush():
        if kind == "thinking":
            thinking_parts.append(piece)
            if on_thinking:
                on_thinking(piece)
        else:
            text_parts.append(piece)
            if on_text:
                on_text(piece)

    if not saw_done and not finish_reason:
        raise RuntimeError(f"模型流提前中断（未收到完成标志，异常 JSON 行={bad_json_lines}）")
    if finish_reason == "error":
        raise RuntimeError("模型流返回异常终止 finish_reason=error")
    if strict:
        if bad_json_lines > 0:
            raise RuntimeError(f"严格探针拒绝损坏 SSE JSON 帧（{bad_json_lines} 行）")
        if not saw_done:
            raise RuntimeError("严格探针未收到 data: [DONE] 终止标志")
        if finish_reason != "stop":
            raise RuntimeError(f"严格探针拒绝非正常结束 finish_reason={finish_reason!r}")
        if not seen_models or seen_models != {model_name}:
            raise RuntimeError(f"严格探针模型不匹配：响应模型集合 {sorted(seen_models)!r} != 预期 [{model_name!r}]")
    if unclosed_think:
        raise RuntimeError("模型思考标签 <think> 未正常闭合（可能被 max_tokens 截断）")

    full_thinking = "".join(thinking_parts).strip()
    full_text = "".join(text_parts).strip()
    if not full_text:
        if full_thinking:
            raise RuntimeError("模型仅输出了思考过程，未生成最终正文回复（请尝试调大 max_tokens 或关闭思考模式）")
        raise RuntimeError("模型返回空响应")

    elapsed = max(0.001, time.monotonic() - t0)
    ttft = (first_tok_t - t0) if first_tok_t is not None else elapsed
    out_toks = int(usage.get("completion_tokens") or 0)
    tps = round(out_toks / elapsed, 2) if out_toks else 0.0

    return {
        "thinking": full_thinking,
        "text": full_text,
        "usage": usage,
        "model": actual_model or model_name,
        "base_url": active_base,
        "finish_reason": finish_reason or "stop",
        "elapsed": round(elapsed, 2),
        "ttft": round(ttft, 2),
        "tps": tps,
    }


def handle_control_command(cfg: dict[str, Any], text: str, channel: str = "mac") -> str | None:
    s = (text or "").strip()
    if not s:
        return None
    if _RE_STATUS.match(s):
        return format_status(cfg, as_json=False)
    m_start = _RE_START.match(s)
    if m_start:
        mode = (m_start.group(1) or "auto").lower()
        with _file_lock(LIFECYCLE_LOCK_PATH):
            code, out, err = remote_dell_ps(
                cfg,
                r"C:\llm\scripts\start-xiao3.ps1",
                [f"-Mode {mode}", "-Ensure", "-TotalTimeoutSeconds 220", *_remote_bind_args(cfg)],
                timeout=255,
            )
            if code == 0:
                touch_activity({"last_wake_ts": time.time(), "last_wake_mode": mode})
        if code == 0:
            return f"已启动工位小3 服务（请求模式：{mode}）：\n{format_status(cfg, as_json=False)}"
        # Re-check actual status in case SSH timed out right as model finished loading
        st_txt = format_status(cfg, as_json=False)
        return f"启动工位小3 未正常返回（退出码 {code}）：{(err or out)[-360:]}\n当前实况：\n{st_txt}"
    if _RE_STOP.match(s):
        with _file_lock(LIFECYCLE_LOCK_PATH):
            code, out, err = remote_dell_ps(cfg, r"C:\llm\scripts\stop-xiao3.ps1", _remote_port_args(cfg), timeout=50)
        if code == 0:
            return "已停止工位小3 的 llama-server 进程（已释放全部显存/内存）。"
        return f"停止工位小3 失败（退出码 {code}）：{(err or out)[-240:]}"
    m_think = _RE_THINK.match(s)
    if m_think:
        arg = (m_think.group(1) or "").lower()
        if arg in ("on", "1", "true", "开", "开启"):
            update_state(lambda st: st.__setitem__("thinking", True))
            return "已开启小3 思考模式（Thinking ON）。"
        if arg in ("off", "0", "false", "关", "关闭"):
            update_state(lambda st: st.__setitem__("thinking", False))
            return "已关闭小3 思考模式（Thinking OFF，响应更快）。"
        cur = load_state().get("thinking", cfg.get("default_thinking", True))
        return f"当前小3 思考模式：{'开启' if cur else '关闭'}。用法：`/think on` 或 `/think off`。"
    m_idle = _RE_IDLE.match(s)
    if m_idle:
        arg = (m_idle.group(1) or "").lower()
        if not arg:
            cur_mins = _effective_idle_minutes(cfg)
            auto_on = bool(cfg.get("auto_start", True) and (cfg.get("dell_ssh_host") or "").strip())
            desc = f"闲置 {cur_mins} 分钟自动停服" if cur_mins > 0 else "已关闭自动休眠"
            return f"当前小3 休眠策略：{desc}（按需自动唤醒：{'开启' if auto_on else '关闭'}）。用法：`/idle 30` 或 `/idle off`。"
        if arg in ("off", "关", "关闭", "0"):
            update_state(lambda st: st.__setitem__("idle_shutdown_minutes", 0))
            return "已关闭小3 自动休眠（将保持常驻，直到你手动发 `/stop`）。"
        mins = int(arg)
        if mins < 1 or mins > 1440:
            return "自动休眠时间需在 1 ~ 1440 分钟之间（或发 `/idle off` 关闭）。"
        update_state(lambda st: st.__setitem__("idle_shutdown_minutes", mins))
        return f"已设置小3 自动休眠：闲置 {mins} 分钟后自动停服释放 4080 显存（下次发消息时自动唤醒）。"
    if channel == "wechat" and _RE_NEW_WECHAT.match(s):
        new_sid = str(uuid.uuid4())
        update_state(lambda st: st.__setitem__("wechat_sid", new_sid))
        return "好，小3 已开启全新对话，之前的微信上下文已清空。"
    if _RE_HELP.match(s):
        cur_mins = _effective_idle_minutes(cfg)
        idle_hint = f"当前闲置 {cur_mins} 分钟自动停服" if cur_mins > 0 else "当前自动休眠关闭"
        return (
            "【小3 快捷指令】\n"
            "• 直接发消息：休眠时自动按需唤醒工位服务（约 15 秒，4080 有科研任务时自动退回 CPU）\n"
            "• 状态 / `/status`：查看工位模型在线状态、休眠倒计时与 4080 显存\n"
            "• 启动 [auto|gpu|cpu] / `/start`：手动拉起工位小3 服务（auto 自动避让科研训模）\n"
            "• 停止 / `/stop`：立即停止工位服务释放显存/内存\n"
            f"• 休眠 [分钟|关] / `/idle [分钟|off]`：设置自动休眠时长（{idle_hint}）\n"
            "• 思考 开/关 / `/think on|off`：开关思考链\n"
            "• 新对话（微信）：清空小3 微信多轮上下文\n"
            "• 微信发 `/router` 或 `/小r` 可随时切回小r"
        )
    return None


def cmd_mac(args: list[str]) -> int:
    turn_user_ts = _resolve_user_ts()
    cfg = load_cfg()
    resume_sid = ""
    fork_mode = False
    model_override = ""
    effort = ""
    images: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--resume" and i + 1 < len(args):
            resume_sid = args[i + 1]
            i += 2
        elif args[i] == "--fork":
            fork_mode = True
            i += 1
        elif args[i] == "--model" and i + 1 < len(args):
            model_override = args[i + 1]
            i += 2
        elif args[i] == "--effort" and i + 1 < len(args):
            effort = args[i + 1]
            i += 2
        elif args[i] == "--images" and i + 1 < len(args):
            images = [p for p in args[i + 1].split(",") if p]
            i += 2
        else:
            i += 1

    try:
        if resume_sid:
            validated_resume = validate_sid(resume_sid)
            if fork_mode:
                sid = str(uuid.uuid4())
                src_path = session_file_path(validated_resume)
                dst_path = session_file_path(sid)
                with session_lock(validated_resume):
                    if not src_path.is_file():
                        raise ValueError(f"无法分叉：源会话不存在（{validated_resume}）")
                    raw_lines = src_path.read_text(encoding="utf-8", errors="replace").split("\n")
                rewritten = []
                for ln in raw_lines:
                    if not ln.strip():
                        continue
                    try:
                        o = json.loads(ln)
                        o["sessionId"] = sid
                        rewritten.append(jsonline(o))
                    except ValueError:
                        continue
                if rewritten:
                    dst_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
            else:
                sid = validated_resume
        else:
            sid = str(uuid.uuid4())
    except ValueError as exc:
        print(jsonline({"type": "result", "subtype": "error", "is_error": True, "result": str(exc)}), flush=True)
        return 1

    prompt = sys.stdin.read().strip()
    effective_model = model_override or cfg["model"]
    print(jsonline({"type": "system", "subtype": "init", "session_id": sid, "model": effective_model}), flush=True)

    with session_lock(sid):
        ctrl = handle_control_command(cfg, prompt, channel="mac")
        if ctrl is not None:
            ans_id = append_session_turn(sid, prompt, ctrl, model=effective_model, user_timestamp=turn_user_ts)
            print(jsonline({
                "type": "assistant",
                "uuid": ans_id,
                "session_id": sid,
                "message": {"role": "assistant", "model": effective_model, "content": [{"type": "text", "text": ctrl}]},
            }), flush=True)
            print(jsonline({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": ctrl,
                "session_id": sid,
            }), flush=True)
            return 0

        st = load_state()
        thinking = bool(st.get("thinking", cfg.get("default_thinking", True)))
        if not effort:
            ef_file = CTX_DIR / "effort"
            if ef_file.is_file():
                effort = ef_file.read_text(encoding="utf-8", errors="replace").strip()

        try:
            user_content, accepted_imgs = _build_user_content(prompt or "请看我上传的图片", images)
        except ValueError as exc:
            print(jsonline({
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": str(exc),
                "session_id": sid,
            }), flush=True)
            return 1

        persona_raw = load_persona()
        samp_key = "thinking_on" if thinking else "thinking_off"
        max_toks = int(((cfg.get("sampling") or {}).get(samp_key) or {}).get("max_tokens") or (8192 if thinking else 4096))
        ctx_window = int(cfg.get("ctx_window") or 32768)

        raw_history = load_session_messages(sid, max_turns=int(cfg.get("max_history_turns") or 24))
        # 先做一次预算前置校验，避免超长输入白白唤醒工位服务
        try:
            trim_history_to_budget(raw_history, build_system_prompt(persona_raw), user_content, ctx_window, max_toks)
        except ValueError as exc:
            print(jsonline({
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": str(exc),
                "session_id": sid,
            }), flush=True)
            return 1

        def on_thinking(chunk: str) -> None:
            print(jsonline({
                "type": "stream_event",
                "session_id": sid,
                "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": chunk}},
            }), flush=True)

        def on_text(chunk: str) -> None:
            print(jsonline({
                "type": "stream_event",
                "session_id": sid,
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": chunk}},
            }), flush=True)

        def on_waking(mode: str) -> None:
            on_thinking(f"小3 当前休眠中，正在按需唤醒工位服务（约 15 秒，模式：{mode}）...\n")

        try:
            with active_inference_guard(cfg, allow_auto_start=True, on_waking=on_waking):
                # 唤醒完成后刷新当前时间与历史前缀（防跨年/冷启动期间时间陈旧）再组装最终 messages
                fresh_history = load_session_messages(sid, max_turns=int(cfg.get("max_history_turns") or 24))
                sys_prompt = build_system_prompt(persona_raw)
                history, eff_max_toks = trim_history_to_budget(fresh_history, sys_prompt, user_content, ctx_window, max_toks)
                messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
                messages.extend(history)
                messages.append({"role": "user", "content": user_content})
                res = stream_chat_completion(
                    cfg,
                    messages,
                    thinking=thinking,
                    effort=effort,
                    model_override=model_override,
                    max_tokens_override=eff_max_toks,
                    on_thinking=on_thinking,
                    on_text=on_text,
                )
        except Exception as e:
            print(jsonline({
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": str(e),
                "session_id": sid,
            }), flush=True)
            return 1

        ans_id = append_session_turn(
            sid,
            prompt or "请看我上传的图片",
            res["text"],
            thinking_text=res["thinking"],
            model=res["model"],
            usage=res["usage"],
            images=accepted_imgs,
            user_timestamp=turn_user_ts,
        )
        blocks: list[dict[str, Any]] = []
        if res["thinking"]:
            blocks.append({"type": "thinking", "thinking": res["thinking"]})
        blocks.append({"type": "text", "text": res["text"]})
        asst_payload: dict[str, Any] = {
            "role": "assistant",
            "model": res["model"],
            "content": blocks,
        }
        if res["usage"]:
            asst_payload["usage"] = {
                "input_tokens": int(res["usage"].get("prompt_tokens") or 0),
                "output_tokens": int(res["usage"].get("completion_tokens") or 0),
            }
        print(jsonline({"type": "assistant", "uuid": ans_id, "session_id": sid, "message": asst_payload}), flush=True)
        print(jsonline({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": res["text"],
            "session_id": sid,
        }), flush=True)
        return 0


def cmd_wechat(text: str) -> int:
    turn_user_ts = _resolve_user_ts()
    cfg = load_cfg()
    prompt = (text or "").strip()
    if not prompt:
        print("叫我呀？直接发消息给小3就行。发 `/小3 状态` 看工位状态，发 `/小3 帮助` 看全部指令。")
        return 0

    ctrl = handle_control_command(cfg, prompt, channel="wechat")
    if ctrl is not None:
        print(ctrl)
        return 0

    def _ensure_wechat_sid(st: dict[str, Any]) -> None:
        cur = st.get("wechat_sid")
        try:
            if cur:
                st["wechat_sid"] = validate_sid(cur)
                return
        except ValueError:
            pass
        st["wechat_sid"] = str(uuid.uuid4())

    st = update_state(_ensure_wechat_sid)
    sid = st["wechat_sid"]

    with session_lock(sid):
        thinking = bool(st.get("thinking", cfg.get("default_thinking", True)))
        persona_raw = load_persona()
        samp_key = "thinking_on" if thinking else "thinking_off"
        max_toks = int(((cfg.get("sampling") or {}).get(samp_key) or {}).get("max_tokens") or (8192 if thinking else 4096))
        ctx_window = int(cfg.get("ctx_window") or 32768)

        raw_history = load_session_messages(sid, max_turns=int(cfg.get("max_history_turns") or 20))
        try:
            trim_history_to_budget(raw_history, build_system_prompt(persona_raw), prompt, ctx_window, max_toks)
        except ValueError as exc:
            print(f"【小3】{exc}")
            return 0

        try:
            with active_inference_guard(cfg, allow_auto_start=True):
                fresh_history = load_session_messages(sid, max_turns=int(cfg.get("max_history_turns") or 20))
                sys_prompt = build_system_prompt(persona_raw)
                history, eff_max_toks = trim_history_to_budget(fresh_history, sys_prompt, prompt, ctx_window, max_toks)
                messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
                messages.extend(history)
                messages.append({"role": "user", "content": prompt})
                res = stream_chat_completion(
                    cfg,
                    messages,
                    thinking=thinking,
                    effort=cfg.get("default_effort", "medium"),
                    max_tokens_override=eff_max_toks,
                )
        except Exception as e:
            print(f"【小3】{e}")
            return 0

        append_session_turn(
            sid,
            prompt,
            res["text"],
            thinking_text=res["thinking"],
            model=res["model"],
            usage=res["usage"],
            user_timestamp=turn_user_ts,
        )
        print(res["text"])
        return 0


def _verify_auth_enforced(cfg: dict[str, Any]) -> None:
    """Negative auth check (R2-P0-06): when api_key is configured, unauthenticated /v1/models MUST reject with 401/403."""
    if not (cfg.get("api_key") or "").strip():
        return
    base = cfg["base_url"].rstrip("/")
    req = urllib.request.Request(f"{base}/models", method="GET")
    opener = _no_proxy_opener()
    try:
        with opener.open(req, timeout=5.0) as resp:
            raise RuntimeError(f"安全验收失败：未携带 API Key 访问 {base}/models 竟然返回 HTTP {resp.status}（服务端未启用鉴权）")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return
        raise RuntimeError(f"安全验收异常：无鉴权请求返回 HTTP {exc.code}（预期 401/403）") from exc


def cmd_probe() -> int:
    cfg = load_cfg()
    try:
        _verify_auth_enforced(cfg)
        res = stream_chat_completion(
            cfg,
            [
                {"role": "system", "content": "你是小3，本地大模型。简短回复即可。"},
                {"role": "user", "content": "报个到，用一句话说明你是小3并且运行正常。"},
            ],
            thinking=False,
            effort="off",
            strict=True,
            allow_fallback=False,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    reply = (res.get("text") or "").strip()
    if not reply:
        print(json.dumps({"ok": False, "error": "empty reply"}, ensure_ascii=False))
        return 1
    print(json.dumps({
        "ok": True,
        "model": res["model"],
        "base_url": res["base_url"],
        "reply": reply[:200],
        "finish_reason": res.get("finish_reason", ""),
        "auth_enforced": bool((cfg.get("api_key") or "").strip()),
        "elapsed": res["elapsed"],
        "ttft": res["ttft"],
        "tps": res["tps"],
        "usage": res["usage"],
    }, ensure_ascii=False))
    return 0


def cmd_idle_reap(args: list[str]) -> int:
    """Stop dell-4080 llama-server when idle beyond threshold or when 4080 needs GPU yield.

    Designed for periodic systemd timer execution (every 3-5 min):
    - Zero SSH cost when already offline.
    - Non-blocking exclusive lifecycle lock guarantees active chat/wakeups are never interrupted.
    - Double-checks llama-server /slots to ensure no external client is generating.
    """
    cfg = load_cfg()
    force = "--force" in args
    dry_run = "--dry-run" in args

    online, active_base, detail = check_health(cfg, timeout=1.2, allow_fallback=False)
    if not online:
        out = {"ok": True, "action": "noop", "reason": "already_offline", "detail": detail}
        print(jsonline(out))
        return 0

    XIAO3_DIR.mkdir(parents=True, exist_ok=True)
    with LIFECYCLE_LOCK_PATH.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            out = {"ok": True, "action": "skip", "reason": "active_request"}
            print(jsonline(out))
            return 0
        try:
            # Re-verify health under exclusive lock
            online, active_base, detail = check_health(cfg, timeout=1.2, allow_fallback=False)
            if not online:
                out = {"ok": True, "action": "noop", "reason": "already_offline"}
                print(jsonline(out))
                return 0

            busy, slot_note = _check_slots_busy(cfg, active_base, timeout=3.0)
            if busy and not force:
                out = {"ok": True, "action": "skip", "reason": "slot_processing", "detail": slot_note}
                print(jsonline(out))
                return 0

            st = load_state()
            idle_mins = _effective_idle_minutes(cfg, st)
            gpu_yield = bool(cfg.get("gpu_yield_on_idle", True))

            code, dell_info, dell_err = _query_dell_status(cfg, timeout=15)
            if code != 0 and not force:
                out = {"ok": False, "action": "error", "reason": "dell_status_failed", "detail": dell_err}
                _append_idle_log(out)
                print(jsonline(out))
                return 1
            if dell_info and not dell_info.get("ok") and not force:
                out = {"ok": True, "action": "noop", "reason": "dell_already_offline"}
                print(jsonline(out))
                return 0

            now = time.time()
            eff_last, remote_clock_skew = _resolve_effective_activity(
                st, dell_info, now, persist_guard=(not dry_run)
            )

            stop_reason = ""
            if force:
                stop_reason = "forced"
            elif (
                gpu_yield
                and dell_info
                and dell_info.get("mode") == "gpu-hybrid"
                and (dell_info.get("external_gpu_compute_apps") or [])
            ):
                stop_reason = "gpu_yield"
            elif idle_mins > 0:
                if eff_last <= 0:
                    # First observation without activity/start timestamp: seed activity now and grant full window
                    touch_activity()
                    out = {"ok": True, "action": "seed", "reason": "seeded_activity_ts", "idle_limit_sec": idle_mins * 60}
                    print(jsonline(out))
                    return 0
                idle_sec = max(0.0, now - eff_last)
                if idle_sec >= idle_mins * 60:
                    stop_reason = "idle_timeout"
            else:
                idle_sec = max(0.0, now - eff_last) if eff_last > 0 else 0.0

            idle_sec = max(0.0, now - eff_last) if eff_last > 0 else 0.0
            if not stop_reason:
                out = {
                    "ok": True,
                    "action": "keep",
                    "idle_sec": round(idle_sec, 1),
                    "idle_limit_sec": idle_mins * 60,
                    "mode": dell_info.get("mode", "") if dell_info else "",
                    "clock_skew_ignored": remote_clock_skew,
                }
                print(jsonline(out))
                return 0

            if dry_run:
                out = {
                    "ok": True,
                    "action": "would_stop",
                    "reason": stop_reason,
                    "idle_sec": round(idle_sec, 1),
                    "idle_limit_sec": idle_mins * 60,
                    "mode": dell_info.get("mode", "") if dell_info else "",
                    "clock_skew_ignored": remote_clock_skew,
                }
                print(jsonline(out))
                return 0

            scode, sout, serr = remote_dell_ps(cfg, r"C:\llm\scripts\stop-xiao3.ps1", _remote_port_args(cfg), timeout=50)
            if scode != 0:
                out = {
                    "ok": False,
                    "action": "stop_failed",
                    "reason": stop_reason,
                    "exit_code": scode,
                    "detail": (serr or sout)[-240:],
                }
                _append_idle_log(out)
                print(jsonline(out))
                return 1

            update_state(
                lambda s: s.update({
                    "last_auto_stop_ts": time.time(),
                    "last_auto_stop_iso": utc_now(),
                    "last_auto_stop_reason": stop_reason,
                })
            )
            out = {
                "ok": True,
                "action": "stopped",
                "reason": stop_reason,
                "idle_sec": round(idle_sec, 1),
                "idle_limit_sec": idle_mins * 60,
                "prev_mode": dell_info.get("mode", "") if dell_info else "",
                "external_gpu_apps": (dell_info.get("external_gpu_compute_apps") or []) if dell_info else [],
            }
            _append_idle_log(out)
            print(jsonline(out))
            return 0
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: xiao3_core.py <mac|wechat|status|probe|idle-reap> [...]", file=sys.stderr)
        return 2
    sub = sys.argv[1]
    if sub == "mac":
        return cmd_mac(sys.argv[2:])
    if sub == "wechat":
        text = sys.argv[2] if len(sys.argv) > 2 else sys.stdin.read()
        return cmd_wechat(text)
    if sub == "status":
        as_json = "--json" in sys.argv[2:]
        print(format_status(load_cfg(), as_json=as_json))
        return 0
    if sub == "probe":
        return cmd_probe()
    if sub == "idle-reap":
        return cmd_idle_reap(sys.argv[2:])
    print(f"unknown subcommand: {sub}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
