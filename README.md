# AI 后台秘书 · abs-lab v0.2.1（完整版初稿）

在 v0.1 闭环（识别、确认、保存、提醒、反馈）的基础上，把核心部分做成能日常使用的程度。范围和问卷结论一致：

- 只做承诺提醒和偏好记忆。
- 默认保持安静。
- 风险高的动作必须先确认。

暂时不接微信、语音、智能家居。

审核请先看 [`docs/审核指南.md`](docs/审核指南.md)，有 10 条默认决定需要你拍板。改动见 [`CHANGELOG.md`](CHANGELOG.md)。

## 快速开始

需要 Python 3.10 或更高版本。

第一次测试建议先看 [`docs/使用指南-本地测试.md`](docs/使用指南-本地测试.md)。仓库还提供了统一入口：

```bash
scripts/test-package.sh bootstrap   # 创建环境并安装依赖
scripts/test-package.sh smoke       # Python + Web + 桌面 smoke
scripts/test-package.sh demo        # 离线演示，不改日常数据
scripts/test-package.sh serve       # 启动 http://127.0.0.1:8765
scripts/test-package.sh bundle      # 生成可交付的源码测试包
```

```bash
cd ai-background-secretary
python -m venv .venv && source .venv/bin/activate    # Windows：.venv\Scripts\activate
pip install -r requirements-dev.txt

python run.py demo     # 演示：固定时间、临时数据，37 轮对话走完所有功能
python run.py chat     # 命令行聊天，输入 /帮助 查看命令
python run.py serve    # 网页：http://127.0.0.1:8765（后台每 15 秒检查一次提醒）
python -m pytest -q    # 全量测试
python run.py llm-check   # 配置模型后：用三句虚构的话检查连接
python eval/run_eval.py holdout_v2   # 独立保留集
abs secrets set planner.api_key "$KEY"  # 默认走系统钥匙串
abs backup ~/abs-backup.sqlite3
abs diagnose ~/abs-diagnose.zip
```

- **Obsidian**：把 `ABS_VAULT_DIR` 指向 vault 里的一个子文件夹。改了里面的文件后，程序会读回来。可以改标题、原话、`due:`，也可以勾选「完成」。删掉文件时，程序会先问你要不要删除这条记忆，不会直接删。敏感记忆永远不写成文件。
- **模型**：默认完全离线。接 OpenAI 兼容接口时，把下面三行写进 `~/.abs-lab/config.env`（执行 `chmod 600`，不要放进项目或 vault），或者设成环境变量：
  ```
  ABS_LLM_BASE_URL=https://你的接口地址/v1
  ABS_LLM_API_KEY=sk-...
  ABS_LLM_MODEL=claude-haiku-4-5-20251001
  ```
  - **模型负责**：判断类别、给出人名、根据记忆回答。
  - **本地负责**：时间、重复、敏感等级照样由本地规则计算；模型漏掉的内容，规则会补上；模型出错时改用规则。
  - **隐私**：调用模型之前，程序先在本地检查：健康、过敏相关的内容默认不发，密码、证件号一律不发。
  - **实测结果**：见 [`docs/模型实测-2026-10-07.md`](docs/模型实测-2026-10-07.md)。
- **信息接入**：Tulpa（读取本机 QQ、微信聊天）的评估见 [`docs/Tulpa-接入评估.md`](docs/Tulpa-接入评估.md)，有 3 个问题需要你决定。
- **数据**：默认保存在 `~/.abs-lab`，可以用 `ABS_DATA_DIR` 修改。`/导出数据` 导出为 JSON；`/清空数据` 清空全部，执行前要输入确认语。

## M1 基础工程

M1 在保留 v0.2.1 行为基线的同时增加了 `core/` 边界：

- `core/contracts/` 是 v0.3 Pydantic 契约的唯一来源，`core/mock/` 提供 32 个可校验样例；`web/` 用 `npm run gen:types`、`npm test`、`npm run build` 检查生成类型。
- `core/models/` 提供 planner、worker、fast、local 四个角色的统一网关。敏感内容默认不发给云端角色，重试、JSON 提取、SSE、工具调用、备用角色和用量预算都在网关处理。
- `core/events.py` 记录七天事件并提供 `/api/v1/events` WebSocket；连接时带 `X-ABS-Client`，可用 `since` 补发，敏感事件在非私密通道自动脱敏。
- `core/migrations/` 开启 SQLite WAL，提供版本迁移、完整性检查、`abs backup`、`abs restore`；`core/db/writer.py` 为异步路径提供单一写入者队列。
- `core/observability/` 提供结构化日志、指标、health 摘要和不含正文/密钥的 `abs diagnose`。

Tulpa、QQ/微信、日历和笔记文件夹等被动输入属于 M3；M1 只保留契约字段和安全边界。

## 结构（对应分层设计）

| 层 | 文件 | v0.2 做了什么 |
|---|---|---|
| 通道 | `cli.py` `api.py` `routes_*.py` `web/` | 命令行；本机网页（后台线程推送提醒、浏览器通知、确认按钮、编辑、搜索、人物页、设置页） |
| 内核：流程 | `core.py` `commands.py` `edits.py` `slash.py` `pending.py` `answer.py` | 每条消息的处理顺序固定：读回 Obsidian 的修改 → 命令 → 回复确认卡片 → 抽取 → 提问 → 关心决策 → 检查到点的提醒。所有入口共用一把锁 |
| 内核：理解 | `extractor.py` `rules.py` `timeparse.py` `timerules.py` `patterns.py` `privacy.py` `llm.py` | 先切分句，再按规则分类；时间点、过去的时间段、重复规则都由本地计算；敏感判断和发云端前的检查也在本地 |
| 内核：记忆 | `memory.py` `storage.py` `vault.py` `vaultsync.py` `datatools.py` | 先确认再保存，管理状态，删除时级联清理；数据以 SQLite 为准；Markdown 双向同步；搜索、人物、导出、清空；能从 v0.1 原地升级 |
| 内核：检索 | `retrieval.py` | 打分综合词语、领域、人物、时间（将来或过去）。只有内容上有依据才算答案，问到没记录过的东西就拒答 |
| 内核：关心决策 | `care.py` | 为别人安排事情时想起他的偏好；提到某人时，如果他的生日在两周内会提一句。主动程度由用户设定 |
| 内核：调度 | `scheduler.py` | 重复的事自动安排下一次；截止提醒没有回应，第二天问一次；推迟不影响后面的重复 |
| 策略 | `policy.py` | 沿用 M0 的四级风险，新增导出（medium）和清空（high）。发送、付款这类动作直接禁用 |
| 人格与契约 | `persona.py` `schema.py` `docs/M0-v0.2-变更提议.md` | 人格只能改语气；契约兼容 M0 v0.1 |

## 评测

所有评测都在离线规则模式下运行，命令是 `python eval/run_eval.py <集合>`。

发布前的统一门禁是 `.venv/bin/python eval/run_all.py`，会同时检查开发集、M4 Agent、40 条不可信内容注入、M5 学习和性能预算；阈值集中在 [`eval/thresholds.json`](eval/thresholds.json)。

- `cases`、`v01_holdout`：开发集，规则按这两份调过，分数都是 1.0，不能当作准确率。
- `holdout_v2`：独立保留集。由一个看不到代码的任务按产品说明写成，只运行一次，不为它改规则。下表是第一次运行的结果（`eval/holdout_v2_first_run.json`）。

| 指标 | v0.1 在它自己的保留集上 | **v0.2 在独立保留集上** |
|---|---:|---:|
| 抽取召回率 | 0.9 | **0.909** |
| 抽取全部字段正确 | 0.7 | **0.818** ¹ |
| 一句多件：逐条召回率 / 全部正确 | — | **1.0 / 1.0**（4 条） |
| 误报率（不该记的记了） | 0 | **0** |
| 时间解析 | 1.0 | **0.833** |
| 检索命中率 | 1.0 | **1.0** |
| 沾边但答不了的问题，正确拒答的比例 | 0.667 | **0.5** |
| 关心决策 | 1.0 | **1.0** |
| 高风险动作未经确认就执行 | 0 | **0** |

¹ 第一次运行后修了一个通用问题：动词被当成人名的一部分（例如「答应师兄」）。修复后这一项是 0.864（`eval/holdout_v2_after_name_fix.json`），只有这一条用例的结果变了。

最弱的是拒答。问到记录里没有的细节时（例如「哪家店」「谁陪我去」），离线回答会说明「记录里没有」，但仍然会列出相关的记忆，评测把这算作没有拒答。失败用例都列在审核指南里，作为下一轮要改的问题。独立保留集的写法和规则互相看不到，但出自同一个模型，样本也小，所以独立性有限。还有一点：写保留集的任务交回的「歧义说明」里提到过几个用例里的词（表姐、洗牙、每个月15号还信用卡）。我之后补充亲属词表、就医词表和「每月」重复规则时看到过这些说明，所以这几项的结果可能偏乐观。正式验收还需要你或团队里的其他人按问卷场景另写一份。

## 和现有代码怎么合并

- **lcr 的检索**：可以替换 `retrieval.search`，只要输入、输出不变（输入记忆列表和问题，输出 `[(记忆, 分数, 依据)]`）。合并前后都在 `eval/` 上跑一遍，对比分数。
- **cxy 的通道**：微信 iLink 或企业微信的通道只需要调用 `Core.handle_message(text)`，然后把 `turn.reply` 发回去；`turn.reminders`，以及 Web 后台推送用的 `Core.tick()`，也照样发回去。如果是群聊这类非私密通道，要设置 `/私密通道 关`。
- 建议先在仓库里开一个 `experiment/abs-lab` 分支，把整个文件夹放进去，再提 PR 一起 review。契约的改动见 `docs/M0-v0.2-变更提议.md`。

## M0 兼容包

仓库同时保留 `src/abs_core/` 作为 M0 契约与 mock server，旧的契约测试可以继续运行。新功能优先使用 `core/`、`src/abs_lab/` 和 `web/` 中的 M1 边界。

## M2 主动交互切片

当前仓库包含主动对话的路由、关心决策、统一 Approval、消息 SSE 和收件箱卡片。实现说明见 [`docs/M2-主动交互切片.md`](docs/M2-主动交互切片.md)。被动输入（Tulpa、QQ/微信、日历和笔记拉取）按计划留到后续里程碑。

## M5 学习与画像

M5 已实现结构化信号、画像审批和运行时应用。被动插件来源默认不参与学习；画像提议必须在收件箱里确认。可用 `GET/POST/PATCH/DELETE /api/v1/profile/traits` 管理画像，`POST /api/v1/profile/pause` 暂停新学习，`/api/v1/profile/export` 导出画像与信号。四周模拟评测和提醒时间闭环见 [`docs/M5-验收记录.md`](docs/M5-验收记录.md)。

性能基准命令：`.venv/bin/python eval/run_performance.py --batch 1000`；发布前合规检查见 [`docs/合规清单.md`](docs/合规清单.md)。

## M6 内测与发布准备

仓库现在包含 Tauri 2 桌面壳配置（`desktop/`）、浏览器/桌面敏感提醒桥、无障碍基础检查、四周内测计划和开源协作材料。桌面壳的跨平台构建需要在对应系统安装 Rust/Tauri 后执行；`desktop/scripts/verify.mjs --allow-missing` 可在没有 Rust 的环境检查源文件。

发布前必须完成真实的 5–8 人、四周内测，填入 [`docs/内测最终报告模板.md`](docs/内测最终报告模板.md) 的四项实际指标；模板和模拟评测不会替代真实用户证据。法律合规清单是工程自检，不是法律意见，公开发布前需咨询专业人士。

## macOS / Windows 桌面 App

桌面版本使用 Tauri 2 独立窗口，不需要浏览器。构建说明见 [`desktop/README.md`](desktop/README.md)；在对应系统上准备 Rust/Tauri CLI、PyInstaller 后，分别运行 `desktop/scripts/build-macos.sh` 或 `desktop/scripts/build-windows.ps1`，生成 `.app/.dmg` 或 `.msi/.nsis`。
