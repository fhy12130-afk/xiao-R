# Contributing

感谢贡献。先在 issue 里说明用户场景和验收标准，再提交一个小而完整的变更。契约、风险等级、数据字段和隐私边界变动需要在 PR 中明确说明。

## 开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
python -m ruff check core src/abs_lab tests eval --select F --ignore F401,F403
cd web && npm ci && npm test && npm run build
```

提交前运行 `scripts/release-check.sh`。不要把真实聊天、密钥、诊断包或个人 vault 文件放入 issue、测试 fixture 或提交历史。新增数据字段要同步更新 `docs/数据地图.md` 和导出/删除测试。

## PR 要求

- 描述触发场景、行为变化和风险。
- 为每条验收标准提供自动化测试或说明人工测试步骤。
- 高风险动作必须保持审批；外部内容必须作为不可信数据处理。
- 用户可见变化写入 `CHANGELOG.md`。
