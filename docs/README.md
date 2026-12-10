# 文档索引

当前主力系统位于 [`xiaor-cluster/`](../xiaor-cluster/README.md)。部署小r 集群请看 [WSL2 / Ubuntu 安装指南](../xiaor-cluster/install/WSL-GUIDE.md)，使用 Web 工作台请看[工作台说明](../xiaor-cluster/workbench/README.md)，构建 macOS 或 Windows 桌面壳请看[桌面端打包说明](../xiaor-cluster/desktop-app/README.md)。

使用 `git clone https://github.com/fhy12130-afk/xiao-R.git` 克隆，进入 `xiao-R/`，按[贡献指南](../CONTRIBUTING.md)安装所需依赖。以下命令从仓库根目录运行。

| 系统 | 测试命令 |
|---|---|
| 小r 集群、工作台与仓库工具 | `python -m pytest -q tests/test_xiaor_cluster_core.py tests/test_xiaor_workbench_sync.py tests/test_repo_tooling.py` |
| 早期单机原型（`core/`、`src/abs_lab/`、`desktop/`） | `python -m pytest -q --ignore=tests/test_xiaor_cluster_core.py --ignore=tests/test_xiaor_workbench_sync.py --ignore=tests/test_repo_tooling.py` |

以下文档记录早期单机原型 abs-lab 的使用、设计和发布过程。

部分文档里的 `[[双向链接]]` 是 Obsidian 语法，在 GitHub 上点不开，按下面的目录找就行。完整开发计划（任务卡、里程碑、分工）在负责人的 Obsidian 知识库里，不在仓库中。

## 使用

| 文件 | 内容 |
|---|---|
| [使用指南-本地测试.md](使用指南-本地测试.md) | 安装、启动、测试和打包的命令 |
| [审核指南.md](审核指南.md) | 当前默认行为（健康内容默认算敏感、明说「记住」才直接保存等），以及每条为什么这样定 |

## 设计与契约

| 文件 | 内容 |
|---|---|
| [设计规范.md](设计规范.md) | 界面的颜色、字体、布局、组件、文案和无障碍底线 |
| [契约-v0.3-冻结记录.md](契约-v0.3-冻结记录.md) | 当前数据契约，代码以 `core/contracts/` 为准 |
| [数据地图.md](数据地图.md) | 每类数据存在哪里、怎么导出、怎么删除 |
| [威胁模型.md](威胁模型.md) | 攻击面和对应的防护 |
| [学习边界.md](学习边界.md) | 画像能学什么，不能学什么 |

## 插件

| 文件 | 内容 |
|---|---|
| [插件开发指南.md](插件开发指南.md) | 写一个插件的最短路径 |
| [插件清单规范.md](插件清单规范.md) | `plugin.toml` 字段 |
| [插件安全说明.md](插件安全说明.md) | 插件的安全基线 |
| [插件审核清单.md](插件审核清单.md) | 上架前的检查项 |
| [Tulpa-接入评估.md](Tulpa-接入评估.md) | 读取本机 QQ 和微信的风险评估 |

## 质量与评测

| 文件 | 内容 |
|---|---|
| [评测规则.md](评测规则.md) | 开发集和保留集怎么管理 |
| [性能预算与长运行测试.md](性能预算与长运行测试.md) | 性能阈值 |
| [无障碍检查.md](无障碍检查.md) | 键盘和读屏检查记录 |
| [模型实测-2026-10-07.md](模型实测-2026-10-07.md) | 真实模型的抽取结果 |
| [模型选型-2026-10-07.md](模型选型-2026-10-07.md) | 各模型角色的默认选择。注意：其中「计划质量」和「费用」两列在 `eval/` 里找不到原始数据 |

## 里程碑记录

[M1](M1-完成报告.md) · [M2](M2-主动交互切片.md) · [M3](M3-完成切片.md) · [M4](M4-完成切片.md) · [M5](M5-验收记录.md) · [M6](M6-验收记录.md)

这些记录是各里程碑完成时团队的自评。验收项是否达成，以开发计划里的任务卡为准。

## 内测与发布

| 文件 | 内容 |
|---|---|
| [内测计划.md](内测计划.md) | 5–8 人、四周的内测安排 |
| [内测周报模板.md](内测周报模板.md)、[内测最终报告模板.md](内测最终报告模板.md) | 内测记录模板 |
| [可用性测试报告.md](可用性测试报告.md) | 可用性测试模板 |
| [合规清单.md](合规清单.md) | 公开发布前的工程自检。这不是法律意见 |
| [新人任务池.md](新人任务池.md) | 适合第一次贡献的任务 |
