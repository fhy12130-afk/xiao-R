# 存量 17 个学术与工具 Skill 梳理与整理对照表

> 整理日期：2026-12-08  
> 原目录完整备份：`~/.gemini/config/skills-backup-20261208-presync.tar.gz`（848 条目 / 75 MB，已校验完整）  
> 核心原则：**只归档不删除**——所有移出默认启用的旧版/重叠 Skill 均原样保留在 `skills-hub/_archive/`，随时可一行 `skills-sync enable <target> _archive/<name> --apply` 恢复。

## 一、总览与精简效果

| 分类 | 原存量 | 主线默认启用 | 移入 `_archive/` | 关键收益 |
|---|---:|---:|---:|---|
| 论文配图与版式类 | 7 | **3** | 4 | 清除 3 个指向不存在 `../docs/` 与缺失兄弟 Skill 的半残包 + 1 个缺少 `pubfig`/`pubtab` 依赖的重叠绘图包，消除约 57% 配图提示词冗余与误触发 |
| 学术写作、润色与审稿类 | 9 | **8** | 1 | 消除早期纯文字自查清单 `paper-self-review` 与 v6.0 脚本化 `paper-audit` 的正面撞车；明确中英文 LaTeX、审稿/Rebuttal、引文核验、中英去 AI 味的触发边界 |
| 通用工具类（工作站） | 1 | **1** | 0 | `colab-operator` 归入 `tools/`，与中枢 Worker 的 `colab-l4-sweep` / `autoresearch` 统一分层 |
| **合计（工作站存量）** | **17** | **12** | **5** | 每次会话上下文减少 5 个高冲突 Skill 描述，全库 0 断链 |

---

## 二、逐项整理对照表与触发边界

### A. 论文配图与版式类（7 → 3 启用 + 4 归档）

| 原 Skill 名称 | 归属路径 | 状态 | 体积 / 脚本 | 定位与触发边界 | 处置依据 |
|---|---|---|---|---|---|
| `academic-figure-skill` | `academic/academic-figure-skill` | **主线启用** (`academic-figures`) | 83 MB / 17 个 QA 与绘图脚本 | **主入口 1：科研实验数据图代码生成与 CNS 级质检**（matplotlib/R 矢量图绘制、配色、尺寸/字号/导出校验，自带 `references/color-palettes.md`） | 功能最完备、具备完整脚本与图鉴，覆盖数据绘图全链路 |
| `academic-figure-prompt` | `academic/academic-figure-prompt` | **主线启用** (`academic-figures`) | 12 KB / 含 `json-schema.md` | **主入口 2：模型框架图 / 架构图 / 模块细节图 JSON Spec**（`exact_text` 锁字与版块布局规范，供 AI 生图/示意图设计） | 与代码数据图完全互补，零重叠；注：上游引用 `../docs/palettes.md` 缺失，见 Open Questions |
| `paperfit` | `academic/paperfit` | **主线启用** (`academic-figures`) | 20 KB | **主入口 3：LaTeX 渲染 PDF 逐页视觉排版闭环修复**（图表溢出、浮动体漂移、可读性与页数预算控制） | 位于成稿编译后视觉修复环节，与绘图/写作完全正交 |
| `academic-figure-workflow` | `_archive/academic-figure-workflow` | **归档（默认关闭）** | 4 KB / 无脚本 | 原多技能包总路由 | 引用的 `../docs/palettes.md`、`../docs/missing-info-policy.md` 及 3 个兄弟 Skill（`academic-repo-analyzer` / `academic-figure-architecture-extractor` / `academic-figure-prompt-pastel`）均不存在，必然断链与误触发 |
| `academic-figure-paper-analyzer` | `_archive/academic-figure-paper-analyzer` | **归档（默认关闭）** | 4 KB / 无脚本 | 原多技能包章节配图规划 | 依赖缺失的 `../docs/`；规划步骤与 `academic-figure-skill` Step -1~1 高度重叠 |
| `academic-figure-color-expert` | `_archive/academic-figure-color-expert` | **归档（默认关闭）** | 4 KB / 无脚本 | 原多技能包配色选择 | 强依赖缺失的 `../docs/palettes.md`（自身无色表）；配色规范已被 `academic-figure-skill/references/color-palettes.md` 覆盖 |
| `publication-chart-skill` | `_archive/publication-chart-skill` | **归档（默认关闭）** | 136 KB / 仅环境检测脚本 | 基于 `pubfig`/`pubtab` 的科研图表与 Excel→LaTeX 表格 | 绘图触发词与 `academic-figure-skill` 高度重叠，且本机未安装 `pubfig`/`pubtab`；LaTeX 三线表已由 `latex-paper-en` 覆盖 |

### B. 学术写作、润色与审稿类（9 → 8 启用 + 1 归档）

> **依赖保护说明**：`paper-audit`（v6.0.0）在执行 `.tex` 脚本化检查时会自动从同级父目录解析 `latex-paper-en/scripts` 与 `latex-thesis-zh/scripts`。将 v6.0 套件四件套全部放在 `academic/` 并在目标目录平级软链，可同时满足解析相对路径与真实路径两种查找方式。

| 原 Skill 名称 | 归属路径 | 状态 | 版本 / 脚本 | 定位与触发边界 | 处置依据 |
|---|---|---|---|---|---|
| `latex-paper-en` | `academic/latex-paper-en` | **主线启用** (`academic-writing`) | v6.0.0 / 24 脚本 | **英文期刊/会议 `.tex` 论文主力**：编译修复、期刊格式、参考文献、章节写作、Related Work、三线表、伪代码、英文论文去 AI 味、换投 | 英文论文核心引擎，且为 `paper-audit` 兄弟依赖 |
| `latex-thesis-zh` | `academic/latex-thesis-zh` | **主线启用** (`academic-writing`) | v6.0.0 / 全套脚本 | **中文硕博 `.tex` 学位论文主力**：XeLaTeX、GB/T 7714、模板/规范终检、盲审隐匿、**学位论文评阅书**逐条回复 | 中文学位论文核心引擎，且为 `paper-audit` 兄弟依赖；明确不负责期刊 Rebuttal |
| `paper-audit` | `academic/paper-audit` | **主线启用** (`academic-writing`) | v6.0.0 / 28 脚本 | **审稿人视角深度体检与投稿门控（Gate）**：支持 `.tex`/`.typ`/`.pdf`，含 `PRESUBMISSION` 机械检查与修订路线图（只审不直接改源码） | 唯一高配脚本化审稿引擎，完全覆盖 `paper-self-review` |
| `cover-letter` | `academic/cover-letter` | **主线启用** (`academic-writing`) | v6.0.0 / 10 脚本 | **投稿信（Cover Letter）专用**：生成、优化、稿件证据对齐检查（align-check）、期刊匹配评估 | 与 v6.0 套件同源，专注投稿信无替代 |
| `review-response` | `academic/review-response` | **主线启用** (`academic-writing`) | v0.1.0 / 含参考模板 | **期刊/会议审稿意见回复（Rebuttal）专用**：解析审稿意见、制定应对策略、撰写正式 Rebuttal 与语气把控 | 填补 `latex-thesis-zh` 与 `paper-audit` 空白，无重叠 |
| `citation-verification` | `academic/citation-verification` | **主线启用** (`academic-writing`) | v0.1.0 / 3 个 API 核验脚本 | **防 AI 假引文外部权威核验**：内置 `api-clients.py`/`verify-citations.py`/`format-checker.py`，对接 CrossRef/DOI/arXiv/Semantic Scholar 核实文献真实性 | 与 `latex-paper-en` 的本地 bib 语法检查互补，具备真实联网核验脚本 |
| `academic-humanizer` | `academic/academic-humanizer` | **主线启用** (`academic-writing`) | v0.3.3 / 含示例与规则 | **英文学术散文与基金申请书（NSF/NIH）去 AI 味**：聚焦英文学术语域与「主张-证据强度严格匹配」（Layer 6 基金本子规则） | 与 `shuorenhua` 按语种与基金场景分工（详见下方 Open Questions） |
| `shuorenhua` | `academic/shuorenhua` | **主线启用** (`academic-writing`) | 中文/通用 / 含参考 | **中文及通用文本去 AI 味 / 去翻译腔 / 去套话**：克制改写、严守事实/代码/责任主体、支持只标问题 | 日常中文文稿、说明文档、中文段落润色主力，与 `academic-humanizer` 互补 |
| `paper-self-review` | `_archive/paper-self-review` | **归档（默认关闭）** | v0.1.0 / 无脚本 | 早期纯文字版投稿前自查清单 | 功能与触发词（"review paper" / "self-review" / "audit claims"）100% 被 v6.0 脚本化 `paper-audit` 超集覆盖 |

### C. 通用工具类（工作站 1 + 中枢 Worker 2 = 3 启用）

| Skill 名称 | 归属路径 | 典型启用目标 | 触发边界 |
|---|---|---|---|
| `colab-operator` | `tools/colab-operator` | 工作站 `{agy,claude,codex}` | 本机调用官方 `colab` CLI（支持 A100/H100/TPU/L4 全权限） |
| `colab-l4-sweep` | `tools/colab-l4-sweep` | 训模 Worker `{claude,codex}` | 受限调用封装工具（仅限 L4，硬拦截 A100/H100/TPU） |
| `autoresearch` | `tools/autoresearch` | 训模 Worker `claude` | 面向指标驱动的自主迭代实验闭环 |

---

## 三、推荐调用心智图（避免选错 Skill）

- **写英文期刊/会议 `.tex`** → `latex-paper-en`
- **写中文硕博 `.tex` / 回学位评阅书** → `latex-thesis-zh`
- **投稿前当审稿人全面把关 / 门控** → `paper-audit`
- **核查引用是否真实防假文献** → `citation-verification`
- **写/核对投稿信** → `cover-letter`
- **写期刊/会议审稿回复（Rebuttal）** → `review-response`
- **英文论文/基金本子去 AI 味 + 控过度主张** → `academic-humanizer`
- **中文段落/通用文档去 AI 味与翻译腔** → `shuorenhua`
- **用代码画 CNS 级实验数据图** → `academic-figure-skill`
- **写框架图/架构图 JSON Prompt** → `academic-figure-prompt`
- **编完 PDF 后修图表溢出与版面** → `paperfit`

---

## 四、待用户确认项（Open Questions）

1. **`publication-chart-skill` 归档取舍**：因本机未安装 `pubfig`/`pubtab` 且绘图触发词与 `academic-figure-skill` 重叠，已归入 `_archive/`；若后续计划用它批量将 Excel 转为 LaTeX 表格，是否需要提前安装工具并重新启用？
2. **`academic-humanizer` 与 `shuorenhua` / `latex-paper-en` 双保留策略**：当前两者按「英文学术/基金本子 vs 中文/通用去 AI 味」双保留；若希望进一步精简英文润色入口（只留 `latex-paper-en` 内置去 AI 味 + `shuorenhua`），可一键将 `academic-humanizer` 移入 `_archive/`。
3. **`academic-figure-prompt` 缺失上游 `../docs/palettes.md`**：该技能本身保留了完整的 `json-schema.md`，但正文里仍指向不存在的 `../docs/palettes.md` 与 `../docs/missing-info-policy.md`；是否希望后续将其精简配色表直接内联进该 Skill（或保持上游原件不改）？
