from __future__ import annotations

from pathlib import Path
import ast

import pytest

from core.events import EventBus
from core.models.config import ModelConfig, RoleConfig
from core.models.gateway import ModelGateway, PrivacyBlocked
from core.observability import create_diagnostic_bundle
from core.secrets import SecretAccessError, SecretStore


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
