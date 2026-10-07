from pathlib import Path

import pytest

from core.plugins.manifest import ManifestError, load_manifest, validate_manifest


def test_example_manifests_validate_and_hash():
    manifest = load_manifest(Path("plugins/example_source/plugin.toml"))
    assert manifest.id == "example.source"
    assert len(manifest.digest) == 64


def test_unknown_category_is_rejected():
    data = {"id": "bad.plugin", "name": "坏插件", "version": "0.1.0", "kind": ["capability"],
            "runtime": {"type": "http", "url": "http://localhost"},
            "permissions": {"data_read": [], "data_write": [], "network": [], "secrets": []},
            "tools": [{"name": "bad", "category": "device.magic"}], "config_schema": {}}
    with pytest.raises(ManifestError, match="未知风险类别"):
        validate_manifest(data)
