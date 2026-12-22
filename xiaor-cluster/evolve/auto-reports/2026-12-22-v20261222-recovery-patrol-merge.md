# 【小r自主迭代】自动续查自愈与巡检诊断增强合并发布（3 项提案）

> 🤖 **自主迭代声明**：以下 3 项核心实现与配套单测均由 **小r（Xiao-R）自迭代闭环（`evolver` + `gpt-6.3-astra` + 独立双审）** 自动产出（Gemini 全部 `pass`、Claude 0 `block`），经人工三方合并复核并在 `fhy-center` 真机跑通 93/93 回归测试后晋升为稳定基线 `lkg`。

- **迭代来源**：小r 自主迭代（`auto_evolved: true`，人工合并核准）
- **日期**：2026-12-22
- **合并提案 ID**：
  - `20261220-184736-62b9ad060e`（任务超时或卡死中止时自动核查现状并续跑，不再反问用户）
  - `20261222-032009-880e2b5924`（巡检自维护异常信封解析、失败强制复验与 24h 原因统计）
  - `20261222-032009-fhy-health-tunnel-service`（`fhy-health-tunnel.service` 10 秒单调时钟稳定窗与重启循环诊断）
- **发布版本 SHA**：`v20261222-recovery-patrol-merge`
- **内部基线提交**：`2909cd354eb62be073dd8a7ca8cbaa29d589d10a`
- **涉及文件**：`alwayson.py`, `patrol.py`, `tests/test_alwayson_recovery.py`, `tests/test_patrol_selfheal.py`, `tests/test_patrol_health_tunnel.py`
- **独立复核引擎**：`gemini-agy` (3/3 pass), `claude-api` (0 block), 人工合并核准
- **沙箱验证主机**：`fhy-center`（93/93 Linux 单测全绿 + 本地 267 tests & 64 subtests 全绿）
- **健康观测结论**：已通过 `/ping` 与 0-token 巡检复验，正式晋升为 `lkg`（稳定基线）
