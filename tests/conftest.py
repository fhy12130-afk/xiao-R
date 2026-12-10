import socket
from http.client import HTTPConnection
from threading import Thread
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from abs_lab.clock import Clock
from abs_lab.config import Settings
from abs_lab.core import Core

TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path_factory):
    """开发机上的环境变量（模型 key、令牌、vault 路径）不能影响测试。"""
    for name in ("ABS_VAULT_DIR", "ABS_LLM_BASE_URL", "ABS_LLM_API_KEY", "ABS_LLM_MODEL", "ABS_API_TOKEN",
                 "ABS_OFFLINE", "ABS_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ABS_TOKENIZER", "bigram")
    monkeypatch.setenv("ABS_CONFIG_FILE", str(tmp_path_factory.mktemp("cfg") / "none.env"))  # 不读开发机的配置文件


@pytest.fixture
def clock():
    return Clock(fixed=datetime(2026, 10, 7, 20, 0, tzinfo=TZ))  # 周三 20:00


@pytest.fixture
def core(tmp_path, clock):
    return Core(Settings(data_dir=tmp_path, offline=True), clock)


def confirm(core, text):
    """说一句话并确认所有候选，返回最后一条记忆。"""
    core.handle_message(text)
    core.handle_message("好")
    return core.memory.list()[-1]


@pytest.fixture
def http_relay(monkeypatch):
    """Run real HTTP client/handler I/O locally, without binding a TCP port."""
    workers = []
    address = ("127.0.0.1", 8765)

    def serve(handler):
        def connect(connection):
            assert (connection.host, connection.port) == address
            client, server = socket.socketpair()
            client.settimeout(connection.timeout)
            connection.sock = client

            def handle_request():
                with server:
                    handler(server, address, None)

            worker = Thread(target=handle_request, daemon=True)
            workers.append(worker)
            worker.start()

        monkeypatch.setattr(HTTPConnection, "connect", connect)
        return f"http://{address[0]}:{address[1]}"

    yield serve
    for worker in workers:
        worker.join(timeout=2)
        assert not worker.is_alive()
