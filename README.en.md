<div align="center">

<img src="xiaor-cluster/router-ui/Resources/xiaor-avatar.png" alt="xiao R" width="160" style="border-radius: 26px;" />

# xiao R (小r)

**A personal AI assistant & multi-machine agent workbench hosted on your own always-on box.**

Chat over WeChat (with attachments and custom chibi stickers) or manage multiple machines, shared Markdown memory, Skills, and isolated background workers from a zero-build web workbench and thin macOS/Windows desktop shells.

[中文文档](README.md) · [Cluster Architecture](xiaor-cluster/README.md) · [WSL2 / Ubuntu Guide](xiaor-cluster/install/WSL-GUIDE.md)

</div>

---

## What It Does

- **WeChat + Stickers (`weclaw-router` & `router-core/stickers.py`)**: Single-owner WeChat bridge with inbound attachment decryption (images, files, voice, video), async long-thinking queue, and autonomous chibi sticker replies (`[STICKER:<id>]`).
- **6-Tab Zero-Build Web Workbench (`workbench/`)**: FastAPI backend + vanilla JS/CSS PWA covering Overview, live SSE Chat & Workers, Agent Mail proxy, Shared Memory, Skills & MCP, and Patrol/Wakeup controls.
- **Thin Native Desktop Shells (`desktop-app/`)**: 2-second `swiftc` `AppKit + WKWebView` app for macOS and Tauri 2 (WebView2) installer for Windows via GitHub Actions.
- **Small Tasks Directly, Heavy Pipelines via Workers (`control-plane/`)**: Everyday lookups, notes, reminders, and tracking happen in xiao R's Git-backed workspace; long-running jobs are dispatched via `agentctl` to isolated worktree workers running Claude Code, Codex, or Gemini CLI.
- **Cross-Device Memory & Skills Sync (`mem-sync/`, `skills-sync/`)**: Hub-and-spoke Git sync for Markdown memories and matrix symlink deployment for CLI skills.
- **Quiet by Default & Guardrailed**: 0-token pre-checks before waking an LLM, quiet hours, and session-level allow/deny rules against destructive commands or prompt injection.

## Quick Start (Linux / WSL2)

```bash
git clone https://github.com/fhy12130-afk/xiao-R.git
cd xiao-R
bash xiaor-cluster/install/install-wsl.sh --mode standalone
```

All personal configs live outside the repo in `xiaor.yaml` (see [`xiaor-cluster/examples/`](xiaor-cluster/examples/)).

> Note: Root-level `core/`, `src/abs_lab/`, and `desktop/` are the earlier local-first personal secretary prototype kept for archival reference. Active development lives in [`xiaor-cluster/`](xiaor-cluster/).

## License

[MIT](LICENSE)
