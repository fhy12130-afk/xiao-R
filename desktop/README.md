# 桌面应用（macOS / Windows）

Tauri 2 做的独立窗口。窗口里是随包带的界面（和网页版同一份 `src/abs_lab/web/`），后台是打包成单个可执行文件的 Python Core。打开应用时它会自己启动 Core，退出时一起停掉。

## 在 Mac 上构建并安装

第一次需要装四样东西，脚本会逐项检查，缺什么会告诉你怎么装：

| 工具 | 装法 |
|---|---|
| Xcode 命令行工具 | `xcode-select --install` |
| Rust | `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \| sh`，装完重开终端 |
| Node 20+ | <https://nodejs.org/> 或 `brew install node` |
| Python 3.11 | <https://www.python.org/downloads/> 或 `brew install python@3.11` |

然后在仓库根目录运行：

```bash
bash desktop/scripts/build-macos.sh --install
```

它会依次：安装 Tauri CLI（只有第一次，几分钟）→ 在 `.venv` 里装好 Python 依赖和 PyInstaller → 把 Core 打成 `abs-core` → 准备界面 → 生成 `AI 后台秘书.app` 和 `.dmg` → 复制到「应用程序」。不加 `--install` 就只构建，产物在 `desktop/src-tauri/target/release/bundle/`。

**第一次打开**：这个应用还没有签名，macOS 会拦一下。到「系统设置 → 隐私与安全性」，在下面点「仍要打开」。之后就和普通应用一样，从启动台或程序坞打开。

## 数据、配置和日志

| 内容 | 位置 |
|---|---|
| 数据（和网页版、命令行共用） | `~/.abs-lab/` |
| 配置：模型地址和 key、`ABS_VAULT_DIR` | `~/.abs-lab/config.env`，改完重新打开应用 |
| Core 的日志 | `~/Library/Logs/com.abs-lab.desktop/core.log` |

如果 `127.0.0.1:8765` 上已经有一个在运行的 Core（比如你在终端里开了 `python run.py serve`），应用会直接用它，不另起一个。

## Windows

在 Windows 的 PowerShell 里，装好 Python 3.11、Node 20+、Rust 和 `cargo install tauri-cli --version "^2"` 之后：

```powershell
py -3.11 -m pip install -r requirements.txt -r requirements-desktop.txt
cd desktop
.\scripts\build-windows.ps1
```

产物在 `desktop\src-tauri\target\release\bundle\msi\` 和 `nsis\`。

也可以在 GitHub Actions 里手动运行 `desktop-build`，在 macOS 和 Windows runner 上分别构建，产物从运行记录里下载。

## 生命周期

- 先探测 `127.0.0.1:<端口>`（默认 8765，可用 `ABS_CORE_PORT` 改）。只复用通过 `/api/v1/health` 校验的 Core，端口被别的服务占着时不会把数据发过去。
- 否则启动和应用可执行文件放在一起的 `abs-core`（Tauri 把 `externalBin` 放在 `Contents/MacOS/`）。窗口立刻打开，界面显示「正在连接秘书」，等 Core 就绪；30 秒还没好就显示日志位置和重试按钮。
- Core 收到 `ABS_PARENT_PID`，应用意外退出时它会自己停下（macOS / Linux）。
- 正常退出时只停自己启动的 Core：先发 SIGTERM，3 秒后还没停才强制结束。
- 只申请系统通知这一项权限（`src-tauri/capabilities/default.json`）。敏感提醒的系统通知只显示「有一条敏感提醒」。

## 检查

```bash
cd desktop
npm run build:frontend
node scripts/verify.mjs                     # 配置、图标、权限、生命周期约定
node scripts/verify.mjs --require-sidecar   # 已经构建过 abs-core 时
```

**哪些只能在真机上验证**：签名和 Gatekeeper、系统通知权限弹窗、`tauri://` 页面访问本机 Core、钥匙串弹窗、Windows 上结束子进程。这些是 `verify.mjs` 和 Linux 上的检查覆盖不到的。
