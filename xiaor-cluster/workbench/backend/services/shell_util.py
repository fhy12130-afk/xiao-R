"""Safe async subprocess, atomic file writing, and path validation utilities."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any


SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    home = str(Path.home())
    prefix_parts = [f"{home}/opt/bin", f"{home}/.local/bin", f"{home}/opt/node/bin", f"{home}/.npm-global/bin"]
    cur_path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PATH"] = ":".join(prefix_parts) + ":" + cur_path
    if extra:
        env.update(extra)
    return env


async def run_cmd(
    argv: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = 30.0,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env if env is not None else cli_env(),
    )
    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.communicate()
        return 124, "", f"command timed out after {timeout:.0f}s"
    return (
        proc.returncode if proc.returncode is not None else 1,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


def parse_json_output(raw: str) -> Any:
    """Parse JSON from CLI stdout, tolerating leading log lines."""
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        pass
    for line in reversed(s.splitlines()):
        ls = line.strip()
        if (ls.startswith("{") and ls.endswith("}")) or (ls.startswith("[") and ls.endswith("]")):
            try:
                return json.loads(ls)
            except ValueError:
                continue
    # Fallback: try slicing outermost JSON object/array
    first_obj = s.find("{")
    last_obj = s.rfind("}")
    if 0 <= first_obj < last_obj:
        try:
            return json.loads(s[first_obj : last_obj + 1])
        except ValueError:
            pass
    return None


def write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = (path.stat().st_mode & 0o777) if path.exists() else (mode if mode is not None else 0o644)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, existing_mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def backup_file(path: Path, suffix: str = "bak") -> Path | None:
    if not path.is_file():
        return None
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(f"{path.name}.{suffix}-{stamp}")
    shutil.copy2(path, dst)
    return dst


def safe_child(base: Path, *parts: str) -> Path:
    """Resolve child path under base and block path traversal."""
    base_resolved = base.resolve()
    for part in parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise ValueError(f"非法路径段: {part!r}")
    candidate = (base_resolved.joinpath(*parts)).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError("路径越界，已拦截") from exc
    return candidate
