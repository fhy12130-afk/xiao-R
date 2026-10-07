"""Markdown 镜像，可以在 Obsidian 里查看和修改（双向）。

- 只镜像已确认、非敏感、状态为 active / done 的记忆。敏感记忆永远不写文件。
- 可以在文件里改：标题（# 开头那行）、「## 原话」下面的内容、due 时间、勾选框（勾上 = 完成）。
- 不能改的字段（id、类别、来源）改了也不生效。删掉文件不会直接删记忆，而是发起一个需要确认的删除请求。
- 程序写文件时会记下内容的哈希；下次检查时哈希变了，说明是你在外面改过，就把修改读回来。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .clock import Clock, fmt_local, from_iso

_FOLDERS = {"commitment": "承诺", "preference": "偏好", "fact": "事实"}
_DUE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mirrored(mem: dict) -> bool:
    return mem["status"] in ("active", "done") and mem["sensitivity"] == "normal"


class Vault:
    def __init__(self, root: Path, clock: Clock):
        self.root, self.clock = root, clock

    def path_for(self, mem: dict[str, Any]) -> Path:
        return self.root / _FOLDERS.get(mem["kind"], "其他") / f"{mem['handle']:04d}-{mem['id']}.md"

    def render(self, mem: dict[str, Any]) -> str:
        due = ""
        if mem.get("due_at"):
            d = self.clock.local(from_iso(mem["due_at"]))
            due = d.strftime("%Y-%m-%d %H:%M") if mem.get("due_has_time") else d.strftime("%Y-%m-%d")
        lines = ["---", f"id: {mem['id']}", f"handle: {mem['handle']}", f"kind: {mem['kind']}",
                 f"category: {mem['category']}", f"status: {mem['status']}", f"due: {due}",
                 f"recurrence: {mem.get('recurrence') or ''}", f"counterpart: {mem.get('counterpart') or ''}",
                 f"source_context_id: {mem['source_context_id']}",
                 "# 可以改：上面的 due（如 2026-10-09 或 2026-10-09 15:00）、下面的标题、原话、勾选框。", "---", "",
                 f"# {mem['title']}", ""]
        if mem["kind"] == "commitment":
            lines += [f"- [{'x' if mem['status'] == 'done' else ' '}] 完成", ""]
        lines += ["## 原话", "", mem["content"], ""]
        if mem.get("due_at"):
            lines += [f"（记录于 {fmt_local(mem['created_at'], self.clock, with_time=False)}）", ""]
        return "\n".join(lines)

    def write(self, mem: dict[str, Any]) -> str | None:
        """写文件并返回内容哈希；不该有文件的就删掉并返回 None。"""
        path = self.path_for(mem)
        if not mirrored(mem):
            path.unlink(missing_ok=True)
            return None
        text = self.render(mem)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return digest(text)

    def remove(self, mem: dict[str, Any]) -> None:
        self.path_for(mem).unlink(missing_ok=True)

    def read(self, mem: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """读出文件哈希和可编辑字段。文件不存在返回 None。"""
        path = self.path_for(mem)
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8")
        front, body, fields = {}, text, {}
        parts = text.split("---", 2)
        if text.startswith("---") and len(parts) == 3:
            for line in parts[1].splitlines():
                key, sep, value = line.partition(":")
                if sep and not key.startswith("#"):
                    front[key.strip()] = value.strip()
            body = parts[2]
        m = _DUE.match(front.get("due", ""))
        if m:
            y, mo, d, h, mi = m.groups()
            dt = self.clock.now().replace(year=int(y), month=int(mo), day=int(d), hour=int(h or 9),
                                          minute=int(mi or 0), second=0, microsecond=0)
            fields["due"], fields["due_has_time"] = dt, bool(h)
        elif front.get("due", None) == "":
            fields["due"] = None
        lines = body.splitlines()
        heading = next((ln[2:].strip() for ln in lines if ln.startswith("# ")), None)
        if heading:
            fields["title"] = heading[:40]
        box = next((ln for ln in lines if re.match(r"^- \[[ xX]\]", ln)), None)
        if box is not None:
            fields["checked"] = box[3] in "xX"
        if "## 原话" in body:
            after = body.split("## 原话", 1)[1].splitlines()
            content = "\n".join(ln for ln in after if ln.strip() and not ln.startswith("（记录于")).strip()
            if content:
                fields["content"] = content
        return digest(text), fields
