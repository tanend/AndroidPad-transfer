#!/bin/zsh
# 一键编译并打包为 macOS 原生单实例应用：/Applications/安卓pad传输助手.app
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="安卓pad传输助手"
APP_DIR="/Applications/${APP_NAME}.app"

echo "==> 正在关闭可能运行中的旧实例..."
pkill -f "MatePadTransfer" 2>/dev/null || true
pkill -f "${APP_NAME}.app/Contents/Resources/server.py" 2>/dev/null || true
sleep 0.4

echo "==> 正在组装应用目录结构..."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources/bin"

cp -p "$SCRIPT_DIR/server.py" "$APP_DIR/Contents/Resources/server.py"
cp -p "$SCRIPT_DIR/index.html" "$APP_DIR/Contents/Resources/index.html"
chmod +x "$APP_DIR/Contents/Resources/server.py"

if [ -x "$SCRIPT_DIR/bin/mtp-cli" ]; then
  cp -p "$SCRIPT_DIR/bin/mtp-cli" "$APP_DIR/Contents/Resources/bin/mtp-cli"
  chmod +x "$APP_DIR/Contents/Resources/bin/mtp-cli"
else
  echo "警告：未找到 bin/mtp-cli，MTP 模式将不可用（ADB 模式仍可正常使用）"
fi

# 若本机已安装 adb，可选复制一份到 App 内兜底
ADB_SRC="$(command -v adb 2>/dev/null || true)"
if [ -z "$ADB_SRC" ] && [ -d "/Applications/Unity/Hub/Editor" ]; then
  ADB_SRC="$(find /Applications/Unity/Hub/Editor -maxdepth 5 -path '*/platform-tools/adb' 2>/dev/null | sort -r | head -n 1 || true)"
fi
if [ -n "$ADB_SRC" ] && [ -x "$ADB_SRC" ]; then
  cp -p "$ADB_SRC" "$APP_DIR/Contents/Resources/bin/adb"
  chmod +x "$APP_DIR/Contents/Resources/bin/adb"
fi

echo "==> 正在编译原生 Swift + WebKit 宿主程序..."
/usr/bin/swiftc -O \
  -framework AppKit \
  -framework WebKit \
  "$SCRIPT_DIR/main.swift" \
  -o "$APP_DIR/Contents/MacOS/MatePadTransfer"
chmod +x "$APP_DIR/Contents/MacOS/MatePadTransfer"

echo "==> 正在生成 Info.plist..."
cat > "$APP_DIR/Contents/Info.plist" << 'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>安卓pad传输助手</string>
  <key>CFBundleExecutable</key>
  <string>MatePadTransfer</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.local.matepad.transfer</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>安卓pad传输助手</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>2.0.1</string>
  <key>CFBundleVersion</key>
  <string>3</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

echo "==> 正在生成应用图标 AppIcon.icns..."
TMP_ICON_DIR="/tmp/androidpad_icon_build"
rm -rf "$TMP_ICON_DIR"
mkdir -p "$TMP_ICON_DIR/AppIcon.iconset"

/usr/bin/swift - "$TMP_ICON_DIR/icon_512.png" << 'SWIFT_EOF'
import AppKit

let outPath = CommandLine.arguments[1]
let size = NSSize(width: 512, height: 512)
let img = NSImage(size: size)
img.lockFocus()

let rect = NSRect(origin: .zero, size: size)
let bgPath = NSBezierPath(roundedRect: rect.insetBy(dx: 24, dy: 24), xRadius: 108, yRadius: 108)
let grad = NSGradient(starting: NSColor(calibratedRed: 0.11, green: 0.36, blue: 0.92, alpha: 1.0),
                      ending: NSColor(calibratedRed: 0.05, green: 0.65, blue: 0.91, alpha: 1.0))!
grad.draw(in: bgPath, angle: -45)

let padRect = NSRect(x: 116, y: 146, width: 280, height: 210)
let padPath = NSBezierPath(roundedRect: padRect, xRadius: 24, yRadius: 24)
NSColor.white.withAlphaComponent(0.95).setStroke()
padPath.lineWidth = 18
padPath.stroke()

let attrs: [NSAttributedString.Key: Any] = [
    .font: NSFont.systemFont(ofSize: 112, weight: .bold),
    .foregroundColor: NSColor.white
]
let sym = NSString(string: "⇄")
let sSize = sym.size(withAttributes: attrs)
sym.draw(at: NSPoint(x: (512 - sSize.width) / 2, y: (512 - sSize.height) / 2 - 4), withAttributes: attrs)

img.unlockFocus()

if let tiff = img.tiffRepresentation,
   let rep = NSBitmapImageRep(data: tiff),
   let png = rep.representation(using: .png, properties: [:]) {
    try png.write(to: URL(fileURLWithPath: outPath))
}
SWIFT_EOF

for sz in 16 32 128 256 512; do
  sips -z $sz $sz "$TMP_ICON_DIR/icon_512.png" --out "$TMP_ICON_DIR/AppIcon.iconset/icon_${sz}x${sz}.png" >/dev/null
done
for sz in 16 32 128 256; do
  dbl=$((sz * 2))
  sips -z $dbl $dbl "$TMP_ICON_DIR/icon_512.png" --out "$TMP_ICON_DIR/AppIcon.iconset/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "$TMP_ICON_DIR/AppIcon.iconset" -o "$APP_DIR/Contents/Resources/AppIcon.icns"
rm -rf "$TMP_ICON_DIR"

echo "==> 正在进行本地签名..."
codesign --force --deep --sign - "$APP_DIR"
touch "$APP_DIR"

echo "构建完成：${APP_DIR}"
