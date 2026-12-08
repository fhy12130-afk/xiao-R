#!/usr/bin/env python3
import os
import sys
from pathlib import Path
core=Path("/data/agents/router/core/router_core.py")
os.execv(sys.executable,[sys.executable,str(core),"wechat",*sys.argv[1:]])
