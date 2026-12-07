"""一键开始：读取 setup_wizard 写好的配置，显示摘要和倒计时，然后开始等待 → 到点高频查询 → 有货立即下单。

    run.bat start              （或双击 start_windows.bat）
    run.bat start --live       直接正式抢购，不询问
    run.bat start --dry        直接 dry-run（走到确认页，不提交订单）

配置里的 launcher（setup_wizard 第 ④ 步）决定不带参数时的行为：ask = 先问 / live = 直接正式抢购 / dry = 直接 dry-run。
Chrome 没开调试端口时，Windows 上会自动运行 start_chrome_windows.bat 并等它就绪。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

from booth.common import ROOT, load_config, resolve_config

JST = timezone(timedelta(hours=9))


def chrome_ready(cdp_url: str) -> bool:
    try:
        return httpx.get(cdp_url.rstrip("/") + "/json/version", timeout=2, trust_env=False).status_code == 200
    except Exception:
        return False


def ensure_chrome(cdp_url: str) -> bool:
    if chrome_ready(cdp_url):
        return True
    bat = ROOT / "start_chrome_windows.bat"
    if os.name != "nt" or not bat.exists():
        print(f"Chrome 调试端口 {cdp_url} 没有打开：请先运行 start_chrome 脚本")
        return False
    print("Chrome 调试端口没有打开 → 正在运行 start_chrome_windows.bat …")
    subprocess.Popen(["cmd", "/c", "start", "", str(bat)], cwd=str(ROOT))
    for _ in range(40):
        time.sleep(0.5)
        if chrome_ready(cdp_url):
            print("Chrome 已就绪")
            return True
    print("等了 20 秒 Chrome 还没就绪：请关闭所有 Chrome 窗口（包括后台进程）后重试")
    return False


def summary(cfg) -> None:
    print("=" * 60)
    print(f"配置文件：{cfg.config_path}")
    seen = set()
    for it in cfg.items:
        key = (it.id, tuple(it.variation_ids))
        if key in seen:
            continue
        seen.add(key)
        print(f"  商品 {it.id} {it.label or ''}  购买项 {it.variation_ids or '任意有货的'}"
              f"{'  店铺 ' + it.shop if it.shop else ''}")
    if cfg.window_start:
        s = cfg.window_start.astimezone(JST)
        left = cfg.window_start.timestamp() - time.time()
        when = (f"还有 {int(left // 86400)} 天 {int(left % 86400 // 3600)} 小时 {int(left % 3600 // 60)} 分"
                if left > 0 else "已经开始" if cfg.window_end and cfg.window_end.timestamp() > time.time() else "已经结束")
        print(f"  开售：{s:%Y-%m-%d %H:%M} 日本时间（本机 {cfg.window_start.astimezone():%m-%d %H:%M}），{when}；"
              f"提前 {cfg.lead_seconds:g}s 开始高频查询（每秒最多 {cfg.max_rps:g} 次）")
        if cfg.window_end:
            print(f"  结束：{cfg.window_end.astimezone(JST):%Y-%m-%d %H:%M} 日本时间")
    print(f"  付款：{cfg.payment_type}  自动点 pixiv 支付确认：{cfg.auto_confirm_payment}  "
          f"提前取确认页：{cfg.early_confirm_ms or '关'}  对话记录：{'开' if cfg.netlog else '关'}")
    print("=" * 60)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--live", action="store_true", help="直接正式抢购")
    g.add_argument("--dry", action="store_true", help="直接 dry-run")
    a = ap.parse_args()
    path = resolve_config(a.config)
    if not path.exists():
        print("还没有配置：先运行设置向导")
        import setup_wizard
        setup_wizard.main()
        path = resolve_config(a.config)
        if not path.exists():
            return
    cfg = load_config(path)
    summary(cfg)
    mode = "live" if a.live else "dry" if a.dry else str(cfg.raw.get("launcher", "ask")).lower()
    if mode not in ("live", "dry"):
        print("1 = 开始正式抢购（真实下单）   2 = dry-run（走到确认页，不提交）   3 = 修改设置   q = 退出")
        c = input("选择：").strip().lower()
        if c == "3":
            import setup_wizard
            setup_wizard.main()
            return main()
        if c not in ("1", "2"):
            return
        mode = "live" if c == "1" else "dry"
    if cfg.window_end and cfg.window_end.timestamp() < time.time():
        print("⚠ 配置里的开售时间窗口已经结束了：请运行设置向导改时间")
        return
    cfg.dry_run = mode != "live"
    if not ensure_chrome(cfg.cdp_url):
        return
    print(f"{datetime.now():%H:%M:%S} 开始（{'正式抢购：会真实下单' if mode == 'live' else 'dry-run：不会提交订单'}）。"
          f"保持本窗口和 Chrome 打开；按 Ctrl+C 结束")
    import bot
    try:
        asyncio.run(bot.Bot(cfg).run())
    except KeyboardInterrupt:
        print("已结束")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
    sys.exit(0)
