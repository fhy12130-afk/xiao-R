from fastapi.testclient import TestClient

from abs_lab.api import create_app
from core.plugins.manifest import load_manifest

H = {"X-ABS-Client": "m3-test"}


def item(author="self", ref="1", plugin="example.source"):
    data = {"source": {"type": "fake", "name": "example"}, "timestamp": "2026-10-07T12:00:00Z",
            "content": "我答应小王周五前把报告发给他", "source_ref": {"type": "fake", "value": ref},
            "plugin_id": plugin}
    if author is not None:
        data["author"] = author
    return data


def test_capture_requires_bound_plugin_grant_and_dedupes(core, monkeypatch):
    manifest = core.plugin_host.install("plugins/example_source/plugin.toml")
    core.grants.grant(manifest)
    monkeypatch.setenv("ABS_PLUGIN_TOKEN_EXAMPLE_SOURCE", "secret")
    headers = {**H, "X-ABS-Plugin-ID": "example.source", "X-ABS-Plugin-Token": "secret"}
    with TestClient(create_app(core, background=False)) as client:
        first = client.post("/api/v1/capture", json=[item()], headers=headers).json()["data"]
        second = client.post("/api/v1/capture", json=[item()], headers=headers).json()["data"]
        assert first["accepted"] == 1 and first["items"][0]["id"].startswith("ctx_")
        assert second["duplicates"] == 1


def test_capture_rejects_uninstalled_plugin(core):
    headers = {**H, "X-ABS-Plugin-ID": "unknown.source", "X-ABS-Plugin-Token": "secret"}
    with TestClient(create_app(core, background=False)) as client:
        response = client.post("/api/v1/capture", json=[item(plugin="unknown.source")], headers=headers)
        assert response.status_code == 401
