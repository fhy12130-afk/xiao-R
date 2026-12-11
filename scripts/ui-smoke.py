"""Real-browser smoke test for the app UI (Playwright + Chromium).

Starts nothing by itself: point it at a running Core, e.g.

    ABS_DATA_DIR=$(mktemp -d) ABS_OFFLINE=1 python run.py serve --port 8799 &
    python scripts/ui-smoke.py --base http://127.0.0.1:8799 --shots /tmp/shots

Needs `pip install playwright==1.55.0 && python -m playwright install chromium`.
Walks the core flows a user does on day one and fails on any page error,
console error, or broken step. Screenshots go to --shots.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8765")
    ap.add_argument("--shots", default="")
    ap.add_argument("--executable", default="", help="Chromium binary (optional)")
    args = ap.parse_args()
    shots = Path(args.shots) if args.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []

    def snap(page, name):
        if shots:
            page.screenshot(path=str(shots / f"{name}.png"))

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.executable or None, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1280, "height": 820}, locale="zh-CN", timezone_id="Asia/Shanghai")
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda m: m.type == "error" and errors.append(f"console: {m.text}"))
        page.on("dialog", lambda d: (errors.append(f"native dialog: {d.message}"), d.dismiss()))

        page.goto(args.base + "/")
        page.wait_for_selector("#boot", state="detached", timeout=20000)
        expect(page.locator(".nav a")).to_have_count(9)

        def say(text):
            box = page.get_by_role("textbox", name="对秘书说")
            box.fill(text)
            before = page.locator(".entry.bot").count()
            box.press("Enter")
            expect(page.locator(".entry.bot")).to_have_count(before + 1, timeout=10000)

        snap(page, "01-chat-empty")
        # 1. a commitment containing the task word 发给 becomes a slip, and 记下 stamps it
        say("我答应小王周五前把报告发给他")
        page.get_by_role("button", name="记下").last.click()
        expect(page.locator(".log .seal.stamp").last).to_be_visible()
        expect(page.locator(".log").get_by_text("已记下 #").last).to_be_visible()
        def slip(text):
            return page.locator(".log .slip").filter(has_text=text).last

        # 2. two candidates in one sentence -> two slips handled separately
        say("我对花生过敏，我妈不吃辣")
        slip("花生").get_by_role("button", name="记下").click()
        expect(slip("花生").get_by_text("已记下 #")).to_be_visible()
        slip("不吃辣").get_by_role("button", name="记下").click()
        say("我答应师兄明天帮他改简历")
        slip("师兄").get_by_role("button", name="忽略").click()
        expect(slip("师兄").get_by_text("已忽略")).to_be_visible()
        # 3. edit on the slip, then save: title change + approve in one step
        say("每周三下午3点组会")
        meeting = page.locator(".log .slip").nth(page.locator(".log .slip").count() - 1)  # fixed index: text changes while editing
        meeting.get_by_role("button", name="修改").click()
        meeting.get_by_role("textbox", name="标题").fill("周三组会")
        meeting.get_by_role("button", name="保存并记下").click()
        expect(meeting.get_by_text("已记下 #")).to_be_visible()
        expect(meeting.get_by_text("周三组会")).to_be_visible()
        # 4. markup is shown as text; explicit 提醒我 saves directly
        say("<script>window.__xss=1</script> 提醒我明天上午10点交作业")
        assert page.evaluate("window.__xss") is None, "script in a message was executed"
        assert page.locator(".log script").count() == 0
        say("提醒我1分钟后喝水")
        say("下周二上午10点去医院复查")  # left pending: shows up in the inbox
        say("我答应过小王什么？")
        expect(page.locator(".sources a").last).to_be_visible()
        snap(page, "02-chat-flow")

        def no_junk(where):
            body = page.locator("#app").inner_text()
            for junk in ("null", "undefined", "[object", "NaN"):
                assert junk not in body, f"{where}: page shows {junk!r}"

        # 4. memory library -> document view -> delete dialog (focus on 取消, Esc closes)
        page.get_by_role("link", name="记忆").click()
        page.locator(".list-scroll .row").filter(has_text="周三组会").first.click()
        expect(page.locator(".doc-title")).to_be_visible()
        snap(page, "03-memory-doc")
        page.get_by_role("button", name="删除").click()
        dialog = page.get_by_role("alertdialog")
        expect(dialog).to_be_visible()
        assert page.evaluate("document.activeElement.textContent") == "取消", "dialog focus must start on 取消"
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)

        # 5. every page renders without errors
        no_junk("memory doc")
        for name in ("收件箱", "提醒", "人物", "任务", "画像", "插件", "设置"):
            page.get_by_role("link", name=name, exact=False).first.click()
            expect(page.locator(".page-head h1")).to_have_text(name)
            page.wait_for_timeout(300)
            no_junk(name)
            snap(page, f"10-{name}")
        page.get_by_role("link", name="收件箱", exact=False).first.click()
        expect(page.locator(".slip").filter(has_text="复查")).to_be_visible()

        # 6. private channel off -> sensitive content hidden everywhere
        page.get_by_role("link", name="设置").click()
        page.get_by_role("switch").first.click()
        page.get_by_role("link", name="记忆").click()
        expect(page.get_by_text("敏感内容，已隐藏").first).to_be_visible()
        page.get_by_role("link", name="设置").click()
        page.get_by_role("switch").first.click()

        # 7. clear-all needs the typed phrase; Enter in the field does not confirm
        page.get_by_role("button", name="清空…").click()
        ok = page.get_by_role("alertdialog").get_by_role("button", name="清空")
        expect(ok).to_be_disabled()
        page.get_by_role("alertdialog").get_by_role("textbox").fill("确认清空所有数据")
        expect(ok).to_be_enabled()
        page.keyboard.press("Enter")
        expect(page.get_by_role("alertdialog")).to_be_visible()
        page.keyboard.press("Escape")

        expect(page.get_by_role("alertdialog")).to_have_count(0)

        # 8. keyboard shortcuts
        page.keyboard.press("Control+4")
        expect(page.locator(".page-head h1")).to_have_text("记忆")
        page.keyboard.press("Control+k")
        expect(page.get_by_role("textbox", name="对秘书说")).to_be_focused()

        # 9. the 1-minute reminder fires through the real scheduler: toast off the chat page
        page.get_by_role("link", name="提醒").click()
        toast = page.locator(".toast").filter(has_text="到时间了").filter(has_text="喝水")
        expect(toast).to_be_visible(timeout=95000)
        snap(page, "30-reminder-toast")
        toast.get_by_role("button", name="完成").click()
        expect(toast).to_have_count(0)
        page.get_by_role("link", name="对话").click()
        expect(slip("喝水").get_by_text("已完成")).to_be_visible()
        no_junk("chat after reminder")

        # 10. dark mode and a narrow window
        page.get_by_role("link", name="对话").click()
        page.emulate_media(color_scheme="dark")
        snap(page, "20-chat-dark")
        page.get_by_role("link", name="记忆").click()
        page.locator(".list-scroll .row").first.click()
        snap(page, "21-memory-dark")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size({"width": 720, "height": 900})
        page.get_by_role("link", name="对话").click()
        snap(page, "22-narrow")
        browser.close()

    for line in errors:
        print("ERROR", line)
    print("ui smoke:", "FAILED" if errors else "passed")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
