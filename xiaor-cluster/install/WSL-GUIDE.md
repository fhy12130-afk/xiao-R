# Windows WSL2 / Ubuntu 双模式部署指南

> 架构原则：**Windows 宿主机仅开浏览器或 PWA 独立窗口，绝不在原生 Windows 跑同步或 Agent 后台进程**；所有同步、CLI、本地 MCP 对接及可选单机中枢统一运行在 **WSL2（Ubuntu + systemd）** 内，与 24/7 Linux 中枢共用同一套代码与环境变量契约。

---

## 1. 前置准备（WSL2 开启 systemd）

### 1.1 安装 Ubuntu WSL2（如尚未安装）
在 Windows PowerShell（管理员）中执行：

```powershell
wsl --install -d Ubuntu-24.04
```

### 1.2 开启 `systemd`（必须，用于后台服务与定时同步）
进入 WSL2 Ubuntu 终端执行：

```bash
sudo tee /etc/wsl.conf >/dev/null <<'EOF'
[boot]
systemd=true
EOF
```

随后在 **Windows PowerShell** 中重启 WSL2 使配置生效：

```powershell
wsl --shutdown
```

重新打开 WSL2 终端，确认 `systemd` 与基础工具就绪：

```bash
systemctl --user status
sudo apt update && sudo apt install -y python3 python3-venv git openssh-client curl
```

> **性能提示**：请始终把本仓库与 `$XIAOR_HOME`（默认 `~/.xiaor`）放在 WSL2 原生 Linux 文件系统（`~/`）内，**不要放在 `/mnt/c/`**，否则 Git 同步与 Python venv 速度会下降数倍且 POSIX 权限会失真。

---

## 2. 模式一：接入已有中枢（`--mode client`）

适合在日常 Windows 电脑上通过 WSL2 接入已经运行在 24/7 Linux 主机上的小r 中枢。

### 2.1 前置联通检查
确保 WSL2 内可以经内网（如 Headscale / Tailscale / 局域网）免密 SSH 到中枢主机：

```bash
ssh <your-hub> echo ok
```

### 2.2 一键安装

```bash
cd xiaor-cluster/install
chmod +x install-wsl.sh

# 先做只读演练（不修改磁盘）
./install-wsl.sh --mode client --hub-ssh <your-hub> --hub-url http://<your-hub>:8788 --dry-run

# 正式安装
./install-wsl.sh --mode client \
  --hub-ssh <your-hub> \
  --hub-url http://<your-hub>:8788 \
  --node wsl-workstation
```

安装完成后会自动落地：
1. `~/.local/bin/mem-sync`、`~/.local/bin/skills-sync` 与 `~/.local/bin/router` 轻量 CLI；
2. `~/.config/systemd/user/xiaor-mem-sync.timer` 与 `xiaor-skills-sync.timer` 并自动启用；
3. 自动合并 WSL 内 **Claude Code（`~/.claude.json`）**、**Codex（`~/.codex/config.toml`）** 与 **Antigravity（`~/.gemini/config/mcp_config.json`）** 的 `mcp_agent_mail` 端点配置（修改前自动备份原文件，严格保留你原有的其他 MCP 服务）。

如中枢 `mcp_agent_mail` 启用了 Bearer Token，可传入 `--mail-token-env XIAOR_MAIL_TOKEN`（仅写入环境变量名，不把明文令牌落盘）。

### 2.3 验证

```bash
export PATH="$HOME/.local/bin:$PATH"
mem-sync status
skills-sync status
router status
systemctl --user list-timers 'xiaor-*'
```

---

## 3. 模式二：任意 WSL2 单机独立版（`--mode standalone`）

适合没有单独 24/7 服务器的用户，在任意 Windows 电脑的 WSL2（或原生 Ubuntu）里直接跑起完整单机版（含本地共享记忆库、技能库与统一 6 页签 Web 工作台）。

### 3.1 一键初始化与启动

```bash
cd xiaor-cluster/install
chmod +x install-wsl.sh

# 仅演练查看将创建的目录与服务
./install-wsl.sh --mode standalone --dry-run

# 正式安装（默认监听 127.0.0.1:8788，巡检模块 patrol 默认关闭）
./install-wsl.sh --mode standalone
```

可选参数：
- `--xiaor-home <dir>`：自定义数据目录（默认 `~/.xiaor`）；
- `--port <port>`：自定义工作台端口（默认 `8788`）；
- `--with-mail`：额外在 `127.0.0.1:8765` 启动本地 `mcp_agent_mail` 通信总线，并自动注入 WSL 本地 CLI 的 MCP 配置；
- `--enable-patrol`：安装时即开启巡检守护模块（默认关闭）。

### 3.2 Windows 宿主机直接访问
WSL2 会自动把 `127.0.0.1:<port>` 映射到 Windows 宿主机的 `localhost`：
- 直接在 Windows Edge / Chrome 打开：`http://localhost:8788`

---

## 4. 生成 Windows 独立 PWA / App 窗口快捷方式

如果你希望像桌面原生软件一样独立打开工作台窗口，在 **Windows PowerShell** 中运行极简脚本 `windows-pwa-shortcut.ps1`（该脚本仅创建 `.lnk` 快捷方式，不在原生 Windows 驻留任何进程）：

```powershell
# 单机模式
powershell.exe -ExecutionPolicy Bypass -File .\windows-pwa-shortcut.ps1 `
  -Url "http://localhost:8788" -Name "Xiaor Workbench"

# 客户端模式（指向你的内网中枢地址）
powershell.exe -ExecutionPolicy Bypass -File .\windows-pwa-shortcut.ps1 `
  -Url "http://<your-hub>:8788" -Name "Xiaor Workbench" -Browser edge
```

也可以直接在 Edge / Chrome 打开工作台后，点击地址栏右侧的「安装应用（Install App）」使用原生 PWA 安装。

> **说明**：浏览器原生「安装应用」PWA 通常要求 `localhost` 或 HTTPS；通过 Headscale 等内网 HTTP 地址访问中枢时，直接使用上方 `windows-pwa-shortcut.ps1`（`--app=<Url>`）即可获得无地址栏独立桌面窗口，无需额外折腾证书。

---

## 5. 自定义巡检开关、人设与环境变量

- **环境变量**：所有后端、同步工具与服务模板均支持通过以下变量覆盖路径，零硬编码：
  - `XIAOR_HOME`：单机数据根目录（默认 `~/.xiaor`）
  - `XIAOR_CONFIG`：主配置文件路径（默认 `$XIAOR_HOME/xiaor.yaml`）
  - `WORKBENCH_HOST` / `WORKBENCH_PORT`：工作台监听地址与端口
- **自定义人设**：直接编辑 `$XIAOR_HOME/persona.md`（重复运行安装脚本时不会覆盖你已修改的 `persona.md`）。
- **巡检与简报开关**：
  - 单机模式默认 `patrol.enabled: false`（零后台巡检触发）；
  - 可随时在 Web 工作台第 6 页签「唤醒与巡检中心」图形化开关，或编辑 `$XIAOR_HOME/xiaor.yaml` 的 `patrol` 段，开启后再执行：
    ```bash
    systemctl --user enable --now xiaor-patrol.timer xiaor-briefing.timer
    ```

---

## 6. 沙盒自测（零污染本机）

在正式部署前，可用 `--prefix` 将全部文件、Git 裸库、MCP 配置和 systemd unit 隔离到临时目录演练，绝不触碰真实 `~/.ai-memory`、`~/.config` 或 `~/.claude.json`：

```bash
./install-wsl.sh --mode standalone --prefix /tmp/xiaor-wsl-test --no-pip
./install-wsl.sh --mode client --hub-ssh example-hub --skip-remote-sync --prefix /tmp/xiaor-client-test
rm -rf /tmp/xiaor-wsl-test /tmp/xiaor-client-test
```

---

## 7. 常见问题排查

| 现象 | 排查与解决 |
|---|---|
| `systemctl --user` 报错 `Failed to connect to bus` | `/etc/wsl.conf` 未开启 `[boot] systemd=true`，或未在 Windows PowerShell 执行 `wsl --shutdown` 重启 WSL2。 |
| Windows 浏览器打不开 `http://localhost:8788` | 1) 在 WSL2 内先测 `curl -i http://127.0.0.1:8788/api/health` 与 `systemctl --user status xiaor-workbench.service`；2) 检查 Windows `.wslconfig` 是否误设 `localhostForwarding=false`。 |
| `client` 模式 `mem-sync` / `skills-sync` 提示 SSH 认证失败 | `mem-sync` 使用 `BatchMode=yes` 非交互 SSH；请确认 `~/.ssh/config` 配妥别名与密钥（无 passphrase 或已加载 `ssh-agent`），并手动 `ssh -o BatchMode=yes <your-hub> true` 验证。 |
| 已有 Claude/Codex/Antigravity MCP 担心被覆盖 | 合并前会自动生成 `*.bak-xiaor-<时间戳>` 备份，仅增改 `mcp_agent_mail` 键；若需回退直接恢复对应备份文件即可。 |
| WSL2 磁盘 I/O 很慢或提示权限异常 | 检查 `$XIAOR_HOME` 与 `~/.ai-memory` 是否误建在 `/mnt/c/...`；迁移到 `~/`（ext4 虚拟盘）即可恢复正常速度与 `0700` 权限。 |
| 如何彻底卸载单机版 | `systemctl --user disable --now xiaor-workbench.service xiaor-mem-sync.timer xiaor-skills-sync.timer xiaor-patrol.timer xiaor-agent-mail.service 2>/dev/null || true`，再删除 `~/.config/systemd/user/xiaor-*.{service,timer}`、`~/.xiaor` 与 `~/.config/{xiaor,mem-sync,skills-sync}`。 |
