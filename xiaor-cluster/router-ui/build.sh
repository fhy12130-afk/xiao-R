#!/bin/bash
# 编译并打包成 /Applications/RouterLegacy.app
set -euo pipefail
cd "$(dirname "$0")"

APP=build/RouterLegacy.app
SDK=$(xcrun --show-sdk-path)

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

echo "== 编译"
swiftc -O \
  -sdk "$SDK" \
  -target arm64-apple-macos14.0 \
  -swift-version 5 \
  -framework SwiftUI -framework AppKit -framework WebKit \
  -o "$APP/Contents/MacOS/Router" \
  Sources/*.swift

echo "== 资源"
cp Resources/* "$APP/Contents/Resources/"

echo "== 图标"
swift tools/makeicon.swift build/icon.png 2>/dev/null || true
if [ -f build/icon.png ]; then
  mkdir -p build/icon.iconset
  for s in 16 32 64 128 256 512; do
    sips -z $s $s build/icon.png --out "build/icon.iconset/icon_${s}x${s}.png" >/dev/null
    d=$((s*2))
    sips -z $d $d build/icon.png --out "build/icon.iconset/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns build/icon.iconset -o "$APP/Contents/Resources/Router.icns" || true
fi

echo "== Info.plist"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>RouterLegacy</string>
  <key>CFBundleDisplayName</key><string>Router Legacy</string>
  <key>CFBundleIdentifier</key><string>fun.fhy.router</string>
  <key>CFBundleExecutable</key><string>Router</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>CFBundleIconFile</key><string>Router</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSRequiresAquaSystemAppearance</key><false/>
</dict>
</plist>
PLIST

echo "== 签名"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

echo "== 安装"
rm -rf /Applications/RouterLegacy.app
cp -R "$APP" /Applications/RouterLegacy.app
echo "装好了：/Applications/RouterLegacy.app"
