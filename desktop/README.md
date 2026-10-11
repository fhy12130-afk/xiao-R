# abs-lab 桌面 App

这是 macOS 和 Windows 共用的 Tauri 2 桌面 App。打开的是独立窗口，不需要浏览器；窗口里的 UI 资源会随安装包一起打进本地 App。Python Core 会先打成同平台的 `abs-core` sidecar，再由 App 管理它的生命周期。

## 本地开发

开发模式使用本地 Python Core，最终运行在 Tauri 独立窗口中：

```bash
cd /path/to/ai-background-secretary
python3 -m pip install -r requirements-dev.txt
cd desktop
npm run build:frontend
```

安装 Rust、`cargo` 和 Tauri 2 CLI 后，在 `desktop/` 目录执行：

```bash
npm run tauri dev       # 如果采用 npm 的 Tauri CLI
# 或 cargo tauri dev
```

## 生成安装包

打包机需要 Python 3.10+、Node 20+、Rust/Tauri CLI 和 PyInstaller 6.x。先在仓库根目录安装桌面构建依赖：

```bash
python3 -m pip install -r requirements-desktop.txt
```

sidecar 必须使用与 Tauri 目标相同的 Rust target triple；脚本会从 `rustc -vV` 自动读取，也可以显式设置 `TAURI_ENV_TARGET_TRIPLE`。

macOS（在 macOS runner 上执行）：

```bash
cd desktop
bash scripts/build-macos.sh
```

产物在 `desktop/src-tauri/target/release/bundle/macos/*.app` 和 `*.dmg`。Windows（在 Windows runner 的 PowerShell 执行）：

```powershell
cd desktop
.\scripts\build-windows.ps1
```

产物在 `desktop\src-tauri\target\release\bundle\msi\` 和 `nsis\`。发布前应在各自平台完成代码签名和安装后启动检查；跨平台交叉编译不等于真实安装验收。

如果只想构建 Core sidecar，macOS/Linux 运行 `npm run build:sidecar`，Windows 运行 `npm run build:sidecar:windows`。`node scripts/verify.mjs --allow-missing` 检查配置；sidecar 已生成时再加 `--require-sidecar`。

仓库还提供 `.github/workflows/desktop-build.yml`：手动触发 `desktop-build` 或推送 `v*` 标签，会在 GitHub 的 macOS/Windows runner 上分别上传 `.app/.dmg` 与 `.msi/.nsis` 构建产物。正式发布前仍需在组织的签名环境中补充代码签名和安装验收。

## 生命周期约定

- 壳启动时先探测本机 Core 端口；服务已运行则复用它。
- 发行版优先启动随包的 `abs-core` sidecar，开发模式回退到 `python run.py`。端口、数据目录和子进程句柄只在本次 App 生命周期内管理。
- 桌面包默认使用 `127.0.0.1:8765`，只复用通过 `/api/v1/health` 校验的 ABS Core；若该端口被其他服务占用，App 会报告启动失败，不会把数据发给陌生服务。
- 退出时只终止本次启动的子进程，不触碰用户自己运行的 Core。
- 通知正文遵循 Web 通知桥的敏感信息规则；敏感提醒只显示笼统文案。
- 开机启动、全局快捷键和托盘菜单在平台插件接入后默认关闭，必须由用户在设置里打开。

当前环境未安装 Rust/PyInstaller，无法在这里产出可安装的 macOS/Windows 二进制；配置和脚本已准备好，发布流水线必须在对应 runner 上完成构建、签名和真实安装验收。
