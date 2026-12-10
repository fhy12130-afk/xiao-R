import pytest
from datetime import datetime, time, timezone

from plugins.notify.sender import GENERIC, NotificationSender
from core.plugins import load_manifest
from core.plugins import GrantStore, PluginHost
import sqlite3


def test_sensitive_notification_never_contains_body():
    delivered = []
    sender = NotificationSender(delivered.append)
    item = sender.send("身份证号码 123", sensitive=True, now=datetime(2026, 10, 8, 12, tzinfo=timezone.utc))
    assert item and item.body == GENERIC and "123" not in item.body
    assert delivered == [item]


def test_quiet_notifications_merge_after_quiet_hours():
    delivered = []
    sender = NotificationSender(delivered.append, quiet_start=time(22), quiet_end=time(8))
    quiet = datetime(2026, 10, 8, 23, tzinfo=timezone.utc)
    assert sender.send("普通一", now=quiet) is None
    assert sender.send("普通二", sensitive=True, now=quiet) is None
    assert sender.pending_count == 2
    item = sender.flush(now=datetime(2026, 10, 9, 9, tzinfo=timezone.utc))
    assert item and item.count == 2 and item.body == GENERIC and sender.pending_count == 0


def test_notify_manifest_is_low_risk_and_local():
    manifest = load_manifest("plugins/notify/plugin.toml")
    assert manifest.runtime["type"] == "stdio"
    assert manifest.tools[0].category == "notify.user"


def test_notify_stdio_runner_redacts_through_plugin_host():
    manifest = load_manifest("plugins/notify/plugin.toml")
    grants = GrantStore(sqlite3.connect(":memory:"))
    grants.grant(manifest)
    host = PluginHost(grants)
    host.install("plugins/notify")
    host.start(manifest.id)
    result = host.call(manifest.id, "notify.user", {"body": "secret", "sensitive": True})
    host.stop(manifest.id)
    assert result == {"status": "not_configured", "sensitive": True}


def test_stdio_runner_uses_local_time_for_configured_delivery(monkeypatch):
    import io
    import json
    from plugins.notify import runner

    class QuietNight(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 10, 8, 23, 30).astimezone()

    sender = NotificationSender(lambda item: pytest.fail("quiet delivery"))
    request = json.dumps({"tool": "notify.user", "arguments": {"body": "message"}})
    output = io.StringIO()
    monkeypatch.setattr(runner, "datetime", QuietNight)
    monkeypatch.setattr(runner, "NotificationSender", lambda: sender)
    monkeypatch.setattr(runner.sys, "stdin", io.StringIO(request + "\n"))
    monkeypatch.setattr(runner.sys, "stdout", output)
    runner.main()
    assert json.loads(output.getvalue())["status"] == "queued"
    assert sender.pending_count == 1
