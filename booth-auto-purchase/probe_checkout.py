"""连通性 / 链路探测脚本：在你的 Chrome 里用一件「有货的测试商品」实测各条链路。

默认不会下单：只走到最终确认页就停，结束后把测试商品从购物车移除。

    python probe_checkout.py --config config.yaml --item 8285350
    python probe_checkout.py --config config.yaml --item 8285350 --payment pixivcoban --create   # 真实提交一次

测试内容：
  E1 商品 JSON 延迟（监控用）
  E2 加入购物车（页面内请求）的延迟和 Cloudflare 情况
  E3 标准链路 step1 → step2 → step3（到最终确认页）
  E4 跳过 step2：step1 表单直接提交到 step3
  E5 （--create）点击确认订单后跳转到哪里（coban / PayPal / 完成页）
结果写入 logs/probe-*.json，可以直接发给我分析（里面不含 Cookie 和地址）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from dataclasses import replace
from datetime import datetime

from booth.checkout import READY, payment_options, run_checkout
from booth.common import (JS_CART_ADD, JS_CART_REMOVE, LOG_DIR, connect, fetch_json, fmt_ms,
                          load_config, log, pick_variations)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--item", type=int, required=True, help="有货的测试商品 ID（实体商品）")
    ap.add_argument("--variation", type=int, default=0)
    ap.add_argument("--payment", default="", help="覆盖配置中的支付方式")
    ap.add_argument("--repeat", type=int, default=2, help="E3/E4 各重复几次取平均")
    ap.add_argument("--create", action="store_true", help="E5：真实点击确认订单（会产生订单）")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    report: dict = {"time": datetime.now().isoformat(), "item": a.item, "payment": cfg.payment_type}

    pw, browser, ctx = await connect(cfg.cdp_url)
    try:
        mon = await ctx.new_page()
        await mon.goto("https://booth.pm/ja", wait_until="domcontentloaded")

        # E1
        lat = []
        data = None
        for _ in range(5):
            r = await fetch_json(mon, f"https://booth.pm/ja/items/{a.item}.json")
            lat.append(r["ms"])
            data = r.get("data") or data
            await asyncio.sleep(1)
        report["E1_item_json_ms"] = {"median": round(statistics.median(lat)), "all": [round(x) for x in lat]}
        log(f"E1 商品 JSON 延迟 中位数 {fmt_ms(statistics.median(lat))}  {[round(x) for x in lat]}", tag="probe")
        if not data:
            log("读取商品失败，退出", tag="probe")
            return
        sub, uuid = data["shop"]["subdomain"], data["shop"]["uuid"]
        report["variations"] = [(v["id"], v.get("status")) for v in data.get("variations") or []]
        picks = pick_variations(data, [a.variation] if a.variation else [])
        if not picks:
            log(f"该商品当前没有可购买规格: {report['variations']}", tag="probe")
            return
        vid = picks[0]["id"]

        shop = await ctx.new_page()
        await shop.goto(f"https://{sub}.booth.pm/items/{a.item}", wait_until="domcontentloaded")

        # E2
        r = await shop.evaluate(JS_CART_ADD, {"vid": vid})
        report["E2_cart_add"] = r
        log(f"E2 加入购物车 → status={r.get('status')} cf={r.get('cf')} {fmt_ms(r.get('ms'))}", tag="probe")
        if r.get("status") != 200:
            log("加入购物车没有成功。若是 403/Cloudflare：请在这个 Chrome 里手动把任意商品加入一次购物车"
                "完成验证后再运行本脚本", tag="probe")
            return

        page = await ctx.new_page()
        await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
        report["payment_options"] = await payment_options(page) if "step1" in page.url else page.url
        log(f"可用支付方式: {report['payment_options']}", tag="probe")

        for key, skip in (("E3_standard", False), ("E4_skip_step2", True)):
            runs = []
            for i in range(a.repeat):
                c2 = replace(cfg, skip_step2=skip, dry_run=True)
                res = await run_checkout(page, uuid, c2, tag=key, stop_before_create=True)
                runs.append({"status": res.status, "timings": res.timings, "url": res.url[:80],
                             "detail": res.detail[:200]})
                log(f"{key} #{i+1}: {res.status} {res.timings} {res.detail[:120]}", tag="probe")
            report[key] = runs
        e4_ok = all(r["status"] == READY for r in report["E4_skip_step2"])
        log(f"结论：跳过 step2 {'✔ 可行' if e4_ok else '✘ 不可行'}", tag="probe")

        if a.create:
            ans = input(f"E5 将用 {cfg.payment_type} 真实提交订单（之后需要你手动完成或取消支付），输入 YES 继续: ")
            if ans.strip() == "YES":
                c2 = replace(cfg, skip_step2=e4_ok, dry_run=False, auto_click_create=True)
                res = await run_checkout(page, uuid, c2, tag="E5", stop_before_create=False)
                report["E5_create"] = {"status": res.status, "timings": res.timings,
                                       "landing": res.url.split("?")[0], "detail": res.detail[:200]}
                log(f"E5 {res.status} {res.timings} → {res.url.split('?')[0]}", tag="probe")
                await page.bring_to_front()
        else:
            st = await shop.evaluate(JS_CART_REMOVE, {"vid": vid})
            log(f"已从购物车移除测试商品（status={st}）", tag="probe")
    finally:
        out = LOG_DIR / f"probe-{datetime.now():%Y%m%d-%H%M%S}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"报告已保存: {out}", tag="probe")
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
