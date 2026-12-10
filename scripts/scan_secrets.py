#!/usr/bin/env python3
"""Small release-time scan for obvious secrets in tracked text files.

This is a fast preflight check, not a replacement for gitleaks or a full history audit.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", ".venv", "node_modules", "dist", "__pycache__", ".pytest_cache", ".ruff_cache"}
PATTERNS = [
    re.compile(
        r"""(?i)(?:api[_-]?key|secret|token|password)['"]?\s*[:=]\s*['"]?"""
        r"(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{12,})"
    ),
    re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{40,})\b"),
    re.compile(r"\b((?:AKIA|ASIA)[A-Z0-9]{16})\b"),
    re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{20,})\b"),
    re.compile(r"(-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----)"),
]

# Only this exact value in the diagnostics redaction test is a known fixture.
FIXTURES = {("tests/test_m1_gateway_events.py", "sk-super-secret")}


def tracked_files() -> list[Path]:
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    paths = (Path(os.fsdecode(name)) for name in names.split(b"\0") if name)
    return [path for path in paths if not SKIP.intersection(path.parts)]


def main() -> int:
    hits: list[str] = []
    scanned = 0
    non_ascii_paths = 0
    for relative in tracked_files():
        path = ROOT / relative
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        scanned += 1
        name = relative.as_posix()
        non_ascii_paths += not name.isascii()
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(
                (name, match.group(1)) not in FIXTURES
                for pattern in PATTERNS
                for match in pattern.finditer(line)
            ):
                hits.append(f"{name}:{lineno}")
    if hits:
        print("possible secrets:")
        print("\n".join(hits))
        return 1
    print(f"tracked-file secret preflight passed ({scanned} text files, {non_ascii_paths} non-ASCII paths)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
