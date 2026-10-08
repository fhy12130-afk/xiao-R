"""Small release-time scan for obvious secrets and local personal files.

This is a fast preflight check, not a replacement for gitleaks or a full history audit.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", ".venv", "node_modules", "dist", "__pycache__", ".pytest_cache", ".ruff_cache"}
PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{12,})"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]
ALLOW = ("example", "placeholder", "your_", "<key>", "sk-...", "test-token")

def tracked_files() -> list[Path]:
    result = subprocess.run(["git", "ls-files"], cwd=ROOT, text=True, capture_output=True, check=True)
    return [ROOT / name for name in result.stdout.splitlines() if not any(part in SKIP for part in Path(name).parts)]

def main() -> int:
    hits: list[str] = []
    for path in tracked_files():
        if not path.is_file() or path.stat().st_size > 2_000_000:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(marker in line.lower() for marker in ALLOW):
                continue
            if any(pattern.search(line) for pattern in PATTERNS):
                hits.append(f"{path.relative_to(ROOT)}:{lineno}")
    if hits:
        print("possible secrets:")
        print("\n".join(hits))
        return 1
    print("tracked-file secret preflight passed")
    return 0

if __name__ == "__main__":
    sys.exit(main())
