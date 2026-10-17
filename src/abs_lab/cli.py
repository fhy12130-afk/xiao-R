"""命令行通道：abs chat / say / demo / serve / tick / brief / stats。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .config import Settings
from .core import Core

_MODE = {"quiet": "安静", "standard": "标准", "active": "积极"}


def _core(args) -> Core:
    settings = _settings(args)
    return Core(settings)


def _settings(args) -> Settings:
    """Build settings without opening the database.

    Restore must use this path before constructing ``Core``.  ``Core`` opens
    a live SQLite connection (and its task-store connection); replacing the
    database file while those connections are open lets a later write land in
    the old inode and silently overwrite the restored backup.
    """
    settings = Settings()
    if args.data_dir:
        settings.data_dir = Path(args.data_dir).expanduser()
    if args.offline:
        settings.offline = True
    return settings


def _print_reminders(items: list[dict]) -> None:
    for r in items:
        print(f"\n[提醒] {r['text']}")


def chat(core: Core) -> None:
    model = f"模型：{core.settings.llm_model}" if core.llm else "离线模式（未配置模型）"
    print(core.say("greeting"))
    print(f"（{model} · 主动程度：{_MODE[core.proactivity]} · 数据：{core.settings.data_dir} · 输入 exit 退出）")
    while True:
        _print_reminders(core.tick())
        try:
            text = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if text.lower() in ("exit", "quit", "退出"):
            break
        turn = core.handle_message(text)
        print(turn.reply)
        _print_reminders(turn.reminders)


def serve(host: str, port: int) -> int:
    if host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("ABS_API_TOKEN"):
        print("拒绝启动：要在本机以外的地址提供服务，必须先设置 ABS_API_TOKEN（请求需要带这个令牌）。")
        return 2
    import uvicorn
    from .api import create_app
    _watch_parent(os.environ.get("ABS_PARENT_PID", ""))
    print(f"打开 http://{host}:{port} 使用网页界面。只在本机可访问。")
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
    return 0


def _watch_parent(pid_text: str) -> None:
    """Stop the Core when the desktop app that started it is gone.

    The desktop shell passes its own pid in ABS_PARENT_PID.  If the shell
    crashes or is force-quit, nothing would stop this process; poll the pid
    and send ourselves SIGTERM so uvicorn shuts down cleanly.  POSIX only:
    on Windows ``os.kill(pid, 0)`` would terminate the target.
    """
    if not pid_text.isdigit() or os.name != "posix":
        return
    import signal
    import threading
    import time
    pid = int(pid_text)

    def watch() -> None:
        while True:
            time.sleep(2)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                os.kill(os.getpid(), signal.SIGTERM)
                return
            except PermissionError:
                continue  # exists but owned by someone else: still alive

    threading.Thread(target=watch, name="abs-parent-watch", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")  # Windows 终端默认不是 UTF-8
    p = argparse.ArgumentParser(prog="abs", description="AI 后台秘书 v0.2")
    p.add_argument("--data-dir", help="数据目录，默认 ~/.abs-lab")
    p.add_argument("--offline", action="store_true", help="不调用任何模型，只用本地规则")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("chat", help="交互式聊天（默认）")
    s = sub.add_parser("say", help="说一句话就退出")
    s.add_argument("text")
    sub.add_parser("demo", help="跑一遍演示脚本（固定时间、临时数据，不影响你的数据）")
    v = sub.add_parser("serve", help="启动网页界面")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8765)
    secrets_cmd = sub.add_parser("secrets", help="管理本机密钥（只显示名称，不显示值）")
    secrets_sub = secrets_cmd.add_subparsers(dest="secrets_action", required=True)
    ss = secrets_sub.add_parser("set"); ss.add_argument("name"); ss.add_argument("value")
    sl = secrets_sub.add_parser("list"); sl.add_argument("--plugin")
    sd = secrets_sub.add_parser("delete"); sd.add_argument("name")
    backup_cmd = sub.add_parser("backup", help="备份 SQLite 数据库")
    backup_cmd.add_argument("path")
    restore_cmd = sub.add_parser("restore", help="恢复并校验 SQLite 数据库")
    restore_cmd.add_argument("path")
    diagnose_cmd = sub.add_parser("diagnose", help="生成不含正文和密钥的诊断包")
    diagnose_cmd.add_argument("path", nargs="?", default="abs-diagnose.zip")
    for name, desc in (("tick", "检查到点的提醒"), ("brief", "今日简报"), ("stats", "第一阶段验收统计"),
                       ("export", "导出全部数据到 JSON"), ("sync", "读回你在 Obsidian 里对 Markdown 的修改")):
        sub.add_parser(name, help=desc)
    plugin_cmd = sub.add_parser("plugin", help="校验和管理插件")
    plugin_sub = plugin_cmd.add_subparsers(dest="plugin_action", required=True)
    plugin_validate = plugin_sub.add_parser("validate", help="校验 plugin.toml 清单")
    plugin_validate.add_argument("path")
    llm_check = sub.add_parser("llm-check", help="按模型角色检查连接（只发虚构内容）")
    llm_check.add_argument("--role", choices=("planner", "worker", "fast", "local"))
    args = p.parse_args(argv)

    if args.cmd == "demo":
        from .demo import run
        return run()
    if args.cmd == "serve":
        if args.data_dir:
            os.environ["ABS_DATA_DIR"] = args.data_dir
        if args.offline:
            os.environ["ABS_OFFLINE"] = "1"
        return serve(args.host, args.port)
    if args.cmd == "plugin":
        if args.plugin_action == "validate":
            from core.plugins.manifest import load_manifest
            try:
                manifest_path = Path(args.path)
                if manifest_path.is_dir():
                    manifest_path = manifest_path / "plugin.toml"
                manifest = load_manifest(manifest_path)
            except Exception as exc:
                print(f"校验失败：{exc}", file=sys.stderr)
                return 2
            print(f"校验通过：{manifest.id} {manifest.version} sha256={manifest.digest}")
            return 0

    if args.cmd == "secrets":
        from core.secrets import SecretStore
        store = SecretStore()
        if args.secrets_action == "set":
            store.set(args.name, args.value)
            print(f"已保存密钥名称：{args.name}")
        elif args.secrets_action == "list":
            print("\n".join(store.list_names(plugin_id=args.plugin)))
        else:
            print("已删除" if store.delete(args.name) else "不存在")
        return 0
    # A restore is deliberately handled before Core opens any SQLite
    # connection.  See _settings() for why constructing Core first loses
    # writes after the atomic file replacement.
    if args.cmd == "restore":
        from core.migrations.manager import restore_database
        settings = _settings(args)
        restore_database(args.path, settings.db_path)
        print(f"已恢复并校验：{settings.db_path}")
        return 0

    core = _core(args)
    if args.cmd == "backup":
        from core.migrations.manager import backup_database
        print(backup_database(core.settings.db_path, args.path))
        return 0
    if args.cmd == "diagnose":
        from core.observability import create_diagnostic_bundle, health_snapshot
        print(create_diagnostic_bundle(args.path,
              health=health_snapshot(db_path=core.settings.db_path,
                                     roles={k: {"model": v.model, "enabled": v.enabled} for k, v in (core.model_config.roles.items() if core.model_config else [])}),
              config={"data_dir": str(core.settings.data_dir), "llm_enabled": bool(core.llm)}))
        return 0
    if args.cmd == "say":
        turn = core.handle_message(args.text)
        print(turn.reply)
        _print_reminders(turn.reminders)
    elif args.cmd == "tick":
        items = core.tick()
        _print_reminders(items) if items else print("现在没有到点的提醒。")
    elif args.cmd == "llm-check":
        role_configured = getattr(core, "model_config", None) and any(cfg.enabled for cfg in core.model_config.roles.values())
        if getattr(core, "gateway", None) and role_configured and args.role:
            result = core.gateway.check(args.role)
            print(result)
            return 0 if result.get("ok") else 2
        if getattr(core, "gateway", None) and role_configured and not core.llm:
            results = [core.gateway.check(role) for role in ("planner", "worker", "fast", "local")]
            for result in results:
                print(result)
            return 0 if all(result.get("ok") for result in results) else 2
        from .llmcheck import run as check
        return check(core)
    elif args.cmd in ("brief", "stats", "export", "sync"):
        cmd = {"brief": "/简报", "stats": "/统计", "export": "/导出数据", "sync": "/同步"}[args.cmd]
        print(core.handle_message(cmd).reply)
    else:
        chat(core)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
