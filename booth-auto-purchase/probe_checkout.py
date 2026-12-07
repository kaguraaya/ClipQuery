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
        先每条路线跑一遍「热身」（不计入结果，避免先跑的路线替后面的路线把连接/缓存预热了），
        之后各路线按随机顺序交替跑，取中位数
        standard      step1 → step2 → step3
        skip_step2    step1 → step3
        direct_step3   在已打开的结算页直接 POST step3（不经过 step1）
        launchpad_ck   在 checkout 域名的轻量起跳页 POST step3，用结算页的令牌
        launchpad_shop 同上，但用店铺页的令牌（可行的话就完全不需要预热）
        cross_origin   在店铺页面直接 POST 到 checkout step3
  E4  字段矩阵：直接 POST step3，逐项去掉/修改字段，看服务器是否仍进入确认页
  E5  （--create）用最快可行路线真实点击确认订单，记录跳转位置（加 --fast 用快速下单路线）
  E6  快速下单路线演练：起跳页预加载 reCAPTCHA → 并行取确认页数据+生成令牌 → 拼出订单字段，
      与真实确认页的字段逐一对比；不提交
  E7  （--skip-test，仅银行卡 ucc，需输入 YES）验证「跳过 step3」：
        a) 金额故意少 1 円提交 → 服务器应拒绝；b) 用缓存的表单字段 + 正确金额 + 新令牌提交 → 服务器应接受。
        只发 create 请求、不跟随跳转、不点 pixiv 支付确认 → 不会锁单（之后商品可能从购物车转入待支付订单，
        不付款即可，测试结束会尝试移出购物车）
  E8  （--conn-test）空闲 90 秒后的冷连接延迟 vs 热连接延迟
结果：logs/probe-*.json（不含 Cookie / 地址 / 令牌，可以直接发给我）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from dataclasses import replace
from datetime import datetime

from booth.checkout import (JS_CONFIRM_FIELDS, warm_recaptcha, READY, open_launchpad_page, fast_prepare, preload_recaptcha, capture_profile, payment_options, post_fetch, post_nav,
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


# 只发 create 请求、不跟随跳转：302 = 服务器接受（会跳去 pixiv 支付确认页，但我们不过去、也不点确认 → 不锁单），
# 200 = 服务器重新显示了表单（拒绝）
JS_CREATE_MANUAL = """
async ({action, pairs}) => {
  const t0 = performance.now();
  try {
    const r = await fetch(action, {method: 'POST', body: new URLSearchParams(pairs), credentials: 'include',
                                   redirect: 'manual'});
    let back = '';
    if (r.type !== 'opaqueredirect') { const h = await r.text(); back = h.includes('recaptcha-form') ? '仍是确认页' : h.slice(0, 80); }
    return {type: r.type, status: r.status, accepted: r.type === 'opaqueredirect', back, ms: Math.round(performance.now() - t0)};
  } catch (e) { return {err: String(e), ms: Math.round(performance.now() - t0)}; }
}
"""


async def e7_skip_test(ctx, cfg, uuid: str, price: int, ck_token, shop, vid) -> dict:
    from booth.checkout import (FORM_CACHE, _VOLATILE, recaptcha_token, save_form_cache)
    out: dict = {}
    if cfg.payment_type != "ucc":
        log("E7 只对银行卡（ucc）做：其它支付方式提交后可能直接锁单，跳过", tag="probe")
        return {"skipped": "payment_type != ucc"}
    ans = input("E7 会向 BOOTH 发送 2~3 次订单提交请求（不跟随跳转、不点 pixiv 支付确认 → 不锁单、不扣款），输入 YES 继续: ")
    if ans.strip() != "YES":
        return {"skipped": "not confirmed"}
    lp = await ctx.new_page()
    try:
        if not await open_launchpad_page(lp):
            return {"err": "起跳页打不开"}
        await warm_recaptcha(lp)
        prep = await fast_prepare(lp, uuid, cfg.payment_type, ck_token)
        if not prep.get("ok"):
            return {"err": f"取确认页失败 {prep.get('err')}"}
        save_form_cache(prep, uuid, price or None)
        amount = prep.get("amount")
        out["real_amount"], out["shipping"] = amount, (amount - price) if (amount and price) else None
        log(f"E7 确认页金额 {amount} 円（商品 {price} → 运费 {out['shipping']}），表单已缓存到 {FORM_CACHE.name}",
            tag="probe")
        meta = await lp.evaluate("() => (document.querySelector('meta[name=csrf-token]') || {}).content || ''")
        cached = [p for p in prep["pairs"] if p[0] not in _VOLATILE]

        async def build(amt: int) -> list:
            tok = await recaptcha_token(lp)
            return ([["authenticity_token", ck_token or meta], ["uuid", uuid]] + cached
                    + [["amount_of_customer_payment", str(amt)], ["g-recaptcha-response", tok.get("token", "")]])
        # a) 金额少 1 円：应被拒绝
        r = await lp.evaluate(JS_CREATE_MANUAL, {"action": prep["action"], "pairs": await build(amount - 1)})
        out["a_wrong_amount"] = r
        log(f"E7a 金额少 1 円 → {'✘ 服务器接受了（不校验金额！不要开 skip_step3）' if r.get('accepted') else '✔ 被拒绝'} {r}",
            tag="probe")
        if r.get("accepted"):
            return out
        await asyncio.sleep(1)
        # b) 缓存字段 + 正确金额：应被接受
        r = await lp.evaluate(JS_CREATE_MANUAL, {"action": prep["action"], "pairs": await build(amount)})
        out["b_constructed"] = r
        log(f"E7b 缓存字段 + 正确金额 → {'✔ 服务器接受（可以开 skip_step3）' if r.get('accepted') else '✘ 被拒绝'} {r}",
            tag="probe")
        if not r.get("accepted"):     # 对照：用刚取到的真实字段（换新令牌）
            pairs = [list(p) for p in prep["pairs"]]
            tok = await recaptcha_token(lp)
            for p in pairs:
                if p[0] == "g-recaptcha-response":
                    p[1] = tok.get("token", "")
            r = await lp.evaluate(JS_CREATE_MANUAL, {"action": prep["action"], "pairs": pairs})
            out["c_real_fields"] = r
            log(f"E7c 对照（真实字段）→ {'接受' if r.get('accepted') else '拒绝'} {r}", tag="probe")
        out["verdict"] = "skip_step3 可用" if out["b_constructed"].get("accepted") else "skip_step3 不可用"
        log("E7 结束：服务器接受的那次会生成一个待支付的订单（还没点 pixiv 确认，不会锁单）；"
            "不付款即可，它会自动失效。若商品还在购物车，测试结束时会移出", tag="probe")
        return out
    finally:
        await lp.close()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--item", type=int, required=True, help="有货的测试商品 ID（实体商品）")
    ap.add_argument("--variation", type=int, default=0)
    ap.add_argument("--extra-item", type=int, default=0, help="同店铺另一件有货商品，用于测试购物车清理")
    ap.add_argument("--payment", default="")
    ap.add_argument("--repeat", "--reps", type=int, default=3, help="E3/E6 每条路线计入结果的次数")
    ap.add_argument("--skip-test", action="store_true", help="E7：验证跳过 step3 直接提交（仅 ucc，不点 pixiv 确认）")
    ap.add_argument("--create", action="store_true", help="E5：真实点击确认订单（会产生订单）")
    ap.add_argument("--fast", action="store_true", help="E5 使用快速下单路线（fast_create）")
    ap.add_argument("--conn-test", action="store_true", help="E8：测量冷/热连接延迟差（约多花 2 分钟）")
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

        async def one_run(route: str, i: int, page):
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
                run = {"status": READY if okc else "FAILED", "timings": {"cross_step3": ms},
                       "url": tmp.url.split("?")[0]}
                await tmp.close()
                return run
            elif route.startswith("launchpad"):
                # 预先打开的 checkout 域名轻量页 + 令牌，直接 POST step3
                tmp = await ctx.new_page()
                lp_ok = await open_launchpad_page(tmp)
                lp_url = tmp.url if lp_ok else f"不可用（{tmp.url}）"
                tok = ck_token if route == "launchpad_ck" else await shop.evaluate(
                    "() => document.querySelector('meta[name=csrf-token]')?.content")
                res = await run_checkout(tmp, uuid, replace(cfg, dry_run=True), tag=route, route="direct_step3",
                                         expected_total=price or None, stop_before_create=True, token=tok,
                                         fast=False)
                fell_back = "step1" in (res.timings or {})
                run = {"status": "FAILED(退回skip_step2)" if fell_back else res.status,
                       "timings": res.timings, "amount": res.amount, "launchpad": lp_url,
                       "url": res.url.split("?")[0]}
                await tmp.close()
                return run
            else:
                if route == "direct_step3" and "checkout.booth.pm" not in page.url:
                    await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}",
                                    wait_until="domcontentloaded")
                res = await run_checkout(page, uuid, replace(cfg, dry_run=True), tag=route, route=route,
                                         profile=profile, expected_total=price or None,
                                         stop_before_create=True, fast=False)
                st = res.status
                if route == "direct_step3" and "step1" in (res.timings or {}):
                    st = "FAILED(退回skip_step2)"
                return {"status": st, "timings": res.timings, "amount": res.amount,
                        "url": res.url.split("?")[0], "detail": res.detail[:160]}

        # 热身一轮（不计入）+ 交替顺序：先跑的路线会替后面的路线建好连接、缓存好脚本，
        # 按固定顺序各跑 N 次会让后面的路线显得更快
        e3 = {r: [] for r in routes}
        order = [("warmup", r) for r in routes]
        import random
        for i in range(a.repeat):
            rr = list(routes)
            random.shuffle(rr)
            order += [(i, r) for r in rr]
        for i, route in order:
            # 每次单独计时和兜底：某一条路线卡住/页面崩溃不会拖垮整个测试
            try:
                run = await asyncio.wait_for(one_run(route, 0 if i == "warmup" else i, page), timeout=45)
            except Exception as e:
                run = {"status": f"ERROR {type(e).__name__}", "timings": None, "detail": repr(e)[:160]}
                log(f"E3 {route} #{i} 出错（继续下一项）: {e!r}", tag="probe")
                if page.is_closed():
                    page = await ctx.new_page()
            label = "热身（不计入）" if i == "warmup" else f"#{i + 1}"
            log(f"E3 {route} {label}: {run['status']} {run['timings']}", tag="probe")
            if i != "warmup":
                e3[route].append(run)
        rep["E3_routes"] = e3
        rep["E3_method"] = f"热身 1 轮不计入 + {a.repeat} 轮随机交替顺序"

        def total(r):
            vals = [v for k, v in (r.get("timings") or {}).items() if isinstance(v, (int, float)) and not k.endswith("_ms")]
            return max(vals) if vals else 10 ** 9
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

        # ---- E6 快速下单路线演练（不提交）
        lp = await ctx.new_page()
        lp_ok = await open_launchpad_page(lp)
        rc = await preload_recaptcha(lp) if lp_ok else {"ok": False, "ms": 0}
        e6 = {"launchpad_ok": lp_ok, "recaptcha_preload": {"ok": rc.get("ok"), "ms": round(rc.get("ms") or 0)}, "runs": []}
        log(f"E6 起跳页 reCAPTCHA 预加载 {'✔' if rc.get('ok') else '✘'} {fmt_ms(rc.get('ms'))}", tag="probe")
        real_fields = None
        if "checkout.booth.pm" in page.url and await page.query_selector("form.recaptcha-form"):
            real_fields = await page.evaluate(JS_CONFIRM_FIELDS)
        if rc.get("ok"):
            for i in range(a.repeat):
                try:
                    prep = await asyncio.wait_for(fast_prepare(lp, uuid, cfg.payment_type, ck_token), timeout=30)
                except Exception as e:
                    prep = {"ok": False, "err": repr(e)[:120]}
                names = [k for k, _ in prep.get("pairs", [])]
                run = {"ok": prep.get("ok"), "err": prep.get("err"), "amount": prep.get("amount"),
                       "step3_ms": prep.get("step3Ms"), "token_ms": prep.get("tokenMs"),
                       "total_ms": prep.get("totalMs"), "fields": names,
                       "token_len": len(dict(prep.get("pairs", [])).get("g-recaptcha-response", ""))}
                if real_fields is not None and prep.get("ok"):
                    run["missing_vs_real"] = sorted(set(real_fields) - set(names))
                    run["extra_vs_real"] = sorted(set(names) - set(real_fields) - {"g-recaptcha-response"})
                e6["runs"].append(run)
                log(f"E6 #{i+1}: {'✔' if prep.get('ok') else '✘ ' + str(prep.get('err'))} 总 {run['total_ms']}ms "
                    f"(确认页数据 {run['step3_ms']}ms ∥ 令牌 {run['token_ms']}ms) 金额={run['amount']} "
                    f"字段差异 缺{run.get('missing_vs_real')} 多{run.get('extra_vs_real')}", tag="probe")
                await asyncio.sleep(1)
        rep["E6_fast_create_dry"] = e6
        await lp.close()

        # ---- E7 跳过 step3 验证（仅 ucc）
        if a.skip_test:
            rep["E7_skip_step3"] = await e7_skip_test(ctx, cfg, uuid, price, ck_token, shop, vid)

        # ---- E8 冷/热连接
        if a.conn_test:
            lp = await ctx.new_page()
            lp_ok = await open_launchpad_page(lp)
            js = ("() => { const t = performance.now(); return fetch('/robots.txt', {method: 'HEAD', "
                  "cache: 'no-store'}).then(() => performance.now() - t); }")
            log("E8 等待 90 秒让连接空闲断开…", tag="probe")
            await asyncio.sleep(90)
            cold = await lp.evaluate(js)
            warm = [await lp.evaluate(js) for _ in range(3)]
            rep["E8_conn"] = {"cold_ms": round(cold), "warm_ms": [round(x) for x in warm]}
            log(f"E8 冷连接 {fmt_ms(cold)}，热连接 {[round(x) for x in warm]}ms", tag="probe")
            await lp.close()

        # ---- E5
        if a.create and viable:
            best = min(viable, key=viable.get)
            if best in ("cross_origin", "launchpad_ck", "launchpad_shop"):
                best = "direct_step3"
            if a.fast:
                best = "direct_step3"
            ans = input(f"E5 将用路线 {best}{'（快速下单）' if a.fast else ''}、支付 {cfg.payment_type} "
                        f"真实提交订单，输入 YES 继续: ")
            if ans.strip() == "YES":
                tok = None
                if a.fast:
                    page = await ctx.new_page()
                    await open_launchpad_page(page)
                    w = await warm_recaptcha(page)     # 预热一次令牌（首个令牌可能要十几秒，不放在计时里）
                    log(f"起跳页 reCAPTCHA 预热：{w}", tag="probe")
                    tok = ck_token
                elif "checkout.booth.pm" not in page.url:
                    await page.goto(f"https://checkout.booth.pm/checkout/step1?uuid={uuid}",
                                    wait_until="domcontentloaded")
                res = await run_checkout(page, uuid, replace(cfg, dry_run=False, auto_click_create=True),
                                         tag="E5", route=best, profile=profile, expected_total=price or None,
                                         stop_before_create=False, token=tok, fast=a.fast)
                rep["E5_create"] = {"route": best, "fast": a.fast, "status": res.status, "timings": res.timings,
                                    "amount": res.amount, "landing": res.url.split("?")[0],
                                    "detail": res.detail[:200]}
                log(f"E5 {res.status} {res.timings} → {res.url.split('?')[0]}", tag="probe")
                if res.status == "LOCKED_PAY_IN_APP":
                    log(f"🔒 已锁单（点 pixiv 支付确认用了 {res.timings.get('pay_confirm_ms')}ms）：5 分钟内在手机发卡行 App "
                        "确认 = 付款；不想付款就拒绝或等它超时（不会扣款）", tag="probe")
                elif cfg.payment_type == "ucc":
                    log(f"银行卡：{res.status} {res.detail[:160]}", tag="probe")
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
