# `weclaw-router` 补丁说明

基于上游 [`github.com/shp-ai/weclaw`](https://github.com/shp-ai/weclaw) 提交 `75df5da`，合并：
1. 单主人校验（`~/.weclaw/router-owner.json`）、主动推送文本与媒体（`SendText`/`SendMedia`）均复用 `ReplyToken`，并持久化 `~/.weclaw/context-tokens.json` 防止重启丢失；
2. 微信入站附件（文件、图片、语音含转文字、视频、引用消息附件）的 iLink CDN 下载、AES-128-ECB + PKCS#7 解密与落盘转发。

## 构建步骤

```bash
git clone https://github.com/shp-ai/weclaw.git weclaw-router
cd weclaw-router
git checkout 75df5da
git apply /path/to/weclaw-router-media-and-owner.patch
cp /path/to/download_test.go internal/ilink/
cp /path/to/attachments_test.go internal/router/
go test -v ./...
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -o dist/weclaw-router .
```
