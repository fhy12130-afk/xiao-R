"""Regression coverage for the mainline prototype's data and permission boundaries."""
from fastapi.testclient import TestClient
import pytest

from abs_lab.api import create_app
from abs_lab.privacy import cloud_ok

CLIENT = {"X-ABS-Client": "legacy-security-test"}


def test_mixed_sources_and_orphaned_approvals(core):
    core.store.set_setting("channel_private", "false")
    with TestClient(create_app(core, background=False)) as c:
        turn = c.post("/api/v1/message", headers=CLIENT, json={"text": "我对山核桃过敏，我喜欢听歌"}).json()["data"]
        assert len(turn["proposed"]) == 2
        assert "山核桃" not in str(turn)
        items = c.get("/api/v1/memories").json()["data"]["items"]
        normal, = [m for m in items if m["sensitivity"] == "normal"]
        assert normal["source_text"] == "我喜欢听歌"
        secret, = [m for m in turn["proposed"] if m["sensitivity"] == "sensitive"]
        result = c.post("/api/v1/approvals/" + secret["approval_id"], headers=CLIENT,
                        json={"decision": "reject"})
        assert result.status_code == 200 and "山核桃" not in result.text
        assert core.memory.get(secret["id"]) is None
        assert "山核桃" not in c.get("/api/v1/approvals?status=rejected").text
        assert "山核桃" not in c.get("/api/v1/memories").text

        # Previously normal prose can also acquire a sensitive mark manually.
        core.memory.update(core.memory.get(normal["id"]), sensitivity="sensitive")
        core.memory.delete(core.memory.get(normal["id"]))
        history = c.get("/api/v1/inbox?status=rejected").json()["data"]["items"]
        assert len(history) == 2 and all(card["redacted"] for card in history)
        assert "喜欢听歌" not in str(history)


def test_profile_redacted_for_each_response(core):
    core.store.set_setting("channel_private", "false")
    with TestClient(create_app(core, background=False)) as c:
        created = c.post("/api/v1/profile", headers=CLIENT, json={
            "domain": "other", "key": "私事代号", "value": "私事取值", "statement": "私事描述", "sensitive": True})
        assert created.status_code == 200 and "私事" not in created.text
        tid = created.json()["data"]["trait"]["id"]
        for response in (c.get("/api/v1/profile"), c.get("/api/v1/profile/export"),
                         c.patch(f"/api/v1/profile/{tid}", headers=CLIENT, json={"value": "私事新值"}),
                         c.post(f"/api/v1/profile/{tid}/pause", headers=CLIENT)):
            assert response.status_code == 200 and "私事" not in response.text
        core.store.set_setting("channel_private", "true")
        assert c.get("/api/v1/profile/export").json()["data"]["traits"][0]["value"] == "私事新值"


@pytest.mark.parametrize("fields", [
    {"content": "周末的私人安排", "sensitivity": "sensitive"},
    {"content": "我对荞麦过敏"},
])
def test_approval_edit_redacts_the_decision_response(core, fields):
    from abs_lab.privacy import HIDDEN_TEXT, HIDDEN_TITLE

    core.store.set_setting("channel_private", "false")
    pending, = core.handle_message("我喜欢手工绘图").proposed
    card = core.approvals.get(pending["approval_id"])
    assert card["sensitivity"] == "normal"
    endpoint = "/api/v1/approvals/" + card["id"]
    with TestClient(create_app(core, background=False)) as client:
        response = client.post(endpoint, headers=CLIENT, json={"decision": "edit", "fields": fields})
        assert response.status_code == 200
        data = response.json()["data"]
        updated = data["approval"]
        assert updated["status"] == "edited" and updated["redacted"]
        assert (updated["title"], updated["detail"], updated["reason"]) == (HIDDEN_TITLE, HIDDEN_TEXT, HIDDEN_TEXT)
        assert "手工绘图" not in response.text and fields["content"] not in response.text
        assert core.memory.get(pending["id"])["sensitivity"] == "sensitive"


@pytest.mark.parametrize("body", ["我的密码是演示字符串", "API_KEY=unit-test-value", "sk-example-token",
                                  "证件号 123456789012345678", "github_pat_demo_value_for_test"])
def test_secrets_stay_protected_on_create_edit_and_downgrade(core, body):
    assert not cloud_ok(body, share_sensitive=True)
    mem, = core.handle_message("记住" + body).saved
    assert mem["sensitivity"] == "sensitive"
    vault = core.memory.vault
    assert not vault.path_for(mem).exists()
    assert core.memory.update(mem, sensitivity="normal")["sensitivity"] == "sensitive"
    # Exercise the serializer independently with stale metadata.
    vault.write({**mem, "sensitivity": "normal"})
    assert not vault.path_for(mem).exists()
    normal, = core.handle_message("记住周末带伞").saved
    assert vault.path_for(normal).exists()
    edited = core.memory.update(normal, title=body, sensitivity="normal")
    assert edited["sensitivity"] == "sensitive" and not vault.path_for(normal).exists()


def test_mirror_directory_link_is_preserved_and_bad_date_does_not_stop_sync(core, tmp_path, caplog):
    from abs_lab.datatools import delete_all, export_all
    from conftest import confirm
    import json
    from pathlib import Path

    first = confirm(core, "我答应小王周五前把报告发给他")
    second = confirm(core, "记住：我喜欢柠檬茶")
    bad = core.memory.vault.path_for(first)
    good = core.memory.vault.path_for(second)
    bad.write_text(bad.read_text().replace("due: 2026-10-09", "due: 2026-02-31"))
    good.write_text(good.read_text().replace("柠檬茶", "葡萄茶"))
    core.handle_message("在吗")
    core.tick()
    assert bad.name in caplog.text
    assert core.memory.get(first["id"])["due_at"] == first["due_at"]
    assert "葡萄茶" in core.memory.get(second["id"])["content"]

    outside = tmp_path / "outside"
    good.parent.rename(outside)
    good.parent.symlink_to(outside, target_is_directory=True)
    exported = json.loads(Path(export_all(core)["path"]).read_text())
    assert not any(good.name in entry["path"] for entry in exported["vault_files"])
    delete_all(core)
    assert good.parent.is_symlink() and good.is_file()
    assert not bad.exists()


def test_secret_cannot_be_written_via_note_append(core):
    from core.tasks.tools import build_builtin_tools
    import pytest

    append = build_builtin_tools(core)["note.append"].handler
    with pytest.raises(ValueError, match="高敏"):
        append(title="一条备注", content="我的 API key 是测试占位符")
    assert not list(core.settings.vault_dir.rglob("*.md"))


@pytest.mark.parametrize("base_url", ["https://api.example.com/v1", "http://127.0.0.1:8765/v1", "http://[::1]/v1"])
@pytest.mark.parametrize("legacy", [False, True], ids=["gateway", "legacy"])
def test_gateway_dispatches_cloud_and_loopback(base_url, legacy, monkeypatch):
    import io
    import urllib.request
    from core.models.config import RoleConfig
    from core.models.gateway import ModelGateway, make_http_transport

    seen = []

    def receive(opener, request, *, timeout):
        seen.append((request.full_url, request.get_method(), timeout))
        response = io.BytesIO(b'{"choices":[]}')
        response.status = 200
        return response

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", receive)
    role = RoleConfig("fast", base_url=base_url, timeout_seconds=3)
    transport = make_http_transport(base_url) if legacy else ModelGateway()._http_transport
    assert transport(role, {"messages": []}) == (200, {"choices": []}, "")
    assert seen == [(base_url + "/chat/completions", "POST", 3)]


def test_secret_file_import_and_delete_keep_original_config(tmp_path):
    from core.secrets import SecretStore

    cfg = tmp_path / "config.env"
    original = b"# keep formatting\nABS_TZ=Asia/Shanghai\nABS_SECRET_old=legacy-value\n"
    cfg.write_bytes(original)
    cfg.chmod(0o600)
    store = SecretStore(cfg, use_keyring=False)
    assert store.get("old") == "legacy-value"
    new_secret = 'spaces "quotes" and\na newline'
    store.set("current", new_secret)
    assert store.delete("old")
    reloaded = SecretStore(cfg, use_keyring=False)
    assert reloaded.list_names() == ["current"] and reloaded.get("current") == new_secret
    assert reloaded.delete("current")
    assert not SecretStore(cfg, use_keyring=False).list_names()
    assert cfg.read_bytes() == original
    import os
    if os.name == "posix":
        assert store.secrets_file.stat().st_mode & 0o777 == 0o600


def test_keyring_delete_prunes_name_index(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from core import secrets

    values = {}
    def delete(service, name):
        del values[service, name]

    backend = SimpleNamespace(get_keyring=lambda: SimpleNamespace(priority=1),
                              set_password=lambda service, name, value: values.update({(service, name): value}),
                              delete_password=delete)
    monkeypatch.setattr(secrets, "keyring", backend)
    store = secrets.SecretStore(tmp_path / "config.env")
    store.set("one", "test-only")
    store.set("two", "test-only")
    assert store.delete("one")
    assert store.list_names() == ["two"] and ("abs-lab", "one") not in values


def test_restore_checks_schema_and_snapshots_existing_wal(tmp_path):
    from contextlib import closing
    import sqlite3
    from core.migrations import MigrationError, connect, migrate, restore_database

    live = tmp_path / "abs.sqlite3"
    source = tmp_path / "backup.sqlite3"
    unrelated = tmp_path / "other.sqlite3"
    migrate(live)
    with closing(connect(unrelated)) as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    migrate(source)
    with closing(connect(live)) as reader:
        reader.execute("INSERT INTO settings VALUES ('state', 'before')")
        reader.commit()
        with pytest.raises(MigrationError, match="missing ABS table"):
            restore_database(unrelated, live)
        assert reader.execute("SELECT value FROM settings WHERE key='state'").fetchone()[0] == "before"
        with closing(connect(source)) as conn:
            conn.execute("INSERT INTO settings VALUES ('state', 'after')")
            conn.commit()
        restore_database(source, live)
        assert reader.execute("SELECT value FROM settings WHERE key='state'").fetchone()[0] == "after"
    snapshot, = tmp_path.glob("abs.sqlite3.pre-restore-*.sqlite3")
    import os
    if os.name == "posix":
        assert snapshot.stat().st_mode & 0o777 == 0o600
    with closing(connect(snapshot, readonly=True)) as previous:
        assert previous.execute("SELECT value FROM settings WHERE key='state'").fetchone()[0] == "before"
    with closing(connect(source)) as conn:
        conn.execute("ALTER TABLE settings RENAME COLUMN value TO unrelated")
        conn.commit()
    with pytest.raises(MigrationError, match="missing ABS columns"):
        restore_database(source, live)


def test_desktop_health_probe_exposes_only_identity(core, monkeypatch):
    monkeypatch.setenv("ABS_API_TOKEN", "test-only-api-token")
    with TestClient(create_app(core, background=False)) as client:
        probe = client.get("/api/health")
        assert probe.status_code == 200
        assert probe.content == b'{"service":"abs-lab-core","status":"ok"}'
        assert client.get("/api/v1/health").status_code == 401
        assert client.get("/api/v1/health", headers={"Authorization": "Bearer test-only-api-token"}).status_code == 200


def test_explicit_empty_grant_through_plugin_api(core):
    from pathlib import Path

    with TestClient(create_app(core, background=False)) as client:
        path = str(Path("plugins/example_source").resolve())
        installed = client.post("/api/v1/plugins/install", headers=CLIENT, json={"path": path})
        assert installed.status_code == 200
        endpoint = "/api/v1/plugins/example.source/grant"
        default = client.post(endpoint, headers=CLIENT, json={}).json()["data"]["grant"]["granted"]
        assert default["data_read"] == ["context.read"]
        for empty in ({}, []):
            response = client.post(endpoint, headers=CLIENT, json={"granted": empty})
            assert response.status_code == 200 and response.json()["data"]["grant"]["granted"] == {}
            with pytest.raises(PermissionError):
                core.plugin_host.call("example.source", "source.poll")


def test_upgrade_masks_orphan_history_and_removes_old_secret_mirror(core):
    from abs_lab.core import Core

    pending, = core.handle_message("我喜欢手工绘图").proposed
    core.memory.reject(pending)
    core.store.execute("DROP TRIGGER protect_memory_approval")
    core.store.execute("ALTER TABLE approvals DROP COLUMN sensitivity")

    note, = core.handle_message("记住演示笔记").saved
    path = core.memory.vault.path_for(note)
    path.write_text("我的密码是旧数据", encoding="utf-8")
    core.store.execute("UPDATE memories SET content=? WHERE id=?", ("我的密码是旧数据", note["id"]))
    core.store.execute("DELETE FROM settings WHERE key='secret_memory_upgrade_v1'")

    reopened = Core(core.settings, core.clock)
    assert reopened.memory.get(note["id"])["sensitivity"] == "sensitive"
    assert not path.exists()
    reopened.store.set_setting("channel_private", "false")
    with TestClient(create_app(reopened, background=False)) as c:
        history = c.get("/api/v1/approvals?status=rejected").json()["data"]["items"]
        assert len(history) == 1 and history[0]["redacted"]
        assert "手工绘图" not in str(history)


def test_overlapping_memory_is_protected_after_sensitive_sibling_is_gone(core):
    from abs_lab.extractor import build

    source = "我喜欢散步，代号蓝鸟"
    cid = core.memory.log_context(source)
    whole = core.memory.add(build("fact", "note", source, core.clock.now()), cid, active=True)
    assert core.memory.vault.path_for(whole).exists()
    private = build("fact", "note", "代号蓝鸟", core.clock.now())
    private.sensitivity = "sensitive"
    sibling = core.memory.add(private, cid, active=False)
    assert core.memory.get(whole["id"])["sensitivity"] == "sensitive"
    assert not core.memory.vault.path_for(whole).exists()
    core.memory.reject(sibling)
    core.store.set_setting("channel_private", "false")
    with TestClient(create_app(core, background=False)) as c:
        assert "蓝鸟" not in c.get("/api/v1/memories").text


def test_restore_damaged_offline_target_keeps_private_raw_snapshot(tmp_path):
    import stat
    import zipfile
    from contextlib import closing
    from core.migrations import connect, migrate, restore_database

    source = tmp_path / "backup #1%20.sqlite3"
    live = tmp_path / "abs.sqlite3"
    migrate(source)
    originals = {live: b"damaged database contents",
                 live.with_suffix(".sqlite3-wal"): b"damaged WAL contents"}
    for path, content in originals.items():
        path.write_bytes(content)
    import os
    if os.name == "posix":
        from core.migrations import MigrationError
        with live.open("rb"), pytest.raises(MigrationError, match="offline|open"):
            restore_database(source, live)
        assert not list(tmp_path.glob("*.pre-restore-*"))
    restore_database(source, live)
    with closing(connect(live, readonly=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0
    snapshot, = tmp_path.glob("abs.sqlite3.pre-restore-*.zip")
    if os.name == "posix":
        assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    with zipfile.ZipFile(snapshot) as raw:
        for path, content in originals.items():
            assert raw.read(path.name) == content


def test_restore_does_not_discard_orphaned_sidecars_or_replace_busy_source(tmp_path, monkeypatch):
    import sqlite3
    from core import migrations

    source = tmp_path / "backup.sqlite3"
    target = tmp_path / "abs.sqlite3"
    migrations.migrate(source)
    orphan = tmp_path / "abs.sqlite3-journal"
    orphan.write_bytes(b"pending recovery")
    with pytest.raises(migrations.MigrationError, match="orphaned"):
        migrations.restore_database(source, target)
    assert not target.exists() and orphan.read_bytes() == b"pending recovery"
    orphan.unlink()
    target.write_bytes(b"unchanged")
    check = migrations.integrity_check

    def busy(path):
        if path == target:
            raise sqlite3.OperationalError("database is locked")
        return check(path)

    monkeypatch.setattr(migrations, "integrity_check", busy)
    with pytest.raises(migrations.MigrationError, match="could not be checked"):
        migrations.restore_database(source, target)
    assert target.read_bytes() == b"unchanged"
    assert not list(tmp_path.glob("*.pre-restore-*"))


def test_fallback_secret_files_are_scoped_to_config_and_preserve_foreign_file(tmp_path):
    from core.secrets import SecretStore

    foreign = tmp_path / "secrets.env"
    original = b"# third-party settings\r\nOTHER_APP_TOKEN=keep-this-value\r\n"
    foreign.write_bytes(original)
    default = SecretStore(tmp_path / "config.env", use_keyring=False)
    other = SecretStore(tmp_path / "work.env", use_keyring=False)
    default.set("shared.name", "default-value")
    other.set("shared.name", "work-value")
    assert default.secrets_file != other.secrets_file
    assert default.get("shared.name") == "default-value"
    assert other.get("shared.name") == "work-value"
    assert default.delete("shared.name")
    assert default.get("shared.name") is None
    assert other.get("shared.name") == "work-value"
    assert foreign.read_bytes() == original


def test_fallback_refuses_foreign_keys_in_unmarked_destination(tmp_path):
    from core.secrets import SecretError, SecretStore

    store = SecretStore(tmp_path / "custom.env", use_keyring=False)
    original = b"# keep all entries\nABS_SECRET_old=old\nTHIRD_PARTY=keep\n"
    store.secrets_file.write_bytes(original)
    with pytest.raises(SecretError):
        store.set("new", "new-value")
    with pytest.raises(SecretError):
        store.delete("old")
    assert store.secrets_file.read_bytes() == original


def test_fallback_snapshots_legacy_secrets_only_for_default_config(tmp_path):
    from core.secrets import SecretStore

    cfg = tmp_path / "config.env"
    cfg.write_text("ABS_SECRET_deleted=obsolete\n", encoding="utf-8")
    old_store = tmp_path / "secrets.env"
    original = b'# abs-lab secrets; do not commit\nABS_SECRET_key="line one\\nline two"\n'
    old_store.write_bytes(original)
    old_store.chmod(0o600)
    store = SecretStore(cfg, use_keyring=False)
    assert SecretStore(tmp_path / "other.env", use_keyring=False).list_names() == []
    assert store.list_names() == ["key"]
    assert store.get("key") == "line one\nline two"
    assert store.delete("key")
    assert SecretStore(cfg, use_keyring=False).list_names() == []
    assert old_store.read_bytes() == original


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_restore_rejects_linked_database_and_sidecars(tmp_path, suffix, link_kind):
    import os
    from contextlib import closing
    from core import migrations

    source = tmp_path / "backup.sqlite3"
    target = tmp_path / "restore.sqlite3"
    external = tmp_path / "external.sqlite3"
    migrations.migrate(source)
    with closing(migrations.connect(source)) as db:
        db.execute("INSERT INTO settings VALUES ('backup-only', 'linked target must stay intact')")
        db.commit()
    migrations.migrate(external)
    if suffix:
        migrations.migrate(target)
    linked = target.with_name(target.name + suffix)
    if link_kind == "hardlink":
        os.link(external, linked)
    else:
        linked.symlink_to(external)
    external_bytes = external.read_bytes()
    target_bytes = target.read_bytes()

    with pytest.raises(migrations.MigrationError, match="single-link regular file"):
        migrations.restore_database(source, target)

    assert external.read_bytes() == external_bytes
    assert target.read_bytes() == target_bytes
    assert linked.samefile(external)
    assert not list(tmp_path.glob("*.pre-restore-*"))


def test_restore_rechecks_destination_after_snapshot(tmp_path, monkeypatch):
    from core import migrations

    source = tmp_path / "backup.sqlite3"
    target = tmp_path / "restore.sqlite3"
    replacement = tmp_path / "replacement.sqlite3"
    migrations.migrate(source)
    migrations.migrate(target)
    migrations.migrate(replacement)
    replacement_bytes = replacement.read_bytes()
    original_path = tmp_path / "original.sqlite3"
    publish = migrations._publish_snapshot

    def replace_after_snapshot(staged, snapshot):
        publish(staged, snapshot)
        target.rename(original_path)
        replacement.rename(target)

    monkeypatch.setattr(migrations, "_publish_snapshot", replace_after_snapshot)
    with pytest.raises(migrations.MigrationError, match="destination changed"):
        migrations.restore_database(source, target)
    assert target.read_bytes() == replacement_bytes


def test_restore_rejects_linked_snapshot_path(tmp_path, monkeypatch):
    from uuid import UUID
    from core import migrations

    source = tmp_path / "backup.sqlite3"
    target = tmp_path / "restore.sqlite3"
    migrations.migrate(source)
    migrations.migrate(target)
    fixed_id = UUID(int=0)
    monkeypatch.setattr(migrations.uuid, "uuid4", lambda: fixed_id)
    snapshot = tmp_path / f"restore.sqlite3.pre-restore-{fixed_id.hex}.sqlite3"
    snapshot.symlink_to(source)
    original_bytes = source.read_bytes(), target.read_bytes()

    with pytest.raises(migrations.MigrationError, match="single-link regular file"):
        migrations.restore_database(source, target)

    assert snapshot.is_symlink()
    assert (source.read_bytes(), target.read_bytes()) == original_bytes


@pytest.mark.parametrize(("global_share", "role_share"), [(False, True), (True, False)])
def test_edited_allergy_removed_from_vault_and_cloud_prompts(tmp_path, clock, monkeypatch, global_share, role_share):
    from abs_lab.config import Settings
    from abs_lab.core import Core

    url = "https://model.example.invalid/v1"
    monkeypatch.setenv("ABS_FAST_BASE_URL", url)
    monkeypatch.setenv("ABS_FAST_ALLOW_SENSITIVE", str(role_share).lower())
    core = Core(Settings(data_dir=tmp_path, llm_base_url=url, llm_api_key="test-key", llm_model="fake"), clock)
    sent = []

    def transport(role, body):
        sent.append(body["messages"])
        reply = '{"items":[]}' if body.get("response_format") else "不知道"
        return 200, {"choices": [{"message": {"content": reply}}]}, ""

    core.gateway.transport = transport
    core.store.set_setting("llm_share_sensitive", str(global_share).lower())
    private, = core.handle_message("记住我喜欢烹饪").saved
    public, = core.handle_message("记住我喜欢散步").saved
    mirror = core.memory.vault.path_for(private)
    assert mirror.is_file()
    body = "我喜欢烹饪，但我对山核桃过敏"
    core.handle_message(f"改内容 #{private['handle']} {body}")
    edited = core.memory.get(private["id"])
    assert (edited["content"], edited["sensitivity"], edited["vault_hash"]) == (body, "sensitive", None)
    assert not mirror.exists()

    # A pre-upgrade row can have the same body with a stale normal label.
    core.store.execute("UPDATE memories SET sensitivity='normal' WHERE id=?", (private["id"],))
    sent.clear()
    core.handle_message("帮我点个外卖")
    assert any(public["content"] in messages[0]["content"] for messages in sent)
    assert "山核桃" not in str(sent)

    sent.clear()
    answer = core.handle_message("我有哪些喜欢的东西？")
    assert {s["memory_id"] for s in answer.sources} >= {private["id"], public["id"]}
    assert any(public["content"] in messages[-1]["content"] for messages in sent)
    assert "山核桃" not in str(sent)


@pytest.mark.parametrize("existing", [False, True])
def test_secret_update_preserves_foreign_file_created_during_write(tmp_path, monkeypatch, existing):
    import os
    from core.secrets import SecretError, SecretStore

    store = SecretStore(tmp_path / "config.env", use_keyring=False)
    if existing:
        store.set("first", "original")
    foreign = b"THIRD_PARTY_TOKEN=preserve\n"
    replacement = tmp_path / "foreign.env"
    replacement.write_bytes(foreign)
    fsync = os.fsync

    def replace_during_flush(fd):
        fsync(fd)
        replacement.replace(store.secrets_file)

    monkeypatch.setattr(os, "fsync", replace_during_flush)
    with pytest.raises(SecretError):
        store.set("second", "new-value")
    assert store.secrets_file.read_bytes() == foreign


def test_reclassifying_edit_checks_unchanged_fields_and_old_allergy_category(core):
    from abs_lab.privacy import shareable_memory

    mem, = core.handle_message("记住我喜欢烹饪").saved
    core.store.execute("UPDATE memories SET title=? WHERE id=?", ("我的复诊安排", mem["id"]))
    changed = core.memory.update(mem, content="周二下午")
    assert changed["sensitivity"] == "sensitive"
    assert not core.memory.vault.path_for(mem).exists()
    stale = {**changed, "sensitivity": "normal", "title": "核桃", "category": "allergy", "content": "核桃"}
    assert not shareable_memory(stale, False)
    assert shareable_memory(stale, True)
