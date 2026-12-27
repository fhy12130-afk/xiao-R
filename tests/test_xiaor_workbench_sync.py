"""Workbench security and sync regressions, isolated from installed tools and user data."""
import asyncio
import json
import os
import re
import runpy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

CLUSTER = Path(__file__).resolve().parents[1] / "xiaor-cluster"
BACKEND = "xiaor-cluster.workbench.backend"


@pytest.fixture(autouse=True)
def local_guard_environment(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("AGY_", "CODEX_TASK_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGY_TASK_STATE", str(tmp_path / "agy-state"))
    monkeypatch.setenv("CODEX_TASK_STATE", str(tmp_path / "codex-state"))
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setenv("XIAOR_CONFIG", str(tmp_path / "xiaor.yaml"))
    monkeypatch.setenv("MEMORY_TRASH_FILE", str(tmp_path / "trash.jsonl"))
    monkeypatch.delenv("XIAOR_WORKBENCH_TOKEN", raising=False)
    monkeypatch.delenv("XIAOR_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("XIAOR_ALLOWED_HOSTS", raising=False)
    config = import_module(f"{BACKEND}.config")
    main = import_module(f"{BACKEND}.main")

    def configure(**overrides):
        settings = replace(
            config.build_settings(), upload_dir=tmp_path / "uploads", jobs_dir=tmp_path / "jobs",
            memory_dir_override=str(tmp_path / "memory"), agentctl_bin=None, mem_sync_bin=None,
            skills_sync_bin=None, agent_mail_url="disabled", agent_mail_token="test-upstream",
            static_dir=CLUSTER / "workbench/static", **overrides,
        )
        for module in (config, main, main.chat, main.memory, main.mail_proxy, main.skills, main.patrol, main.overview):
            monkeypatch.setattr(module, "settings", settings)
        return settings

    settings = configure()
    with TestClient(main.app, base_url="http://127.0.0.1:8788") as client:
        yield SimpleNamespace(client=client, cfg=settings, configure=configure, main=main, config=config)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("header", ["Origin", "Referer"])
def test_cross_origin_rejected_before_writes(bench, method, header):
    response = bench.client.request(method, "/api/unused", headers={header: "https://elsewhere.example"})
    assert response.status_code == 403


def test_origin_host_scheme_port_and_allowlist(bench):
    bench.configure(allowed_origins=("https://team.example",))
    path = "/api/patrol/config"
    for origin in ("http://127.0.0.1:8788", "https://team.example:443"):
        assert bench.client.put(path, json={}, headers={"Origin": origin}).status_code == 200
    for origin in ("http://127.0.0.1", "https://127.0.0.1:8788", "null"):
        assert bench.client.put(path, json={}, headers={"Origin": origin}).status_code == 403
    assert bench.client.put(path, json={}, headers={"Referer": "http://127.0.0.1:8788/page"}).status_code == 200
    assert bench.client.get("/api/chat/targets").status_code == 200


def test_protected_routes_validate_host_first(bench):
    for path in ("/api/health", "/api/chat/targets", "/mail", "/mcp/"):
        headers = {"Host": "unknown.example", "Origin": "http://unknown.example"}
        assert bench.client.get(path, headers=headers).status_code == 403
    with pytest.raises(WebSocketDenialResponse) as denied, bench.client.websocket_connect(
        "ws://unknown.example/mail/events"
    ):
        pass
    assert denied.value.status_code == 403


def test_host_allowlist_and_loopback(bench, monkeypatch):
    monkeypatch.setenv("XIAOR_ALLOWED_HOSTS", "alias.example, second.example")
    bench.configure(workbench_hosts=("0.0.0.0", "::", "bind.example"),
                    allowed_origins=("https://team.example:8080",))
    with TestClient(bench.main.app, client=("127.0.0.1", 12345)) as client:
        for host in ("localhost", "127.0.0.1:8788", "[::1]:8788", "bind.example",
                     "team.example:8080", "alias.example", "second.example"):
            assert client.get("/api/chat/targets", headers={"Host": host}).status_code == 200
        for host in ("0.0.0.0", "[::]", "testserver", "testclient", "localhost/",
                     "[::1]bad", "user@localhost", "localhost:65536"):
            assert client.get("/api/chat/targets", headers={"Host": host}).status_code == 403
        assert client.get("/api/health", headers=[("Host", "localhost"), ("Host", "localhost")]).status_code == 403
        monkeypatch.setenv("XIAOR_ALLOWED_HOSTS", "testserver")
        bench.configure()
        assert client.get("/api/health").status_code == 200


def test_testclient_peer_name_on_server_requires_explicit_host(bench):
    async def server_app(scope, receive, send):
        await bench.main.app({**scope, "asgi": {"version": "3.0"}}, receive, send)

    with TestClient(server_app) as client:
        assert client.get("/api/health").status_code == 403
        bench.configure(allowed_hosts=("testserver",))
        assert client.get("/api/health").status_code == 200


def test_token_settings_and_startup_warning(bench, monkeypatch, caplog):
    bench.cfg.xiaor_config.write_text("workbench:\n  auth_token: yaml-secret\n  allowed_origins: [https://team.example]\n")
    settings = bench.config.build_settings()
    assert (settings.auth_token, settings.allowed_origins) == ("yaml-secret", ("https://team.example",))
    monkeypatch.setenv("XIAOR_WORKBENCH_TOKEN", "env-secret")
    monkeypatch.setenv("XIAOR_ALLOWED_ORIGINS", "https://one.example, https://two.example")
    settings = bench.config.build_settings()
    assert (settings.auth_token, settings.allowed_origins) == ("env-secret", ("https://one.example", "https://two.example"))
    bench.configure(workbench_hosts=("0.0.0.0",), auth_token="")
    with TestClient(bench.main.app):
        assert "非回环" in caplog.text


def test_token_headers_login_cookie_and_proxy(bench):
    client = bench.client
    bench.configure(auth_token="local-secret")
    for path in ("/", "/js/utils.js", "/api/health"):
        assert client.get(path).status_code == 200
    for path in ("/api/chat/targets", "/api/docs", "/mail", "/mail/sub", "/mcp/"):
        assert client.get(path).status_code == 401
    with TestClient(bench.main.app, root_path="/workbench") as mounted:
        assert mounted.get("/workbench/api/chat/targets").status_code == 401
    for headers in ({"Authorization": "Bearer local-secret"}, {"X-Xiaor-Token": "local-secret"}):
        assert client.get("/api/chat/targets", headers=headers).status_code == 200
    assert client.post("/api/auth/login", json={"token": "wrong"}).status_code == 401
    body = {"token": "local-secret"}
    assert client.post("/api/auth/login", json=body, headers={"Origin": "http://other.example"}).status_code == 403
    login = client.post("/api/auth/login", json=body)
    cookie = login.headers["set-cookie"].lower()
    assert login.status_code == 200 and "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/chat/targets").status_code == 200
    assert client.get("/mail/sub", headers={"Origin": "https://other.example"}).status_code == 403
    assert client.get("/mail").status_code == 503  # authenticated; upstream is disabled in this fixture
    headers = bench.main.mail_proxy._upstream_headers({
        "Authorization": "Bearer local-secret", "X-Xiaor-Token": "local-secret",
        "Cookie": login.headers["set-cookie"].split(";")[0] + "; mail_theme=dark",
    })
    assert headers == {"Cookie": "mail_theme=dark", "Authorization": "Bearer test-upstream"}


@pytest.mark.parametrize(("headers", "status"), [
    ({"Origin": "https://other.example", "X-Xiaor-Token": "secret"}, 403),
    ({"Origin": "http://127.0.0.1:8788"}, 401),
])
def test_websocket_denial(bench, headers, status):
    bench.configure(auth_token="secret")
    with pytest.raises(WebSocketDenialResponse) as denied, bench.client.websocket_connect(
        "ws://127.0.0.1:8788/mail/events", headers=headers
    ):
        pass
    assert denied.value.status_code == status


def test_target_config_redaction(bench, monkeypatch):
    env = {"Api_Key": "private", "nested": [{"db_PASSWORD": "private", "LANG": "zh"}],
           "secret_file": "private", "ToKeN": "private"}
    mcp = [{"env": env, "headers": {"Authorization": "private", "Set-Cookie": "private", "Accept": "json"}}]
    monkeypatch.setattr(bench.main.chat, "call_agentctl", AsyncMock(return_value=(0, {"mcp": mcp}, "", "")))
    response = bench.client.get("/api/chat/targets/router/config")
    assert response.status_code == 200 and "private" not in response.text
    spec = response.json()["config"]["mcp"][0]
    assert spec["env"]["Api_Key"] == "***" and spec["env"]["nested"][0]["LANG"] == "zh"
    assert spec["headers"] == {"Authorization": "***", "Set-Cookie": "***", "Accept": "json"}
    assert env["Api_Key"] == "private"  # redaction affects only the response


def upload(client, name, content):
    response = client.post("/api/chat/upload", files={"file": (name, content, "application/octet-stream")})
    assert response.status_code == 200, response.text
    return response.json()["files"][0]


def test_same_name_concurrent_uploads_and_failed_upload(bench, monkeypatch):
    bodies = [f"body-{i}".encode() for i in range(8)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        saved = list(pool.map(lambda body: upload(bench.client, "same.txt", body), bodies))
    assert len({item["name"] for item in saved}) == len(bodies)
    for item, body in zip(saved, bodies):
        stamp, suffix, base = item["name"].split("-", 2)
        assert stamp.isdigit() and re.fullmatch(r"[0-9a-f]{12}", suffix) and base == "same.txt"
        assert Path(item["path"]).read_bytes() == body
    monkeypatch.setattr(bench.main.chat, "MAX_UPLOAD_BYTES", 2)
    response = bench.client.post("/api/chat/upload", files={"file": ("same.txt", b"large")})
    assert response.status_code == 413
    assert sorted(p.name for p in bench.cfg.upload_dir.iterdir()) == sorted(item["name"] for item in saved)


@pytest.mark.parametrize(("name", "content"), [
    ("figure.svg", b"<svg/>"), ("index.html", b"<title>example</title>"),
    ("note.js", b"// note"), ("not-image.png", b"plain text"),
])
def test_download_headers(bench, name, content):
    item = upload(bench.client, name, content)
    response = bench.client.get(item["preview_url"])
    assert response.status_code == 200 and response.content == content
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["content-type"] == "application/octet-stream"
    assert {"default-src 'none'", "sandbox"} <= set(response.headers["content-security-policy"].split("; "))


def test_raster_preview(bench):
    item = upload(bench.client, "pixel.gif", b"GIF89a\x01\x00\x01\x00")
    response = bench.client.get(item["preview_url"])
    assert response.headers["content-type"] == "image/gif"
    assert not response.headers.get("content-disposition", "").startswith("attachment")


def test_send_rejects_external_paths_and_symlinks(bench, tmp_path, monkeypatch):
    upload_dir = bench.cfg.upload_dir
    upload_dir.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"test")
    link = upload_dir / "link.png"
    link.symlink_to(outside)
    cli = AsyncMock()
    monkeypatch.setattr(bench.main.chat, "call_agentctl", cli)
    for path in (link, outside, upload_dir, upload_dir / ".." / "outside.png"):
        response = bench.client.post("/api/chat/targets/router/send", json={"prompt": "test", "images": [str(path)]})
        assert response.status_code == 400
    cli.assert_not_awaited()


def test_memory_lists_ignore_symlinks(bench, tmp_path):
    root = bench.cfg.memory_dir
    root.mkdir()
    (root / "visible.md").write_text("visible")
    outside = tmp_path / "outside.md"
    outside.write_text("external-marker")
    (root / "MEMORY.md").symlink_to(outside)
    (root / "shortcut.md").symlink_to(outside)
    assert [f["name"] for f in bench.client.get("/api/memory/files").json()["files"]] == ["visible.md"]
    assert bench.client.get("/api/memory/files?q=external-marker").json()["files"] == []
    (tmp_path / "outside.conflict.md").write_text("external-marker")
    cdir = root / "conflicts"
    cdir.symlink_to(tmp_path, target_is_directory=True)
    assert bench.client.get("/api/memory/conflicts").json()["conflicts"] == []
    cdir.unlink()
    cdir.mkdir()
    (cdir / "link.conflict.md").symlink_to(outside)
    assert bench.client.get("/api/memory/conflicts").json()["conflicts"] == []


@pytest.mark.parametrize("kind", ["file_edit", "conflict_backup"])
def test_restore_whole_file_backs_up_replaced_version(bench, kind):
    parser = import_module(f"{BACKEND}.services.memory_parser")
    root, trash = bench.cfg.memory_dir, bench.cfg.memory_trash_file
    root.mkdir()
    path = root / "notes.md"
    path.write_text("current\n")
    tid = parser.trash_append(trash, {"kind": kind, "file": path.name, "text": "previous\n"})
    assert bench.client.post(f"/api/memory/trash/{tid}/restore").status_code == 200
    assert path.read_text() == "previous\n"
    records = parser.trash_read(trash)
    assert len(records) == 1 and records[0]["text"] == "current\n"


@pytest.mark.parametrize("conflict", [False, True])
def test_restore_edited_entry(bench, conflict):
    parser = import_module(f"{BACKEND}.services.memory_parser")
    root, trash = bench.cfg.memory_dir, bench.cfg.memory_trash_file
    root.mkdir()
    path = root / "notes.md"
    original = "- first\n- second\n"
    path.write_text(original)
    updated = parser.update_memory_entry(root, trash, path.name, parser.entry_id("- first"), "- revised")
    if conflict:
        path.write_text("- newer\n- second\n")
    tid = updated["trash_id"]
    response = bench.client.post(f"/api/memory/trash/{tid}/restore")
    if conflict:
        assert response.status_code == 409 and path.read_text() == "- newer\n- second\n"
        assert any(rec["id"] == tid for rec in parser.trash_read(trash))
    else:
        assert response.status_code == 200 and path.read_text() == original


@pytest.mark.parametrize("contents", [b"unclosed: [\n", b"- sequence\n", b"", b"\xff"])
def test_invalid_yaml_preserved(bench, contents):
    path = bench.cfg.xiaor_config
    path.write_bytes(contents)
    response = bench.client.put("/api/patrol/config", json={"patrol": {"enabled": True}})
    assert response.status_code in (400, 500) and path.read_bytes() == contents
    assert not list(path.parent.glob("xiaor.yaml.bak*"))


@pytest.mark.parametrize("tool", ["mem-sync", "skills-sync"])
def test_nul_status_entries(tool, tmp_path, monkeypatch):
    monkeypatch.delenv("SKILLS_HUB_DIR", raising=False)
    backend = runpy.run_path(str(CLUSTER / tool / tool))["GitSyncBackend"](
        {"node": "test", "repo": str(tmp_path), "remote": "local"}
    )

    def status(*args, binary=False):
        assert args == ("status", "--porcelain", "-z") and binary
        raw = "R  新名\0UU 旧名\0UU 笔记 甲.md\0DU 换\n行.md\0"
        return SimpleNamespace(stdout=raw.encode())
    monkeypatch.setattr(backend, "_git", status)
    assert backend._status_entries() == [("R ", "新名"), ("UU", "笔记 甲.md"), ("DU", "换\n行.md")]


@pytest.mark.parametrize("invalid", ["skill", "group", "collision", "unmanaged", "empty-mapping"])
def test_skills_apply_preserves_existing_links(tmp_path, monkeypatch, invalid):
    cli = runpy.run_path(str(CLUSTER / "skills-sync/skills-sync"))
    repo, target, state = (tmp_path / name for name in ("hub", "target", "state"))
    monkeypatch.setenv("SKILLS_HUB_DIR", str(repo))
    monkeypatch.setenv("SKILLS_SYNC_STATE_DIR", str(state))
    for sid in ("core/old", "core/new", "tools/new"):
        (repo / sid).mkdir(parents=True)
        (repo / sid / "SKILL.md").write_text("# Skill")
    target_conf = {"path": str(target), "skills": ["core/old"]}
    manifest = {"categories": ["core", "tools"], "nodes": {"test": {"targets": {"cli": target_conf}}}}
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"repo": str(repo), "remote": "local", "node": "test"}))
    args = ["--config", str(cfg), "apply", "--json"]
    cli["save_manifest"](repo, manifest)
    assert cli["main"](args) == 0
    old = target / "old"
    assert old.resolve() == repo / "core/old"
    target_conf["skills"] = ["core/new"]
    if invalid == "skill":
        target_conf["skills"].append("core/absent")
    elif invalid == "empty-mapping":
        target_conf["skills"] = {}
    elif invalid == "group":
        target_conf["groups"] = ["absent"]
    elif invalid == "collision":
        target_conf["skills"].append("tools/new")
    else:
        (target / "new").symlink_to(tmp_path / "external")
    cli["save_manifest"](repo, manifest)
    assert cli["main"](args) != 0
    if invalid == "unmanaged":
        assert (target / "new").readlink() == tmp_path / "external"
    else:
        assert old.is_symlink() and old.resolve() == repo / "core/old"
        assert not (target / "new").is_symlink()


def test_malformed_startup_config_cannot_disable_auth(bench):
    path = bench.cfg.xiaor_config
    path.write_text("workbench: [")
    bench.configure()
    assert bench.client.get("/api/health").status_code == 200
    assert bench.client.get("/api/chat/targets").status_code == 500
    response = bench.client.put("/api/patrol/config", json={"patrol": {"enabled": False}})
    assert response.status_code == 500 and path.read_text() == "workbench: ["


@pytest.mark.parametrize(("parsed", "code"), [
    ({"code": "SESSION_NOT_FOUND"}, 1), ({"id": "another"}, 0),
])
def test_explicit_missing_session_is_404(bench, monkeypatch, parsed, code):
    monkeypatch.setattr(bench.main.chat, "call_agentctl", AsyncMock(return_value=(code, parsed, "", "")))
    response = bench.client.get("/api/chat/targets/router/sessions/wanted/transcript")
    assert response.status_code == 404 and response.json()["code"] == "SESSION_NOT_FOUND"


def test_agy_step_update_tool_and_context(bench):
    normalize = bench.main.chat.normalize_stream_line
    step = {
        "conversation_id": "conv", "step_index": 140, "step_type": "tool",
        "state": "ACTIVE", "tool_name": "run_command",
        "tool_info": {"parameters": {"Path": "/tmp", "CommandLine": "echo 你好"}},
        "usage": {"input_tokens": 12345, "cache_read_tokens": 30000, "output_tokens": 5000},
    }
    assert normalize(json.dumps({"event": "step_update", "step_update": step}), 203) == [
        ("meta", {"session_id": "conv", "offset": 203}),
        ("meta", {"tokens": 42345, "percent": 4.2, "offset": 203}),
        ("delta", {"kind": "tool", "name": "run_command", "text": "echo 你好",
                   "tool_id": "agy-step-140", "append": False, "offset": 203}),
    ]
    step.update(state="DONE", usage={}, tool_info={"output": "你好"})
    assert normalize(json.dumps({"event": "step_update", "step_update": step}), 345) == [
        ("meta", {"session_id": "conv", "offset": 345}),
        ("delta", {"kind": "result", "text": "你好", "error": False,
                   "tool_id": "agy-step-140", "append": False, "offset": 345}),
    ]


def test_agy_tool_fallback_summary_and_error(bench):
    normalize = bench.main.chat.normalize_stream_line
    step = {"step_index": 0, "step_type": "tool", "state": "ACTIVE",
            "tool_info": {"name": "lookup", "parameters": {"ids": [1, 2]}}}
    raw = {"event": "step_update", "step_update": step}
    assert normalize(json.dumps(raw), 10) == [
        ("delta", {"kind": "tool", "name": "lookup", "text": '{"ids":[1,2]}',
                   "tool_id": "agy-step-0", "append": False, "offset": 10}),
    ]
    step.update(state="DONE", tool_info={"output": ""})
    assert normalize(json.dumps(raw), 20) == []
    step["tool_info"] = {"error": "错" * 1100, "output": "忽略"}
    assert normalize(json.dumps(raw), 30) == [
        ("delta", {"kind": "result", "text": "错" * 1000, "error": True,
                   "tool_id": "agy-step-0", "append": False, "offset": 30}),
    ]


def test_agy_agent_response_only_updates_context(bench):
    step = {"step_type": "agent_response", "state": "DONE", "response": "等待最终结果",
            "usage": {"input_tokens": 5000, "cache_read_tokens": 2500}}
    raw = {"event": "step_update", "step_update": step, "conversation_id": "conv"}
    assert bench.main.chat.normalize_stream_line(json.dumps(raw), 120) == [
        ("meta", {"session_id": "conv", "offset": 120}),
        ("meta", {"tokens": 7500, "percent": 0.8, "offset": 120}),
    ]


def test_agy_agent_response_text_delta_and_status_events(bench):
    normalize = bench.main.chat.normalize_stream_line
    step = {
        "conversation_id": "conv", "step_index": 0, "step_type": "agent_response",
        "state": "ACTIVE", "text_delta": "阶段进度播报",
    }
    assert normalize(json.dumps({"event": "step_update", "step_update": step}), 88) == [
        ("meta", {"session_id": "conv", "offset": 88}),
        ("delta", {"kind": "text", "text": "阶段进度播报", "append": True,
                   "message_id": "agy-step-0", "block_index": 0, "offset": 88}),
    ]
    queued = {
        "event": "status", "status": "queued", "holder": "ml-train",
        "conversation_id": "conv", "message": "正在排队等待 agy 执行锁（当前占用：ml-train）…",
    }
    assert normalize(json.dumps(queued), 150) == [
        ("meta", {"session_id": "conv", "offset": 150}),
        ("status", {"status": "queued", "holder": "ml-train",
                    "message": "正在排队等待 agy 执行锁（当前占用：ml-train）…", "offset": 150}),
    ]
    stalled = {"event": "error", "status": "stalled", "error": "工具超时中止"}
    assert normalize(json.dumps(stalled), 210) == [
        ("delta", {"kind": "result", "text": "工具超时中止", "error": True,
                   "append": False, "offset": 210}),
    ]


def test_transcript_cursor_replays_queued_status_event(bench, monkeypatch):
    worker = bench.cfg.xiaor_home / "workers/shop-ops"
    sessions = worker / "ctx/gemini"
    sessions.mkdir(parents=True)
    (worker / "worker.env").touch()
    (sessions / "sid.jsonl").touch()
    job = "20261219-003500-abcdef"
    folder = bench.cfg.jobs_dir / job
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"target": "shop-ops"}))
    queued = {"event": "status", "status": "queued", "conversation_id": "sid",
              "holder": "ml-train", "message": "正在排队等待 agy 执行锁…"}
    (folder / "events.jsonl").write_bytes(_jsonl_bytes(queued))
    settings = replace(bench.cfg, agentctl_bin=CLUSTER / "control-plane/agentctl")
    monkeypatch.setattr(bench.main.chat, "settings", settings)
    response = bench.client.get(f"/api/chat/targets/shop-ops/sessions/sid/transcript?job={job}")
    assert response.status_code == 200, response.text
    assert response.json()["cursor"]["offset"] == 0
    (folder / "exit").write_text("0")
    stream = bench.client.get(f"/api/chat/jobs/{job}/stream?offset=0").text
    assert "event: status\n" in stream and "ml-train" in stream


def test_agentctl_agy_lock_queue_status_and_owner_cleanup(tmp_path, monkeypatch, capsys):
    import fcntl
    import threading
    import time

    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    mod = runpy.run_path(str(CLUSTER / "control-plane/agentctl"))
    lock_file = tmp_path / ".lock"
    owner_file = tmp_path / ".lock.owner.json"

    # 1. Uncontended acquisition emits no queued status and cleans owner on release
    fh, waited = mod["_acquire_agy_lock"]("shop-ops", conv_id="c0",
                                          lock_path=str(lock_file), owner_path=str(owner_file))
    assert waited == 0.0 and capsys.readouterr().out == ""
    assert json.loads(owner_file.read_text(encoding="utf-8"))["holder"] == "shop-ops"
    mod["_release_agy_lock"](fh, owner_path=str(owner_file))
    assert not owner_file.exists()

    # 2. Contended acquisition emits queued -> running with live holder name
    with lock_file.open("a+", encoding="utf-8") as holder_fh:
        fcntl.flock(holder_fh, fcntl.LOCK_EX)
        owner_file.write_text(json.dumps({"holder": "ml-train", "pid": os.getpid(), "started": time.time() - 65}),
                              encoding="utf-8")
        owner_file.chmod(0o600)

        def _release_later():
            time.sleep(0.12)
            fcntl.flock(holder_fh, fcntl.LOCK_UN)

        t = threading.Thread(target=_release_later)
        t.start()
        try:
            fh2, waited2 = mod["_acquire_agy_lock"](
                "shop-ops", conv_id="conv-1", lock_path=str(lock_file),
                owner_path=str(owner_file), poll_sec=0.03, status_interval_sec=30.0,
            )
        finally:
            t.join()
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert waited2 > 0
    assert len(lines) == 2
    assert lines[0]["event"] == "status" and lines[0]["status"] == "queued"
    assert lines[0]["holder"] == "ml-train" and lines[0]["conversation_id"] == "conv-1"
    assert "ml-train" in lines[0]["message"]
    assert lines[1] == {"event": "status", "status": "running", "message": "", "conversation_id": "conv-1"}
    assert json.loads(owner_file.read_text(encoding="utf-8"))["holder"] == "shop-ops"
    mod["_release_agy_lock"](fh2, owner_path=str(owner_file))
    assert not owner_file.exists()

    # 3. Dead PID owner metadata is ignored
    owner_file.write_text(json.dumps({"holder": "ghost", "pid": 999999999, "started": 1.0}), encoding="utf-8")
    owner_file.chmod(0o600)
    assert mod["_read_agy_lock_owner"](str(owner_file)) is None


@pytest.mark.parametrize(("result", "expected"), [
    ({"status": "OK", "response": "最终回复", "text": "备用"}, {"kind": "text", "text": "最终回复", "complete": True}),
    ({"status": "OK", "text": "旧格式"}, {"kind": "text", "text": "旧格式", "complete": True}),
    ({"status": "ERROR", "error": "失败", "response": "忽略"}, {"kind": "result", "text": "失败", "error": True}),
])
def test_agy_result_ignores_cumulative_usage(bench, result, expected):
    result = {**result, "conversation_id": "conv", "usage": {"input_tokens": 2_000_000}}
    raw = json.dumps({"event": "result", "result": result})
    assert bench.main.chat.normalize_stream_line(raw, 456) == [
        ("meta", {"session_id": "conv", "offset": 456}),
        ("delta", {**expected, "append": False, "offset": 456}),
    ]


def _jsonl_bytes(*events):
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events).encode()


def test_transcript_cursor_skips_only_persisted_claude_events(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    cursor = runpy.run_path(str(CLUSTER / "control-plane/agentctl"))["transcript_cursor"]
    folder = tmp_path / "jobs" / "job"
    folder.mkdir(parents=True)
    delta = {"type": "stream_event", "api_message_id": "m",
             "event": {"type": "content_block_delta", "index": 0}}
    saved = {"type": "assistant", "uuid": "a", "apiBlockIndex": 0,
             "message": {"id": "m", "content": [{"type": "text", "text": "已保存"}]}}
    prefix = _jsonl_bytes(delta, saved)
    next_delta = {**delta, "event": {**delta["event"], "index": 1}}
    for pending in (next_delta, {**saved, "uuid": "b"}, {"type": "result"}):
        (folder / "events.jsonl").write_bytes(prefix + _jsonl_bytes(pending))
        assert cursor([saved], "job") == {
            "offset": len(prefix), "records": ["a"], "blocks": ["m:0"], "answerInHistory": True,
        }
        assert cursor([], "job")["offset"] == 0


@pytest.mark.parametrize(("directory", "init", "pending"), [
    ("gemini", {"event": "init", "conversation_id": "sid"},
     {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE"}}),
    ("codex/sessions", {"type": "thread.started", "thread_id": "sid"},
     {"type": "item.completed", "item": {"type": "agent_message", "text": "新回复"}}),
])
def test_transcript_cursor_returns_first_live_event_offset(bench, monkeypatch, directory, init, pending):
    # Exercise the real transcript command too, including its separate Codex rollout branch.
    worker = bench.cfg.xiaor_home / "workers/shop-ops"
    sessions = worker / "ctx" / directory
    sessions.mkdir(parents=True)
    (worker / "worker.env").touch()
    (sessions / "sid.jsonl").touch()
    job = "20261210-123456-abcdef"
    folder = bench.cfg.jobs_dir / job
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"target": "shop-ops"}))
    prefix = _jsonl_bytes(init)
    (folder / "events.jsonl").write_bytes(prefix + _jsonl_bytes(pending))
    settings = replace(bench.cfg, agentctl_bin=CLUSTER / "control-plane/agentctl")
    monkeypatch.setattr(bench.main.chat, "settings", settings)
    response = bench.client.get(f"/api/chat/targets/shop-ops/sessions/sid/transcript?job={job}")
    assert response.status_code == 200, response.text
    offset = response.json()["cursor"]["offset"]
    assert offset == len(prefix)
    (folder / "exit").write_text("0")
    stream = bench.client.get(f"/api/chat/jobs/{job}/stream?offset={offset}").text
    assert "event: delta\n" in stream and "event: done\n" in stream


def test_stream_handles_long_jsonl_and_reports_limit(bench, monkeypatch):
    job = "20261210-123456-abcdef"
    folder = bench.cfg.jobs_dir / job
    folder.mkdir(parents=True)
    (folder / "exit").write_text("0")
    content = "文本" * 100_000
    raw = json.dumps({"type": "assistant", "message": {"content": content}}, ensure_ascii=False)
    events = folder / "events.jsonl"
    events.write_text(raw + "\n", encoding="utf-8")
    route = f"/api/chat/jobs/{job}/stream"
    frames = bench.client.get(route).text.split("\n\n")
    payload = next(json.loads(frame.split("data: ", 1)[1]) for frame in frames if frame.startswith("event: delta"))
    assert payload["text"] == content and payload["offset"] == events.stat().st_size
    monkeypatch.setattr(bench.main.chat, "MAX_EVENT_BYTES", 512 * 1024)
    frames = bench.client.get(route).text
    assert "event: error\n" in frames and "event: delta\n" not in frames


@pytest.mark.parametrize("unit_state", ["ActiveState=inactive\\nJob=42", "ActiveState=activating\\nJob=0"])
def test_stream_waits_for_delayed_unit(bench, tmp_path, monkeypatch, unit_state):
    job = "20261210-123456-abcdef"
    folder = bench.cfg.jobs_dir / job
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text("{}")
    (folder / "unit").write_text(f"agentctl-job-{job}")
    os.utime(folder / "meta.json", (1, 1))
    # Deliver the worker's final event while agentctl is checking the queued unit.
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\ncd "$JOB_FOLDER" || exit 1\n'
        "printf '%s\\n' '{\"thread_id\":\"delayed-thread\"}' > events.jsonl\n"
        f"echo 0 > exit\nprintf 'LoadState=loaded\\n{unit_state}\\n'\n"
    )
    systemctl.chmod(0o700)
    monkeypatch.setenv("JOB_FOLDER", str(folder))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    settings = replace(bench.cfg, agentctl_bin=CLUSTER / "control-plane/agentctl")
    monkeypatch.setattr(bench.main.chat, "settings", settings)
    stream = bench.client.get(f"/api/chat/jobs/{job}/stream").text.split("\n\n")
    final = next(frame for frame in stream if frame.startswith("event: done\n"))
    data = json.loads(final.split("data: ", 1)[1])
    assert data["state"] == "done" and data["session_id"] == "delayed-thread"


def test_job_stream_state_with_pgid_only(bench):
    svc = import_module(f"{BACKEND}.services.agentctl_svc")
    job = "20261210-123456-abcdef"
    folder = bench.cfg.jobs_dir / job
    folder.mkdir(parents=True)
    (folder / "pgid").write_text(str(os.getpid()))
    settings = replace(bench.cfg, agentctl_bin=CLUSTER / "control-plane/agentctl")
    assert asyncio.run(svc.read_job_state(settings, job)) == "running"


def test_model_patch_for_default_forwards_empty_model(bench, monkeypatch):
    cli = AsyncMock(return_value=(0, {"ok": True}, "", ""))
    monkeypatch.setattr(bench.main.chat, "call_agentctl", cli)
    response = bench.client.patch("/api/chat/targets/router/config", json={"model": ""})
    assert response.json()["updated"] == {"model": ""}
    assert cli.await_args.args[1] == ["config", "model", "router", ""]


def test_tokenless_mail_rejects_external_origin(bench):
    bench.configure(allowed_origins=("https://team.example",))
    assert bench.client.get("/mail", headers={"Origin": "https://team.example"}).status_code == 403
    assert bench.client.get("/mcp/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert bench.client.get("/mail", headers={"Origin": "http://127.0.0.1:8788"}).status_code == 503


@pytest.mark.parametrize("tool", ["mem-sync", "skills-sync"])
def test_conflict_archives_use_only_index_blobs(tool, bench, tmp_path, monkeypatch):
    import subprocess

    repo = bench.cfg.memory_dir
    repo.mkdir()
    monkeypatch.delenv("SKILLS_HUB_DIR", raising=False)
    backend = runpy.run_path(str(CLUSTER / tool / tool))["GitSyncBackend"](
        {"node": "test", "repo": str(repo), "remote": "local"}
    )
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    outside = tmp_path / "outside.md"
    outside.write_text("external body")
    rel = "notes 甲.md"
    (repo / rel).symlink_to(outside)

    stages = []
    remote_body = "before\n````markdown\nexample\n````\n`````\n\nafter\n"
    (repo / "regular.md").write_text("worktree only")
    for mode, path, versions in [
        ("120000", rel, ["base.md", str(outside), "remote.md"]),
        ("100644", "regular.md", ["base", "local", remote_body]),
    ]:
        for stage, version in enumerate(versions, 1):
            oid = subprocess.check_output(
                ["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=version.encode()
            ).strip()
            stages.append(mode.encode() + b" " + oid + f" {stage}\t{path}\0".encode())
    subprocess.run(["git", "-C", str(repo), "update-index", "-z", "--index-info"],
                   input=b"".join(stages), check=True)

    git = backend._git

    def skip_commit(*args, **kwargs):
        if args[0] != "commit":
            return git(*args, **kwargs)

    monkeypatch.setattr(backend, "_git", skip_commit)
    snapshots = repo / "conflicts"
    snapshots.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        backend._archive_and_resolve_conflicts()
    snapshots.unlink()
    snapshots.mkdir()
    occupied = snapshots / "existing.conflict.md"
    occupied.symlink_to(outside)
    with pytest.raises(FileExistsError):
        backend._create_snapshot(occupied, "unwanted")
    occupied.unlink()

    names = backend._archive_and_resolve_conflicts()
    assert len(names) == 2
    snapshot = next(snapshots.glob("*notes*conflict.md")).read_text()
    assert str(outside) in snapshot and "remote.md" in snapshot
    assert "external body" not in snapshot and outside.read_text() == "external body"
    assert (repo / rel).readlink() == outside
    assert not git("ls-files", "-u").stdout
    regular = next(snapshots.glob("*regular.md.conflict.md"))
    raw = regular.read_text()
    assert "worktree only" not in raw and "``````" in raw
    if tool == "mem-sync":
        for text in [raw, raw.replace("``````", "````")]:  # new and legacy delimiters
            regular.write_text(text)
            item, = bench.client.get("/api/memory/conflicts").json()["conflicts"]
            assert item["remote_content"] == remote_body
            response = bench.client.post(f"/api/memory/conflicts/{regular.name}/resolve",
                                         json={"action": "apply_remote"})
            assert response.status_code == 200 and (repo / "regular.md").read_text() == remote_body



@pytest.mark.parametrize("rel", [".git/config", ".git/notes.md", "link/notes.md", "alias.md", "notes.txt"])
def test_memory_conflict_targets_and_trash_share_path_validation(bench, rel):
    parser = import_module(f"{BACKEND}.services.memory_parser")
    root = bench.cfg.memory_dir
    cdir = root / "conflicts"
    cdir.mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "link").symlink_to(root / "docs", target_is_directory=True)
    (root / "alias.md").symlink_to(root / "docs/notes.md")
    protected = root / rel
    protected.parent.mkdir(parents=True, exist_ok=True)
    protected.write_text("private fixture")
    snap = cdir / "issue.conflict.md"
    snap.write_text(f"# 同步冲突归档：{rel}\n")

    assert bench.client.get("/api/memory/conflicts").json()["conflicts"] == []
    response = bench.client.post(f"/api/memory/conflicts/{snap.name}/resolve",
                                 json={"action": "apply_custom", "custom_content": "replacement"})
    assert response.status_code == 400 and snap.is_file()
    tid = parser.trash_append(bench.cfg.memory_trash_file, {
        "kind": "conflict_backup", "file": rel, "text": "backup",
    })
    assert bench.client.post(f"/api/memory/trash/{tid}/restore").status_code == 400
    assert protected.read_text() == "private fixture"
    assert [r["id"] for r in parser.trash_read(bench.cfg.memory_trash_file)] == [tid]


def test_conflict_nested_markdown_can_be_previewed_resolved_and_restored(bench):
    root = bench.cfg.memory_dir
    (root / "docs").mkdir(parents=True)
    (root / "conflicts").mkdir()
    path = root / "docs/notes.md"
    path.write_text("current")
    snap = root / "conflicts/notes.conflict.md"
    snap.write_text("# 同步冲突归档：docs/notes.md\n")
    item, = bench.client.get("/api/memory/conflicts").json()["conflicts"]
    assert item["current_content"] == "current"
    response = bench.client.post(f"/api/memory/conflicts/{snap.name}/resolve",
                                 json={"action": "apply_custom", "custom_content": "new"})
    assert response.status_code == 200 and path.read_text() == "new"
    record, = bench.client.get("/api/memory/trash").json()["records"]
    assert bench.client.post(f"/api/memory/trash/{record['id']}/restore").status_code == 200
    assert path.read_text() == "current"


def test_overview_survives_malformed_world_state(bench, tmp_path):
    bench.configure(board_dir=tmp_path)
    for data in ("bad JSON", "[]", "null"):
        (tmp_path / "LIVE-STATE.json").write_text(data)
        assert not bench.main.overview._read_live_state()["available"]


def test_overview_falls_back_only_for_legacy_status(bench, tmp_path, monkeypatch):
    binary = tmp_path / "agy-task"
    bench.configure(agy_task_bin=binary)
    old = {"last_5h": 4, "max_5h": 22, "last_24h": 19, "max_day": 70}
    for err in ("unrecognized arguments: --cached-only", ""):
        probe = AsyncMock(side_effect=[(2, "", err), (0, json.dumps(old), "")])
        monkeypatch.setattr(bench.main.overview, "run_cmd", probe)
        quota = asyncio.run(bench.main.overview._read_ultra_quota())
        assert quota["available"] and quota["batch_5h"] == 4 and quota["batch_max_day"] == 70
        assert quota["tunables"] is None and quota["selftask_5h"] is None
        assert [call.args[0] for call in probe.await_args_list] == [
            [str(binary), "--status", "--cached-only"], [str(binary), "--status"],
        ]
        assert "env" not in probe.await_args_list[0].kwargs
        env = probe.await_args_list[1].kwargs["env"]
        assert env["AGY_QUOTA_GUARD_DISABLE"] == "1" and env["AGY_TASK_STATE"] == os.environ["AGY_TASK_STATE"]
        assert "AGY_QUOTA_GUARD_DISABLE" not in os.environ
    for code, err in ((1, "failed"), (124, "timed out"), (2, "invalid state")):
        probe = AsyncMock(return_value=(code, "", err))
        monkeypatch.setattr(bench.main.overview, "run_cmd", probe)
        assert asyncio.run(bench.main.overview._read_ultra_quota()) == {"available": False}
        probe.assert_awaited_once()


def test_overview_real_legacy_cli_runs_offline_child_only(bench, tmp_path, monkeypatch):
    binary = tmp_path / "agy-task"
    binary.write_text(
        "#!/bin/sh\n"
        'printf "%s %s\\n" "$*" "$AGY_QUOTA_GUARD_DISABLE" >> "$HOME/probes"\n'
        'if [ "$2" = "--cached-only" ]; then exit 2; fi\n'
        '[ "$AGY_QUOTA_GUARD_DISABLE" = "1" ] || exit 99\n'
        "echo '{\"last_5h\": 3, \"max_5h\": 8}'\n"
    )
    binary.chmod(0o755)
    bench.configure(agy_task_bin=binary)
    monkeypatch.setenv("AGY_QUOTA_GUARD_DISABLE", "0")
    quota = asyncio.run(bench.main.overview._read_ultra_quota())
    assert quota["available"] and quota["batch_5h"] == 3 and quota["batch_max_5h"] == 8
    assert (tmp_path / "probes").read_text().splitlines() == ["--status --cached-only 0", "--status 1"]
    assert os.environ["AGY_QUOTA_GUARD_DISABLE"] == "0"


def test_overview_cached_quota_and_four_lane_warning_display(bench, tmp_path, monkeypatch):
    import shutil
    import subprocess

    binary = tmp_path / "agy-task"
    bench.configure(agy_task_bin=binary)
    status = {
        "last_5h": 1, "max_5h": 21, "last_24h": 5, "max_day": 98,
        "interactive_5h": 2, "interactive_max_5h": 61,
        "selftask_5h": 3, "selftask_max_5h": 32, "xiaor_bg_5h": 0, "xiaor_bg_max_5h": 37,
        "inflight_by_lane": {"xiaor-bg": 2}, "aggregate_5h": 6, "aggregate_max_5h": 151,
        "tunables": {"state": "degraded", "warnings": ["<warning>"]},
        "cache_age_sec": 52, "batch_pacing_sec": 5, "execution_lock_enabled": False,
    }
    probe = AsyncMock(return_value=(0, json.dumps(status), ""))
    monkeypatch.setattr(bench.main.overview, "run_cmd", probe)
    quota = asyncio.run(bench.main.overview._read_ultra_quota())
    probe.assert_awaited_once_with([str(binary), "--status", "--cached-only"], timeout=10)
    assert quota["available"] and quota["batch_max_5h"] == 21 and quota["batch_max_day"] == 98
    for k in ("tunables", "inflight_by_lane", "cache_age_sec", "batch_pacing_sec", "execution_lock_enabled"):
        assert quota[k] == status[k]
    probe.return_value = (0, json.dumps({
        **status, "max_5h": 0, "last_5h": 44, "last_24h": 60, "max_day": 120,
        "selftask_max_5h": None, "xiaor_bg_max_5h": 0, "xiaor_bg_24h": 4, "xiaor_bg_max_day": 200,
        "aggregate_5h": 49, "aggregate_max_5h": 0, "aggregate_24h": 69, "aggregate_max_day": 650,
    }), "")
    unlimited = asyncio.run(bench.main.overview._read_ultra_quota())
    assert unlimited["batch_max_5h"] == unlimited["xiaor_bg_max_5h"] == unlimited["aggregate_max_5h"] == 0
    assert unlimited["selftask_max_5h"] is None
    probe.return_value = (0, "{}", "")
    legacy = asyncio.run(bench.main.overview._read_ultra_quota())
    assert legacy["batch_max_5h"] is None and legacy["batch_max_day"] is None

    # Exercise the same API and ES module render path as the browser, without network access.
    shutil.copytree(CLUSTER / "workbench/static/js", tmp_path / "js")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    (tmp_path / "quota.json").write_text(json.dumps([quota, unlimited]))
    script = r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
globalThis.document = {
  documentElement: { getAttribute: () => null },
  getElementById: () => null,
  addEventListener() {},
};
const [quota, unlimited] = JSON.parse(readFileSync('quota.json'));
const codex_sub = {
  active: '2/1', last_5h: '7/40', last_24h: '20/80', can_launch: false,
  blocked_by: ['concurrency'], tunables: { state: 'loaded', warnings: [] },
};
globalThis.fetch = async () => Response.json({
  ultra_quota: quota, live_state: { raw: { models: { codex_sub } } },
});
const { initOverview, load } = await import('./js/tabs/overview.js');
const el = { querySelector: () => null, querySelectorAll: () => [] };
initOverview(el);
await load();
for (const item of ['1 / 21', '5 / 98', '2 / 61', '3 / 32', '0 / 37', '6 / 151',
                    '运行中 2', '降级', '&lt;warning&gt;', 'Codex 配置 已加载',
                    '活跃槽位 2/1', '暂不可启动 concurrency', '52 秒前更新']) {
  assert.ok(el.innerHTML.includes(item), item);
}
assert.ok(!el.innerHTML.includes('<warning>'));
Object.assign(quota, unlimited);
await load();
for (const item of ['批处理额度 (24h)', '60 / 120', 'width:50.0%', '5h：44 / 不限',
                    '小r后台额度 (24h)', '4 / 200', '5h：0 / 不限 · 运行中 2',
                    '合计额度 (24h)', '69 / 650', '5h：49 / 不限',
                    '交互额度 (5h)', '2 / 61', '自办额度 (5h)', '3 / ?']) {
  assert.ok(el.innerHTML.includes(item), item);
}
assert.doesNotMatch(el.innerHTML, /[0-9?] *[/] *0\b|Infinity%|NaN%/);
"""
    subprocess.run(["node", "--input-type=module"], cwd=tmp_path, input=script, text=True, check=True)


def test_overview_rejects_symlink_registry(bench, tmp_path):
    root = bench.cfg.memory_dir
    root.mkdir()
    existing = tmp_path / "registry-data.md"
    existing.write_text("registry fixture")
    registry = root / "AGENTS-REGISTRY.md"
    registry.symlink_to(existing)
    summary = bench.main.overview._read_agents_registry()
    assert not summary["available"] and not summary["raw_md"]
    registry.unlink()
    registry.write_text("normal registry")
    assert bench.main.overview._read_agents_registry()["raw_md"] == "normal registry"


def test_agentctl_jobs_reports_queued_pending_and_gemini_sid(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTS", str(tmp_path))
    mod = runpy.run_path(str(CLUSTER / "control-plane/agentctl"))
    jobs_dir = tmp_path / "jobs"

    # 1. Running queued Gemini new session (no sid yet)
    j_queued = "20261219-010201-aa0001"
    d_q = jobs_dir / j_queued
    d_q.mkdir(parents=True)
    (d_q / "meta.json").write_text(json.dumps({
        "id": j_queued, "target": "shop-ops", "started": 100.0,
        "args": ["shop-ops", "--model", "gemini-4-neon-high"], "initiator": "user",
    }))
    (d_q / "pid").write_text(str(os.getpid()))
    (d_q / "prompt.txt").write_text("测试   新站点\n多行提示词内容 " + "x" * 80, encoding="utf-8")
    (d_q / "events.jsonl").write_bytes(_jsonl_bytes(
        {"event": "status", "status": "queued", "holder": "shop-ops",
         "message": "正在排队等待 agy 执行锁（当前占用：shop-ops）…"},
    ))

    # 2. Running Gemini new session after lock release (conversation_id emitted, no session_id file yet)
    j_run = "20261219-010202-aa0002"
    d_r = jobs_dir / j_run
    d_r.mkdir(parents=True)
    (d_r / "meta.json").write_text(json.dumps({
        "id": j_run, "target": "shop-ops", "started": 101.0,
        "args": ["shop-ops", "--model", "gemini-4-neon-high"], "initiator": "user",
    }))
    (d_r / "pid").write_text(str(os.getpid()))
    (d_r / "prompt.txt").write_text("正在跑的 Gemini 对话", encoding="utf-8")
    (d_r / "events.jsonl").write_bytes(_jsonl_bytes(
        {"event": "status", "status": "queued", "message": "排队中"},
        {"event": "status", "status": "running", "message": ""},
        {"event": "init", "conversation_id": "11111111-2222-3333-4444-555555555555"},
    ))

    # 3. Fork job before new sid arrives must not leak parent --resume
    j_fork = "20261219-010203-aa0003"
    d_f = jobs_dir / j_fork
    d_f.mkdir(parents=True)
    (d_f / "meta.json").write_text(json.dumps({
        "id": j_fork, "target": "shop-ops", "started": 102.0,
        "args": ["shop-ops", "--resume", "parent-sid", "--fork"], "initiator": "user",
    }))
    (d_f / "pid").write_text(str(os.getpid()))

    # 4. Finished new session retains session_id from session_id file
    j_done = "20261219-010100-aa0000"
    d_d = jobs_dir / j_done
    d_d.mkdir(parents=True)
    (d_d / "meta.json").write_text(json.dumps({
        "id": j_done, "target": "shop-ops", "started": 90.0,
        "args": ["shop-ops"], "initiator": "user",
    }))
    (d_d / "exit").write_text("0")
    (d_d / "session_id").write_text("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n")

    assert mod["job_sid"](j_queued) == ""
    assert mod["job_sid"](j_run) == "11111111-2222-3333-4444-555555555555"
    assert mod["job_sid"](j_fork) == ""

    assert mod["cmd_jobs"](["shop-ops"]) == 0
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}

    assert rows[j_queued]["state"] == "running"
    assert rows[j_queued]["sid"] == ""
    assert rows[j_queued]["status"] == "queued"
    assert "agy 执行锁" in rows[j_queued]["status_message"]
    assert rows[j_queued]["prompt"].startswith("测试 新站点 多行提示词内容 ")
    assert len(rows[j_queued]["prompt"]) == 60

    assert rows[j_run]["state"] == "running"
    assert rows[j_run]["sid"] == "11111111-2222-3333-4444-555555555555"
    assert rows[j_run]["status"] == "running"
    assert "status_message" not in rows[j_run]

    assert rows[j_fork]["sid"] == ""
    assert rows[j_done]["state"] == "done"
    assert rows[j_done]["sid"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_agy_concurrent_default_no_lock_and_dream_orphan_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTS", str(tmp_path))
    monkeypatch.delenv("AGY_LOCK_ENABLED", raising=False)
    monkeypatch.delenv("AGY_TASK_LOCK_ENABLED", raising=False)

    agentctl_mod = runpy.run_path(str(CLUSTER / "control-plane/agentctl"))
    agytask_mod = runpy.run_path(str(CLUSTER / "control-plane/agy-task"))
    dream_mod = runpy.run_path(str(CLUSTER / "control-plane/dream-nightly"))

    assert agentctl_mod["_agy_lock_enabled"]() is False
    assert agytask_mod["_lock_enabled"]() is False
    monkeypatch.setenv("AGY_LOCK_ENABLED", "1")
    monkeypatch.setenv("AGY_TASK_LOCK_ENABLED", "1")
    assert agentctl_mod["_agy_lock_enabled"]() is True
    assert agytask_mod["_lock_enabled"]() is True

    # Process tree: active concurrent agy (>2h) under agentctl -> sg -> agy must NOT be killed,
    # while detached orphan (ppid=1, >2h) MUST be detected.
    ps_out = """  PID  PPID ELAPSED   UID COMMAND
  100     1    9000  1000 python3 /home/test/opt/bin/agentctl _run 20261219-010203-aa0001
  101   100    9000     0 sg codexnet -c exec /home/test/opt/agy/agy
  102   101    9000  1000 /home/test/opt/agy/agy -p active-worker
  200     1    9000  1000 python3 /home/test/opt/bin/agy-task --lane interactive
  201   200    9000  1000 /home/test/opt/agy/agy -p active-agytask
  300     1    9000  1000 /home/test/opt/agy/agy -p true-orphan
  301     1    1000  1000 /home/test/opt/agy/agy -p young-orphan
  400     1    9000  1000 /home/test/opt/agy/agy -p live-job-owned"""
    orphans = dream_mod["_find_orphan_agy_pids"](ps_out, uid=1000, live_job_pids={400}, min_etimes=7200)
    # pid 400 has ppid=1; live_job_pids tracks runner PIDs (ancestors). Verify runner PID in ancestry works too:
    assert 102 not in orphans
    assert 201 not in orphans
    assert 300 in orphans
    assert 301 not in orphans
    ps_live = ps_out + "\n  401   400    9000  1000 /home/test/opt/agy/agy -p child-of-live-job"
    orphans2 = dream_mod["_find_orphan_agy_pids"](ps_live, uid=1000, live_job_pids={400}, min_etimes=7200)
    assert 401 not in orphans2
