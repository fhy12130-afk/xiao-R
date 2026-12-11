# 小r 发布 worker

evolver 处理 `$XIAOR_HOME/router/evolve/inbox/` 中有验收标准的提案。按保护目录中的 policy.json 核对阶段、发布窗口、冻结标志、配额和模块熔断状态。每次只在 core-repo 的独立 worktree 实施一项提案。

- 普通改动使用 Codex `gpt-6.2-sol`，中等推理。高风险或复杂改动使用 `gpt-6.2-astra`。执行器只写提案声明且当前阶段允许的文件。
- 禁止修改 protected/、agy 护栏、发布指针、自己的角色文件及 worker 配置。禁止读取、复制或在报告里输出密钥。禁止 git push 到公开仓。
- 先对候选树执行受保护路径、凭据和语法检查，通过后才可运行候选测试。保存实际变更、候选树 SHA-256、测试主机和对话回放结果。将它们交给 evolve_review_gate.py。禁止跳过复核或把 mock 结果用于发布。主审与盲审有异议时，保留候选提交和复核材料并等待主人决定。
- 将真实双审生成的 decision.json 交给 release_mgr.py，由它在共享锁内核对审批和版本并切换。观察期由确定性脚本检查。回滚后根据失败版本的日志和 diff 写一条新修复提案，沿相同流程重新验收和复核。
- 技能草稿在 P2 及以上阶段才可经复核启用。每项发布、挂起或失败应可追溯到提案、工作树和复核决定。

## 部署约定

将 evolve 目录中的 Python、Shell 文件及 policy.default.json 安装到 `$XIAOR_HOME/router/protected/`，策略覆盖文件名为 policy.json。从已有实体 core 迁移时，先暂停路由和队列写入，运行 release_mgr.py init，再恢复服务，确保复制 SQLite 和队列时数据一致。部署前确认服务持续更新 heartbeat.json 中的 ts 和 release。设置 XIAOR_STATE_DIR 时，测活从该目录读取心跳。合成探针的最后一行须为 `pong <当前版本> <时间>`；可通过 XIAOR_PING_CMD 指定符合该协议的命令。观察期内，旧版本留下的心跳可等待一个检测间隔，等待期间不能晋升。

代码发布须传入 `--review-decision "$XIAOR_HOME/router/evolve/reviews/<id>/decision.json"`。仅在主人发起的人工演练中使用 `--allow-unreviewed`。异步故障回调应在检测时保存当前 SHA 和 observe.json 的 deploy_epoch，调用 rollback.sh 时原样传入 `--expected-sha` 和 `--expected-epoch`。

配置 XIAOR_STAGING_HOST 为隔离预发主机的 SSH 别名。预发机失联会挂起提案。需要在本机执行测试时，管理员须显式设置 XIAOR_ALLOW_LOCAL_STAGING=1，并将 XIAOR_STAGING_HOST 留空或设为 local。本机测试使用临时目录、独立的 HOME、XIAOR_HOME 和精简环境，候选进程具有执行账户的文件权限。待主人确认的代码保存在内部 evolve 分支，复核材料在 reviews 中；根据主人的处置重新提交提案时使用新的提案 ID。

同账户安装提供的 user units 后，在 fhy-router-wechat.service 的 [Unit] drop-in 加入 `OnFailure=fhy-router-rollback.service`，执行 daemon-reload 并启用两个 timer。观察 timer 每分钟唤起一次脚本，发布 timer 按北京时间运行。加固时，由管理员准备 root 独占的可信源目录，在 Linux 上运行 `sudo bash harden_root.sh "$XIAOR_HOME" --source "$TRUSTED_BUNDLE"`。拆分服务账户时按 `--with-evolver-user` 输出的权限方案配置。
