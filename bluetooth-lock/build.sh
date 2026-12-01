#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

CONFIG="${1:-release}"
APP="dist/BTLock.app"

swift build -c "$CONFIG" --product BTLock
BIN_PATH="$(swift build -c "$CONFIG" --show-bin-path)"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN_PATH/BTLock" "$APP/Contents/MacOS/BTLock"
cp Resources/Info.plist "$APP/Contents/Info.plist"
codesign --force --sign - "$APP"

echo "已生成：$PWD/$APP"
echo "运行：open \"$PWD/$APP\""
