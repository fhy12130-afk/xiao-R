"""演示脚本：固定时间、临时数据目录、离线规则。一条命令跑完 v0.2 的主要功能，不影响你自己的数据。

以 @ 开头的行是演示用的操作：@时间 改时钟；@勾选 #N / @删文件 #N / @改文件 #N 旧→新 模拟你在 Obsidian 里改文件。
"""
from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .clock import Clock
from .config import Settings
from .core import Core

TZ = ZoneInfo("Asia/Shanghai")

SCRIPT = [
    ("0. 上周四（10月1日）说过一件事。它没有说具体哪天，所以 3 天后（10月4日）会问进展，下面第 1 步会看到这条提醒",
     ["@时间 2026-10-01 20:00", "我答应师姐下周帮她改开题报告", "好", "@时间 2026-10-07 20:00"]),
    ("1. 一句话里有两件事：分别确认，敏感的单独标出", ["我对花生过敏，我妈不吃辣", "好"]),
    ("2. 重复的事：每周自动排下一次", ["每周三下午3点组会", "好"]),
    ("3. 答应别人的事和自己的待办（一句话两件），加一个明确要求的提醒",
     ["我答应小王周五前把报告发给他，还有周四前要把作业交给李老师", "好", "记得明天提醒我给房东转房租"]),
    ("4. 为别人安排事情时，想起他的忌口；只是提到不算", ["周末帮我妈订个餐厅", "我妈今天打电话了"]),
    ("5. 从记忆里回答，标出依据；没有依据就拒答", ["我上周答应谁什么了？", "我答应过小李什么？", "我对花生过敏吗？",
                                         "我对海鲜过敏吗？"]),
    ("6. 修改、搜索、人物视图", ["改时间 #5 周六下午3点", "/搜索 报告", "/人物"]),
    ("7. 在 Obsidian 里改文件，能读回来", ["@改文件 #5 # 答应小王把报告发给他→# 周六给小王报告", "在吗",
                                       "@勾选 #5", "嗯"]),
    ("8. 删掉文件不会直接删记忆，而是先问你", ["@删文件 #3", "好的", "取消删除 #3"]),
    ("9. 到点提醒；截止提醒没回应，第二天问一次；重复的事到点提醒", [
        "@时间 2026-10-08 09:01", "早", "完成 #7", "@时间 2026-10-09 10:01", "早", "完成 #6",
        "@时间 2026-10-14 14:31", "早"]),
    ("10. 风险策略：发送禁用、删除要确认、清空要输入确认语", ["/发送 小王 报告发你了", "删除 #2", "确认删除 #2",
                                                 "/清空数据", "取消清空"]),
    ("11. 人格只改语气，不改确认规则", ["/人格 nagging", "我答应爸爸周末回家", "不用", "/人格 butler"]),
    ("12. 验收统计", ["/统计"]),
]


def _show(core: Core, text: str) -> None:
    turn = core.handle_message(text)
    print(f"\n你> {text}")
    print("\n".join("  " + line for line in turn.reply.splitlines()))
    for r in turn.reminders:
        print("  [提醒] " + r["text"].replace("\n", "\n         "))


def _file_op(core: Core, op: str) -> None:
    verb, _, rest = op[1:].partition(" ")
    handle, _, change = rest.partition(" ")
    if verb == "时间":
        core.clock.set(datetime.fromisoformat(rest).replace(tzinfo=TZ))
        print(f"\n（时间：{rest}）")
        return
    path = core.memory.vault.path_for(core.memory.get(handle))
    text = path.read_text(encoding="utf-8")
    if verb == "勾选":
        path.write_text(text.replace("- [ ] 完成", "- [x] 完成"), encoding="utf-8")
        print(f"\n（在 Obsidian 里勾选了 {handle} 的「完成」）")
    elif verb == "删文件":
        path.unlink()
        print(f"\n（在文件夹里删掉了 {handle} 的文件）")
    elif verb == "改文件":
        old, new = change.split("→")
        path.write_text(text.replace(old, new), encoding="utf-8")
        print(f"\n（在 Obsidian 里把 {handle} 的标题改成「{new.lstrip('# ')}」）")


def run() -> int:
    data_dir = Path(tempfile.mkdtemp(prefix="abs-demo-"))
    core = Core(Settings(data_dir=data_dir, offline=True), Clock(fixed=datetime(2026, 10, 7, 20, 0, tzinfo=TZ)))
    print("=" * 70)
    print("AI 后台秘书 v0.2 演示：离线规则模式，固定时间，临时数据目录")
    print("=" * 70)
    for title, lines in SCRIPT:
        print(f"\n—— {title} ——")
        for text in lines:
            _file_op(core, text) if text.startswith("@") else _show(core, text)
    files = sorted(str(p.relative_to(data_dir)) for p in core.settings.vault_dir.rglob("*.md"))
    print(f"\nMarkdown 镜像里的文件（敏感记忆不会出现在这里）：{files or '无'}")
    print(f"演示数据在临时目录：{data_dir}")
    return 0
