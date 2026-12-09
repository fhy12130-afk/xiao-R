# Router 跨平台桌面 App（macOS / Windows）

本目录提供与统一 6 页签 Web 工作台（`../workbench/`）完全同步的**极薄原生桌面客户端外壳**：界面与功能永远以中枢工作台为准，Mac 与 Windows 端均作为独立 App 安装运行，零双端代码漂移。

## 1. macOS 原生版（`macos/`）

- 基于 macOS 原生 `AppKit + WKWebView`，仅需系统自带 Command Line Tools（`swiftc`），2 秒编译安装，无需 Xcode。
- 一键编译并安装到 `/Applications/Router.app`（首次自动备份旧版 SwiftUI 客户端至 `/Applications/Router-Legacy.app`）：

```bash
bash xiaor-cluster/desktop-app/macos/build.sh --url http://<你的中枢地址>:8788 --install
```

- 按 `⌘,` 可随时切换中枢地址（如内网 Headscale 中枢或本机 `http://127.0.0.1:8788`）。

## 2. Windows 原生版（`tauri/`，Tauri 2 + WebView2）

- 基于 Tauri 2 + Windows 11 原生 WebView2，产物为独立安装包（`Router_2.0.0_x64-setup.exe` / `.msi`），启动后自动记住中枢地址，按 `Ctrl+,` 可随时切换 `WSL2 本机 (http://127.0.0.1:8788)` 或内网中枢地址。
- **方式 A：GitHub Actions 云端一键打包（推荐，无需在 Windows 装 Rust）**
  - 在 GitHub 仓库 → **Actions** → **Build Router Desktop App (Windows)** → 点击 **Run workflow**（可填默认工作台 URL），约 3 分钟后在 Artifacts 下载 `Router-Windows-Installer` 解压安装即可。
- **方式 B：在 Windows 本机编译**（已装 Rust + Node 20+）：

```powershell
cd xiaor-cluster\desktop-app\tauri
npx --yes @tauri-apps/cli@2 build --bundles nsis,msi
```

安装包生成在 `src-tauri\target\release\bundle\{nsis,msi}\`。
