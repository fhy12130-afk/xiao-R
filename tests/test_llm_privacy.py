"""用一个假的 OpenAI 兼容服务器测试模型接入：协议、回退，以及隐私——敏感内容根本不发出去。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from abs_lab.config import Settings
from abs_lab.core import Core

MODE = {"extract": "ok", "answer": "ok"}


class FakeLLM(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        FakeLLM.seen.append(body)
        user = body["messages"][-1]["content"]
        if body.get("response_format"):
            content = "{broken" if MODE["extract"] == "broken" else json.dumps({"items": [
                {"text": "答应小王周五前把报告发给他", "kind": "commitment", "category": "i_promised",
                 "title": "给小王发报告", "explicit": False}]} if "小王" in user else {"items": []}, ensure_ascii=False)
        else:
            content = "你答应小王周五前发报告（#99）。" if MODE["answer"] == "bad_cite" else "你答应小王周五前发报告（#1）。"
        data = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def llm_core(tmp_path, clock):
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeLLM.seen = []
    MODE.update(extract="ok", answer="ok")
    s = Settings(data_dir=tmp_path, llm_base_url=f"http://127.0.0.1:{server.server_port}",
                 llm_api_key="test-key", llm_model="fake")
    yield Core(s, clock)
    server.shutdown()


def sent_text():
    return json.dumps(FakeLLM.seen, ensure_ascii=False)


def test_llm_category_with_local_time(llm_core):
    turn = llm_core.handle_message("我答应小王周五前把报告发给他")
    mem = turn.proposed[0]
    assert mem["title"] == "给小王发报告"  # 标题来自模型
    assert mem["due_at"] == "2026-10-09T15:59:00Z"  # 时间由本地规则算：周五 23:59（北京时间）


def test_sensitive_text_never_leaves_the_machine(llm_core):
    llm_core.handle_message("我对芝麻过敏")
    llm_core.handle_message("好")
    llm_core.handle_message("我对芝麻过敏吗？")
    llm_core.handle_message("我的银行卡密码是123456")
    llm_core.handle_message("帮我点个外卖")
    assert "芝麻" not in sent_text() and "123456" not in sent_text()
    assert "芝麻" in llm_core.handle_message("帮我点个外卖").reply  # 本地仍然会提醒


def test_broken_json_falls_back_to_rules(llm_core):
    MODE["extract"] = "broken"
    turn = llm_core.handle_message("我答应小王周五前把报告发给他")
    assert turn.proposed and turn.proposed[0]["category"] == "i_promised"


def test_answer_with_unknown_citation_is_discarded(llm_core):
    llm_core.handle_message("我答应小王周五前把报告发给他")
    llm_core.handle_message("好")
    MODE["answer"] = "bad_cite"
    reply = llm_core.handle_message("我答应过小王什么？").reply
    assert "#99" not in reply and "根据你之前告诉我的" in reply


def test_share_sensitive_switch(llm_core):
    llm_core.handle_message("/云端敏感 开")
    llm_core.handle_message("我对芝麻过敏")
    assert "芝麻" in sent_text()  # 用户明确打开开关后才会发
