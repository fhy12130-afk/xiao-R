"""stdio runner for the local notification plugin."""
from __future__ import annotations

import json
import sys
from datetime import datetime

from .sender import NotificationSender


def main() -> None:
    sender = NotificationSender()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            args = request.get("arguments") or {}
            if request.get("tool") != "notify.user":
                raise ValueError("unknown tool")
            sensitive = bool(args.get("sensitive"))
            status = "not_configured"
            if sender.deliver is not None:
                now = datetime.now().astimezone()
                sender.flush(now=now)
                item = sender.send(str(args.get("body", "有一条提醒")), sensitive=sensitive, now=now)
                status = "sent" if item else "queued"
            response = {"status": status, "sensitive": sensitive}
        except Exception as exc:  # protocol errors stay structured
            response = {"status": "error", "error": str(exc)}
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
