"""免安装启动入口：python run.py demo / chat / serve ...

等价于安装后运行 `abs ...`。只是把 src/ 加进 import 路径，方便直接跑。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from abs_lab.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
