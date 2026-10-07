"""检查模型连接：python run.py llm-check。只发三句虚构的话，不发你的任何真实数据。"""
from __future__ import annotations

import time
from urllib.parse import urlparse

from .config import config_file

PROBE_MEMORY = [{"handle": 1, "category": "i_promised", "content": "我答应小王周五前把报告发给他",
                 "due_at": "2026-10-09T15:59:00Z"}]


def run(core) -> int:
    f = config_file()
    if f.exists() and f.stat().st_mode & 0o077:
        print(f"注意：{f} 的权限允许别人读取，建议执行 chmod 600 {f}")
    if not core.llm:
        print("没有配置模型（或设置了离线模式），程序会只用本地规则。")
        print(f"需要 ABS_LLM_BASE_URL、ABS_LLM_API_KEY、ABS_LLM_MODEL，写在环境变量或 {f} 里。")
        return 1
    s = core.settings
    print(f"模型：{s.llm_model} · 接口：{urlparse(s.llm_base_url).netloc} · key 已配置（长度 {len(s.llm_api_key)}）")
    probes = [
        ("抽取", lambda: core.llm.extract("我答应小王周五前把报告发给他", core.clock.now()),
         lambda r: bool(r) and r[0].category == "i_promised"),
        ("有依据的回答", lambda: core.llm.answer("我答应过小王什么？", PROBE_MEMORY),
         lambda r: bool(r) and "#1" in r),
        ("没有依据时承认不知道", lambda: core.llm.answer("我答应过小李什么？", PROBE_MEMORY),
         lambda r: r is None or "#1" not in r or "没有" in r),
    ]
    failed = 0
    for name, call, good in probes:
        start = time.monotonic()
        result = call()
        ms = int((time.monotonic() - start) * 1000)
        ok = good(result)
        failed += not ok
        detail = "" if ok else f"（{core.llm.last_error or '返回内容不符合要求，已回落到本地规则'}）"
        print(f"  {'通过' if ok else '失败'} · {name} · {ms} ms{detail}")
    if failed and "http_404" in core.llm.last_error:
        print("提示：OpenAI 兼容接口的地址一般以 /v1 结尾，例如 https://example.com/v1")
    print("全部通过。" if not failed else f"{failed} 项失败。失败时程序会自动改用本地规则，不会丢数据。")
    return 0 if not failed else 2
