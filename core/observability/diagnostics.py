"""不含正文或密钥的结构化日志、指标和诊断包。"""
from __future__ import annotations

import json
import logging
import os
import platform
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SENSITIVE_KEYS = {"content", "text", "body", "prompt", "messages", "api_key", "token", "secret", "password"}


def redact(value: Any, *, key: str = "") -> Any:
    if key.lower() in _SENSITIVE_KEYS or any(x in key.lower() for x in ("secret", "password", "api_key", "token")):
        return "[redacted]"
    if isinstance(value, dict):
        return {k: redact(v, key=k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, key=key) for v in value]
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"ts": datetime.now(timezone.utc).isoformat(), "level": record.levelname,
                   "logger": record.name, "message": record.getMessage()}
        if hasattr(record, "fields"):
            payload.update(redact(getattr(record, "fields")))
        if record.exc_info:
            payload["error"] = record.exc_info[0].__name__ if record.exc_info[0] else "error"
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class Metrics:
    def __init__(self):
        self.counters: Counter[str] = Counter()
        self.timings: dict[str, list[float]] = {}

    def count(self, name: str, amount: int = 1) -> None:
        self.counters[name] += amount

    def observe(self, name: str, seconds: float) -> None:
        self.timings.setdefault(name, []).append(float(seconds))

    def snapshot(self) -> dict[str, Any]:
        return {"counters": dict(self.counters), "timings": {
            k: {"count": len(v), "last_ms": round(v[-1] * 1000, 2), "avg_ms": round(sum(v) / len(v) * 1000, 2)}
            for k, v in self.timings.items() if v
        }}


def health_snapshot(*, roles: dict[str, Any] | None = None, plugins: dict[str, Any] | None = None,
                    db_path: str | Path | None = None, metrics: Metrics | None = None) -> dict[str, Any]:
    db_ok = True
    if db_path:
        try:
            import sqlite3
            with sqlite3.connect(str(db_path)) as conn:
                db_ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        except Exception:
            db_ok = False
    return {"status": "ok" if db_ok else "degraded", "version": "1.0-m1",
            "components": {"database": "ok" if db_ok else "error", "events": "ok", "gateway": "ok"},
            "models": roles or {}, "plugins": plugins or {}, "metrics": metrics.snapshot() if metrics else {}}


def create_diagnostic_bundle(path: str | Path, *, health: dict[str, Any], metrics: dict[str, Any] | None = None,
                             config: dict[str, Any] | None = None) -> Path:
    """创建可安全上传的 zip。调用方只应传入摘要，不要传正文。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                "python": platform.python_version(), "pid": os.getpid()}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("health.json", json.dumps(redact(health), ensure_ascii=False, indent=2))
        archive.writestr("metrics.json", json.dumps(redact(metrics or {}), ensure_ascii=False, indent=2))
        archive.writestr("config.json", json.dumps(redact(config or {}), ensure_ascii=False, indent=2))
    return target
