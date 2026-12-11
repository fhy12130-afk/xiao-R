#!/usr/bin/env bash
set -euo pipefail

# 编译安装 macOS 原生 Router.app（薄壳 WKWebView，加载统一 6 页签工作台）
# 用法：
#   bash build.sh [--url http://127.0.0.1:8788] [--install]

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="${SCRIPT_DIR}/build"
APP_BUNDLE="${OUT_DIR}/Router.app"
DEFAULT_URL="${XIAOR_WORKBENCH_URL:-http://127.0.0.1:8788}"
DO_INSTALL=0
ICON_SRC=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url) DEFAULT_URL="$2"; shift 2 ;;
    --icon) ICON_SRC="$2"; shift 2 ;;
    --install) DO_INSTALL=1; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

rm -rf "$APP_BUNDLE"
mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources"

echo "[build] Compiling RouterShell.swift..."
swiftc -O \
  -framework AppKit -framework WebKit -framework UserNotifications \
  "${SCRIPT_DIR}/RouterShell.swift" \
  -o "${APP_BUNDLE}/Contents/MacOS/Router"

# Resolve app icon (.icns)
if [[ -z "$ICON_SRC" ]]; then
  for cand in \
    "${SCRIPT_DIR}/Router.icns" \
    "${SCRIPT_DIR}/../tauri/src-tauri/icons/icon.icns" \
    "/Applications/Router.app/Contents/Resources/Router.icns" \
    "/Applications/Router-Legacy.app/Contents/Resources/Router.icns"; do
    if [[ -f "$cand" ]]; then
      ICON_SRC="$cand"
      break
    fi
  done
fi
if [[ -n "$ICON_SRC" && -f "$ICON_SRC" ]]; then
  cp "$ICON_SRC" "${APP_BUNDLE}/Contents/Resources/Router.icns"
fi

cat > "${APP_BUNDLE}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Router</string>
  <key>CFBundleDisplayName</key>
  <string>Router</string>
  <key>CFBundleIdentifier</key>
  <string>com.xiaor.router.workbench</string>
  <key>CFBundleVersion</key>
  <string>2.1.0</string>
  <key>CFBundleShortVersionString</key>
  <string>2.1.0</string>
  <key>CFBundleExecutable</key>
  <string>Router</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleIconFile</key>
  <string>Router</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsArbitraryLoads</key>
    <true/>
  </dict>
  <key>XiaorDefaultURL</key>
  <string>${DEFAULT_URL}</string>
</dict>
</plist>
EOF

codesign --force --deep --sign - "$APP_BUNDLE"
codesign --verify --deep --strict "$APP_BUNDLE"
echo "[build] Built: ${APP_BUNDLE}"

if [[ "$DO_INSTALL" == "1" ]]; then
  # Backup legacy SwiftUI Router.app once if not already backed up
  if [[ -d "/Applications/Router.app" && ! -d "/Applications/Router-Legacy.app" ]]; then
    if ! /usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" /Applications/Router.app/Contents/Info.plist 2>/dev/null | grep -q "com.xiaor.router.workbench"; then
      echo "[install] Backing up old Router.app -> /Applications/Router-Legacy.app"
      cp -a "/Applications/Router.app" "/Applications/Router-Legacy.app"
    fi
  fi
  stage_dir="$(mktemp -d "/Applications/.router-install.XXXXXX")"
  trap 'rm -rf "$stage_dir"' EXIT
  cp -a "$APP_BUNDLE" "$stage_dir/Router.app"
  codesign --verify --deep --strict "$stage_dir/Router.app"

  # Both paths reside on the destination volume. Swap existing bundles in one syscall.
  swift - "$stage_dir/Router.app" "/Applications/Router.app" <<'SWIFT'
import Darwin
let source = CommandLine.arguments[1]
let destination = CommandLine.arguments[2]
if renamex_np(source, destination, UInt32(RENAME_EXCL)) != 0 {
    guard errno == EEXIST, renamex_np(source, destination, UInt32(RENAME_SWAP)) == 0 else {
        perror("install Router.app")
        exit(1)
    }
}
SWIFT
  defaults write com.xiaor.router.workbench XiaorWorkbenchURL -string "$DEFAULT_URL"
  echo "[install] Installed /Applications/Router.app (default URL: ${DEFAULT_URL})"
fi
