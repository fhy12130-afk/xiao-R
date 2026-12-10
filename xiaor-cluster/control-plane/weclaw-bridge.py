#!/usr/bin/env python3
import os
import sys
from pathlib import Path

root = Path(os.environ.get("XIAOR_HOME") or os.environ.get("AGENTS") or "~/.xiaor").expanduser()
core = root / "router/core/router_core.py"
os.execv(sys.executable, [sys.executable, str(core), "wechat", *sys.argv[1:]])
