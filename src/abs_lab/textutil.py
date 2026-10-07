"""中文文本工具：归一化、分词、token 估算。

分词默认用「中文单字 + 二元组 + 英文单词」，零依赖、结果确定，评测可以复现。
设置 ABS_TOKENIZER=jieba 并安装 jieba 后改用 jieba 分词。
"""
from __future__ import annotations

import math
import os
import re
import unicodedata

_CJK = "一-鿿"
_RUN = re.compile(f"[{_CJK}]+|[a-z]+|\\d+")
# 只在单字层面忽略的高频虚词；二元组照常保留，交给 IDF 自动降权
_STOP = set("的了是我你他她它们这那和与及或在也都就要会吗呢吧啊呀哦嗯个把被给让么什")


def normalize(text: str) -> str:
    """全角转半角、合并空白。只用于匹配，展示时保留用户原文。"""
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _jieba_cut(text: str) -> list[str] | None:
    if os.environ.get("ABS_TOKENIZER", "bigram") != "jieba":
        return None
    try:
        import jieba  # type: ignore
    except ImportError:
        return None
    return [w.strip() for w in jieba.cut(text) if w.strip() and w.strip() not in _STOP]


def tokenize(text: str) -> list[str]:
    text = normalize(text).lower()
    cut = _jieba_cut(text)
    if cut is not None:
        return cut
    tokens: list[str] = []
    for run in _RUN.findall(text):
        if re.match(f"[{_CJK}]", run):
            tokens.extend(ch for ch in run if ch not in _STOP)
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            tokens.append(run)
    return tokens


def estimate_tokens(text: str) -> int:
    """按 DeepSeek 文档的换算估算：中文字符约 0.6 token，其他字符约 0.3 token。
    只是估算，真实用量以模型返回的 usage 为准。"""
    text = text or ""
    cjk = len(re.findall(f"[{_CJK}]", text))
    return math.ceil(cjk * 0.6 + (len(text) - cjk) * 0.3)
