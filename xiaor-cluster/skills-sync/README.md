# `skills-sync` — 跨端中央 Skills 星型同步与软链分发工具

与 `mem-sync` 同构的**零第三方依赖** Python 3.9+ CLI，将全设备、全 CLI（Antigravity / Claude Code / Codex / 小r / 重型 Worker）的 Skills 统一托管在中央 Git 裸库 `skills-hub.git` 中，按声明式 `manifest.yaml` 通过符号链接（symlink）精准落盘。

## 目录规范（四层 + 归档）

```text
skills-hub/
├── manifest.yaml         # 声明分组（groups）与 node × target/CLI 启用矩阵
├── core/                 # 小r 通用轻量 Skill（如 patrol-briefing、obsidian-notes 等）
├── equip/                # 可选重型装备卡（如 equip-hpc-ops、equip-ml-train）
├── academic/             # 学术写作、审稿、润色、科研配图与排版
├── tools/                # 通用算力与工程工具（如 colab-operator、autoresearch 等）
└── _archive/             # 冗余/旧版归档区（只归档不删除，可随时重新 enable）
```

## 环境变量与配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `SKILLS_SYNC_CONFIG` | `~/.config/skills-sync/config.json` | 本机节点配置（node、repo、remote、`path_vars`） |
| `SKILLS_SYNC_STATE_DIR` | `~/.local/state/skills-sync` | 运行态锁、同步状态、托管清单与切软链前的实体备份 |
| `SKILLS_HUB_DIR` | 读取 `config.json` 的 `repo` | 可选覆盖本地 `skills-hub` 工作区路径 |
| `XIAOR_HOME` | 读取 `path_vars` 或回退 `~/.xiaor` | 用于展开 `manifest.yaml` 中的 `${XIAOR_HOME}` 路径变量 |

## 快速开始

### 1. 客户端接入已有中枢（Mac / WSL2）

```bash
install -m 755 skills-sync ~/.local/bin/skills-sync
skills-sync init \
  --node my-workstation \
  --role client \
  --remote ssh://hub-server/data/skills-hub.git \
  --repo ~/.skills-hub
skills-sync apply
skills-sync status
```

### 2. 单机独立初始化（WSL2 `--mode standalone`）

```bash
skills-sync init \
  --node local-hub \
  --role hub \
  --remote "${XIAOR_HOME:-$HOME/.xiaor}/skills-hub.git" \
  --repo "${XIAOR_HOME:-$HOME/.xiaor}/skills-hub" \
  --path-var "XIAOR_HOME=${XIAOR_HOME:-$HOME/.xiaor}" \
  --create-hub
```

## 子命令与 `--json` 调用规范（供 Web 工作台对接）

| 子命令 | 说明 | 关键 JSON 字段 |
|---|---|---|
| `skills-sync status --json` | 同步状态 + 本机各目标软链健康度 | `ok`, `node`, `hub_dir`, `repo`, `remote`, `head`, `dirty_files`, `ahead`, `behind`, `broken_links`, `drift_count`, `targets_count`, `skills_count`, `targets[]`, `last_sync_str` |
| `skills-sync list [--category C] [--target N/T] --json` | 全库技能目录 + 全节点 `node/target` 矩阵 | `ok`, `categories[]`, `groups{}`, `skills[]{id,name,category,title,version,description,rel_path,archived,file_count,size_bytes,enabled_on[]}`, `targets[]{id,node,target,cli,label,dir,is_local,enabled_skills[],active_links[],broken_links[],unmanaged[]}`, `manifest_path` |
| `skills-sync enable <node/target> <skill\|@group> [--apply] [--sync] --json` | 为任意本机或远端目标启用技能/分组 | `ok`, `action`, `target_id`, `changed`, `changed_items[]`, `enabled_skills[]`, `applied`, `apply_result?`, `sync_result?` |
| `skills-sync disable <node/target> <skill\|@group> [--apply] [--sync] --json` | 禁用直接技能或从分组继承的技能（写入 `disabled`） | 同上 |
| `skills-sync apply [--target T] [--dry-run] --json` | 按 `manifest.yaml` 生成/更新本机软链 | `ok`, `node`, `dry_run`, `results[]{target,dir,enabled_count,created[],updated[],unchanged[],removed[],pruned_broken[],backed_up[],unmanaged_kept[],missing_skills[]}` |
| `skills-sync sync [--apply\|--no-apply] [--quiet] --json` | 双向 Git 增量同步（默认同步后自动 `apply`） | `ok`, `state`, `action`, `head`, `conflicts_created[]`, `apply_results[]?` |
| `skills-sync audit [--strict] --json` | 校验 `SKILL.md` frontmatter、重名、manifest 完整性、软链断链与相对路径引用 | `ok`, `skills_total`, `skills_active`, `skills_archived`, `broken_links_count`, `errors[]`, `warnings[]`, `dangling_relative_refs[]`, `unmanaged_entries{}` |

## 安全护栏

- **绝不触碰点文件与系统目录**：如 Codex 的 `.system/`、`.DS_Store` 等一律原样保留。
- **绝不误删非托管用户目录**：仅清理托管记录中名称、目的路径都匹配的旧链接与断链。手动创建或改指向的链接会保留；若它占用了需要新建的技能链接位置，apply 会报错。
- **切软链前自动完整备份**：若目标目录下已有与启用技能同名的实体目录，先完整移入 `~/.local/state/skills-sync/backups/<node>/<target>/<timestamp>/<skill>` 再建立软链，零数据丢失。

## 存量整理对照表

Mac 17 个存量学术与工具 Skill 的重叠分析与归档说明见 [ACADEMIC_SKILLS_AUDIT.md](ACADEMIC_SKILLS_AUDIT.md)。
