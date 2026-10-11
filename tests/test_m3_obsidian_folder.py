import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from core.plugins import GrantStore, PluginHost, load_manifest
from plugins.obsidian_folder import ObsidianFolderReader, ReaderError


def _set_mtime(path: Path, timestamp: str = "2026-10-07T12:00:00+00:00"):
    value = datetime.fromisoformat(timestamp).timestamp()
    os.utime(path, (value, value))


def test_reader_only_reads_safe_markdown_and_emits_revision_refs(tmp_path):
    root = tmp_path / "notes"
    root.mkdir()
    note = root / "work.md"
    note.write_text("---\nauthor: self\ntags: [work, todo]\n---\n我答应周五前发报告。\n", encoding="utf-8")
    _set_mtime(note)
    (root / "private.txt").write_text("不要读", encoding="utf-8")
    hidden = root / ".obsidian"
    hidden.mkdir()
    (hidden / "state.md").write_text("不要读", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("不要读", encoding="utf-8")
    (root / "link.md").symlink_to(outside)

    reader = ObsidianFolderReader(root)
    items, cursor = reader.poll()
    assert len(items) == 1
    item = items[0]
    assert item["source_ref"]["type"] == "obsidian_note"
    assert item["source_ref"]["value"].startswith("work.md#")
    assert item["trust"] == "untrusted" and item["author"] == "self"
    assert item["tags"] == ["work", "todo"]
    assert "不要读" not in item["content"]
    again, same_cursor = reader.poll(cursor)
    assert again == [] and same_cursor == cursor

    note.write_text(note.read_text(encoding="utf-8").replace("周五", "下周五"), encoding="utf-8")
    _set_mtime(note, "2026-10-07T13:00:00+00:00")
    changed, next_cursor = reader.poll(cursor)
    assert len(changed) == 1
    assert changed[0]["source_ref"]["value"] != item["source_ref"]["value"]
    assert next_cursor != cursor


def test_reader_rejects_invalid_root_and_bounds_file_size(tmp_path):
    with pytest.raises(ReaderError):
        ObsidianFolderReader(tmp_path / "missing")
    root = tmp_path / "vault"
    root.mkdir()
    huge = root / "huge.md"
    huge.write_text("x" * 100, encoding="utf-8")
    reader = ObsidianFolderReader(root, max_bytes=32)
    items, cursor = reader.poll()
    assert items == []
    assert reader.last_errors and "大小上限" in reader.last_errors[0]
    assert json.loads(cursor)["files"]["huge.md"][1] == 100


def test_invalid_frontmatter_author_is_safe_and_other_is_explicit(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    bad = root / "bad.md"
    bad.write_text("---\nauthor: someone\ntimestamp: invalid\n---\n内容", encoding="utf-8")
    _set_mtime(bad)
    other = root / "other.md"
    other.write_text("---\nauthor: other\n---\n别人的消息", encoding="utf-8")
    _set_mtime(other)
    items, _ = ObsidianFolderReader(root).poll()
    by_path = {item["structured_fields"]["path"]: item for item in items}
    assert by_path["bad.md"]["author"] == "other"
    assert by_path["other.md"]["author"] == "other"


def test_stdio_plugin_host_returns_incremental_items(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "note.md"
    note.write_text("我的本周计划", encoding="utf-8")
    _set_mtime(note)
    manifest = load_manifest("plugins/obsidian_folder/plugin.toml")
    grants = GrantStore(sqlite3.connect(":memory:"))
    grants.grant(manifest)
    host = PluginHost(grants, call_timeout=5)
    host.install("plugins/obsidian_folder")
    host.start(manifest.id)
    try:
        first = host.call(manifest.id, "source.poll", {"root": str(root)})
        assert len(first["items"]) == 1
        second = host.call(manifest.id, "source.poll", {"root": str(root), "cursor": first["cursor"]})
        assert second["items"] == []
    finally:
        host.stop(manifest.id)


def test_folder_reader_closes_the_ingest_loop(core, tmp_path, clock):
    root = tmp_path / "notes"
    root.mkdir()
    note = root / "commitment.md"
    note.write_text("我答应小王周五前把报告发给他", encoding="utf-8")
    _set_mtime(note)
    reader = ObsidianFolderReader(root)
    first = core.ingest.poll("obsidian.folder", reader, now=clock.now())
    second = core.ingest.poll("obsidian.folder", reader, now=clock.now())
    assert first.accepted == 1 and first.candidates >= 1
    assert second.duplicates == 0 and second.accepted == 0
    context = core.store.one("SELECT * FROM context_items WHERE plugin_id=?", ("obsidian.folder",))
    assert context and context["trust"] == "untrusted" and context["author"] == "self"
