# 更新记录

## v1.1.0（2026-12-11）小r 受控自迭代、用户画像蒸馏与独立告警

### 新增与升级

- **P0 发布、按需测活与确定性回滚（`xiaor-cluster/evolve/`）**
  - 引入四区分离目录布局：`router/skills/`（技能）、`router/person/`（主人画像，永不进公开仓）、`router/releases/<sha>/` + `current`/`lkg` 原子软链 + `core -> current`（本体代码）与 `router/protected/`（护栏、闸门、测活与回滚脚本）。
  - 持久化运行态抽离至独立 `router/state/`（带 `.state_ready` 迁移校验与双库冲突保护），切版或回滚不再丢失 SQLite 对话与锁状态；`xiaor_config.py` 原生兼容 `releases/<sha>` 软链解析。
  - 按需测活（`health_check.sh`）与零模型确定性回滚（`rollback.sh`）：平时零开销，仅在发布后 30 分钟观察期按固定规则校验进程、心跳、严格 `/ping` 响应与新增错误日志；连续失败自动切回 `lkg`、按 `deploy_epoch` 防延迟回调误回滚、对 LKG 持续故障止损并支持 7 天同模块 2 次回滚熔断；配合 `systemd OnFailure=fhy-router-rollback.service` 兜底。
  - 新增 `harden_root.sh`（支持 `--source` 与 `--allow-user-parent`），通过 `O_NOFOLLOW` + `renameat2` + `ioctl(FS_IOC_SETFLAGS)` 零竞态完成 `root:root` 与内核不可变位 `+i` 加固。
- **三权复核闸门与专职 `evolver` Worker**
  - 新增 `evolve_review_gate.py` 与 `evolver_runner.py`：作者（Codex API `gpt-6.2-sol`/`astra`）≠ 主审（Gemini）≠ 盲审（agy 内置 Claude 剩余 >30% 才用，否则自动退回 Claude API），静态检查前移，`deploy` 强制校验阶段门控（默认 `stage: P1`）、非模拟双审决议与候选树 SHA-256 摘要。
  - 新增 `worker-roles/evolver/` 角色模板与 systemd 观察/发布窗口模板（默认发布窗口 `04:00–10:00`，夜间归并 `03:00`，晨报 `11:30`）。
- **用户画像蒸馏、技能草稿隔离与目标调研（`router-core/` & `dream-nightly`）**
  - 新增 `person_store.py`：原始观察（绑定可信来源与事件去重）→ 夜间 `dream-nightly` 按 ≥3 次独立观察升格至 `person/profile.md`（8 维度 + 证据标注 + 冲突替代标注 + 每日 diff）→ 注入对话上下文；支持 `/不对 <条目>` 极性否决（写入 `vetoed.md` 永不回流）与既有 SQLite 偏好同步迁移/撤销。
  - 新增 `evolve_client.py` 与 8 条确定性主人命令：`/ping`、`/freeze`、`/unfreeze`、`/blind`、`/unblind`、`/rollback`、`/不对`、`/evolve`；技能草稿严格隔离在 `skills/_draft/`（加载器跳过 `_`/`.` 前缀目录），新增 6 段格式目标扩展方案报告（`save_goal_plan` / `approve_goal_plan`）；`patrol.py` 晨报自动附昨晚画像与演进 diff。
- **独立告警链路与新版 macOS `Router.app` 2.1.0（`agentctl` / `workbench` / `desktop-app` / `router-ui`）**
  - 告警直接读写 `router/evolve/alerts.jsonl`，完全不依赖 `router_core` 或微信网关；`agentctl overview`/`alerts` 与工作台 `/api/evolve/alerts`、`/api/evolve/status` 均支持游标分页、非回环 ACK 鉴权保护与损坏行容错。
  - 工作台后端升至 `v1.1.0`，总览页顶部新增未读自迭代告警横幅与一键确认；macOS 原生 `Router.app` 升至 `v2.1.0`，新增 10 秒后台轮询、睡眠唤醒 3 秒补弹 `UNUserNotificationCenter` 原生系统通知与会话 Cookie 源绑定；Legacy `router-ui` 同步兼容。
- **质量门禁与自动化回归**
  - 新增 `tests/test_xiaor_evolve.py`（66 项测试 + 57 子测试），CI 补齐 `xiaor-cluster/evolve` 静态检查与脚本语法验证；同时收录前期 `xiaor-cluster` CI 门禁与中文路径密钥扫描修复。

### 从旧版（v1.0 / 实体 `router/core/` 部署）升级步骤

1. **停写与备份**：临时停止 `fhy-router-*.timer` 与 `fhy-router-wechat.service`，备份原 `router/core`、`xiaor.yaml`、`agy-router-settings.json`、`agentctl`、`dream-nightly` 与工作台文件（建议后缀 `.bak-20261211-evolve`）。
2. **部署 `protected/` 并初始化原子发布结构**：将 `xiaor-cluster/evolve/` 放至 `$XIAOR_HOME/router/protected/`，复制 `policy.default.json` 为 `policy.json`（默认 `stage: P1`），更新 `router-core` 文件后执行：
   ```bash
   python3 "$XIAOR_HOME/router/protected/release_mgr.py" --home "$XIAOR_HOME" init --sha v1.1.0
   ```
   此命令会自动迁移 `core/state` → `router/state`（写 `.state_ready` 校验）、生成 `releases/v1.1.0` 并原子切换 `current`/`lkg`/`core` 软链。
3. **迁入既有偏好与更新护栏**：运行一次 `person_store.migrate_from_sqlite()` 迁移原 SQLite 偏好；按 `config-templates/agy-router-settings.json` 补齐 `protected` / `releases` / `current` / `lkg` / `core-repo` / `skills` / `evolver` 写保护。
4. **启用守护与升级桌面端**：安装 `config-templates/systemd/fhy-router-rollback.service`、`fhy-evolve-observe.*`、`fhy-evolve-window.*` 并为既有 router 服务加 `OnFailure=fhy-router-rollback.service`；重启工作台；在 macOS 执行 `bash xiaor-cluster/desktop-app/macos/build.sh --url <工作台地址> --install` 升级 `Router.app`。
5. **可选 root 不可变加固**：在 Linux 中枢执行 `sudo bash .../harden_root.sh "$XIAOR_HOME" --source <root暂存目录>`（若 `$XIAOR_HOME` 父目录归普通用户所有可加 `--allow-user-parent`）。
6. **回退方法**：任意阶段发送 `/freeze` → 停用 `fhy-evolve-*` 定时器 → 将 `router/core` 指回备份目录即可恢复旧版运行方式。

从 `git clone https://github.com/fhy12130-afk/xiao-R.git` 得到的 `xiao-R/` 根目录运行测试，依赖安装见[贡献指南](CONTRIBUTING.md)。

| 系统 | 测试命令 |
|---|---|
| 小r 集群、自迭代与仓库工具 | `python -m pytest -q tests/test_xiaor_cluster_core.py tests/test_xiaor_workbench_sync.py tests/test_xiaor_evolve.py tests/test_repo_tooling.py` |
| 早期单机原型（`core/`、`src/abs_lab/`、`desktop/`） | `python -m pytest -q --ignore=tests/test_xiaor_cluster_core.py --ignore=tests/test_xiaor_workbench_sync.py --ignore=tests/test_xiaor_evolve.py --ignore=tests/test_repo_tooling.py` |

以下版本和里程碑属于早期单机原型 abs-lab。

## v0.3.0（2026-10-11）应用界面与清理

- **新界面**
  - 重写 `src/abs_lab/web/`，做成 Mac 应用式的界面：侧栏加内容区，9 个页面（对话、收件箱、提醒、记忆、人物、任务、画像、插件、设置），支持深色模式。规范见 `docs/设计规范.md`。
  - 对话里的候选是可以直接处理的便签：记下、修改、忽略、标为敏感。记下之后盖一枚「记」字印。
  - 记忆按文档翻看，可以修改、暂停、标为完成、删除。
  - 删除、清空、授权插件、批准高风险计划用应用内对话框，不再用 `confirm()`/`prompt()`（桌面 WebView 不支持它们）。
  - 网页版和桌面版用同一份界面。删掉了从没接入过的 `web/` TS 外壳。
- **修复：影响使用的问题**
  - `/message/stream` 把含「发给」「提醒我」的承诺当成任务，什么都没记下（例如「我答应小王周五前把报告发给他」）。
  - 在卡片上点「记下」不安排提醒。
  - 确认卡片 10 分钟就过期。现在跟着候选本身走，候选在别处确认或拒绝后，卡片同步关闭。
  - 每条消息都会多出一张一样的画像建议卡片。
  - 清空数据会删掉正在使用的 SQLite `-wal`/`-shm` 文件，之后的写入在重启后丢失；同时还会删掉 `config.env`。
  - 重试失败的任务后没有计划卡片，任务永远开始不了；取消任务后计划卡片还挂着。
  - `/inbox?status=` 传了未知状态时返回 500。
  - `PATCH /models/roles` 没有类型检查：字符串 "false" 会打开 `allow_sensitive`，`api_key_ref` 能指向插件的密钥。
- **桌面壳**
  - 在 `Contents/MacOS` 找 Core。原来去 Resources 下找，打包后的 App 永远启动不了 Core。
  - 不再阻塞窗口：界面显示「正在连接秘书」，同时等 Core 启动。
  - Core 日志写到 `core.log`；退出时先发 SIGTERM；壳意外退出时 Core 自己停下。
  - 加上通知权限的 capability，以及 `.icns` / `.ico` 图标和新的应用图标。
  - 提供一条命令的 `build-macos.sh --install`。和命令行共用 `~/.abs-lab`。
- **清理**
  - 移除 M0 mock server（`src/abs_core`）、M0 v0.1 契约文档、和 vault 重复的项目文档、过期的团队指南和代码盘点。
  - 新增 `scripts/web-check.mjs`、`scripts/ui-smoke.py`（真实浏览器），CI 改为运行它们。

## M1 基础就绪（2026-10-07）

- 建立 `core`、`web`、`plugins`、`sdk`、`legacy` 边界，冻结数据契约 v0.3。
- 增加四角色模型网关、隐私闸门、预算/用量、事件日志和 WebSocket 实时通道。
- 增加版本化迁移、WAL、备份恢复、异步单写入者和诊断包。
- 被动输入插件（Tulpa、QQ/微信、日历、笔记文件夹）按计划留到 M3。

## v0.2.1（2026-10-07）真实模型实测后的修复

第一次在真实模型上测试（经 OpenAI 兼容中转，测了 Claude Haiku 4.5、Claude Sonnet 4.6、GPT-5.5），发现 v0.2 的模型接入实际上没有生效。详见 `docs/模型实测-2026-10-07.md`。

- **修复：模型接入**
  - Claude 返回的 JSON 包在代码块里，v0.2 解析失败后悄悄改用了规则。现在能从回复里正确取出 JSON。
  - 模型自造类别时，v0.2 会把整条承诺丢掉。现在不合法的类别丢弃；一条合法的都没有时改用规则。
  - 规则补漏：模型漏掉的句子（比如「提醒我…」）由规则补上；模型给的片段比整句短时，人物、时间也从规则补上。
  - 模型可以直接给出人名，但只接受原文里出现过的名字。
  - 遇到 429 或 5xx 重试一次；遇到 400 时去掉 `temperature` 和 `response_format` 再试。
- **修复：隐私**：问的是自己的事（「我答应过小李什么」）但没找到记忆时，不再发给模型做泛泛回答，避免模型编出一个像真的答案。
- **新增：工具**
  - `python run.py llm-check`：用三句虚构的话检查模型连接。
  - 配置文件 `~/.abs-lab/config.env`，优先级：环境变量 > 配置文件 > 默认值。
  - 新增 `ABS_LLM_TIMEOUT` 设置。
  - 每次调用模型都记一条审计（操作、结果、耗时，不记内容），`/统计` 里能看到调用次数和失败次数。
- **新增：评测**
  - `run_eval.py --llm` 走产品里的同一条路径（模型 + 规则补漏 + 隐私检查），`--only=` 可以分部分跑。
  - 新增 answers 部分：把问题当作消息交给系统，检查回复是否引用了正确的编号，或者明确拒答。
- **文档**：`docs/Tulpa-接入评估.md`。

## v0.2.0（2026-10-07）完整版初稿

### 新功能

- **一条消息多件事**：「我对花生过敏，我妈不吃辣」会出两张卡片，可以一起确认，也可以按编号分别处理。
- **别人的偏好和信息**：「我妈不吃辣」「张姐是我们部门经理」记在对应的人名下。为这个人安排事情时（例如「帮我妈订餐厅」）会想起来；只是提到这个人，不会提。
- **重复的事**：支持每天、工作日、每周、每月、每年，提醒发出后自动安排下一次。
- **逾期询问**：截止当天的提醒没有回应，第二天 10:00 会问一次「完成了吗」。安静模式下不问。
- **问过去的事**：「我上周答应谁什么了」按这件事说出口的时间来找；那段时间没有说过就拒答。
- **Obsidian 双向同步**：在 Markdown 里改标题、原话、due，或者勾选「完成」，都会读回数据库。删掉文件时会先问，不会直接删除记忆。
- **新命令**：改时间 #N、改内容 #N、标为敏感 #N、#N 改成：…、/搜索、/人物、/导出数据、/清空数据、/同步、/私密通道、/云端敏感。
- **Web**：
  - 后台线程定时检查提醒，支持浏览器通知；敏感提醒的通知只显示「有一条敏感提醒」。
  - 界面拆成模块：确认卡片下面直接带按钮，增加编辑、搜索、人物页和设置页，标签页可以用方向键切换。
- **数据**：可以导出全部数据为 JSON。清空全部数据要输入确认语，审计日志会保留。v0.1 的数据库可以原地升级。

### 修复

- 修复了 v0.1 保留集里的全部失败用例：
  - 「说好」不算承诺。
  - 「去医院复查」被当成待办，应该是约定。
  - 「简短的回复」没有归入沟通偏好。
  - 「上周答应谁」没有拒答。
  - 问「我对海鲜过敏吗」时，现在会明确说「没有记录过海鲜」，再列出已知的过敏。
- **隐私**：v0.1 接入模型时，会把原话（包括「我对芝麻过敏」）直接发给云端。现在调用模型之前先在本地检查：健康、过敏相关的内容默认不发；密码、证件号一律不发。这一点有假服务器测试覆盖。
- **人名识别**：「答应师兄」里的「答应」被当成了人名的一部分。这是独立保留集第一次运行时发现的问题，修复的是动词的通用处理，不是只针对这一句。

### 行为变化

- 健康、就医相关的承诺（复查、体检、吃药等）默认标为敏感，确认卡片上可以改成「一般」。
- 重复的事说「完成」，只完成这一次。说「不用了」，整个系列停掉，之后可以恢复。
- 风险表新增两项：`data.export`（medium）、`data.delete_all`（high）。

## M2 主动交互切片

- 增加主动消息意图路由、关心/预算展示策略与统一 Approval 状态机。
- 增加消息 SSE、Approval、Inbox API，并将旧网页确认卡迁移到统一 Approval。
- 被动输入来源继续留在后续里程碑。

## M5 学习与画像（2026-10-08）

- 新增结构化学习信号（180 天保留）、画像 CRUD/API、画像页和全局暂停学习开关。
- 统计规则只生成提案；画像必须通过 `profile` 审批，支持编辑后接受、拒绝抑制和证据复查。
- 已确认的提醒时间、主动程度上限和回复风格会进入运行时；删除画像后提醒恢复默认。
- 导出/清空覆盖画像、信号、任务、插件、事件和 Markdown 数据；审计日志保留。
- 新增 M5 学习、性能和安全边界评测脚本。

## M6 发布准备（2026-10-08）

- 增加 Tauri 2 桌面壳配置、Core 子进程归属处理和 macOS/Windows 构建脚本。
- 增加敏感提醒通知桥、无障碍基础 smoke 检查和键盘流程清单。
- 增加中文/英文 README、贡献指南、行为准则、Issue 模板、Security policy 和新人任务池。
- 增加四周内测计划、周报与最终报告模板；真实用户指标仍需在内测后填写。
