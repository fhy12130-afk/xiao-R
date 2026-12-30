# 小r 集群协同系统（`xiaor-cluster`）

面向多机（Mac + Linux 控制中枢 + Windows WSL2 + 算力节点）的可配置个人 AI 助手与重装备 Worker 协同框架，包含微信桥接、双锁道 Gemini CLI 调度、可开关巡检简报（`patrol-briefing`）、多端共享记忆星型同步、中央 Skills 同步分发、一体化 6 页签零构建 PWA Web 工作台（同域反代原生 `mcp_agent_mail`）与 WSL2 双模式一键安装器。

## 目录结构

| 目录 | 说明 |
|---|---|
| [`router-core/`](router-core/) | 小r（Router）核心大脑：外部配置加载与软链兼容（`xiaor_config.py`）、用户画像蒸馏（`person_store.py`）、自迭代命令/提案/草稿/目标方案（`evolve_client.py`）、自主表情包引擎（`stickers.py`）、可开关 0-token 巡检与分级简报（`patrol.py`）、Gemini 主对话与多步工具编排（`alwayson.py`）、消息路由与回退（`router_core.py`）、通知整理（`mobile.py` / `watch.py` / `inbox_review.py`）、记忆与待办（`casebook.py` / `router_memory.py`）、人设与指令（`persona.md` / `instructions.md`） |
| [`evolve/`](evolve/) | 受控自迭代基础设施（部署至只读 `router/protected/`）：原子软链发布/晋升/回滚与熔断（`release_mgr.py`）、按需零模型测活（`health_check.sh`）、确定性回滚（`rollback.sh`）、Linux root 不可变加固（`harden_root.sh`）、三权复核闸门（`evolve_review_gate.py`）、专职 `evolver` 编排器（`evolver_runner.py`）与分阶段策略模板（`policy.default.json`） |
| [`workbench/`](workbench/) | 一体化 6 页签零构建 PWA Web 工作台：Python 3.12 独立 venv 后端（总览 / 对话与 Worker SSE / 同域反代原生 `mcp_agent_mail` / 共享记忆 / Skills & MCP 中心 / 唤醒与巡检）+ 纯静态前端（含新头像与 8 款 Q 版表情包内联渲染）+ 接口契约 `API_SPEC.md` |
| [`desktop-app/`](desktop-app/) | 跨平台桌面 App 极薄外壳：macOS 原生 `AppKit + WKWebView` 版 `Router.app`（`swiftc` 2 秒编译安装）与 Windows 原生 Tauri 2（WebView2）工程 + GitHub Actions 云端一键打包 `.exe`/`.msi` |
| [`skills-sync/`](skills-sync/) | 中央技能库（`skills-hub.git`）与零依赖 `skills-sync` CLI：按设备 × CLI（Antigravity / Claude Code / Codex / 小r / Worker）矩阵软链分发、四层目录治理与学术 Skill 整理对照表 |
| [`install/`](install/) | Windows WSL2 / Ubuntu 双模式一键安装体系：`install-wsl.sh`（支持 `--mode client` 接入已有中枢与 `--mode standalone` 单机独立运行）、Windows PWA 桌面窗口快捷方式脚本、参数化 systemd 模板与 `WSL-GUIDE.md` |
| [`examples/`](examples/) | 脱敏配置模板：`xiaor.example.yaml`（默认关闭集群巡检，便于个人单机按需自定义）与 `persona.example.md` |
| [`control-plane/`](control-plane/) | 集群控制面脚本：多引擎调度器（`agentctl`，支持 Claude / Codex / Gemini）、双锁道官方 CLI 封装（`agy-task` / `agy`）、六维实时实况总线（`world-state`）、夜间归并（`dream-nightly`）、独立审计（`audit-gemini`）、worker 建删与信箱（`wnew` / `wrun` / `wmsg`） |
| [`mem-sync/`](mem-sync/) | 多端共享记忆星型同步框架：零依赖可插拔 `SyncBackend` 接口、Git 三方行级合并、同行冲突 hub-order LWW 并归档快照回传、删改保护，以及 macOS `launchd` 模板 |
| [`weclaw-router/`](weclaw-router/) | 基于 `github.com/shp-ai/weclaw@75df5da` 的主人校验、主动发图 `ReplyToken` 复用与持久化、微信入站附件（文件/图片/语音/视频）iLink CDN 下载与 AES-128-ECB 解密落盘补丁及单元测试 |
| [`router-ui/`](router-ui/) | macOS 原生 SwiftUI 客户端（`Router.app`，过渡期兼容保留）：三栏会话管理、工具轨迹、模型/权限/PAUSE 调度开关、拖文件粘图 |
| [`worker-roles/`](worker-roles/) | 代表性后台治理与门禁脚本（专职自迭代 `evolver` 角色模板、`ml-train` 复核闸门 `review_gate.py`、投卡门禁 `safe_q.py`、定时科研体检 `research_audit.py`，以及已并入小r 的原 `overseer` 参考脚本） |
| [`config-templates/`](config-templates/) | 参数化 `agy` 会话级权限配置模板（`useG1Credits: false` + `protected`/`releases`/`skills` 写隔离）与 Linux `systemd --user` 服务/定时器模板（含 `patrol` / `briefing` / `fhy-router-rollback` / `fhy-evolve-observe` / `fhy-evolve-window`） |

## 架构设计要点

1. **小r 为唯一主体，Worker 为重装备生产线**：日常轻活与资料整理小r 在独立 Git 托管工作区亲手完成；仅长程、复杂、高频反复的工作流（仿真流水线、训模流水线、代码自迭代 `evolver`）建独立 Worker。
2. **四区分离与受控自迭代**：`skills/`（技能，草稿隔离在 `_draft/`）、`person/`（用户画像，≥3 次独立观察升格 + 极性否决）、`releases/<sha>/`（原子软链切换）与 `protected/`（只读/root 不可变）严格分离；作者、主审、盲审三权独立，测活与回滚由确定性脚本负责，告警经独立链路直推工作台与桌面端。
3. **双锁道与合规护栏**：`agy-task` 拆分为 `interactive`（小r 聊天专用）与 `batch`（后台 worker/巡查）两条串行锁道，共享 429 冷却表、显式 `useG1Credits: false`，只读/讨论模式自动退回 `--mode plan --sandbox --no-tools`。
4. **四层混合唤醒**：事件触发 + 0-token 告警预检 + 自主 `self` 闹钟（含最小间隔与防嵌套护栏）+ 低频保底巡查。
5. **多端共享记忆同步**：中心裸库常驻 24/7 内网中枢，Mac/服务器/其他客户端经 `mem-sync` 定时增量同步，兼容 Markdown 与本地 `memory-manager`。

## 自迭代的公开仓契约检查

将 `evolve/public_ci.py` 与 `evolver_runner.py` 一起部署至 `$XIAOR_HOME/router/protected/`，同时更新 `xiaor-github-sync`。SSH 同步会把这份检查程序一并传到 Mac。执行检查的主机需要 Git、Node.js 和安装了 `pytest`、`ruff` 及 `workbench/requirements.txt` 依赖的 Python 环境。可使用 `$XIAOR_HOME/router/evolve/ci-venv/bin/python` 或设置 `XIAOR_CI_PYTHON`。

候选沙箱通过后，编排器把白名单文件叠加到公开仓 HEAD 的临时工作树，运行与 `xiaor-cluster-ci` 相同的顶层 pytest 契约。默认仓库为 `$XIAOR_HOME/router/evolve/public-repo`，可用 `XIAOR_PUBLIC_CI_REPO` 指定。未配置 Git 仓库或缺少 `.github/workflows/ci.yml` 时跳过这一步。检查失败时将诊断交还当前工作树返工。

同步脚本会在实际推送的临时提交上重新检查，并重跑 Router 单测。缺少可用的 pytest、找不到任何契约文件或检查失败时停止推送。巡检会报告 `public_queue/*.json` 中的 `blocked_ci` 及原因。修复后由维护者确认是否重新排队，定时同步只处理 `pending`。

## 从旧版升级至 v1.1.0（原子发布 + 画像 + 独立告警）

完整升级与回退步骤见根目录 [CHANGELOG.md](../CHANGELOG.md#v1102026-12-11小r-受控自迭代用户画像蒸馏与独立告警)。核心步骤为：停写备份旧 `router/core` → 部署 `evolve/` 至 `router/protected/` → 运行 `release_mgr.py init` 迁移 `router/state` 并切换 `current`/`lkg`/`core` 软链 → 挂载 `OnFailure=fhy-router-rollback.service` 与观察定时器 → 重编安装 macOS `Router.app` v2.1.0。

> 注意：本目录仅包含源码与脱敏模板，**不包含**任何真实凭据、API Key、微信账号、SQLite 状态库或个人记忆内容。
