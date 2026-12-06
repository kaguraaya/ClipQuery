#!/bin/sh
# 用独立的用户目录启动 Chrome 并开启调试端口
DIR="$(cd "$(dirname "$0")" && pwd)/chrome-profile"
open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir="$DIR" https://booth.pm/ja
