# AI 后台秘书

> **最新集群版（2026-12）**：多机协同、小r（双锁道 Gemini `agy-task` + 微信收附件 `weclaw-router` + 自唤醒）、多端共享记忆同步框架 `mem-sync` 与 macOS 原生 `Router.app` 完整源码位于 [`xiaor-cluster/`](xiaor-cluster/README.md)。

一个克制的个人秘书。你在对话里说答应别人的事、自己的偏好、要提醒的事，它先写一张便签给你看，你点「记下」才保存；到时间提醒你，所有记下的事都能像文档一样翻看、修改、删除。默认安静，数据在本机，风险高的动作必须你确认。

范围和 2026-10 的问卷结论一致：先做承诺提醒和偏好记忆，不做全能管家。

## 在 Mac 上装成应用

在这台 Mac 上构建一次（需要 Xcode 命令行工具、Rust、Node 20+、Python 3.11，脚本会逐项检查并告诉你缺什么）：

```bash
bash desktop/scripts/build-macos.sh --install
```

完成后「AI 后台秘书」会出现在「应用程序」里，打开就是一个独立窗口，不需要浏览器，也不需要开终端。详细步骤和常见问题见 [`desktop/README.md`](desktop/README.md)。

## 不装应用，直接在浏览器里用

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python run.py serve          # 打开 http://127.0.0.1:8765
```

## 界面里有什么

| 页面 | 做什么 |
|---|---|
| 对话 | 说一件事，秘书给出待确认的便签：记下、修改、忽略、标为敏感。问「我答应过小王什么？」会根据记忆回答并给出依据 |
| 收件箱 | 所有等你决定的事：要不要记下、要不要执行任务计划、画像建议。日历、笔记文件夹这些被动来源发现的事只出现在这里 |
| 提醒 | 等你处理的、已经过期的、接下来按天排好的提醒 |
| 记忆 | 全部记下的事，按承诺、偏好、事实分组。每条是一页文档：原话、时间、涉及谁、对应的 Markdown 文件 |
| 人物 | 按人整理和别人有关的记忆 |
| 任务 | 交代给秘书去做的事。多步任务先出计划，你批准后才执行 |
| 画像 | 秘书总结出的习惯，每条都要你采纳才生效，可以暂停学习 |
| 插件 | 安装日历、Obsidian 笔记文件夹等输入，逐项看过权限再授权 |
| 设置 | 主动程度、说话风格、隐私、通知、Obsidian 文件夹、模型、导出和清空数据、统计与审计日志 |

设计规范见 [`docs/设计规范.md`](docs/设计规范.md)。界面是原生 JS（ES modules），不用构建工具，网页版和桌面版用同一份 `src/abs_lab/web/`。

## 数据与隐私

- 数据默认在 `~/.abs-lab`（可以用 `ABS_DATA_DIR` 改），网页版和桌面版共用。
- 确认过的一般记忆还会写成 Markdown 文件。在 `~/.abs-lab/config.env` 里设置 `ABS_VAULT_DIR` 指向 Obsidian 里的一个子文件夹，就可以在 Obsidian 里改标题、原话、时间或勾选完成，秘书会读回来。敏感记忆不写成文件。
- 默认完全离线，只用本机规则。要接 OpenAI 兼容的模型，在 `~/.abs-lab/config.env`（`chmod 600`）里写 `ABS_LLM_BASE_URL`、`ABS_LLM_API_KEY`、`ABS_LLM_MODEL`。健康、过敏相关的内容默认不发给云端，密码、证件号一律不发。
- 在设置里可以导出全部数据（JSON），或输入确认语后清空全部数据。

## 开发

```bash
python -m pytest -q                       # 全部测试
python eval/run_all.py                    # 评测门禁（阈值在 eval/thresholds.json）
node scripts/web-check.mjs                # 界面：语法、导入、不写 HTML
python scripts/ui-smoke.py --base http://127.0.0.1:8799   # 真实浏览器走一遍核心流程，见 CONTRIBUTING.md
scripts/test-package.sh smoke             # 一次跑完 Python、界面和桌面壳检查
```

代码结构：`core/` 是契约、模型网关、事件、插件、任务、学习；`src/abs_lab/` 是对话流程、记忆、提醒、策略和 HTTP 接口；`src/abs_lab/web/` 是界面；`desktop/` 是 Tauri 2 桌面壳；`plugins/` 是自带插件。文档索引见 [`docs/README.md`](docs/README.md)。

## 评测，以及现在的局限

- `holdout_v2` 第一次运行（没调过规则）的结果：抽取召回率 0.909，字段全对 0.818，时间解析 0.833，沾边但答不了的问题正确拒答 0.5（`eval/holdout_v2_first_run.json`）。之后规则按它的失败用例改过，现在跑出来全是 1.0，所以它已经是开发集，不能再当准确率引用。新的独立保留集 `holdout_v3` 已提供（抽取/时间/检索/关心各 60/30/30/30 条），首次结果见 `eval/holdout_v3_first_run.json`；输入和金标准分开存放，可用 `eval/validate_holdout_v3.py` 校验。
- 测试大多用 TestClient 和假的插件、模型，任务规划器是规则版本。没有用真实用户做过四周内测。
- 桌面安装包要在 Mac 或 Windows 上构建；还没有代码签名，第一次打开需要在「系统设置 → 隐私与安全性」里允许。
- 2026-10-17 已修复此前审查列出的 WebSocket 浏览器握手、`memory.changed` 事件、`ModelGateway` 接入、非私密 API 泄敏、恢复写丢和迁移事务问题，并补了回归测试；真实 Windows/Mac 多环境、四周真人内测、签名和法律审查仍未完成。
