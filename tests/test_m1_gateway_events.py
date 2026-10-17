from __future__ import annotations

from pathlib import Path
import ast

import pytest
from fastapi.testclient import TestClient

from core.events import EventBus
from core.migrations import Migration, MigrationError, _execute_script, connect, current_version, migrate
from core.models.config import ModelConfig, RoleConfig
from core.models.gateway import ModelGateway, PrivacyBlocked
from core.observability import create_diagnostic_bundle
from core.secrets import SecretAccessError, SecretStore
from abs_lab.api import create_app
from abs_lab.config import Settings
from abs_lab.core import Core


def test_gateway_privacy_retry_json_and_usage() -> None:
    calls = []

    def transport(cfg, body):
        calls.append(body)
        if len(calls) == 1:
            return 429, None, "rate limited"
        return 200, {"choices": [{"message": {"content": "```json\n{\"ok\": true}\n```"}}],
                      "usage": {"prompt_tokens": 2, "completion_tokens": 3}}, ""

    config = ModelConfig({
        "planner": RoleConfig("planner", base_url="mock://", model="planner"),
        "worker": RoleConfig("worker"), "fast": RoleConfig("fast"), "local": RoleConfig("local"),
    })
    gateway = ModelGateway(config, transport=transport)
    result = gateway.complete("planner", [{"role": "user", "content": "hello"}])
    assert result.content and len(calls) == 2
    assert gateway.usage.totals("planner")["tokens"] == 5
    with pytest.raises(PrivacyBlocked):
        gateway.complete("planner", [{"role": "user", "content": "我的银行卡密码是123456"}], allow_fallback=False)


def test_event_replay_order_and_sensitive_redaction() -> None:
    bus = EventBus(":memory:")
    first = bus.publish("memory.changed", {"memory_id": "m1"})
    second = bus.publish("approval.requested", {"detail": "secret"}, sensitive=True)
    public = bus.replay(first["event_id"], private=False)
    private = bus.replay(first["event_id"], private=True)
    assert [event["event_id"] for event in public] == [second["event_id"]]
    assert public[0]["payload"]["redacted"] is True
    assert private[0]["payload"]["detail"] == "secret"


def test_browser_origin_can_connect_to_events_without_custom_header(tmp_path) -> None:
    core = Core(Settings(data_dir=tmp_path, offline=True))
    client = TestClient(create_app(core, background=False))
    with client.websocket_connect("/api/v1/events", headers={"origin": "http://127.0.0.1:8765"}) as socket:
        core.events.publish("memory.changed", {"memory_id": "m1", "action": "updated"})
        assert socket.receive_json()["type"] == "memory.changed"
    with pytest.raises(Exception):
        with client.websocket_connect("/api/v1/events", headers={"origin": "https://evil.example"}):
            pass


def test_memory_service_publishes_changes(tmp_path) -> None:
    core = Core(Settings(data_dir=tmp_path, offline=True))
    core.handle_message("记住我喜欢绿茶")
    mem = core.memory.list()[0]
    core.memory.update(mem, title="喜欢绿茶")
    core.memory.delete(core.memory.get(mem["id"]))
    events = core.events.replay(private=True)
    changes = [event for event in events if event["type"] == "memory.changed"]
    assert [event["payload"]["action"] for event in changes] == ["created", "updated", "deleted"]


def test_migration_script_rolls_back_all_statements_on_failure(tmp_path) -> None:
    db = tmp_path / "atomic.sqlite3"

    def broken(conn):
        _execute_script(conn, "CREATE TABLE half_applied (id INTEGER); CREATE INDEX half_idx ON half_applied(id);")
        raise RuntimeError("boom")

    with pytest.raises(MigrationError):
        migrate(db, migrations=(Migration(1, "broken", broken),))
    conn = connect(db)
    assert current_version(conn) == 0
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'half_applied'").fetchone() is None
    conn.close()


def test_secrets_namespace_and_diagnostics_never_include_values(tmp_path: Path) -> None:
    store = SecretStore(tmp_path / "config.env", use_keyring=False)
    store.set("demo.token", "sk-super-secret")
    assert store.list_names() == ["demo.token"]
    with pytest.raises(SecretAccessError):
        store.get("other.token", plugin_id="demo")
    bundle = create_diagnostic_bundle(tmp_path / "diagnose.zip", health={"secret": "sk-super-secret"},
                                      config=store.export_safe())
    import zipfile
    with zipfile.ZipFile(bundle) as archive:
        assert "sk-super-secret" not in "".join(archive.read(name).decode() for name in archive.namelist())


def test_model_http_import_is_limited_to_gateway() -> None:
    root = Path(__file__).parents[1]
    offenders = []
    for path in (root / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.Import) and any(alias.name in ("urllib.request", "urllib.error", "requests", "httpx") for alias in node.names)
               or isinstance(node, ast.ImportFrom) and (node.module or "") in ("urllib.request", "urllib.error", "requests", "httpx")
               for node in ast.walk(tree)):
            offenders.append(path)
    assert offenders == [], f"direct model HTTP imports found: {offenders}"
