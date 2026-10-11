"""Read a user-authorized Markdown folder as untrusted passive input.

The adapter is deliberately read-only.  It never imports or writes the Core
store; callers pass the returned ContextItems to ``core.ingest.poll``.  A
cursor is a compact JSON snapshot of file signatures, so unchanged notes are
not sent again while edits create a new source reference revision.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLUGIN_ID = "obsidian.folder"


class ReaderError(ValueError):
    """The folder configuration or cursor is unsafe/invalid."""


@dataclass(frozen=True)
class _FileState:
    path: str
    mtime_ns: int
    size: int
    digest: str

    def as_list(self) -> list[Any]:
        return [self.mtime_ns, self.size, self.digest]


class ObsidianFolderReader:
    """Incrementally read Markdown files below one explicit local directory.

    ``root`` is resolved once and must be a directory.  Hidden directories,
    symlink entries and non-Markdown files are skipped.  Limits are enforced
    before reading content so a malformed or huge note cannot exhaust the
    polling process.
    """

    def __init__(self, root: str | Path, *, max_files: int = 500,
                 max_bytes: int = 512 * 1024, max_cursor_bytes: int = 256 * 1024,
                 include_hidden: bool = False):
        if max_files < 1 or max_bytes < 1 or max_cursor_bytes < 1024:
            raise ReaderError("文件夹输入限制必须为正数")
        raw = Path(root).expanduser()
        try:
            resolved = raw.resolve(strict=True)
        except OSError as exc:
            raise ReaderError(f"文件夹不可用：{exc}") from exc
        if not resolved.is_dir():
            raise ReaderError("文件夹输入必须指向目录")
        self.root = resolved
        self.max_files = int(max_files)
        self.max_bytes = int(max_bytes)
        self.max_cursor_bytes = int(max_cursor_bytes)
        self.include_hidden = bool(include_hidden)
        self.last_errors: list[str] = []
        self.last_skipped: int = 0

    def _safe_relative(self, path: Path) -> str | None:
        """Return a normalized relative path only while it stays below root."""
        try:
            # Do not follow links: a note may be replaced between enumeration
            # and read, and the explicit symlink check protects the usual case.
            if path.is_symlink() or not path.is_file():
                return None
            resolved = path.resolve(strict=True)
            resolved.relative_to(self.root)
        except (OSError, ValueError):
            return None
        rel = resolved.relative_to(self.root).as_posix()
        if not rel or rel.startswith("../") or "/../" in f"/{rel}":
            return None
        if not self.include_hidden and any(part.startswith(".") for part in Path(rel).parts):
            return None
        return rel

    def _iter_paths(self) -> Iterable[tuple[Path, str]]:
        # os.walk with followlinks=False avoids traversing linked directories.
        count = 0
        for current, dirs, files in os.walk(self.root, followlinks=False):
            dirs[:] = sorted(name for name in dirs if self.include_hidden or not name.startswith("."))
            for name in sorted(files):
                if not name.lower().endswith(".md"):
                    continue
                path = Path(current) / name
                rel = self._safe_relative(path)
                if rel is None:
                    self.last_skipped += 1
                    continue
                if count >= self.max_files:
                    self.last_errors.append(f"超过文件数量上限 {self.max_files}，其余文件已跳过")
                    return
                count += 1
                yield path, rel

    @staticmethod
    def _digest(path: Path, max_bytes: int) -> tuple[bytes, os.stat_result, str]:
        try:
            stat = path.stat()
        except OSError as exc:
            raise ReaderError(f"读取文件状态失败：{exc}") from exc
        if stat.st_size > max_bytes:
            raise ReaderError(f"文件超过大小上限 {max_bytes} 字节")
        try:
            with path.open("rb") as handle:
                data = handle.read(max_bytes + 1)
        except OSError as exc:
            raise ReaderError(f"读取文件失败：{exc}") from exc
        if len(data) > max_bytes:
            raise ReaderError(f"文件超过大小上限 {max_bytes} 字节")
        digest = hashlib.sha256(data).hexdigest()
        return data, stat, digest

    @staticmethod
    def _frontmatter(raw: str) -> tuple[dict[str, Any], str]:
        """Parse a tiny allow-list of frontmatter keys without executing YAML."""
        if not raw.startswith("---\n"):
            return {}, raw
        end = raw.find("\n---", 4)
        if end < 0 or end > 64 * 1024:
            return {}, raw
        header, body = raw[4:end], raw[end + 4:]
        body = body.removeprefix("\n")
        fields: dict[str, Any] = {}
        for line in header.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key, value = key.strip().lower(), value.strip().strip("'\"")
            if key in {"author", "timestamp", "created", "updated"}:
                fields[key] = value
            elif key == "tags":
                if value.startswith("[") and value.endswith("]"):
                    fields[key] = [item.strip().strip("'\"") for item in value[1:-1].split(",") if item.strip()]
                elif value:
                    fields[key] = [item for item in value.split() if item]
        return fields, body

    @staticmethod
    def _timestamp(fields: dict[str, Any], stat: os.stat_result) -> str:
        value = fields.get("timestamp") or fields.get("updated") or fields.get("created")
        if value:
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            except ValueError:
                pass
        return datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z")

    def _item(self, path: Path, rel: str, data: bytes, stat: os.stat_result, digest: str) -> dict[str, Any] | None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.last_errors.append(f"跳过非 UTF-8 Markdown：{rel}")
            return None
        fields, body = self._frontmatter(text)
        body = body.strip()
        if not body:
            self.last_skipped += 1
            return None
        author = str(fields.get("author", "self")).lower()
        if author not in {"self", "other", "system"}:
            author = "other"
        source_value = f"{rel}#{digest}"
        tags = fields.get("tags", [])
        if not isinstance(tags, list):
            tags = []
        safe_fields = {"path": rel, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                       "content_sha256": digest}
        return {
            "modality": "text",
            "source": {"type": "obsidian", "name": "local_folder", "uri": str(self.root)},
            "timestamp": self._timestamp(fields, stat),
            "content": body,
            "structured_fields": safe_fields,
            "source_ref": {"type": "obsidian_note", "value": source_value},
            "tags": [str(tag) for tag in tags[:32]],
            "confidence": 1.0,
            "plugin_id": PLUGIN_ID,
            "author": author,
            "trust": "untrusted",
        }

    @staticmethod
    def _decode_cursor(cursor: str | None) -> dict[str, list[Any]]:
        if not cursor:
            return {}
        try:
            value = json.loads(cursor)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ReaderError("游标不是有效 JSON") from exc
        files = value.get("files") if isinstance(value, dict) else None
        if not isinstance(files, dict):
            raise ReaderError("游标缺少 files 对象")
        return {str(path): list(signature) for path, signature in files.items()
                if isinstance(path, str) and isinstance(signature, list) and len(signature) == 3}

    def poll(self, cursor: str | None = None) -> tuple[list[dict[str, Any]], str]:
        """Return changed notes and a new bounded cursor."""
        self.last_errors, self.last_skipped = [], 0
        previous = self._decode_cursor(cursor)
        items: list[dict[str, Any]] = []
        states: dict[str, list[Any]] = {}
        for path, rel in self._iter_paths():
            try:
                stat = path.stat()
                if stat.st_size > self.max_bytes:
                    oversized = [stat.st_mtime_ns, stat.st_size, "oversize"]
                    states[rel] = oversized
                    if previous.get(rel) == oversized:
                        continue
                    raise ReaderError(f"文件超过大小上限 {self.max_bytes} 字节")
                data, stat, digest = self._digest(path, self.max_bytes)
                state = _FileState(rel, stat.st_mtime_ns, stat.st_size, digest)
                states[rel] = state.as_list()
                if previous.get(rel) == state.as_list():
                    continue
                item = self._item(path, rel, data, stat, digest)
                if item is not None:
                    items.append(item)
            except ReaderError as exc:
                self.last_errors.append(f"{rel}: {exc}")
        payload = json.dumps({"version": 1, "files": states}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(payload.encode("utf-8")) > self.max_cursor_bytes:
            raise ReaderError(f"游标超过大小上限 {self.max_cursor_bytes} 字节")
        return items, payload

    def __call__(self, cursor: str | None = None) -> tuple[list[dict[str, Any]], str]:
        return self.poll(cursor)


__all__ = ["PLUGIN_ID", "ObsidianFolderReader", "ReaderError"]
