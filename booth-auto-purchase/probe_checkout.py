"""链路探测：用一件「有货的测试商品」实测哪些步骤可以省略、服务器接受哪些字段组合。

默认不下单：最多走到最终确认页，结束后把测试商品移出购物车。

    python probe_checkout.py --item <测试商品ID>
    python probe_checkout.py --item <ID> --extra-item <同店铺另一件商品ID>   # 额外测试购物车清理
    python probe_checkout.py --item <ID> --payment pixivcoban --create      # 最后真实提交一次

测试项：
  E1  商品 JSON 延迟
  E2  加入购物车（页面内请求）延迟 / Cloudflare 情况
  E2b 购物车清理（--extra-item）：混入同店铺商品后能否并发移除
  E3  到达最终确认页的路线对比（各跑 --repeat 次）
        standard      step1 → step2 → step3
        skip_step2    step1 → step3
        direct_step3   在已打开的结算页直接 POST step3（不经过 step1）
        launchpad_ck   在 checkout 域名的轻量起跳页 POST step3，用结算页的令牌
        launchpad_shop 同上，但用店铺页的令牌（可行的话就完全不需要预热）
        cross_origin   在店铺页面直接 POST 到 checkout step3
  E4  字段矩阵：直接 POST step3，逐项去掉/修改字段，看服务器是否仍进入确认页
  E5  （--create）用最快可行路线真实点击确认订单，记录跳转位置
结果：logs/probe-*.json（不含 Cookie / 地址 / 令牌，可以直接发给我）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from dataclasses import replace
from datetime import datetime

from booth.checkout import (LAUNCHPAD, READY, capture_profile, payment_options, post_fetch, post_nav,
                            run_checkout, step3_fields)
from booth.common import (JS_CART_ADD, JS_CART_ENSURE, JS_CART_REMOVE, LOG_DIR, connect,
                          fetch_json, fmt_ms, load_config, log, pick_variations)


def field_variants(base: dict, payment: str) -> list[tuple[str, dict]]:
    addr = [k for k in base if k.startswith("shipping_address[")]
    v = [("baseline", dict(base))]
    for k in ("button", "save_address", "order[save_address]", "order[warehouse_shipping_method]"):
        if k in base:
            v.append((f"drop {k}", {x: y for x, y in base.items() if x != k}))
    v.append(("drop all shipping_address", {x: y for x, y in base.items() if x not in addr}))
    v.append(("drop order[payment_type]", {x: y for x, y in base.items() if x != "order[payment_type]"}))
    v.append(("only uuid+payment", {"uuid": base["uuid"], "order[payment_type]": payment}))
    for alt in ("ucc", "econtext", "pixivcoban"):
        if alt != payment:
            v.append((f"payment={alt}", dict(base, **{"order[payment_type]": alt})))
    return v


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--item", type=int, required=True, help="有货的测试商品 ID（实体商品）")
    ap.add_argument("--variation", type=int, default=0)
    ap.add_argument("--extra-item", type=int, default=0, help="同店铺另一件有货商品，用于测试购物车清理")
    ap.add_argument("--payment", default="")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--create", action="store_true", help="E5：真实点击确认订单（会产生订单）")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    rep: dict = {"time": datetime.now().isoformat(), "item": a.item, "payment": cfg.payment_type}

    pw, browser, ctx = await connect(cfg.cdp_url)
    vid = None
    shop = None
    try:
        mon = await ctx.new_page()
        await mon.goto("https://booth.pm/ja", wait_until="domcontentloaded")

        # ---- E1
        lat, data = [], None
        for _ in range(5):
            r = await fetch_json(mon, f"https://booth.pm/ja/items/{a.item}.json")
            lat.append(r["ms"])
            data = r.get("data") or data
            await asyncio.sleep(1)
        rep["E1_item_json_ms"] = {"median": round(statistics.median(lat)), "all": [round(x) for x in lat]}
        log(f"E1 商品 JSON 延迟 中位数 {fmt_ms(statistics.median(lat))}", tag="probe")
        if not data:
            log(f"✘ 读取商品 {a.item} 失败（HTTP {r.get('status')}）。--item 要填商品链接里 /items/ 后面的"
                f"商品 ID，不是购买项 ID；购买项 ID 用 python list_variations.py <商品ID> 查看，填到 --variation", tag="probe")
            return
        sub, uuid = data["shop"]["subdomain"], data["shop"]["uuid"]
        picks = pick_variations(data, [a.variation] if a.variation else [])
        if not picks:
            log(f"该商品没有可购买规格: {[(v['id'], v.get('status')) for v in data['variations']]}", tag="probe")
            return
        vid, price = picks[0]["id"], int(picks[0].get("price") or 0)

        shop = await ctx.new_page()
        await shop.goto(f"https://{sub}.booth.pm/items/{a.item}", wait_until="domcontentloaded")

        # ---- E2
        r = await shop.evaluate(JS_CART_ADD, {"vid": vid})
        rep["E2_cart_add"] = r
        log(f"E2 加入购物车 → {r.get('status')} cf={r.get('cf')} {fmt_ms(r.get('ms'))}", tag="probe")
        if r.get("status") != 200:
            log("加入购物车失败。若是 403/Cloudflare：先在这个 Chrome 里手动把任意商品加入一次购物车完成验证", tag="probe")
            return

        # ---- E2b
        if a.extra_item:
            ed = (await fetch_json(mon, f"https://booth.pm/ja/items/{a.extra_item}.json")).get("data") or {}
            ep = pick_variations(ed, [])
            if ep and ed["shop"]["subdomain"] == sub:
                await shop.evaluate(JS_CART_ADD, {"vid": ep[0]["id"]})
                res = await shop.evaluate(JS_CART_ENSURE, {"expected": {str(vid): 1}})
                rep["E2b_cart_ensure"] = {"ms": round(res["ms"]), "clean": res["clean"],
                                          "before": res["before"], "after": res["after"]}
                log(f"E2b 购物车清理 {'✔' if res['clean'] else '✘'} {fmt_ms(res['ms'])} "
                    f"{len(res['before'])}件 → {len(res['after'])}件", tag="probe")
            else:
                log("E2b 跳过：--extra-item 不可购买或不是同一店铺", tag="probe")

        # ---- 地址字段 + 预热 checkout 标签页
        page = await ctx.new_page()
        profile = await capture_profile(page, uuid, cfg.payment_type)
        await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
        rep["payment_options"] = await payment_options(page)
        rep["profile_fields"] = sorted(profile) if profile else None
        log(f"可用支付方式: {[o['value'] for o in rep['payment_options']]}；地址字段: {rep['profile_fields']}",
            tag="probe")

        # ---- E3 路线对比
        ck_token = await page.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        e3 = {}
        routes = ("standard", "skip_step2", "direct_step3", "launchpad_ck", "launchpad_shop", "cross_origin")
        for route in routes:
            runs = []
            for i in range(a.repeat):
                if route == "cross_origin":
                    # 在店铺页面上直接把表单提交到 checkout（不需要起跳页）
                    tmp = await ctx.new_page()
                    await tmp.goto(f"https://{sub}.booth.pm/items/{a.item}", wait_until="domcontentloaded")
                    t0 = asyncio.get_running_loop().time()
                    try:
                        await post_nav(tmp, "https://checkout.booth.pm/checkout/step3",
                                       step3_fields(uuid, None, cfg.payment_type), token=ck_token)
                        okc = await tmp.query_selector("form.recaptcha-form") is not None
                    except Exception as e:
                        okc = False
                        log(f"cross_origin 异常 {e!r}", tag="probe")
                    ms = round((asyncio.get_running_loop().time() - t0) * 1000)
                    runs.append({"status": READY if okc else "FAILED", "timings": {"cross_step3": ms},
                                 "url": tmp.url.split("?")[0]})
                    await tmp.close()
                elif route.startswith("launchpad"):
                    # 预先打开的 checkout 域名轻量页 + 令牌，直接 POST step3
                    tmp = await ctx.new_page()
                    await tmp.goto(LAUNCHPAD, wait_until="domcontentloaded")
                    lp_url = tmp.url
                    tok = ck_token if route == "launchpad_ck" else await shop.evaluate(
                        "() => document.querySelector('meta[name=csrf-token]')?.content")
                    res = await run_checkout(tmp, uuid, replace(cfg, dry_run=True), tag=route, route="direct_step3",
                                             expected_total=price or None, stop_before_create=True, token=tok)
                    fell_back = "step1" in (res.timings or {})
                    runs.append({"status": "FAILED(退回skip_step2)" if fell_back else res.status,
                                 "timings": res.timings, "amount": res.amount, "launchpad": lp_url,
                                 "url": res.url.split("?")[0]})
                    await tmp.close()
                else:
                    if route == "direct_step3" and "checkout.booth.pm" not in page.url:
                        await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}",
                                        wait_until="domcontentloaded")
                    res = await run_checkout(page, uuid, replace(cfg, dry_run=True), tag=route, route=route,
                                             profile=profile, expected_total=price or None,
                                             stop_before_create=True)
                    st = res.status
                    if route == "direct_step3" and "step1" in (res.timings or {}):
                        st = "FAILED(退回skip_step2)"
                    runs.append({"status": st, "timings": res.timings, "amount": res.amount,
                                 "url": res.url.split("?")[0], "detail": res.detail[:160]})
                log(f"E3 {route} #{i+1}: {runs[-1]['status']} {runs[-1]['timings']}", tag="probe")
            e3[route] = runs
        rep["E3_routes"] = e3

        def total(r):
            return max(r["timings"].values()) if r.get("timings") else 10 ** 9
        viable = {k: statistics.median([total(r) for r in v]) for k, v in e3.items()
                  if v and all(r["status"] == READY for r in v)}
        rep["E3_viable_ms"] = viable
        log(f"E3 可行路线（到确认页耗时中位数）: {viable}", tag="probe")

        # ---- E4 字段矩阵（fetch，不跳转）
        if profile:
            if "checkout.booth.pm" not in page.url:
                await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}",
                                wait_until="domcontentloaded")
            base = step3_fields(uuid, profile, cfg.payment_type, full=True)
            e4 = []
            for name, fields in field_variants(base, cfg.payment_type):
                r = await post_fetch(page, "/checkout/step3", fields)
                e4.append({"case": name, "accepted": r["confirm"], "amount": r["amount"], "status": r["status"],
                           "landing": r["url"].split("?")[0], "ms": r["ms"], "err": r["err"][:80]})
                log(f"E4 {name:32} → {'接受' if r['confirm'] else '拒绝'} amount={r['amount']} "
                    f"{r['ms']}ms {r['err'][:40]}", tag="probe")
                await asyncio.sleep(0.5)
            rep["E4_field_matrix"] = e4

        # ---- E5
        if a.create and viable:
            best = min(viable, key=viable.get)
            if best in ("cross_origin", "launchpad_ck", "launchpad_shop"):
                best = "direct_step3"
            ans = input(f"E5 将用路线 {best}、支付 {cfg.payment_type} 真实提交订单，输入 YES 继续: ")
            if ans.strip() == "YES":
                if "checkout.booth.pm" not in page.url:
                    await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}",
                                    wait_until="domcontentloaded")
                res = await run_checkout(page, uuid, replace(cfg, dry_run=False, auto_click_create=True),
                                         tag="E5", route=best, profile=profile, expected_total=price or None,
                                         stop_before_create=False)
                rep["E5_create"] = {"route": best, "status": res.status, "timings": res.timings,
                                    "amount": res.amount, "landing": res.url.split("?")[0],
                                    "detail": res.detail[:200]}
                log(f"E5 {res.status} {res.timings} → {res.url.split('?')[0]}", tag="probe")
                await page.bring_to_front()
                vid = None  # 已下单，不再移出购物车
    finally:
        if vid and shop:
            try:
                await shop.evaluate(JS_CART_REMOVE, {"vid": vid})
                log("已把测试商品移出购物车", tag="probe")
            except Exception:
                pass
        out = LOG_DIR / f"probe-{datetime.now():%Y%m%d-%H%M%S}.json"
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"报告已保存: {out}", tag="probe")
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
