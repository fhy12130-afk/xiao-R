"""轻量插件宿主。

M3 先提供安全边界和可测试的 runner 协议；MCP 传输可以由 runner 或后续
官方 SDK 适配，Core 不把插件当作可信 Python 模块直接 import。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Callable

from .grants import GrantError, GrantStore
from .manifest import PluginManifest, load_manifest


class PluginHostError(RuntimeError):
    pass


@dataclass
class PluginHealth:
    plugin_id: str
    status: str = "stopped"
    last_error: str | None = None
    calls: int = 0
    rejected: int = 0
    truncated: int = 0
    tools: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"plugin_id": self.plugin_id, "status": self.status, "last_error": self.last_error,
                "calls": self.calls, "rejected": self.rejected, "truncated": self.truncated, "tools": self.tools}


@dataclass
class _Loaded:
    manifest: PluginManifest
    health: PluginHealth
    runner: Any = None
    process: subprocess.Popen | None = None


class PluginHost:
    def __init__(self, grants: GrantStore | None = None, *, max_output_bytes: int = 256_000,
                 call_timeout: float = 30.0):
        self.grants = grants
        self.max_output_bytes = max_output_bytes
        self.call_timeout = call_timeout
        self._plugins: dict[str, _Loaded] = {}
        self._lock = threading.RLock()

    @staticmethod
    def safe_environment(plugin_id: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        """只复制必要的 locale/path，绝不把 Core 数据路径和全部环境交给插件。"""
        env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR"}}
        env["ABS_PLUGIN_ID"] = plugin_id
        if extra:
            env.update({k: v for k, v in extra.items() if k.startswith("PLUGIN_")})
        return env

    def install(self, path: str | Path) -> PluginManifest:
        manifest = load_manifest(Path(path) / "plugin.toml" if Path(path).is_dir() else path)
        with self._lock:
            if manifest.id in self._plugins:
                raise PluginHostError(f"插件已经安装：{manifest.id}")
            loaded = _Loaded(manifest, PluginHealth(manifest.id))
            loaded.health.tools = [{"name": t.name, "category": t.category} for t in manifest.tools]
            self._plugins[manifest.id] = loaded
        return manifest

    def register(self, manifest: PluginManifest, runner: Any) -> None:
        """注册测试 runner 或已初始化的 MCP 适配器，不执行不可信 import。"""
        with self._lock:
            loaded = self._plugins.get(manifest.id)
            if loaded is None:
                loaded = _Loaded(manifest, PluginHealth(manifest.id))
                self._plugins[manifest.id] = loaded
            loaded.runner = runner
            loaded.health.tools = [{"name": t.name, "category": t.category} for t in manifest.tools]

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"id": item.manifest.id, "name": item.manifest.name, "version": item.manifest.version,
                     "kind": list(item.manifest.kind), "digest": item.manifest.digest,
                     # The plugin center needs the declared permissions to
                     # render an explicit grant review.  These are manifest
                     # metadata only; secrets and runtime state stay private.
                     "permissions": {key: list(values) for key, values in item.manifest.permissions.items()},
                     "runtime": dict(item.manifest.runtime),
                     "tools": [{"name": tool.name, "category": tool.category} for tool in item.manifest.tools],
                     "health": item.health.as_dict(), "authorized": bool(self.grants and self.grants.valid(item.manifest))}
                    for item in self._plugins.values()]

    def start(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._plugins.get(plugin_id)
            if not item:
                raise PluginHostError(f"未安装插件：{plugin_id}")
            if self.grants and not self.grants.valid(item.manifest):
                item.health.status = "unauthorized"
                raise GrantError(f"插件 {plugin_id} 尚未授权或清单已变化")
            if item.runner is not None:
                if hasattr(item.runner, "start"):
                    item.runner.start()
                item.health.status = "running"
                return item.health.as_dict()
            runtime = item.manifest.runtime
            if runtime["type"] == "http":
                item.health.status = "running"
                return item.health.as_dict()
            try:
                command = list(runtime["command"])
                # A manifest commonly uses ``python`` for portability.  In a
                # virtualenv-only install PATH may expose only ``python3``;
                # use the current interpreter rather than failing startup.
                if command and command[0] in {"python", "python3"} and shutil.which(command[0]) is None:
                    command[0] = sys.executable
                item.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, text=True, env=self.safe_environment(plugin_id),
                                                cwd=str(Path(command[0]).parent) if "/" in command[0] else None)
                item.health.status = "running"
            except OSError as exc:
                item.health.status, item.health.last_error = "error", str(exc)
                raise PluginHostError(f"启动插件失败：{exc}") from exc
            return item.health.as_dict()

    def stop(self, plugin_id: str) -> None:
        with self._lock:
            item = self._plugins.get(plugin_id)
            if not item:
                return
            if item.runner is not None and hasattr(item.runner, "stop"):
                item.runner.stop()
            if item.process and item.process.poll() is None:
                item.process.terminate()
            item.process = None
            item.health.status = "stopped"

    def _tool(self, item: _Loaded, name: str) -> dict[str, str]:
        for tool in item.manifest.tools:
            if tool.name == name:
                return {"name": tool.name, "category": tool.category}
        raise PluginHostError(f"插件 {item.manifest.id} 未声明工具：{name}")

    def call(self, plugin_id: str, tool: str, args: dict[str, Any] | None = None,
             *, timeout: float | None = None, permission: tuple[str, str] | None = None) -> Any:
        with self._lock:
            item = self._plugins.get(plugin_id)
            if not item:
                raise PluginHostError(f"未安装插件：{plugin_id}")
            self._tool(item, tool)
            if self.grants:
                if not self.grants.valid(item.manifest):
                    item.health.rejected += 1
                    raise GrantError(f"插件 {plugin_id} 未获授权")
                if permission:
                    self.grants.require(item.manifest, permission[0], permission[1])
            if item.health.status != "running":
                self.start(plugin_id)
            item.health.calls += 1
            timeout = self.call_timeout if timeout is None else timeout
            payload = args or {}
            runner = item.runner
        try:
            if runner is not None:
                fn = runner.call_tool if hasattr(runner, "call_tool") else runner
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(fn, tool, payload).result(timeout=timeout)
            elif item.process and item.process.stdin and item.process.stdout:
                item.process.stdin.write(json.dumps({"tool": tool, "arguments": payload}) + "\n")
                item.process.stdin.flush()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    line = pool.submit(item.process.stdout.readline).result(timeout=timeout)
                result = json.loads(line)
            else:
                raise PluginHostError("插件没有可用的 runner")
            raw = json.dumps(result, ensure_ascii=False).encode()
            if len(raw) > self.max_output_bytes:
                with self._lock:
                    item.health.truncated += 1
                    item.health.last_error = "插件输出超过大小上限，已截断"
                return {"truncated": True, "text": raw[:self.max_output_bytes].decode("utf-8", "replace")}
            return result
        except TimeoutError as exc:
            with self._lock:
                item.health.last_error = f"调用超时（{timeout:g}s）"
            raise TimeoutError(item.health.last_error) from exc
        except Exception as exc:
            with self._lock:
                item.health.last_error = str(exc)
                item.health.status = "degraded"
            raise


__all__ = ["PluginHealth", "PluginHost", "PluginHostError"]
