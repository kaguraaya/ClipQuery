"""HTTP 引擎（不经过浏览器页面）链路测试。先用这个确认 HTTP 引擎在你的网络/账号上能跑通，再在 config 里用 engine: http。

    python probe_http.py --item <有货的便宜实体商品ID>
    python probe_http.py --item <ID> --extra-item <同店铺另一商品ID>     # 额外测试「购物车混入其它商品 → 自动清理」
    python probe_http.py --item <ID> --payment ucc --create              # 真实下单一次（需输入 YES；银行卡要你完成 3D 验证）

需要先用 start_chrome_windows.bat 启动 Chrome 并登录 BOOTH（只用来导出登录 Cookie、生成 reCAPTCHA 令牌、显示支付页）。

  H0  NTP 时间同步（本机时钟偏差）
  H1  公开商品 JSON：冷连接 vs 热连接延迟、HTTP 版本、CDN 缓存状态
  H2  登录状态：HTTP 请求带上 Chrome 的 Cookie 后，店铺页是否显示已登录；结算域名是否接受 HTTP 请求（Cloudflare）
  H3  HTTP 加入购物车
  H4  HTTP 购物车检查/清理（--extra-item 时会先混入一件再清理）
  H5  HTTP 取确认页（step3）并解析订单字段，与浏览器里真实确认页的字段对比
  H6  浏览器起跳页生成 reCAPTCHA 令牌的耗时
  H7  全链路演练（不下单）：加购 → [购物车检查 ∥ 确认页 ∥ 令牌] → 金额校验，输出毫秒级链路表
  H8  （--create）用 HTTP 提交订单，然后在浏览器中打开支付页
最后把商品移出购物车（下过单则不动）。报告保存在 logs/probe-http-*.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime

from booth.checkout import (CHECKOUT, JS_CONFIRM_FIELDS, LAUNCHPAD, RECAPTCHA_ACTION, RECAPTCHA_SITE_KEY,
                            classify, open_launchpad_page, post_nav, preload_recaptcha, recaptcha_token,
                            step3_fields)
from booth.common import LOG_DIR, connect, log, pick_variations, system_proxy
from booth.http_engine import HttpEngine, parse_trace
from booth.timeline import Timeline
from booth.timesync import describe, ntp_offset


def med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs)) if xs else None


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--item", type=int, required=True, help="有货的便宜实体商品 ID（测试会加入/移出购物车）")
    ap.add_argument("--extra-item", type=int, default=0, help="同店铺的另一件有货商品，用于测试购物车清理")
    ap.add_argument("--payment", default="pixivcoban")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--cdp", default="http://127.0.0.1:9222")
    ap.add_argument("--create", action="store_true", help="H8：真实提交订单（会产生订单）")
    ap.add_argument("--proxy", default="auto", help="HTTP 引擎代理：auto = 跟随系统代理（默认）；none = 直连；或 http://127.0.0.1:7890")
    a = ap.parse_args()
    rep: dict = {"time": datetime.now().isoformat(), "item": a.item, "payment": a.payment}

    pw, browser, ctx = await connect(a.cdp)
    eng: HttpEngine | None = None
    sub = uuid = None
    vid = extra_vid = None
    created = False
    try:
        # ---- H0
        off = await asyncio.to_thread(ntp_offset)
        rep["H0_ntp"] = {k: v for k, v in off.items()}
        log(f"H0 {describe(off)}", tag="probe")

        # 起跳页（令牌）+ 导出 Cookie
        lp = await ctx.new_page()
        t = time.perf_counter()
        lp_ok = await open_launchpad_page(lp)
        rc = await preload_recaptcha(lp) if lp_ok else {"ok": False}
        log(f"起跳页 {'✔' if lp_ok else '✘'} reCAPTCHA {'✔' if rc.get('ok') else '✘'} "
            f"{(time.perf_counter() - t) * 1000:.0f}ms", tag="probe")
        proxy = None if a.proxy == "none" else (system_proxy() if a.proxy == "auto" else a.proxy)
        eng = await HttpEngine.from_browser(ctx, lp, proxy=proxy)
        log(f"HTTP 引擎代理：{proxy or '直连'}", tag="probe")
        js = "() => fetch('/cdn-cgi/trace', {cache: 'no-store'}).then(r => r.text()).catch(e => 'ERR ' + e)"
        br = parse_trace(await lp.evaluate(js)) if lp_ok else {}
        ht = await eng.trace()
        same = bool(br.get("ip")) and br.get("ip") == ht.get("ip")
        rep["H0_egress"] = {"same_ip": same, "browser_loc": br.get("loc"), "http_loc": ht.get("loc"),
                            "browser_http": br.get("http"), "http_http": ht.get("http"), "proxy": bool(proxy)}
        log(f"出口 IP：浏览器与 HTTP 引擎{'一致 ✔' if same else '不一致 ⚠（两边走的网络不同，HTTP 写请求会被 Cloudflare 拦截）'}"
            f"（浏览器 {br.get('loc')} / HTTP {ht.get('loc')}）", tag="probe")
        log(f"已从 Chrome 导出 {len(eng.store.items)} 个 Cookie，UA={eng.ua[:60]}…", tag="probe")

        # ---- H1 公开 JSON
        r = await eng.item(a.item)
        if r["status"] != 200 or not r.get("data"):
            raise SystemExit(f"商品 {a.item} 读取失败 status={r['status']}（要填商品 ID，不是购买项 ID）")
        d = r["data"]
        sub, uuid = d["shop"]["subdomain"], d["shop"]["uuid"]
        picks = pick_variations(d, [])
        if not picks:
            raise SystemExit(f"商品 {a.item} 当前没有可购买的购买项，请换一个有货的商品")
        vid, price = picks[0]["id"], int(picks[0].get("price") or 0)
        log(f"商品 {a.item} 店铺={sub} 购买项={vid} 价格={price}", tag="probe")
        cold = await eng.item(a.item, sub)
        warm = [await eng.item(a.item, sub) for _ in range(10)]
        rep["H1_monitor"] = {"cold_ms": round(cold["ms"]), "warm_ms": [round(x["ms"]) for x in warm],
                             "warm_p50": med([x["ms"] for x in warm]), "http": cold.get("http"),
                             "cache": [x.get("cache") for x in warm], "age": [x.get("age") for x in warm]}
        log(f"H1 店铺域名 JSON：冷连接 {cold['ms']:.0f}ms，热连接 p50 {rep['H1_monitor']['warm_p50']}ms "
            f"{[round(x['ms']) for x in warm]}，{cold.get('http')}，CDN缓存 {set(rep['H1_monitor']['cache'])}",
            tag="probe")

        # ---- H2 登录 / Cloudflare
        m = await eng.page_meta(f"https://{sub}.booth.pm/items/{a.item}")
        ck = await eng.ping(LAUNCHPAD)
        items, cr = await eng.cart_items(sub)
        rep["H2_auth"] = {"shop_status": m["status"], "shop_cf": m.get("cf"), "signed_in": m.get("signed_in"),
                          "csrf": bool(m.get("csrf")), "checkout_status": ck["status"], "checkout_cf": ck.get("cf"),
                          "checkout_http": ck.get("http"), "cart_json": cr["status"], "cart_before": items}
        log(f"H2 店铺页 {m['status']} cf={m.get('cf')} 已登录={m.get('signed_in')} CSRF={'有' if m.get('csrf') else '无'}；"
            f"结算域名 {ck['status']} cf={ck.get('cf')}；购物车 {cr['status']} 现有 {[(i['vid'], i['qty']) for i in items]}",
            tag="probe")
        csrf = m.get("csrf") or ""
        if m.get("cf"):
            log("H2 ✘ 店铺域名的 Cloudflare 不接受 HTTP 引擎的请求 → 请使用 engine: browser（不会尝试绕过）", tag="probe")
            return
        ck_ok = not ck.get("cf") and ck["status"] not in (0, 403, 503)
        if not ck_ok:
            log("H2 结算域名不接受 HTTP 请求（Cloudflare）→ 只测监控/加购；bot 会自动用「HTTP 加购 + 浏览器结算」的混合模式",
                tag="probe")
        if not m.get("signed_in") or not csrf:
            log("H2 ✘ HTTP 请求没有登录状态（Cookie 未生效）→ 请继续使用 engine: browser", tag="probe")
            return
        if any(str(i["vid"]) == str(vid) for i in items):
            await eng.cart_set(sub, vid, 0, csrf)

        # ---- H3 加购
        t = time.perf_counter()
        ca = await eng.cart_add(sub, vid, csrf, a.item)
        rep["H3_cart_add"] = {"status": ca["status"], "ms": round(ca["ms"]), "cf": ca.get("cf"),
                              "location": ca.get("location"), "ok": ca.get("ok")}
        log(f"H3 加入购物车 {ca['status']} {ca['ms']:.0f}ms cf={ca.get('cf')} → {ca.get('location')}", tag="probe")
        if not ca.get("ok"):
            log("H3 ✘ HTTP 加购失败 → 加购请继续用浏览器", tag="probe")
            return

        # ---- H4 购物车清理
        if a.extra_item:
            er = await eng.item(a.extra_item, sub)
            ep = pick_variations(er.get("data") or {}, [])
            if ep and (er["data"]["shop"]["subdomain"] == sub):
                extra_vid = ep[0]["id"]
                await eng.cart_add(sub, extra_vid, csrf, a.extra_item)
            else:
                log("H4 --extra-item 不是同店铺的有货商品，跳过混入测试", tag="probe")
        ens = await eng.cart_ensure(sub, {str(vid): 1}, csrf)
        rep["H4_ensure"] = {"ms": round(ens["ms"]), "before": ens["before"], "after": ens["after"],
                            "clean": ens["clean"], "statuses": ens["statuses"]}
        log(f"H4 购物车检查 {ens['ms']:.0f}ms 原有={[(i['vid'], i['qty']) for i in ens['before']]} → "
            f"{[(i['vid'], i['qty']) for i in ens['after']]} {'✔ 干净' if ens['clean'] else '✘'}", tag="probe")
        if extra_vid and ens["clean"]:
            extra_vid = None

        if not ck_ok:
            rep["conclusion"] = "mixed: HTTP monitor+cart, browser checkout"
            log("结论：监控 + 加购可以走 HTTP；结算请让 bot 自动退回浏览器（engine: http 即可，无需改配置）", tag="probe")
            return

        # ---- H5 step3
        h5 = []
        conf = None
        for i in range(a.repeat):
            s = await eng.step3(uuid, a.payment, csrf)
            conf = s["confirm"]
            h5.append({"status": s["status"], "ms": round(s["ms"]), "ok": conf.get("ok"), "amount": conf.get("amount"),
                       "cf": s.get("cf"), "location": s.get("location")})
            log(f"H5 #{i + 1} step3 {s['status']} {s['ms']:.0f}ms 确认页={'✔' if conf.get('ok') else '✘'} "
                f"金额={conf.get('amount')} cf={s.get('cf')} {s.get('location') or ''}", tag="probe")
            await asyncio.sleep(0.5)
        rep["H5_step3"] = h5
        if not conf or not conf.get("ok"):
            log("H5 ✘ HTTP 拿不到确认页 → 结算请继续用浏览器", tag="probe")
            return
        names = [k for k, _ in conf["pairs"]]
        rc_ok = conf.get("site_key") == RECAPTCHA_SITE_KEY and conf.get("rc_action") == RECAPTCHA_ACTION
        # 浏览器里真实确认页的字段（对比用）
        real = None
        try:
            await eng.push_cookies(ctx)
            bp = await ctx.new_page()
            if await open_launchpad_page(bp, timeout=10):
                await post_nav(bp, f"{CHECKOUT}/checkout/step3", step3_fields(uuid, None, a.payment), token=csrf)
                real = await bp.evaluate(JS_CONFIRM_FIELDS)
            await bp.close()
        except Exception as e:
            log(f"H5 浏览器确认页对比失败（不影响）: {e!r}", tag="probe")
        rep["H5_fields"] = {"http": names, "browser": real, "recaptcha_params_ok": rc_ok,
                            "missing_vs_browser": sorted(set(real or []) - set(names)) if real else None,
                            "extra_vs_browser": sorted(set(names) - set(real or [])) if real else None}
        log(f"H5 字段 {len(names)} 个；reCAPTCHA 参数 {'一致' if rc_ok else '✘ 变化'}；与浏览器确认页对比 "
            f"缺{rep['H5_fields']['missing_vs_browser']} 多{rep['H5_fields']['extra_vs_browser']}", tag="probe")

        # ---- H6 令牌
        h6 = []
        for _ in range(a.repeat):
            t = time.perf_counter()
            tr = await recaptcha_token(lp)
            h6.append({"ok": tr.get("ok"), "ms": round((time.perf_counter() - t) * 1000), "err": tr.get("err")})
            await asyncio.sleep(1)
        rep["H6_token"] = h6
        log(f"H6 reCAPTCHA 令牌 {[x['ms'] for x in h6]}ms {'✔' if all(x['ok'] for x in h6) else '✘ ' + str(h6)}",
            tag="probe")

        # ---- H7 全链路演练
        h7 = []
        for i in range(a.repeat):
            await eng.cart_set(sub, vid, 0, csrf)
            await asyncio.sleep(1)
            tl = Timeline(f"H7#{i + 1}")
            t0 = time.perf_counter()
            tok_task = asyncio.create_task(recaptcha_token(lp))
            ca = await eng.cart_add(sub, vid, csrf, a.item)
            tl.mark("加入购物车", f"{ca['status']}", start=t0)
            t1 = time.perf_counter()

            async def ens_t():
                e = await eng.cart_ensure(sub, {str(vid): 1}, csrf)
                tl.mark("购物车检查", "✔" if e["clean"] else "✘", start=t1)
                return e

            async def s3_t():
                s = await eng.step3(uuid, a.payment, csrf)
                tl.mark("确认页数据 step3", f"{s['status']} 金额={s['confirm'].get('amount')}", start=t1)
                return s

            async def tok_t():
                tr = await tok_task
                tl.mark("reCAPTCHA 令牌（浏览器）", "✔" if tr.get("ok") else "✘", start=t0)
                return tr
            e, s, tr = await asyncio.gather(ens_t(), s3_t(), tok_t())
            amt = s["confirm"].get("amount")
            ready = tl.mark("可以提交订单（全部就绪）", f"金额 {amt}")
            tl.print_table()
            h7.append({"cart_add": round(ca["ms"]), "ensure": round(e["ms"]), "step3": round(s["ms"]),
                       "token_ok": tr.get("ok"), "ready_ms": round(ready), "timeline": tl.as_dict()})
            await asyncio.sleep(1)
        rep["H7_dry"] = h7
        summ = {k: med([x[k] for x in h7]) for k in ("cart_add", "ensure", "step3", "ready_ms")}
        rep["H7_median"] = summ
        log(f"H7 中位数：加购 {summ['cart_add']}ms，确认页 {summ['step3']}ms，购物车检查 {summ['ensure']}ms，"
            f"「发现 → 可以提交」{summ['ready_ms']}ms（另加提交订单本身的耗时）", tag="probe")

        # 和浏览器路线对比（读最近一次 probe_checkout 报告）
        prev = sorted(LOG_DIR.glob("probe-2*.json"))
        if prev:
            try:
                pj = json.loads(prev[-1].read_text(encoding="utf-8"))
                log(f"对比（{prev[-1].name}）：浏览器到确认页 {pj.get('E3_viable_ms')}，"
                    f"浏览器快速准备 {[r.get('total_ms') for r in (pj.get('E6_fast_create_dry') or {}).get('runs', [])]}",
                    tag="probe")
            except Exception:
                pass

        # ---- H8 真实下单
        if a.create:
            ans = input(f"H8 将通过 HTTP 提交订单（商品 {a.item}，支付 {a.payment}，金额约 {amt} 円），输入 YES 继续: ")
            if ans.strip() == "YES":
                tl = Timeline("H8")
                t = time.perf_counter()
                tok_task = asyncio.create_task(recaptcha_token(lp))
                s = await eng.step3(uuid, a.payment, csrf)
                tl.mark("确认页数据 step3", f"{s['status']} 金额={s['confirm'].get('amount')}", start=t)
                tr = await tok_task
                tl.mark("reCAPTCHA 令牌", "✔" if tr.get("ok") else f"✘ {tr.get('err')}", start=t)
                c = s["confirm"]
                if c.get("ok") and tr.get("ok"):
                    pairs = [(k, v) for k, v in c["pairs"] if k != "g-recaptcha-response"] + \
                            [("g-recaptcha-response", tr["token"])]
                    t = time.perf_counter()
                    r = await eng.create(c["action"], pairs)
                    loc = r.get("location") or ""
                    tl.mark("提交订单 create", f"{r['status']} → {loc[:80]}", start=t)
                    created = True        # 已经提交过：无论结果如何都不再动购物车
                    from booth.http_engine import parse_confirm
                    back = bool(r.get("resp") is not None and not loc and parse_confirm(r["resp"].text, CHECKOUT)["ok"])
                    rep["H8_create"] = {"status": r["status"], "location": loc.split("?")[0], "kind": classify(loc),
                                        "ms": round(r["ms"]), "cf": r.get("cf"), "returned_confirm_page": back}
                    if loc:
                        await eng.push_cookies(ctx)
                        pp = await ctx.new_page()
                        t = time.perf_counter()
                        await pp.goto(loc, wait_until="domcontentloaded")
                        await pp.bring_to_front()
                        tl.mark("浏览器打开支付页", pp.url[:80], start=t)
                    tl.print_table()
                    log(f"H8 结果 {r['status']} → {classify(loc) or loc[:80]}"
                        f"{'；请在浏览器中完成支付确认' if loc else ''}", tag="probe")
                else:
                    log("H8 准备失败，未提交", tag="probe")
    finally:
        if eng and sub and vid and not created:
            try:
                await eng.cart_set(sub, vid, 0, csrf)
                if extra_vid:
                    await eng.cart_set(sub, extra_vid, 0, csrf)
                log("已把测试商品移出购物车", tag="probe")
            except Exception as e:
                log(f"移出购物车失败，请手动处理: {e!r}", tag="probe")
        if eng:
            await eng.push_cookies(ctx)
            await eng.close()
        p = LOG_DIR / f"probe-http-{datetime.now():%Y%m%d-%H%M%S}.json"
        p.write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        log(f"报告已保存 {p}", tag="probe")
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
