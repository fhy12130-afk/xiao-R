# abs-lab 桌面壳

这是 M6 的 Tauri 2 桌面壳骨架。网页界面仍是唯一的产品 UI，桌面壳只负责窗口、系统通知和后续托盘/生命周期管理。

## 本地运行

先在仓库根目录构建网页：

```bash
cd web
npm ci
npm run build
cd ..
```

安装 Rust、`cargo` 和 Tauri 2 CLI 后，在 `desktop/` 目录执行：

```bash
npm run tauri dev       # 如果采用 npm 的 Tauri CLI
# 或 cargo tauri dev
```

`desktop/scripts/verify.mjs` 可在没有 Rust 的环境中检查目录和配置；加 `--allow-missing` 可只检查源文件，不要求 `web/dist` 已生成。

## 生命周期约定

- 壳启动时先请求 `http://127.0.0.1:8765/health`；服务已运行则复用它。
- 服务不存在时由发行版启动一个带随机本地端口的 Core 子进程，并把子进程句柄写入内存。
- 退出时只终止本次启动的子进程，不触碰用户自己运行的 Core。
- 通知正文遵循 Web 通知桥的敏感信息规则；敏感提醒只显示笼统文案。
- 开机启动、全局快捷键和托盘菜单在平台插件接入后默认关闭，必须由用户在设置里打开。

当前仓库包含跨平台构建配置和验证脚本，但没有在本机实际产出 macOS/Windows 安装包；发布流水线必须在对应 runner 上完成构建和签名。
