#!/bin/sh
# 卖家账号（自己的测试店铺）用的第二个 Chrome：独立用户目录、调试端口 9223。
# 在里面登录开店的那个 pixiv 账号（不是买家账号），然后运行：./run.sh probe_release
DIR="$HOME/Library/Application Support/booth-bot/chrome-profile-seller"
mkdir -p "$DIR"
open -na "Google Chrome" --args --remote-debugging-port=9223 --user-data-dir="$DIR" https://manage.booth.pm/
