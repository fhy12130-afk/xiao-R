"""stdio runner for the local Obsidian folder source plugin."""
from __future__ import annotations

import json
import sys

from .reader import ObsidianFolderReader


def main() -> None:
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if request.get("tool") not in {"source.poll", "abs_poll"}:
                raise ValueError("unknown tool")
            args = request.get("arguments") or {}
            root = args.get("root")
            if not root:
                raise ValueError("arguments.root is required")
            reader = ObsidianFolderReader(root, max_files=int(args.get("max_files", 500)),
                                          max_bytes=int(args.get("max_bytes", 512 * 1024)))
            items, cursor = reader.poll(args.get("cursor"))
            response = {"items": items, "cursor": cursor, "errors": reader.last_errors,
                        "skipped": reader.last_skipped}
        except (OSError, TypeError, ValueError) as exc:  # protocol errors stay structured
            response = {"status": "error", "error": str(exc)}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
