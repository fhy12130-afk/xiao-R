"""轻量插件宿主。

M3 先提供安全边界和可测试的 runner 协议；MCP 传输可以由 runner 或后续
官方 SDK 适配，Core 不把插件当作可信 Python 模块直接 import。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .grants import GrantError, GrantStore
from .manifest import PluginManifest, PluginTool, load_manifest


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
    call_lock: threading.RLock = field(default_factory=threading.RLock)


class PluginHost:
    def __init__(self, grants: GrantStore | None = None, *, max_output_bytes: int = 256_000,
                 call_timeout: float = 30.0):
        self.grants = grants
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")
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
            if manifest.digest != loaded.manifest.digest:
                raise PluginHostError("runner 清单与已安装插件不符")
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
        with item.call_lock:
            # Starting stdio already runs plugin code. At least one tool must
            # be authorized even when the caller starts the process directly.
            if self.grants is None:
                raise GrantError(f"插件 {plugin_id} 未获授权")
            scopes = [t.permissions if t.permissions is not None else item.manifest.permissions
                      for t in item.manifest.tools] or [item.manifest.permissions]
            for required in scopes:
                try:
                    self.grants.require_permissions(item.manifest, required)
                    break
                except GrantError:
                    continue
            else:
                item.health.status = "unauthorized"
                raise GrantError(f"插件 {plugin_id} 尚未授权或清单已变化")
            if item.health.status == "running" and (item.process is None or item.process.poll() is None):
                return item.health.as_dict()
            if item.process is not None:
                self._stop_process(item)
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
                item.process = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=self.safe_environment(plugin_id), start_new_session=os.name == "posix",
                    cwd=str(Path(command[0]).parent) if "/" in runtime["command"][0] else None,
                )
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
        with item.call_lock:
            if item.runner is not None and hasattr(item.runner, "stop"):
                item.runner.stop()
            self._stop_process(item)
            item.health.status = "stopped"

    @staticmethod
    def _stop_process(item: _Loaded) -> None:
        process, item.process = item.process, None
        if process is None:
            return
        if os.name == "posix":
            # Descendants can inherit the pipe ends. Stop the entire session's
            # process group before closing streams used by the I/O thread.
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    pass
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=0.3)
            except subprocess.TimeoutExpired:
                process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()

    def _tool(self, item: _Loaded, name: str) -> PluginTool:
        for tool in item.manifest.tools:
            if tool.name == name:
                return tool
        raise PluginHostError(f"插件 {item.manifest.id} 未声明工具：{name}")

    @staticmethod
    def _timed_call(fn: Callable, timeout: float, *args) -> Any:
        # No executor context manager here: its __exit__ waits for a blocked read.
        result = Future()

        def run():
            try:
                result.set_result(fn(*args))
            except BaseException as exc:
                result.set_exception(exc)

        threading.Thread(target=run, daemon=True).start()
        return result.result(timeout=timeout)

    def _exchange(self, process: subprocess.Popen, tool: str, args: dict) -> bytes:
        request = json.dumps({"tool": tool, "arguments": args}).encode() + b"\n"
        process.stdin.write(request)
        process.stdin.flush()
        # Allow the framing newline in addition to the JSON payload.
        return process.stdout.readline(self.max_output_bytes + 1)

    def _truncated(self, item: _Loaded, raw: bytes) -> dict:
        item.health.truncated += 1
        item.health.last_error = "插件输出超过大小上限，已截断"
        return {"truncated": True, "text": raw[:self.max_output_bytes].decode("utf-8", "replace")}

    def call(self, plugin_id: str, tool: str, args: dict[str, Any] | None = None,
             *, timeout: float | None = None, permission: tuple[str, str] | None = None) -> Any:
        with self._lock:
            item = self._plugins.get(plugin_id)
            if not item:
                raise PluginHostError(f"未安装插件：{plugin_id}")
        # One request/response pair at a time on a persistent stdio stream.
        with item.call_lock:
            declared = self._tool(item, tool)
            try:
                if self.grants is None:
                    raise GrantError(f"插件 {plugin_id} 未获授权")
                # A v1 manifest without per-tool scopes declares all plugin
                # permissions as requirements for each tool.
                required = declared.permissions if declared.permissions is not None else item.manifest.permissions
                self.grants.require_permissions(item.manifest, required)
                if permission:
                    self.grants.require(item.manifest, *permission)
            except GrantError:
                item.health.rejected += 1
                raise
            self.start(plugin_id)
            item.health.calls += 1
            timeout = self.call_timeout if timeout is None else timeout
            try:
                if item.runner is not None:
                    fn = getattr(item.runner, "call_tool", item.runner)
                    value = self._timed_call(fn, timeout, tool, args or {})
                    raw = json.dumps(value, ensure_ascii=False).encode()
                    if len(raw) > self.max_output_bytes:
                        return self._truncated(item, raw)
                    return value
                if item.process is None:
                    raise PluginHostError("插件没有可用的 runner")
                line = self._timed_call(self._exchange, timeout, item.process, tool, args or {})
                raw = line.removesuffix(b"\n")
                if len(raw) > self.max_output_bytes:
                    # The rest of this frame cannot be reused for the next call.
                    self._stop_process(item)
                    item.health.status = "stopped"
                    return self._truncated(item, raw)
                return json.loads(raw)
            except TimeoutError as exc:
                self._stop_process(item)
                item.health.status = "degraded"
                item.health.last_error = f"调用超时（{timeout:g}s）"
                raise TimeoutError(item.health.last_error) from exc
            except Exception as exc:
                self._stop_process(item)
                item.health.last_error = str(exc)
                item.health.status = "degraded"
                raise


__all__ = ["PluginHealth", "PluginHost", "PluginHostError"]
