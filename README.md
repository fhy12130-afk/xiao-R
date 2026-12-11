<div align="center">

<img src="xiaor-cluster/router-ui/Resources/xiaor-avatar.png" alt="小r (xiao R)" width="176" style="border-radius: 28px;" />

# 小r (xiao R)

**养在自家中枢机器上的个人 AI 助手 & 多机 Agent 协同工作台**

平时在微信里聊天、记碎碎念、发自己画的 Q 版表情包、替我盯着几台电脑的算力和后台任务；<br/>
回到电脑前，打开网页工作台或原生桌面端，把多台机器的对话、记忆、Skills 和后台干活的 Worker 串到一起。

[English](README.en.md) · [核心集群文档](xiaor-cluster/README.md) · [WSL2 / Ubuntu 安装指南](xiaor-cluster/install/WSL-GUIDE.md) · [桌面端打包](xiaor-cluster/desktop-app/README.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-crimson.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab)
![Zero-Build PWA](https://img.shields.io/badge/Frontend-Zero--Build%20PWA-4f46e5)
![macOS & Windows](https://img.shields.io/badge/Desktop-macOS%20%7C%20Windows-111827)

</div>

---

## 为什么会折腾出「小r」

手里设备多了以后，日常工作流很容易散成一地鸡毛：Mac 写文档、Windows 工位机跑通宵计算和训练、Linux 小主机 24 小时挂着内网服务，Claude Code / Codex / Gemini 几个 CLI 在不同终端里轮着切。机器半夜断网或者作业跑挂了，第二天中午才发现；不同电脑上的 AI 记忆和 Skills 也各存各的，来回同步特别烦。

所以我在中枢 Linux 机器上常驻养了一个叫 **小r** 的个人助手，当成自己的“中枢大管家”：

- 平时闲聊、查资料、整理笔记、设闹钟、看一眼显卡和磁盘还剩多少，直接找小r，它自己在独立工作区里顺手就办了。
- 碰到要通宵跑、需要隔离环境的长任务（比如仿真流水线、模型训练），小r 再派给对应的后台 Worker，自己定个闹钟隔一会儿回头盯一眼。
- **平时默认安静**：能自己消化的小波动不吵人，真卡住了、出故障了、或者要花钱/删数据做取舍了，才发微信叫我拍板。

顺手给它画了一套红黑猫娘 Q 版表情包——聊天、接单、报喜或者道晚安的时候，小r 会看气氛自己挑一张发到微信或工作台里（严肃报错和长汇报的时候不发）：

<div align="center">
  <img src="xiaor-cluster/workbench/static/stickers/haoye.png" width="92" alt="好耶" />
  <img src="xiaor-cluster/workbench/static/stickers/shoudao.png" width="92" alt="收到!" />
  <img src="xiaor-cluster/workbench/static/stickers/tietie.png" width="92" alt="贴贴" />
  <img src="xiaor-cluster/workbench/static/stickers/ganhuo.png" width="92" alt="干活中" />
  <img src="xiaor-cluster/workbench/static/stickers/yihuo.png" width="92" alt="嗯？" />
  <img src="xiaor-cluster/workbench/static/stickers/baoqian.png" width="92" alt="抱歉" />
  <img src="xiaor-cluster/workbench/static/stickers/wanan.png" width="92" alt="晚安" />
  <img src="xiaor-cluster/workbench/static/stickers/chaobang.png" width="92" alt="超棒!" />
</div>

---

## 现在每天都在用的几件事

### 1. 微信里直接使唤，不卡超时，还会发表情包
- 基于 [`weclaw`](https://github.com/shp-ai/weclaw) 打了单主人校验和媒体补丁（[`xiaor-cluster/weclaw-router/`](xiaor-cluster/weclaw-router/)）：只认配对的主人账号，微信发过去的图片、文件、语音（带转文字）、视频会自动解密落盘给小r 看。
- 回复走后台异步队列，复杂问题多想几分钟也不会撞微信同步超时；支持 `/now`、`/gpu`、`/timers`、`/reviews`、`/stickers` 这些零模型秒查命令。
- 聊到开心、接单、晚安或小失误道歉时，小r 自己在回复里带 `[STICKER:编号]`，微信端发成真实图片，网页工作台里直接嵌出表情卡片。

### 2. 6 页签零构建工作台 + macOS / Windows 桌面壳
- [`xiaor-cluster/workbench/`](xiaor-cluster/workbench/) 是纯静态前端（原生 JS + CSS，没有 Webpack/Vite）加 Python FastAPI 后端，装在浏览器里就是 PWA，主要管 6 块：总览驾驶舱、和小r / Worker 实时对话（SSE）、共享通信信箱（同域反代 `mcp_agent_mail`）、共享记忆浏览与编辑、Skills & MCP 管理、巡检与唤醒配置。
- [`xiaor-cluster/desktop-app/`](xiaor-cluster/desktop-app/) 把工作台包成了极薄原生桌面 App：macOS 用系统自带 `swiftc` 2 秒编一个 `AppKit + WKWebView` 应用；Windows 用 Tauri 2（WebView2），仓库里带了 GitHub Actions 工作流，点一下就能云端出 `.exe` / `.msi` 安装包。

### 3. 小r 管小活，重装备 Worker 跑长生产线
- 小r 自己的笔记、草稿和进度表全落在带 Git 自动快照的工作区里，改坏了随时回滚。
- 真正需要长期隔离跑的重任务，才经 `agentctl` 建独立 Git worktree、独立上下文目录和信箱的 Worker（支持同时混用 **Claude Code / Codex / Gemini CLI**）。
- 对高风险环节（比如跑贵卡前、改核心逻辑前）可以挂 [`worker-roles/`](xiaor-cluster/worker-roles/) 里的多模型交叉复核闸门：执行、验证、盲审拆开做，有分歧再推微信让我拍板。

### 4. 多台电脑共用一套记忆和 Skills
- [`mem-sync/`](xiaor-cluster/mem-sync/)：零第三方依赖的星型 Git 记忆同步器。中枢放中心裸库，Mac、Linux 服务器、WSL2 定时增量同步 Markdown 记忆，同行冲突自动留快照备份不悄悄覆盖。
- [`skills-sync/`](xiaor-cluster/skills-sync/)：一份中央技能库，按“设备 × CLI（Antigravity / Claude Code / Codex / 小r / Worker）”自动软链分发。

### 5. 守规矩、防失控
- **先用脚本看，没事不烧 token**：定时巡检先跑纯 Python 预检，全绿直接跳过；真有异常或到点简报才叫模型。
- **深夜免打扰**：非紧急提醒默认攒到白天再发。
- **会话级权限护栏**：[`config-templates/`](xiaor-cluster/config-templates/) 里配了读写白名单和危险命令黑名单（拦 `sudo`、`rm -rf`、`git push`、擅自提交/取消计算作业、读密钥目录、写 `protected/` 与 `releases/`），网页和日志里夹带的指令一律当不可信资料处理。

### 6. 受控自迭代、用户画像蒸馏与独立告警（v1.1.0）
- **四区分离 + 原子回滚**：[`xiaor-cluster/evolve/`](xiaor-cluster/evolve/) 把技能、用户画像（`person/`，永不进公开仓）、版本化代码（`releases/<sha>` + `current`/`lkg` 软链）与只读护栏（`protected/`，支持 Linux `chattr +i` 加固）拆开；发布后按需启用 30 分钟纯脚本测活，连续失败直接自动回滚到 `lkg`，不依赖任何模型或额度。
- **专职 `evolver` + 三权复核**：小r 自己不碰代码、不放行自己的改动；由独立 `evolver` 在 worktree 写代码并经双模型交叉复核，默认以阶段门控（`P1` 起步）逐步放权；支持 `/ping`、`/freeze`、`/blind`、`/rollback`、`/不对`、`/evolve` 控制命令与 6 段目标调研报告。
- **夜间画像蒸馏 + 独立桌面告警**：白天记录观察，凌晨 03:00 按 ≥3 次独立证据蒸馏写入稳定画像（支持极性否决永不回流）并随晨报附 diff；回滚与审批告警走独立文件与 API，小r 和微信桥接全挂时新版 macOS `Router.app`（v2.1.0）仍会弹出系统通知（含睡眠唤醒补弹）。升级步骤见 [CHANGELOG.md](CHANGELOG.md)。

---

## 整体长什么样

```mermaid
flowchart LR
  subgraph Entry["平时在哪找小r"]
    WX["微信 (weclaw-router)"]
    PWA["6 页签 Web 工作台 / PWA"]
    APP["macOS / Windows 桌面壳"]
  end

  subgraph Hub["中枢主机（24/7 常驻）"]
    XR["小r Router 核心<br/>对话 · 表情包 · 闹钟 · 巡检 · 护栏"]
    WS["独立 Git 工作区<br/>notes / tracking / drafts"]
    CTL["control-plane<br/>agentctl · agy-task · world-state"]
    SYNC["mem-sync & skills-sync<br/>多端共享记忆 / 技能库"]
  end

  subgraph Fleet["按需挂载的重型 Worker & 算力"]
    W1["Worker A (独立分支/上下文)"]
    W2["Worker B (执行 / 验证 / 盲审)"]
    NODE["其他设备 (Mac / WSL2 / GPU 节点)"]
  end

  WX <--> XR
  PWA <--> XR
  APP --> PWA
  XR --- WS
  XR <--> CTL
  XR --- SYNC
  CTL <--> W1
  CTL <--> W2
  SYNC <--> NODE
```

---

## 怎么在自己机器上跑起来

先说明一句：这不是装个安装包点两下就能开箱全自动的商业 App，而是我自用顺手整理出来的开源工程。要跑起来你需要自己准备：
- Python 3.11+，以及你想用的模型 CLI / API（Gemini CLI / Claude Code / Codex 任选其一或混用）
- 微信接入是可选的（需配合 `weclaw` 扫码登录），只用网页工作台和桌面端的话完全不依赖微信
- 所有个人配置都外置在 `xiaor.yaml`，仓库里全是脱敏模板（[`xiaor-cluster/examples/`](xiaor-cluster/examples/)），**不含**任何真实密钥或个人数据

### 1. 克隆仓库

```bash
git clone https://github.com/fhy12130-afk/xiao-R.git
cd xiao-R
```

### 2. Linux / Windows WSL2 一键安装

单机自己玩（本地初始化小r + 6 页签工作台，默认关闭集群巡检）：

```bash
bash xiaor-cluster/install/install-wsl.sh --mode standalone
```

或者把它当客户端连到你已有的 24/7 中枢主机（同步记忆、Skills 和 MCP）：

```bash
bash xiaor-cluster/install/install-wsl.sh --mode client --hub-ssh <user@hub-host>
```

先不改系统、只看会做哪些动作可以加 `--dry-run`。完整说明见 [`xiaor-cluster/install/WSL-GUIDE.md`](xiaor-cluster/install/WSL-GUIDE.md)。

### 3. 装桌面端外壳（可选）

**macOS**（需要 Command Line Tools，2 秒编译）：

```bash
bash xiaor-cluster/desktop-app/macos/build.sh --url http://127.0.0.1:8788 --install
```

**Windows**：直接去本仓库的 **GitHub Actions → Build Router Desktop App (Windows)** 点运行，大概 3 分钟就能在 Artifacts 里拿到 `Router` 安装包，不用在本机装 Rust。详见 [`xiaor-cluster/desktop-app/README.md`](xiaor-cluster/desktop-app/README.md)。

---

## 目录一览

主力代码全在 [`xiaor-cluster/`](xiaor-cluster/) 下：

| 目录 | 里面是什么 |
|---|---|
| [`xiaor-cluster/router-core/`](xiaor-cluster/router-core/) | 小r 核心大脑：配置加载、Gemini/Claude 对话编排、自主表情包引擎（`stickers.py`）、0-token 巡检简报（`patrol.py`）、定时唤醒、人设与指令模板 |
| [`xiaor-cluster/workbench/`](xiaor-cluster/workbench/) | 6 页签零构建 PWA Web 工作台（FastAPI 后端 + 原生静态前端 + 新头像与 8 张 Q 版表情包资产） |
| [`xiaor-cluster/desktop-app/`](xiaor-cluster/desktop-app/) | macOS 原生 `WKWebView` 壳 + Windows Tauri 2 桌面壳 |
| [`xiaor-cluster/control-plane/`](xiaor-cluster/control-plane/) | `agentctl` 多引擎调度器、双锁道 `agy-task`、实时状态总线 `world-state`、夜间归并 `dream-nightly`、`wnew/wrun/wmsg` |
| [`xiaor-cluster/weclaw-router/`](xiaor-cluster/weclaw-router/) | `weclaw` 补丁：单主人校验、微信入站附件解密落盘、主动发图 `ReplyToken` 复用与持久化 |
| [`xiaor-cluster/mem-sync/`](xiaor-cluster/mem-sync/) | 多端共享 Markdown 记忆的星型 Git 同步框架 |
| [`xiaor-cluster/skills-sync/`](xiaor-cluster/skills-sync/) | 中央 Skills 仓库与按设备/CLI 矩阵软链分发脚本 |
| [`xiaor-cluster/install/`](xiaor-cluster/install/) | WSL2 / Ubuntu 双模式一键安装脚本与 systemd 模板 |
| [`xiaor-cluster/worker-roles/`](xiaor-cluster/worker-roles/) | 多模型复核闸门（`review_gate.py`）、投卡门禁（`safe_q.py`）等后台治理参考脚本 |
| [`xiaor-cluster/examples/`](xiaor-cluster/examples/) | 脱敏版 `xiaor.example.yaml` 与 `persona.example.md` |
| [`xiaor-cluster/router-ui/`](xiaor-cluster/router-ui/) | 早期 macOS 原生 SwiftUI 客户端（保留作参考） |

---

## 提前说清楚的局限和坑

- **带着自用习惯**：`router-core/` 和 `workbench/`、`install/` 已经做过配置外置，但 `control-plane/` 和 `worker-roles/` 里仍有不少按我自己几台机器习惯写的参考脚本，照搬前建议先看一遍按自己环境改掉主机名和路径。
- **没有花钱买代码签名**：macOS 和 Windows 桌面壳首次打开都会被系统拦一下，需要手动在隐私/安全设置里点允许。
- **微信桥接依赖第三方协议**：`weclaw` 走 iLink 协议，上游接口如果变了可能要跟着打补丁；如果只想稳稳用，直接用 Web 工作台 + PWA 就够了。

---

## 关于仓库根目录的早期代码（`abs-lab`）

这个仓库最早叫 `ai-background-secretary`：根目录下的 `core/`、`src/abs_lab/`、`desktop/`、`plugins/`、`eval/` 是更早一版**纯本地离线优先的个人承诺/提醒秘书**原型（支持接 Obsidian 同步和本地 SQLite 评测集）。现在主力日常维护都在 `xiaor-cluster/`，早期代码原样留在这里当历史存档；如果想跑老版本：

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python run.py serve   # http://127.0.0.1:8765
```

---

## License

基于 [MIT License](LICENSE) 开源。如果你也想在自己的服务器或旧电脑上养一个顺手的小助手，欢迎拿去随便改，也欢迎提 Issue 交流玩法。
