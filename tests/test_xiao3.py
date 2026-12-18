"""Comprehensive unit, security & fault-injection tests for xiao3 and hf-fast-fetch."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
XIAO3_CORE = REPO / "xiaor-cluster" / "xiao3" / "xiao3_core.py"
ROUTER_CORE_DIR = REPO / "xiaor-cluster" / "router-core"
HF_FETCH = Path.home() / ".local" / "bin" / "hf-fast-fetch.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
    mode = "reasoning_field"
    require_auth = False
    resp_model = "qwen4-35b-a3b-uncensored"
    received_payloads: list[dict] = []
    received_auth: list[str] = []

    def log_message(self, *_args):
        return

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        if self.path == "/v1/models":
            if type(self).require_auth and not self.headers.get("Authorization"):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[]}')
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).received_payloads.append(body)
        type(self).received_auth.append(self.headers.get("Authorization", ""))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()

        m = type(self).mode
        if m == "inline_think":
            chunks = [
                {"choices": [{"delta": {"content": "<thi"}}]},
                {"choices": [{"delta": {"content": "nk>内部推理</thi"}}]},
                {"choices": [{"delta": {"content": "nk>最终答案。"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 18, "completion_tokens": 9}},
            ]
        elif m == "mixed_reasoning_and_inline_think":
            chunks = [
                {"choices": [{"delta": {"reasoning_content": "第一段推理"}}]},
                {"choices": [{"delta": {"content": "<think>第二段"}}]},
                {"choices": [{"delta": {"content": "推理</think>甲"}}]},
                {"choices": [{"delta": {"content": "乙"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 10}},
            ]
        elif m == "reasoning_only":
            chunks = [
                {"choices": [{"delta": {"reasoning_content": "只思考不说话"}, "finish_reason": "length"}]},
            ]
        elif m == "unclosed_think":
            chunks = [
                {"choices": [{"delta": {"content": "<think>没闭合"}, "finish_reason": "length"}]},
            ]
        elif m == "error_event":
            chunks = [
                {"error": {"message": "context exceeded"}},
            ]
        elif m == "early_eof":
            # Emit partial text without finish_reason or [DONE]
            c = {"choices": [{"delta": {"content": "半截话"}}]}
            self.wfile.write(("data: " + json.dumps(c, ensure_ascii=False) + "\n\n").encode("utf-8"))
            return
        elif m == "empty_stream":
            self.wfile.write(b"data: [DONE]\n\n")
            return
        elif m == "finish_error":
            chunks = [{"model": type(self).resp_model, "choices": [{"delta": {"content": "半句"}, "finish_reason": "error"}]}]
        elif m == "finish_length":
            chunks = [{"model": type(self).resp_model, "choices": [{"delta": {"content": "截断"}, "finish_reason": "length"}]}]
        elif m == "corrupt_json_then_stop":
            self.wfile.write(b"data: {not-json}\n\n")
            chunks = [{"model": type(self).resp_model, "choices": [{"delta": {"content": "正常"}, "finish_reason": "stop"}]}]
        elif m == "wrong_model":
            chunks = [{"model": "some-other-model", "choices": [{"delta": {"content": "答复"}, "finish_reason": "stop"}]}]
        elif m == "missing_model":
            chunks = [{"choices": [{"delta": {"content": "答复"}, "finish_reason": "stop"}]}]
        elif m == "substring_model":
            chunks = [{"model": "qwen4", "choices": [{"delta": {"content": "答复"}, "finish_reason": "stop"}]}]
        elif m == "suffixed_model":
            chunks = [{"model": "qwen4-35b-a3b-uncensored-old", "choices": [{"delta": {"content": "答复"}, "finish_reason": "stop"}]}]
        elif m == "cross_frame_model_change":
            chunks = [
                {"model": type(self).resp_model, "choices": [{"delta": {"content": "前半"}}]},
                {"model": "other-model", "choices": [{"delta": {"content": "后半"}, "finish_reason": "stop"}]},
            ]
        else:
            chunks = [
                {"model": type(self).resp_model, "choices": [{"delta": {"reasoning_content": "先思考一下"}}]},
                {"model": type(self).resp_model, "choices": [{"delta": {"content": "我是小3，"}}]},
                {"model": type(self).resp_model, "choices": [{"delta": {"content": f"收到 {len(body.get('messages', []))} 条消息。"}, "finish_reason": "stop"}]},
                {"choices": [], "usage": {"prompt_tokens": 25, "completion_tokens": 11}},
            ]
        for c in chunks:
            self.wfile.write(("data: " + json.dumps(c, ensure_ascii=False) + "\n\n").encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture()
def mock_openai():
    _MockOpenAIHandler.received_payloads = []
    _MockOpenAIHandler.received_auth = []
    _MockOpenAIHandler.mode = "reasoning_field"
    _MockOpenAIHandler.require_auth = False
    _MockOpenAIHandler.resp_model = "qwen4-35b-a3b-uncensored"
    srv = http.server.HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", _MockOpenAIHandler
    finally:
        srv.shutdown()
        srv.server_close()


def test_think_tag_splitter_exhaustive_3way_splits():
    """Exhaustive 3-way split verification (P0-08): 0/136 reordering or tag leaks."""
    mod = _load_module("xiao3_splitter_mod", XIAO3_CORE)
    sample = "<think>思</think>甲乙"
    n = len(sample)
    checked = 0
    for i in range(n + 1):
        for j in range(i, n + 1):
            parts = [sample[:i], sample[i:j], sample[j:]]
            sp = mod.ThinkTagStreamSplitter()
            think_out, text_out = [], []
            for p in parts:
                for k, v in sp.feed(p):
                    (think_out if k == "thinking" else text_out).append(v)
            for k, v in sp.flush():
                (think_out if k == "thinking" else text_out).append(v)
            assert not sp.in_think
            assert "".join(think_out) == "思", f"split={parts} think={think_out}"
            assert "".join(text_out) == "甲乙", f"split={parts} text={text_out}"
            checked += 1
    assert checked == (n + 1) * (n + 2) // 2


def test_xiao3_mac_streaming_resume_and_fork(tmp_path: Path, mock_openai):
    base_url, handler = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url, XIAO3_API_KEY="secret-k")

    r1 = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac"],
        input="你好小3\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    events = [json.loads(ln) for ln in r1.stdout.strip().splitlines()]
    sid = events[0]["session_id"]
    assert handler.received_auth[-1] == "Bearer secret-k"
    assert events[-1]["is_error"] is False
    assert "收到 2 条消息" in events[-1]["result"]

    r2 = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", sid],
        input="第二轮\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    ev2 = [json.loads(ln) for ln in r2.stdout.strip().splitlines()]
    assert "收到 4 条消息" in ev2[-1]["result"]

    # Fork creates brand new UUID with inherited history, leaving original session untouched
    r3 = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", sid, "--fork"],
        input="分叉分支\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    ev3 = [json.loads(ln) for ln in r3.stdout.strip().splitlines()]
    fork_sid = ev3[0]["session_id"]
    assert fork_sid != sid
    assert "收到 6 条消息" in ev3[-1]["result"]


def test_xiao3_mixed_reasoning_and_inline_think(tmp_path: Path, mock_openai):
    base_url, handler = mock_openai
    handler.mode = "mixed_reasoning_and_inline_think"
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)

    r = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac"],
        input="混合推理测试\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    events = [json.loads(ln) for ln in r.stdout.strip().splitlines()]
    asst = [e for e in events if e.get("type") == "assistant"][-1]
    blocks = asst["message"]["content"]
    assert blocks[0] == {"type": "thinking", "thinking": "第一段推理第二段推理"}
    assert blocks[1] == {"type": "text", "text": "甲乙"}


@pytest.mark.parametrize(
    "bad_mode",
    [
        "reasoning_only",
        "unclosed_think",
        "error_event",
        "early_eof",
        "empty_stream",
        "finish_error",
        "finish_length",
        "corrupt_json_then_stop",
        "wrong_model",
        "missing_model",
        "substring_model",
        "suffixed_model",
        "cross_frame_model_change",
    ],
)
def test_xiao3_probe_rejects_broken_streams(tmp_path: Path, mock_openai, bad_mode: str):
    """P0-08, P0-09 & R2-P0-03: broken/incomplete/error/corrupt/wrong-model SSE MUST fail probe with rc != 0."""
    base_url, handler = mock_openai
    handler.mode = bad_mode
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)

    r = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "probe"],
        text=True,
        capture_output=True,
        env=env,
    )
    assert r.returncode != 0
    payload = json.loads(r.stdout.strip())
    assert payload["ok"] is False


def test_xiao3_probe_enforces_401_negative_auth(tmp_path: Path, mock_openai):
    """R2-P0-06: when api_key is configured, probe MUST fail if server allows unauthenticated /v1/models."""
    base_url, handler = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url, XIAO3_API_KEY="secret-k-1234567890")

    # Server NOT enforcing auth -> probe MUST fail
    handler.require_auth = False
    r_fail = subprocess.run([sys.executable, str(XIAO3_CORE), "probe"], text=True, capture_output=True, env=env)
    assert r_fail.returncode != 0
    assert json.loads(r_fail.stdout.strip())["ok"] is False

    # Server enforcing 401 -> probe MUST pass and report auth_enforced=True
    handler.require_auth = True
    r_ok = subprocess.run([sys.executable, str(XIAO3_CORE), "probe"], text=True, capture_output=True, env=env)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    d = json.loads(r_ok.stdout.strip())
    assert d["ok"] is True and d["auth_enforced"] is True and d["finish_reason"] == "stop"


def test_xiao3_fork_missing_source_and_oversized_input_rejected(tmp_path: Path, mock_openai):
    """R2-P1-12 & R2-P1-13: fork on nonexistent session fails; fixed input > ctx_window fails cleanly."""
    base_url, _ = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)
    r_fork = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", "11111111-2222-3333-4444-555555555555", "--fork"],
        input="hi\n", text=True, capture_output=True, env=env,
    )
    assert r_fork.returncode != 0
    assert "不存在" in r_fork.stdout

    # Oversized fixed user input (> 32768 tokens)
    r_big = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac"],
        input=("超" * 33000) + "\n", text=True, capture_output=True, env=env,
    )
    assert r_big.returncode != 0
    assert "超过单槽上下文上限" in r_big.stdout


def test_xiao3_sid_path_traversal_blocked(tmp_path: Path, mock_openai):
    """P0-07: absolute or ../ SIDs must be rejected before any read/write or control command."""
    base_url, _ = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)
    for bad_sid in ["../../etc/passwd", "/tmp/evil-session", "../escape"]:
        r = subprocess.run(
            [sys.executable, str(XIAO3_CORE), "mac", "--resume", bad_sid],
            input="/help\n",
            text=True,
            capture_output=True,
            env=env,
        )
        assert r.returncode != 0
        out = json.loads(r.stdout.strip())
        assert out["is_error"] is True
        assert "非法会话 ID" in out["result"]


def test_xiao3_control_commands_no_false_positives(tmp_path: Path, mock_openai):
    """P1-13: normal Chinese questions starting with 启动/思考/状态 must go to the model."""
    base_url, handler = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)
    for q in ["启动失败怎么排查", "思考题怎么做", "状态不好怎么办", "启动 invalid_mode"]:
        r = subprocess.run(
            [sys.executable, str(XIAO3_CORE), "wechat", q],
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        assert "我是小3" in r.stdout
    assert len(handler.received_payloads) == 4


def test_xiao3_vision_sandbox_and_magic_validation(tmp_path: Path, mock_openai):
    """P1-14: enforce upload allowlist, reject symlinks and fake image headers."""
    base_url, handler = mock_openai
    allowed_dir = tmp_path / "uploads"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    good_img = allowed_dir / "ok.png"
    good_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    outside_img = outside_dir / "secret.png"
    outside_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    sym_img = allowed_dir / "link.png"
    sym_img.symlink_to(outside_img)
    fake_img = allowed_dir / "fake.png"
    fake_img.write_bytes(b"NOT_A_REAL_PNG_FILE")

    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url)

    # Valid image inside uploads/ succeeds
    r_ok = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--images", str(good_img)],
        input="看看图\n",
        text=True,
        capture_output=True,
        env=env,
    )
    assert r_ok.returncode == 0
    assert any(b.get("type") == "image_url" for b in handler.received_payloads[-1]["messages"][-1]["content"])

    # Outside path, symlink, and fake magic bytes must all be rejected
    for bad in [outside_img, sym_img, fake_img]:
        r_bad = subprocess.run(
            [sys.executable, str(XIAO3_CORE), "mac", "--images", str(bad)],
            input="看看图\n",
            text=True,
            capture_output=True,
            env=env,
        )
        assert r_bad.returncode != 0


def test_router_core_xiao3_routing_matrix(tmp_path: Path, monkeypatch):
    """P2-03 & routing matrix: sticky xiao3 mode forwards bare commands like 帮助 to xiao3 while preserving /router /小r /who."""
    monkeypatch.setenv("XIAOR_HOME", str(tmp_path))
    monkeypatch.setenv("XIAOR_STATE_DIR", str(tmp_path / "state"))
    sys.path.insert(0, str(ROUTER_CORE_DIR))
    try:
        rc = _load_module("router_core_xiao3_test2", ROUTER_CORE_DIR / "router_core.py")
        calls: list[str] = []
        monkeypatch.setattr(rc, "xiao3_chat", lambda msg: (calls.append(msg) or f"X3:{msg}"))
        c = sqlite3.connect(":memory:")
        c.execute("create table settings(k text primary key, v text)")

        assert rc._handle_message(c, "s1", "/小3 测试消息", "wechat") == "X3:测试消息"
        assert rc._handle_message(c, "s1", "小3：你好呀", "wechat") == "X3:你好呀"
        assert rc._handle_message(c, "s1", "小3 帮我算个东西", "wechat") == "X3:帮我算个东西"

        sw = rc._handle_message(c, "s1", "/小3", "wechat")
        assert "已切换到 小3" in sw
        assert "xiao3" in rc._handle_message(c, "s1", "/who", "wechat")
        # Bare "帮助" in sticky xiao3 mode goes to xiao3, NOT Router HELP
        assert rc._handle_message(c, "s1", "帮助", "wechat") == "X3:帮助"
        assert rc._handle_message(c, "s1", "普通续聊消息", "wechat") == "X3:普通续聊消息"

        back = rc._handle_message(c, "s1", "/小r", "wechat")
        assert "切回小r" in back
        assert calls == ["测试消息", "你好呀", "帮我算个东西", "帮助", "普通续聊消息"]
    finally:
        if str(ROUTER_CORE_DIR) in sys.path:
            sys.path.remove(str(ROUTER_CORE_DIR))


@pytest.mark.skipif(not HF_FETCH.is_file(), reason="hf-fast-fetch.py not installed on host")
def test_hf_fast_fetch_chunked_corrupt_recovery_and_200_fallback(tmp_path: Path):
    """P1-01 & P1-02 fault injection: 206 chunked + corrupt chunk self-repair + HTTP 200 single-stream fallback."""
    blob = os.urandom(9 * 1024 * 1024 + 123)  # > 2 * 4 MiB chunks -> triggers chunked mode
    want_sha = hashlib.sha256(blob).hexdigest()
    state = {"ignore_range": False}

    class _RangeHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and not state["ignore_range"]:
                m = re.match(r"^bytes=(\d+)-(\d+)$", rng)
                assert m
                s, e = int(m.group(1)), int(m.group(2))
                part = blob[s : e + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(blob)}")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{port}/model.bin"
        out1 = tmp_path / "model1.bin"
        # Seed a corrupted .downloading + .state.json where chunk 0 is tampered on disk -> must auto-repair!
        tmp1 = tmp_path / "model1.bin.downloading"
        st1 = tmp_path / "model1.bin.state.json"
        chunk_sz = 4 * 1024 * 1024
        corrupted = bytearray(blob)
        corrupted[10] ^= 0xFF
        tmp1.write_bytes(bytes(corrupted))
        done_map = {}
        for i in range((len(blob) + chunk_sz - 1) // chunk_sz):
            s = i * chunk_sz
            e = min(len(blob), s + chunk_sz)
            done_map[str(i)] = hashlib.sha256(blob[s:e]).hexdigest()
        st1.write_text(json.dumps({"url": url, "total_size": len(blob), "chunk_size": chunk_sz, "done_sha256": done_map}))

        r1 = subprocess.run(
            [sys.executable, str(HF_FETCH), "--url", url, "--output", str(out1),
             "--size", str(len(blob)), "--sha256", want_sha, "--workers", "3", "--chunk-mb", "4", "--proxy", ""],
            capture_output=True, text=True,
        )
        assert r1.returncode == 0, r1.stdout + r1.stderr
        assert hashlib.sha256(out1.read_bytes()).hexdigest() == want_sha
        assert "Invalidated 1 corrupted chunk" in r1.stdout

        # Test HTTP 200 Range-ignore fallback to single-stream
        state["ignore_range"] = True
        out2 = tmp_path / "model2.bin"
        r2 = subprocess.run(
            [sys.executable, str(HF_FETCH), "--url", url, "--output", str(out2),
             "--size", str(len(blob)), "--sha256", want_sha, "--workers", "3", "--chunk-mb", "4", "--proxy", ""],
            capture_output=True, text=True,
        )
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert hashlib.sha256(out2.read_bytes()).hexdigest() == want_sha
    finally:
        srv.shutdown()
        srv.server_close()


def test_xiao3_injects_current_time_and_history_timestamps(tmp_path: Path, mock_openai):
    """验证小3 在 mac 与 wechat 模式下均注入当前时间，且仅历史 user 消息带 [MM-DD HH:MM] 前缀。"""
    base_url, handler = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url, XIAO3_TZ="Asia/Shanghai")

    # 1) mac 模式第一轮与续聊第二轮
    r1 = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac"],
        input="第一轮你好\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    ev1 = [json.loads(ln) for ln in r1.stdout.strip().splitlines()]
    sid = ev1[0]["session_id"]
    msgs1 = handler.received_payloads[-1]["messages"]
    assert msgs1[0]["role"] == "system"
    assert "当前时间：" in msgs1[0]["content"]
    assert "CST" in msgs1[0]["content"]
    assert msgs1[1] == {"role": "user", "content": "第一轮你好"}

    subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", sid],
        input="第二轮追问\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    msgs2 = handler.received_payloads[-1]["messages"]
    assert len(msgs2) == 4
    assert re.match(r"^\[\d{2}-\d{2} \d{2}:\d{2}\] 第一轮你好$", msgs2[1]["content"])
    assert not msgs2[2]["content"].startswith("[")
    assert msgs2[3] == {"role": "user", "content": "第二轮追问"}

    # 2) wechat 模式同样注入当前时间
    subprocess.run(
        [sys.executable, str(XIAO3_CORE), "wechat", "微信问几点"],
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    msgs_wx = handler.received_payloads[-1]["messages"]
    assert msgs_wx[0]["role"] == "system" and "当前时间：" in msgs_wx[0]["content"]
    assert msgs_wx[-1] == {"role": "user", "content": "微信问几点"}


def test_xiao3_unicode_line_separators_and_remote_clock_skew_guard(tmp_path: Path, mock_openai, monkeypatch):
    """P1-6 & P1-7:
    1) 含 U+2028/U+2029/U+0085 特殊分隔符的消息在续聊与 --fork 后完整保留正文与时间戳；
    2) 工位 started_at 异常超前 1 小时时，_safe_remote_started_ts 忽略该远端时间以防阻断空闲回收。
    """
    import time as _time

    base_url, handler = mock_openai
    env = dict(os.environ, XIAO3_DIR=str(tmp_path), XIAO3_BASE_URL=base_url, XIAO3_TZ="Asia/Shanghai")

    tricky = "第一段\u2028第二段\u2029第三段\u0085尾段"
    r1 = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac"],
        input=tricky + "\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    sid = [json.loads(ln) for ln in r1.stdout.strip().splitlines()][0]["session_id"]

    # 续聊必须完整读回含 U+2028/U+2029/U+0085 的历史 user 消息
    subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", sid],
        input="续聊确认\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    msgs2 = handler.received_payloads[-1]["messages"]
    assert len(msgs2) == 4
    assert tricky in msgs2[1]["content"] and re.match(r"^\[\d{2}-\d{2} \d{2}:\d{2}\] ", msgs2[1]["content"])

    # fork 也必须保留该历史条目不丢行
    r_fork = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "mac", "--resume", sid, "--fork"],
        input="分叉确认\n",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert r_fork.returncode == 0
    msgs_fork = handler.received_payloads[-1]["messages"]
    assert len(msgs_fork) == 6
    assert tricky in msgs_fork[1]["content"]

    # P1-7: 远端 started_at 超前 1 小时被钳制忽略，正常过去时间正常采信
    mod = _load_module("xiao3_skew_mod", XIAO3_CORE)
    now = _time.time()
    from datetime import datetime, timezone
    future_iso = datetime.fromtimestamp(now + 3600, tz=timezone.utc).isoformat()
    past_iso = datetime.fromtimestamp(now - 600, tz=timezone.utc).isoformat()
    ts_f, skew_f = mod._safe_remote_started_ts(future_iso, now)
    assert ts_f == 0.0 and skew_f is True
    ts_p, skew_p = mod._safe_remote_started_ts(past_iso, now)
    assert abs(ts_p - (now - 600)) < 2.0 and skew_p is False


def test_xiao3_idle_reap_skew_guard_user_ts_env_and_cross_year_wakeup(tmp_path: Path, mock_openai, monkeypatch):
    """P1-B, P1-C, P2-A:
    1) cmd_idle_reap() 遇到旧 last_activity_ts (1h前) + 时钟超前 1h 的新实例：首次巡检记录观察时间判 keep（绝不误停），35 分钟后再巡检同一实例判 would_stop（绝不漏收）；
    2) XIAO3_USER_TS 跨进程透传并准确落盘为 user 消息时间戳；
    3) 冷启动跨年（2026-12-31 -> 2027-01-01）唤醒后刷新 system 时间与历史跨年前缀。
    """
    import time as _time
    from datetime import datetime, timezone
    from contextlib import contextmanager

    base_url, handler = mock_openai
    mod = _load_module("xiao3_reap_e2e_mod", XIAO3_CORE)
    monkeypatch.setattr(mod, "XIAO3_DIR", tmp_path)
    monkeypatch.setattr(mod, "CFG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(mod, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(mod, "STATE_LOCK_PATH", tmp_path / ".state.lock")
    monkeypatch.setattr(mod, "LIFECYCLE_LOCK_PATH", tmp_path / ".lifecycle.lock")
    monkeypatch.setattr(mod, "LOCKS_DIR", tmp_path / ".locks")
    monkeypatch.setattr(mod, "CTX_DIR", tmp_path / "ctx" / "claude")
    monkeypatch.setattr(mod, "PERSONA_PATH", tmp_path / "ctx" / "claude" / "CLAUDE.md")
    monkeypatch.setattr(mod, "SESSION_DIR", tmp_path / "ctx" / "claude" / "projects" / "-data-agents-xiao3")
    monkeypatch.setattr(mod, "LOGS_DIR", tmp_path / "logs")

    # 1) P1-2: 同一实例远端 started_at 超前 1920s，验证跨越 120s 阈值时（1800s 后落入容差内）空闲计时绝不归零
    t0 = 1800000000.0
    (tmp_path / "config.json").write_text(
        json.dumps({"base_url": base_url, "idle_shutdown_minutes": 30, "gpu_yield_on_idle": False}),
        encoding="utf-8",
    )
    # 模拟 1 小时前旧实例留下的 last_activity_ts
    mod.update_state(lambda s: s.__setitem__("last_activity_ts", t0 - 3600.0))
    future_started = datetime.fromtimestamp(t0 + 1920.0, tz=timezone.utc).isoformat()
    fake_dell = {"ok": True, "pid": 4242, "mode": "gpu-hybrid", "started_at": future_started, "external_gpu_compute_apps": []}
    monkeypatch.setattr(mod, "_check_slots_busy", lambda *_a, **_kw: (False, "idle"))
    monkeypatch.setattr(mod, "_query_dell_status", lambda *_a, **_kw: (0, fake_dell, ""))
    monkeypatch.setattr(mod.time, "time", lambda: t0)

    import io
    buf1 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf1)
    rc1 = mod.cmd_idle_reap([])
    assert rc1 == 0
    res1 = json.loads(buf1.getvalue().strip())
    assert res1["action"] == "keep" and res1["clock_skew_ignored"] is True

    # 1799s 后仍 keep
    monkeypatch.setattr(mod.time, "time", lambda: t0 + 1799.0)
    buf1b = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf1b)
    assert mod.cmd_idle_reap(["--dry-run"]) == 0
    res1b = json.loads(buf1b.getvalue().strip())
    assert res1b["action"] == "keep" and res1b["idle_sec"] == 1799.0 and res1b["clock_skew_ignored"] is True

    # 1800s 后（此时 started_at 仅超前 120s，刚好落入容差边界）：必须复用同一实例 skew_guard，准确触发 idle_timeout 而不归零！
    monkeypatch.setattr(mod.time, "time", lambda: t0 + 1800.0)
    buf2 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf2)
    rc2 = mod.cmd_idle_reap(["--dry-run"])
    assert rc2 == 0
    res2 = json.loads(buf2.getvalue().strip())
    assert res2["action"] == "would_stop" and res2["reason"] == "idle_timeout" and res2["idle_sec"] == 1800.0 and res2["clock_skew_ignored"] is True

    # 2) P1-C: 跨进程 XIAO3_USER_TS 透传（微信排队 10 分钟场景）
    queued_iso = "2026-12-16T09:50:00+00:00"
    env_q = dict(os.environ, XIAO3_DIR=str(tmp_path / "qtest"), XIAO3_BASE_URL=base_url, XIAO3_USER_TS=queued_iso)
    rq = subprocess.run(
        [sys.executable, str(XIAO3_CORE), "wechat", "排队十分钟的消息"],
        text=True, capture_output=True, env=env_q, check=True,
    )
    assert "我是小3" in rq.stdout
    q_sessions = list((tmp_path / "qtest" / "ctx" / "claude" / "projects" / "-data-agents-xiao3").glob("*.jsonl"))
    assert len(q_sessions) == 1
    q_entries = [json.loads(ln) for ln in q_sessions[0].read_text(encoding="utf-8").split("\n") if ln.strip()]
    assert q_entries[0]["type"] == "user" and q_entries[0]["timestamp"] == queued_iso

    # 3) P2-A: 跨年冷启动唤醒后刷新历史年份前缀与 system prompt
    sid_ny = "22222222-3333-4444-5555-666666666666"
    mod.SESSION_DIR.mkdir(parents=True, exist_ok=True)
    # 写入 2026-12-31 23:39 CST (15:39 UTC) 的历史记录
    mod.append_session_turn(
        sid_ny, "跨年前的问题", "跨年前的回答",
        user_timestamp="2026-12-31T15:39:00+00:00",
    )
    real_dt = datetime
    clock_state = {"now": real_dt(2026, 12, 31, 23, 59, 50, tzinfo=mod._get_tz())}

    class _FakeDatetime(real_dt):
        @classmethod
        def now(cls, tz=None):
            return clock_state["now"].astimezone(tz) if tz else clock_state["now"]

    @contextmanager
    def _fake_wakeup_crossing_new_year(*_a, **_kw):
        # 模拟唤醒耗时 20 秒，跨入 2027-01-01 00:00:10
        clock_state["now"] = real_dt(2027, 1, 1, 0, 0, 10, tzinfo=mod._get_tz())
        yield {"woke": True, "wake_elapsed": 20.0}

    monkeypatch.setattr(mod.datetime, "datetime", _FakeDatetime)
    monkeypatch.setattr(mod, "active_inference_guard", _fake_wakeup_crossing_new_year)
    monkeypatch.setattr(sys, "stdin", io.StringIO("新年好\n"))
    buf_ny = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf_ny)
    rc_ny = mod.cmd_mac(["--resume", sid_ny])
    assert rc_ny == 0
    sent_ny = handler.received_payloads[-1]["messages"]
    assert "2027-01-01 00:00:10" in sent_ny[0]["content"]
    assert sent_ny[1]["content"] == "[2026-12-31 23:39] 跨年前的问题"


def test_xiao3_remote_bind_args():
    import importlib.util

    spec = importlib.util.spec_from_file_location("xiao3_core_bind_test", XIAO3_CORE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    assert mod._remote_bind_args({"base_url": "http://198.51.100.10:18080/v1"}) == ["-BindHost 198.51.100.10"]
    assert mod._remote_bind_args({"bind_host": "198.51.100.20", "base_url": "http://198.51.100.10:19090/v1"}) == [
        "-BindHost 198.51.100.20", "-Port 19090"
    ]
    assert mod._remote_port_args({"base_url": "http://198.51.100.10:19090/v1"}) == ["-Port 19090"]
    assert mod._remote_port_args({"base_url": "http://198.51.100.10:18080/v1"}) == []
    assert mod._remote_bind_args({"bind_host": "bad;whoami"}) == []
    assert mod._remote_bind_args({"bind_host": "fe80::1"}) == []
