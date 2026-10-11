from pathlib import Path

from fastapi.testclient import TestClient

from abs_lab.api import create_app
from core.plugins.manifest import load_manifest


H = {"X-ABS-Client": "m3-plugin-center"}


def test_plugin_center_lists_manifest_permissions_and_explicit_grant(core):
    path = str(Path("plugins/example_source").resolve())
    with TestClient(create_app(core, background=False)) as client:
        installed = client.post("/api/v1/plugins/install", json={"path": path}, headers=H)
        assert installed.status_code == 200
        manifest = installed.json()["data"]["manifest"]
        assert manifest["id"] == "example.source"

        before = client.get("/api/v1/plugins").json()["data"]["items"]
        item = next(plugin for plugin in before if plugin["id"] == "example.source")
        assert item["authorized"] is False
        assert item["permissions"] == {"data_read": ["context.read"], "data_write": ["context.create"],
                                         "network": [], "secrets": []}

        granted = client.post("/api/v1/plugins/example.source/grant",
                              json={"granted": {"data_read": ["context.read"]}}, headers=H)
        assert granted.status_code == 200
        after = client.get("/api/v1/plugins").json()["data"]["items"]
        assert next(plugin for plugin in after if plugin["id"] == "example.source")["authorized"] is True


def test_plugin_center_rejects_permissions_outside_manifest_and_disable_revokes(core):
    path = str(Path("plugins/example_source").resolve())
    with TestClient(create_app(core, background=False)) as client:
        client.post("/api/v1/plugins/install", json={"path": path}, headers=H)
        invalid = client.post("/api/v1/plugins/example.source/grant",
                              json={"granted": {"network": ["internet"]}}, headers=H)
        assert invalid.status_code == 422

        core.grants.grant(load_manifest(Path(path) / "plugin.toml"))
        disabled = client.post("/api/v1/plugins/example.source/disable", headers=H)
        assert disabled.status_code == 200
        item = next(plugin for plugin in client.get("/api/v1/plugins").json()["data"]["items"]
                    if plugin["id"] == "example.source")
        assert item["authorized"] is False and item["health"]["status"] == "stopped"

