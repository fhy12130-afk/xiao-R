# Contributing

当前主力系统位于 [`xiaor-cluster/`](xiaor-cluster/README.md)，包含小r 集群、Web 工作台和桌面壳。早期单机原型 abs-lab 的核心、应用与桌面壳分别位于 `core/`、`src/abs_lab/` 和 `desktop/`。

从公开仓库克隆后，下文的命令都在仓库根目录运行（以下使用 bash）。

```bash
git clone https://github.com/fhy12130-afk/xiao-R.git
cd xiao-R
python -m venv .venv && source .venv/bin/activate
```

## 小r 集群与工作台

```bash
python -m pip install -r xiaor-cluster/workbench/requirements.txt pytest
python -m pytest -q tests/test_xiaor_cluster_core.py tests/test_xiaor_workbench_sync.py tests/test_repo_tooling.py
```

桌面壳在 `xiaor-cluster/desktop-app/`，构建和安装步骤见[桌面端打包说明](xiaor-cluster/desktop-app/README.md)。

## 早期单机原型 abs-lab

```bash
python -m pip install -e ".[dev]"
python -m pytest -q --ignore=tests/test_xiaor_cluster_core.py --ignore=tests/test_xiaor_workbench_sync.py --ignore=tests/test_repo_tooling.py
python -m ruff check core src/abs_lab tests eval --select F --ignore F401,F403
node scripts/web-check.mjs          # 界面：语法、导入、不写 HTML
```

界面改动还要在真实浏览器里走一遍核心流程（需要 `pip install playwright==1.55.0 && python -m playwright install chromium`）：

```bash
ABS_DATA_DIR=$(mktemp -d) ABS_OFFLINE=1 python run.py serve --port 8799 &
python scripts/ui-smoke.py --base http://127.0.0.1:8799
```

界面代码在 `src/abs_lab/web/`，规范见 `docs/设计规范.md`。新增数据字段要同步更新 `docs/数据地图.md` 和导出/删除测试。运行完整发布预检 `scripts/release-check.sh` 前，请先安装上面两组依赖，脚本会运行整个仓库的 Python 测试。

## PR 要求

- 常规变更先在 Issue 说明用户场景与验收标准，再提交一个小而完整的变更。漏洞请按[安全政策](SECURITY.md)私密报告。
- 请勿将真实聊天、密钥、诊断包或个人 vault 文件放入 Issue、测试 fixture 或提交历史。
- 描述触发场景、行为变化和风险。
- 契约、风险等级、数据字段和隐私边界变动需要在 PR 中明确说明。
- 为每条验收标准提供自动化测试或说明人工测试步骤。
- 高风险动作必须保持审批；外部内容必须作为不可信数据处理。
- 用户可见变化写入 `CHANGELOG.md`。
