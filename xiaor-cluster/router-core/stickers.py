"""Xiaor custom chibi sticker registry, prompt builder, and tag extractor.

Protocol:
- Xiaor may optionally append at most ONE `[STICKER:<id>]` token in a reply.
- Web Workbench renders `[STICKER:<id>]` inline as `/stickers/<id>.png`.
- WeChat delivery (`alwayson._push_wechat`) strips `[STICKER:...]` tokens from
  the outgoing text and sends the resolved sticker image via weclaw `media_url`.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import xiaor_config as xc

STICKER_TOKEN_RE = re.compile(r"\[STICKER\s*[:：]\s*([A-Za-z0-9_-]{1,32})\s*\]", re.IGNORECASE)
ANY_STICKER_TOKEN_RE = re.compile(r"\[STICKER\s*[:：][^\]]*\]", re.IGNORECASE)


def stickers_dir(cfg: dict | None = None) -> Path | None:
    cfg = cfg if cfg is not None else xc.load_config()
    candidates = [
        xc.resolve_path(cfg, "stickers_dir", "router/stickers"),
        xc.xiaor_home() / "router" / "stickers",
        xc.xiaor_home() / "workbench" / "static" / "stickers",
        Path(__file__).resolve().parent.parent / "workbench" / "static" / "stickers",
    ]
    seen: set[str] = set()
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if (p / "manifest.json").is_file():
            return p
    return None


def sticker_base_url(cfg: dict | None = None) -> str:
    env_url = os.environ.get("XIAOR_STICKER_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    cfg = cfg if cfg is not None else xc.load_config()
    ch = cfg.get("channels") or {}
    val = (ch.get("sticker_base_url") or "http://127.0.0.1:8788/stickers").strip()
    return val.rstrip("/")


def load_manifest(cfg: dict | None = None) -> list[dict]:
    sdir = stickers_dir(cfg)
    if not sdir:
        return []
    mpath = sdir / "manifest.json"
    try:
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = raw.get("stickers") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    base_url = sticker_base_url(cfg)
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip().lower()
        fname = str(it.get("file") or f"{sid}.png").strip()
        if not sid or not re.fullmatch(r"[a-z0-9_-]{1,32}", sid):
            continue
        if "/" in fname or "\\" in fname or ".." in fname:
            continue
        fpath = sdir / fname
        if not fpath.is_file():
            continue
        out.append({
            "id": sid,
            "file": fname,
            "label": str(it.get("label") or sid).strip(),
            "when": str(it.get("when") or "").strip(),
            "path": str(fpath),
            "url": f"{base_url}/{fname}",
        })
    return out


def sticker_map(cfg: dict | None = None) -> dict[str, dict]:
    return {it["id"]: it for it in load_manifest(cfg)}


def prompt_block(cfg: dict | None = None) -> str:
    items = load_manifest(cfg)
    if not items:
        return ""
    lines = [
        "## 专属表情包（可自主决定发送）",
        "你有一套自己的红黑猫娘 Q 版表情包。想配表情时，在回复末尾另起一行写 `[STICKER:编号]`（不要加引号或反引号，微信会自动发成图片、工作台会直接展示）：",
    ]
    for it in items:
        lines.append(f"- `{it['id']}`（{it['label']}）：{it['when']}")
    lines.extend([
        "使用分寸：",
        "- 每条回复最多带 1 个 `[STICKER:编号]`，只能用上面列出的编号，不要编造。",
        "- 不要每条消息都发：轻松闲聊、爽快接单、报好消息、安抚、道晚安、小失误道歉或主人主动点播时自然配一张；严肃故障告警、长篇技术报告、复核拍板或 `[SILENT]` 时不发。",
    ])
    return "\n".join(lines)


def list_text(cfg: dict | None = None) -> str:
    items = load_manifest(cfg)
    if not items:
        return "目前还没有装载表情包。"
    lines = ["小r 的专属表情包清单（直接聊天时我会挑合适的发，也可以发 /sticker 编号 让我试发）："]
    for it in items:
        lines.append(f"- {it['id']}（{it['label']}）：{it['when']}")
    return "\n".join(lines)


def extract_stickers(text: str, cfg: dict | None = None, max_count: int = 1) -> tuple[str, list[dict]]:
    """Strip all [STICKER:...] tags from text and return (clean_text, resolved_items)."""
    if not text:
        return "", []
    smap = sticker_map(cfg)
    chosen: list[dict] = []
    seen: set[str] = set()
    for m in STICKER_TOKEN_RE.finditer(text):
        sid = m.group(1).lower()
        if sid in smap and sid not in seen and len(chosen) < max_count:
            seen.add(sid)
            chosen.append(smap[sid])
    cleaned = ANY_STICKER_TOKEN_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, chosen
