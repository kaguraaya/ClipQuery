@echo off
REM 用独立的用户目录启动 Chrome 并开启调试端口（Chrome 不允许在默认用户目录上开启调试端口）。
REM 第一次启动后：在这个窗口里登录 BOOTH / pixiv，走一次结算登录，并把任意商品加入一次购物车完成 Cloudflare 验证。
set PROFILE=%~dp0chrome-profile
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="%PROFILE%" https://booth.pm/ja
