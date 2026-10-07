"""模型接入的健壮性。假服务器按脚本返回，模拟真实中转上遇到过的情况：
Claude 把 JSON 包在 ```json 里、模型自造类别、429 限流、不接受 temperature 参数。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from abs_lab.config import Settings
from abs_lab.core import Core
from abs_lab.llm import parse_json

PROMISE = {"items": [{"text": "我答应小王周五前把报告发给他", "kind": "commitment", "category": "i_promised",
                      "title": "给小王发报告", "explicit": False}]}


class Relay(BaseHTTPRequestHandler):
    script: list = []  # 每个请求依次取一个 (状态码, 回复内容)，取完后重复最后一个
    seen: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        Relay.seen.append(body)
        status, content = Relay.script.pop(0) if len(Relay.script) > 1 else Relay.script[0]
        if status == 400 and "temperature" not in body:
            status, content = 200, Relay.script[0][1] if Relay.script else content
        payload = {"choices": [{"message": {"content": content}}]} if status == 200 else {"error": {"message": "x"}}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def relay_core(tmp_path, clock):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Relay.seen = []
    s = Settings(data_dir=tmp_path, llm_base_url=f"http://127.0.0.1:{server.server_port}",
                 llm_api_key="sk-test-secret-123456", llm_model="fake")
    yield Core(s, clock)
    server.shutdown()


def calls(core):
    return [r["detail"] for r in core.store.all("SELECT * FROM audit_log WHERE event = 'llm.call' ORDER BY id")]


def test_parse_json_handles_code_fence():
    assert parse_json('```json\n{"items": []}\n```') == {"items": []}
    assert parse_json('好的：{"items": [1]} 以上') == {"items": [1]}
    assert parse_json("没有 JSON") is None


def test_fenced_json_from_claude_is_used(relay_core):
    Relay.script = [(200, "```json\n" + json.dumps(PROMISE, ensure_ascii=False) + "\n```")]
    turn = relay_core.handle_message("我答应小王周五前把报告发给他")
    assert turn.proposed[0]["title"] == "给小王发报告"  # 来自模型，说明解析成功
    assert calls(relay_core)[-1]["outcome"] == "ok"


def test_invented_categories_fall_back_to_rules(relay_core):
    bad = {"items": [{"text": "我答应小王周五前把报告发给他", "kind": "commitment", "category": "工作"}]}
    Relay.script = [(200, json.dumps(bad, ensure_ascii=False))]
    turn = relay_core.handle_message("我答应小王周五前把报告发给他")
    assert turn.proposed[0]["category"] == "i_promised"  # 规则接手，承诺没有丢
    assert calls(relay_core)[-1]["outcome"] == "schema_error"


def test_rules_fill_in_what_model_missed(relay_core):
    Relay.script = [(200, '{"items": []}')]
    turn = relay_core.handle_message("记得明天提醒我给房东转房租")
    assert turn.saved and turn.saved[0]["category"] == "reminder"


def test_retry_on_429_then_succeed(relay_core):
    Relay.script = [(429, ""), (200, json.dumps(PROMISE, ensure_ascii=False))]
    turn = relay_core.handle_message("我答应小王周五前把报告发给他")
    assert turn.proposed[0]["title"] == "给小王发报告" and len(Relay.seen) == 2


def test_unsupported_params_are_dropped(relay_core):
    Relay.script = [(400, ""), (200, json.dumps(PROMISE, ensure_ascii=False))]
    relay_core.handle_message("我答应小王周五前把报告发给他")
    assert "temperature" in Relay.seen[0] and "temperature" not in Relay.seen[1]


def test_errors_never_leak_key_or_content(relay_core):
    Relay.script = [(500, "")]
    relay_core.handle_message("我答应小王周五前把报告发给他")
    assert "sk-test-secret" not in relay_core.llm.last_error
    log = json.dumps(relay_core.store.all("SELECT * FROM audit_log"), ensure_ascii=False)
    assert "sk-test-secret" not in log and "报告" not in log and calls(relay_core)[-1]["outcome"] == "http_500"


def test_personal_question_without_memory_is_not_sent_for_generic_answer(relay_core):
    Relay.script = [(200, "你答应过小李帮他搬家。")]
    reply = relay_core.handle_message("我答应过小李什么？").reply
    assert "搬家" not in reply and Relay.seen == []


def test_config_file_and_env_precedence(tmp_path, monkeypatch):
    cfg = tmp_path / "config.env"
    cfg.write_text("# 注释\nABS_LLM_MODEL=from-file\nexport ABS_LLM_BASE_URL='https://x.example/v1'\n", encoding="utf-8")
    monkeypatch.setenv("ABS_CONFIG_FILE", str(cfg))
    s = Settings(data_dir=tmp_path)
    assert (s.llm_model, s.llm_base_url) == ("from-file", "https://x.example/v1")
    monkeypatch.setenv("ABS_LLM_MODEL", "from-env")
    assert Settings(data_dir=tmp_path).llm_model == "from-env"


def test_who_from_model_only_if_in_text(relay_core):
    item = {"text": "陈默是我本科室友", "kind": "fact", "category": "person_info", "who": "陈默"}
    Relay.script = [(200, json.dumps({"items": [item]}, ensure_ascii=False))]
    assert relay_core.handle_message("陈默是我本科室友").proposed[0]["counterpart"] == "陈默"
    item["who"] = "王五"  # 原文里没有这个名字：不接受
    Relay.script = [(200, json.dumps({"items": [item]}, ensure_ascii=False))]
    assert relay_core.handle_message("陈默是我本科室友").proposed[0]["counterpart"] != "王五"


def test_short_span_gets_person_and_time_from_rules(relay_core):
    item = {"text": "把实验数据发给她", "kind": "commitment", "category": "entrusted", "title": "发实验数据"}
    Relay.script = [(200, json.dumps({"items": [item]}, ensure_ascii=False))]
    mem = relay_core.handle_message("导师让我下周一之前把实验数据发给她").proposed[0]
    assert mem["counterpart"] == "导师" and mem["due_at"].startswith("2026-10-12")
