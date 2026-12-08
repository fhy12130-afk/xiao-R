# 小r 集群协同系统（`xiaor-cluster`）

面向多机（Mac + Linux 控制中枢 + 工位/算力节点）的个人 AI 助手与重装备 Worker 协同框架，包含微信桥接、双锁道 Gemini CLI 调度、自唤醒闹钟、多端共享记忆星型同步与 macOS 原生客户端。

## 目录结构

| 目录 | 说明 |
|---|---|
| [`router-core/`](router-core/) | 小r（Router）核心大脑：Gemini 主对话与多步工具编排（`alwayson.py`）、消息路由与 Claude 400 修复回退（`router_core.py`）、通知整理与防误报（`mobile.py` / `watch.py`）、收件箱批报（`inbox_review.py`）、记忆/事实/待办（`casebook.py` / `router_memory.py`）、人设与指令（`persona.md` / `instructions.md`） |
| [`control-plane/`](control-plane/) | 集群控制面脚本：多引擎调度器（`agentctl`，支持 Claude / Codex / Gemini）、双锁道官方 CLI 封装（`agy-task` / `agy`）、六维实时实况总线（`world-state`）、夜间归并（`dream-nightly`）、独立审计（`audit-gemini`）、worker 建删与信箱（`wnew` / `wrun` / `wmsg`） |
| [`mem-sync/`](mem-sync/) | 多端共享记忆星型同步框架：零依赖可插拔 `SyncBackend` 接口、Git 三方行级合并、同行冲突 hub-order LWW 并归档快照回传、删改保护，以及 macOS `launchd` 模板 |
| [`weclaw-router/`](weclaw-router/) | 基于 `github.com/shp-ai/weclaw@75df5da` 的主人校验 + 微信入站附件（文件/图片/语音/视频）iLink CDN 下载与 AES-128-ECB 解密落盘补丁及单元测试 |
| [`router-ui/`](router-ui/) | macOS 原生 SwiftUI 客户端（`Router.app`）：三栏会话管理、工具轨迹、模型/权限/PAUSE 调度开关、拖文件粘图 |
| [`worker-roles/`](worker-roles/) | 代表性后台治理与巡查脚本（`overseer` 0-token 预检与 12h 复盘；`ml-train` 复核闸门 `review_gate.py`、投卡门禁 `safe_q.py`、定时科研体检 `research_audit.py`） |
| [`config-templates/`](config-templates/) | `agy` 会话级权限配置模板（`useG1Credits: false`）与 Linux `systemd --user` 服务/定时器模板 |

## 架构设计要点

1. **小r 为唯一主体，Worker 为重装备生产线**：日常轻活与资料整理小r 在独立 Git 托管工作区亲手完成；仅长程、复杂、高频反复的工作流（仿真流水线、训模流水线）建独立 Worker。
2. **双锁道与合规护栏**：`agy-task` 拆分为 `interactive`（小r 聊天专用）与 `batch`（后台 worker/巡查）两条串行锁道，共享 429 冷却表、显式 `useG1Credits: false`，只读/讨论模式自动退回 `--mode plan --sandbox --no-tools`。
3. **四层混合唤醒**：事件触发 + 0-token 告警预检 + 自主 `self` 闹钟（含最小间隔与防嵌套护栏）+ 低频保底巡查。
4. **多端共享记忆同步**：中心裸库常驻 24/7 内网中枢，Mac/服务器/其他客户端经 `mem-sync` 定时增量同步，兼容 Markdown 与本地 `memory-manager`。

> 注意：本目录仅包含源码与脱敏模板，**不包含**任何真实凭据、API Key、微信账号、SQLite 状态库或个人记忆内容。
