#!/bin/sh
# Builds "Golem.app", a menu bar app with no Dock icon, and prints its path.
set -eu
cd "$(dirname "$0")"
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' ../pyproject.toml)
universal=false
if [ "${1-}" = "--universal" ]; then
  universal=true
  export MACOSX_DEPLOYMENT_TARGET=13.0
  cargo build --release --target aarch64-apple-darwin
  cargo build --release --target x86_64-apple-darwin
else
  cargo build --release
fi
app="target/release/Golem.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
if $universal; then
  lipo -create -output "$app/Contents/MacOS/golem-app" \
    target/aarch64-apple-darwin/release/golem-app target/x86_64-apple-darwin/release/golem-app
else
  cp target/release/golem-app "$app/Contents/MacOS/golem-app"
fi
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>golem-app</string>
  <key>CFBundleIdentifier</key><string>golem.app</string>
  <key>CFBundleName</key><string>Golem</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Golem opens a terminal window to pick up tasks.</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
codesign --force --sign - "$app"
echo "$app"
