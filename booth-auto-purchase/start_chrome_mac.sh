#!/bin/sh
# 用独立的用户目录启动 Chrome 并开启调试端口。
# 用户目录固定放在 ~/Library/Application Support/booth-bot/chrome-profile：换新的压缩包也不用重新登录。
DIR="$HOME/Library/Application Support/booth-bot/chrome-profile"
OLD="$(cd "$(dirname "$0")" && pwd)/chrome-profile"
if [ ! -d "$DIR" ] && [ -d "$OLD" ]; then
  echo "首次使用固定用户目录：从 $OLD 复制登录状态"
  mkdir -p "$(dirname "$DIR")" && cp -R "$OLD" "$DIR"
fi
open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir="$DIR" https://booth.pm/ja
