#!/system/bin/sh
set -eu
# Run from Android root/Shizuku shell. Binaries must first be copied to the
# shared pkg/bin directory (or pass another source directory as $1).
src="${1:-/sdcard/Download/DSH-Go/wechat-mcp/pkg/bin}"
dst=/data/local/tmp/wechat-mcp
mkdir -p "$dst"
for binary in wxlive wxquery wxexport wxaccounts; do
  cp "$src/$binary" "$dst/$binary"
  chmod 700 "$dst/$binary"
done
"$dst/wxaccounts"
echo "installed native helpers; manifest: /sdcard/Download/DSH-Go/wechat-mcp/accounts/manifest.json"
