# Contributing

感谢贡献。先在 issue 里说明用户场景和验收标准，再提交一个小而完整的变更。契约、风险等级、数据字段和隐私边界变动需要在 PR 中明确说明。

## 开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
python -m ruff check core src/abs_lab tests eval --select F --ignore F401,F403
node scripts/web-check.mjs          # 界面：语法、导入、不写 HTML
```

界面改动还要在真实浏览器里走一遍核心流程（需要 `pip install playwright==1.55.0 && python -m playwright install chromium`）：

```bash
ABS_DATA_DIR=$(mktemp -d) ABS_OFFLINE=1 python run.py serve --port 8799 &
python scripts/ui-smoke.py --base http://127.0.0.1:8799
```

界面代码在 `src/abs_lab/web/`，不用构建工具，规范见 `docs/设计规范.md`。提交前运行 `scripts/release-check.sh`。不要把真实聊天、密钥、诊断包或个人 vault 文件放入 issue、测试 fixture 或提交历史。新增数据字段要同步更新 `docs/数据地图.md` 和导出/删除测试。

## PR 要求

- 描述触发场景、行为变化和风险。
- 为每条验收标准提供自动化测试或说明人工测试步骤。
- 高风险动作必须保持审批；外部内容必须作为不可信数据处理。
- 用户可见变化写入 `CHANGELOG.md`。
