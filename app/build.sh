#!/bin/zsh
# 构建「文件助手.app」：编译 SwiftUI 前端 + 打包 Python 引擎 + ad-hoc 签名
# 依赖：macOS 13+、Xcode 命令行工具（swiftc / sips / iconutil / codesign）
# 可选：把 lxml 放到 app/pylib（python3 -m pip install lxml --target app/pylib）随 App 打包；
#       不放也行，App 运行时会用 Python 环境里已安装的 lxml。
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
APP_NAME="文件助手"
APP="$HERE/$APP_NAME.app"
SRC="$HERE/Sources"
ENGINE_SRC="$ROOT/engine/batch_replace.py"
PYLIB_SRC="$HERE/pylib"
ARCH="$(uname -m)"

echo "== 1/4 编译 SwiftUI"
mkdir -p "$HERE/build"
swiftc -O -parse-as-library -target "${ARCH}-apple-macos13.0" \
    "$SRC/main.swift" -o "$HERE/build/FileHelper"

echo "== 2/4 准备图标"
if [[ ! -f "$HERE/AppIcon.icns" && -f "$HERE/tools/make_icon.swift" ]]; then
  swiftc -O "$HERE/tools/make_icon.swift" -o "$HERE/build/make_icon"
  "$HERE/build/make_icon" "$HERE/build/icon_1024.png" >/dev/null
  ICONSET="$HERE/build/AppIcon.iconset"
  rm -rf "$ICONSET"; mkdir -p "$ICONSET"
  for s in 16 32 128 256 512; do
    sips -z $s $s "$HERE/build/icon_1024.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    sips -z $((s*2)) $((s*2)) "$HERE/build/icon_1024.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$HERE/AppIcon.icns"
fi

echo "== 3/4 组装 app bundle"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/engine"
cp "$HERE/build/FileHelper" "$APP/Contents/MacOS/FileHelper"
cp "$ENGINE_SRC" "$APP/Contents/Resources/engine/batch_replace.py"
if [[ -d "$PYLIB_SRC" ]]; then
  rm -rf "$APP/Contents/Resources/engine/pylib"
  cp -R "$PYLIB_SRC" "$APP/Contents/Resources/engine/pylib"
fi
# 可选：内置独立 Python 运行时（scripts/prepare-python-runtime.sh 生成 app/python-runtime）
PYRT_SRC="$HERE/python-runtime"
if [[ -x "$PYRT_SRC/bin/python3" ]]; then
  rm -rf "$APP/Contents/Resources/python"
  ditto "$PYRT_SRC" "$APP/Contents/Resources/python"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>文件助手</string>
    <key>CFBundleDisplayName</key><string>文件助手</string>
    <key>CFBundleIdentifier</key><string>com.bing.filehelper</string>
    <key>CFBundleVersion</key><string>1.1.2</string>
    <key>CFBundleShortVersionString</key><string>1.1.2</string>
    <key>CFBundleExecutable</key><string>FileHelper</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
    <key>LSMinimumSystemVersion</key><string>13.0</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSQuitAlwaysKeepsWindows</key><false/>
    <key>NSPrincipalClass</key><string>NSApplication</string>
    <key>LSApplicationCategoryType</key><string>public.app-category.productivity</string>
    <key>NSHumanReadableCopyright</key><string>本地运行 · 文档不上传</string>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsArbitraryLoads</key><true/>
        <key>NSAllowsLocalNetworking</key><true/>
    </dict>
    <key>CFBundleDocumentTypes</key>
    <array>
        <dict>
            <key>CFBundleTypeName</key><string>文档</string>
            <key>CFBundleTypeRole</key><string>Editor</string>
            <key>LSHandlerRank</key><string>Alternate</string>
            <key>LSItemContentTypes</key>
            <array>
                <string>org.openxmlformats.wordprocessingml.document</string>
                <string>public.plain-text</string>
                <string>net.daringfireball.markdown</string>
            </array>
        </dict>
    </array>
</dict>
</plist>
PLIST

if [[ -f "$HERE/AppIcon.icns" ]]; then
  cp "$HERE/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
  /usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string AppIcon" "$APP/Contents/Info.plist" 2>/dev/null || true
fi

echo "== 4/4 ad-hoc 签名"
codesign --force --deep --sign - "$APP" 2>&1 | tail -2 || true

plutil -lint "$APP/Contents/Info.plist"
du -sh "$APP"
echo "APP=$APP"
echo "安装：ditto \"$APP\" /Applications/文件助手.app"
