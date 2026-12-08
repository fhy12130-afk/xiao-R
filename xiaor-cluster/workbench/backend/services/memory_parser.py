"""Memory parser & manager compatible with the existing memory-manager spec.

Preserves exact entry-splitting rules:
- YAML frontmatter extraction (`split_frontmatter`)
- Top-level bullet (including indented continuations), paragraph, heading,
  and fenced code block entry segmentation (`entry_ranges`)
- Stable 16-hex SHA-1 entry IDs (`entry_id`)
- First YYYY-MM-DD date <= today (`first_date`), with approx mtime fallback
- Soft-delete trash log (`memory-trash.jsonl`) with lossless restore
- Conflict snapshot parser for `mem-sync` `conflicts/*.conflict.md`
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from .shell_util import safe_child, write_atomic

INDEX_NAME = "MEMORY.md"
DATE_RE = re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})")
BULLET_RE = re.compile(r"(?:[-*+]|\d+[.)])\s")
META_RE = re.compile(r"\s*([A-Za-z_]+):\s*(.+?)\s*$")


def split_frontmatter(lines: list[str]) -> tuple[int, dict[str, str]]:
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                meta: dict[str, str] = {}
                for ln in lines[1:i]:
                    m = META_RE.match(ln)
                    if m:
                        meta.setdefault(m.group(1), m.group(2))
                return i + 1, meta
    return 0, {}


def entry_ranges(lines: list[str], start: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    cur: list[int] | None = None
    kind: str | None = None
    in_fence = False
    for i in range(start, len(lines)):
        ln = lines[i]
        fence = ln.lstrip().startswith("```")
        if in_fence:
            if cur is not None:
                cur[1] = i
            in_fence = not fence
            continue
        if not ln.strip():
            if cur is not None:
                ranges.append((cur[0], cur[1]))
                cur = None
            continue
        if fence:
            in_fence = True
        is_bullet = BULLET_RE.match(ln) is not None
        is_head = ln.startswith("#")
        if cur is not None and (
            ln[0] in " \t" or fence or (kind == "para" and not is_bullet and not is_head)
        ):
            cur[1] = i
            continue
        if cur is not None:
            ranges.append((cur[0], cur[1]))
        cur = [i, i]
        kind = "bullet" if is_bullet else ("head" if is_head else "para")
    if cur is not None:
        ranges.append((cur[0], cur[1]))
    return ranges


def entry_id(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def first_date(text: str) -> str | None:
    today = dt.date.today()
    for m in DATE_RE.finditer(text):
        try:
            d = dt.date(*(int(x) for x in m.groups()))
        except ValueError:
            continue
        if d <= today:
            return d.isoformat()
    return None


def read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").split("\n")


def load_memory_file(path: Path, include_entries: bool = True) -> dict[str, Any]:
    lines = read_lines(path)
    start, meta = split_frontmatter(lines)
    st = path.stat()
    fallback = first_date(meta.get("modified", "")) or dt.date.fromtimestamp(st.st_mtime).isoformat()
    ranges = entry_ranges(lines, start)
    entries: list[dict[str, Any]] = []
    if include_entries:
        for s, e in ranges:
            text = "\n".join(lines[s : e + 1])
            d = first_date(text)
            entries.append(
                {
                    "id": entry_id(text),
                    "line": s + 1,
                    "text": text,
                    "date": d or fallback,
                    "approx": d is None,
                }
            )
    return {
        "name": path.name,
        "description": meta.get("description", ""),
        "type": meta.get("type", ""),
        "entry_count": len(ranges),
        "mtime": st.st_mtime,
        "size": st.st_size,
        "entries": entries,
    }


def resolve_md_path(memory_dir: Path, name: str, *, must_exist: bool = True) -> Path:
    if not name or name.startswith(".") or not name.endswith(".md"):
        raise ValueError("文件名必须是以 .md 结尾的非隐藏文件")
    path = safe_child(memory_dir, name)
    if must_exist and not path.is_file():
        raise FileNotFoundError(f"记忆文件不存在：{name}")
    return path


def list_memory_state(memory_dir: Path, *, query: str = "", include_entries: bool = True) -> dict[str, Any]:
    if not memory_dir.is_dir():
        return {"files": [], "index_missing": []}
    q = (query or "").strip().lower()
    raw_files = [
        load_memory_file(p, include_entries=include_entries or bool(q))
        for p in sorted(memory_dir.glob("*.md"))
        if p.is_file() and not p.name.startswith(".")
    ]
    index = next((f for f in raw_files if f["name"] == INDEX_NAME), None)
    if index:
        idx_path = memory_dir / INDEX_NAME
        index_text = idx_path.read_text(encoding="utf-8", errors="replace") if idx_path.is_file() else ""
    else:
        index_text = ""

    for f in raw_files:
        f["in_index"] = f["name"] == INDEX_NAME or f"({f['name']})" in index_text

    linked = set(re.findall(r"\]\(([^)\s]+\.md)\)", index_text))
    missing = sorted(linked - {f["name"] for f in raw_files})

    if q:
        filtered = []
        for f in raw_files:
            name_hit = q in f["name"].lower() or q in (f.get("description") or "").lower()
            matched_entries = [e for e in f["entries"] if q in e["text"].lower() or q in e["date"].lower()]
            if name_hit or matched_entries:
                copied = dict(f)
                if not name_hit:
                    copied["entries"] = matched_entries
                    copied["entry_count"] = len(matched_entries)
                if not include_entries:
                    copied["entries"] = []
                filtered.append(copied)
        raw_files = filtered
    elif not include_entries:
        for f in raw_files:
            f["entries"] = []

    return {"files": raw_files, "index_missing": missing}


def trash_read(trash_file: Path) -> list[dict[str, Any]]:
    if not trash_file.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in trash_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.strip():
            try:
                rec = json.loads(ln)
                if isinstance(rec, dict):
                    out.append(rec)
            except ValueError:
                continue
    return out


def trash_append(trash_file: Path, rec: dict[str, Any]) -> str:
    trash_file.parent.mkdir(parents=True, exist_ok=True)
    record = dict(
        rec,
        id=uuid.uuid4().hex,
        deleted_at=dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    with trash_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record["id"]


def trash_write(trash_file: Path, records: list[dict[str, Any]]) -> None:
    trash_file.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(trash_file, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))


def append_block(path: Path, text: str) -> None:
    old = path.read_text(encoding="utf-8", errors="replace").rstrip("\n") if path.is_file() else ""
    last = old.split("\n")[-1] if old else ""
    sep = "" if not old else ("\n" if BULLET_RE.match(last) and BULLET_RE.match(text) else "\n\n")
    write_atomic(path, old + sep + text.rstrip("\n") + "\n")


def add_memory_entry(memory_dir: Path, name: str, text: str, *, auto_date: bool = True) -> dict[str, Any]:
    body = (text or "").strip()
    if not body:
        raise ValueError("条目内容不能为空")
    path = resolve_md_path(memory_dir, name, must_exist=True)
    if auto_date and not first_date(body) and not body.startswith("#"):
        today = dt.date.today().isoformat()
        if BULLET_RE.match(body):
            body = re.sub(r"^([-*+]|\d+[.)])\s+", rf"\1 {today} ", body, count=1)
        else:
            body = f"- {today} {body}"
    append_block(path, body)
    loaded = load_memory_file(path, include_entries=True)
    eid = entry_id(body)
    created = next((e for e in reversed(loaded["entries"]) if e["id"] == eid), loaded["entries"][-1])
    return {"entry": created, "file": loaded}


def update_memory_entry(
    memory_dir: Path, trash_file: Path, name: str, eid: str, new_text: str
) -> dict[str, Any]:
    replacement = (new_text or "").rstrip("\n")
    if not replacement.strip():
        raise ValueError("条目内容不能为空")
    path = resolve_md_path(memory_dir, name, must_exist=True)
    lines = read_lines(path)
    start, _ = split_frontmatter(lines)
    for s, e in entry_ranges(lines, start):
        old_text = "\n".join(lines[s : e + 1])
        if entry_id(old_text) != eid:
            continue
        tid = trash_append(
            trash_file,
            {
                "kind": "entry_edit",
                "file": name,
                "line": s + 1,
                "text": old_text,
                "before": lines[s - 1] if s > 0 else None,
                "removed": lines[s : e + 1],
            },
        )
        new_lines = lines[:s] + replacement.split("\n") + lines[e + 1 :]
        write_atomic(path, "\n".join(new_lines))
        loaded = load_memory_file(path, include_entries=True)
        new_eid = entry_id(replacement)
        updated = next((x for x in loaded["entries"] if x["id"] == new_eid), None)
        return {"entry": updated, "file": loaded, "trash_id": tid}
    raise LookupError("这条记忆已经被改过或不存在，请刷新后再试")


def delete_memory_entry(memory_dir: Path, trash_file: Path, name: str, eid: str) -> str:
    path = resolve_md_path(memory_dir, name, must_exist=True)
    lines = read_lines(path)
    start, _ = split_frontmatter(lines)
    for s, e in entry_ranges(lines, start):
        text = "\n".join(lines[s : e + 1])
        if entry_id(text) != eid:
            continue
        end = e + 1
        if end < len(lines) and not lines[end].strip() and (s == start or not lines[s - 1].strip()):
            end += 1
        tid = trash_append(
            trash_file,
            {
                "kind": "entry",
                "file": name,
                "line": s + 1,
                "text": text,
                "before": lines[s - 1] if s > 0 else None,
                "removed": lines[s:end],
            },
        )
        write_atomic(path, "\n".join(lines[:s] + lines[end:]))
        return tid
    raise LookupError("这条记忆已经被改过或不存在，请刷新后再试")


def delete_memory_file(memory_dir: Path, trash_file: Path, name: str) -> str:
    if name == INDEX_NAME:
        raise ValueError("MEMORY.md 是索引文件，不能整文件删除，请逐条编辑或删除")
    path = resolve_md_path(memory_dir, name, must_exist=True)
    idx = memory_dir / INDEX_NAME
    keep: list[str] = []
    removed: list[str] = []
    if idx.is_file():
        for ln in read_lines(idx):
            (removed if f"({name})" in ln else keep).append(ln)
    tid = trash_append(
        trash_file,
        {
            "kind": "file",
            "file": name,
            "text": path.read_text(encoding="utf-8", errors="replace"),
            "index_lines": removed,
        },
    )
    if removed:
        write_atomic(idx, "\n".join(keep))
    path.unlink()
    return tid


def restore_from_trash(memory_dir: Path, trash_file: Path, tid: str) -> None:
    records = trash_read(trash_file)
    rec = next((r for r in records if r.get("id") == tid), None)
    if rec is None:
        raise LookupError("回收站里没有这条记录")
    path = resolve_md_path(memory_dir, rec["file"], must_exist=False)
    if rec.get("kind") == "file":
        if path.exists():
            raise ValueError(f"{rec['file']} 已经存在，无法整文件恢复")
        write_atomic(path, rec["text"])
        idx_lines = rec.get("index_lines") or []
        if idx_lines:
            append_block(memory_dir / INDEX_NAME, "\n".join(idx_lines))
    else:
        if not path.is_file():
            raise ValueError(f"{rec['file']} 不存在，请先恢复整个文件")
        lines = read_lines(path)
        i = int(rec.get("line", 0)) - 1
        if rec.get("kind") == "entry" and rec.get("removed") and 0 < i <= len(lines) and lines[i - 1] == rec.get("before"):
            write_atomic(path, "\n".join(lines[:i] + rec["removed"] + lines[i:]))
        else:
            append_block(path, rec["text"])
    trash_write(trash_file, [r for r in records if r.get("id") != tid])


def parse_conflict_file(memory_dir: Path, snap_path: Path) -> dict[str, Any]:
    raw = snap_path.read_text(encoding="utf-8", errors="replace")
    target_m = re.search(r"^#\s*同步冲突归档[：:]\s*(.+?)\s*$", raw, re.M)
    target_file = target_m.group(1).strip() if target_m else ""
    occ_m = re.search(r"\*\*发生时间\*\*[：:]\s*(.+?)\s*$", raw, re.M)
    node_m = re.search(r"\*\*执行节点\*\*[：:]\s*`?([^`（(\n]+)`?", raw, re.M)
    type_m = re.search(r"\*\*冲突类型\*\*[：:]\s*`?([^`\n]+)`?", raw, re.M)
    win_m = re.search(r"\*\*自动裁决\*\*[：:]\s*(.+?)\s*$", raw, re.M)

    fences = re.findall(r"````markdown\n(.*?)\n````", raw, re.S)
    marked_diff = fences[0] if len(fences) >= 1 else ""
    remote_content = fences[1] if len(fences) >= 2 else ""

    current_content = ""
    if target_file:
        try:
            tp = safe_child(memory_dir, *Path(target_file).parts)
            if tp.is_file():
                current_content = tp.read_text(encoding="utf-8", errors="replace")
        except ValueError:
            pass

    return {
        "filename": snap_path.name,
        "target_file": target_file,
        "occurred_at": occ_m.group(1).strip() if occ_m else "",
        "node": node_m.group(1).strip() if node_m else "",
        "conflict_type": type_m.group(1).strip() if type_m else "",
        "winner": win_m.group(1).strip() if win_m else "",
        "content": raw,
        "marked_diff": marked_diff,
        "remote_content": remote_content,
        "current_content": current_content,
    }
