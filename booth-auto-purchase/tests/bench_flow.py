"""离线 A/B/C 对比：用本地模拟的 BOOTH / pixiv 页面（可配置延迟）测下单关键路径，不访问真实网站、不下单。

    python tests/bench_flow.py            # 默认每组 5 次
    python tests/bench_flow.py --n 10 --cookie-ms 800

A = 旧行为：提交后无条件等 DOM（legacy_dom_wait）+ 每件加购后同步一次 Cookie
B = 只改「提交后只等 commit」
C = B + Cookie 不在加购后逐件同步（之后需要时再同步一次，不在关键路径上）
三组的购物车核对逻辑完全相同（严格核对）。

5 个时间点（单调时钟，相对「收到有货响应」）：
  ① 有货响应（= 0） ② 加购完成 ③ 提交请求实际发出（浏览器网络事件） ④ 提交的响应到达（commit）
  ⑤ 支付确认按钮可点（pay_ready）/ 进入 3D 验证页（locked，单独列出）
场景：单件 / 同店铺两件；热（起跳页令牌已预热）/ 冷（首个令牌慢）；演练（dry-run，只比到 READY）。
另外验证「服务器其实收到了提交、但客户端没等到响应」时的处理。

注意：延迟是按实测量级设的假设值（见下面 LAT），这里比较的是三种实现的差别，不是真实网站的绝对耗时。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import booth.checkout as ck  # noqa: E402
from booth.common import JS_CART_ADD, JS_CART_ENSURE, Config, ItemCfg  # noqa: E402

UUID, PRICE, SHIPPING = "00000000-0000-0000-0000-000000000001", 1000, 500
RC_KEY = ck.RECAPTCHA_SITE_KEY
# 支付页地址里同时带上 pixiv 确认页路径和 /checkout/create（模拟 create → pixiv 确认页的跳转，
# Playwright 的 route 不拦截重定向后的请求，所以直接把表单提交到这里）
PAY_URL = "https://payment.pixiv.net/paypal/advancedCheckout/v2/confirm?via=/checkout/create"
LAT = {"cart_add": 0.25, "cart_json": 0.15, "step3": 0.6, "token": 0.27, "token_cold": 1.5,
       "create": 0.7, "pay_script": 1.2, "auth3d": 0.5}


class Mock:
    def __init__(self):
        self.cart: dict[int, int] = {}
        self.creates = 0
        self.hang_creates = 0       # 前 N 次提交：服务器收到了（计数），但一直不回响应
        self.pay_clicks = 0
        self.btn_early = False      # 支付页的按钮在慢脚本之前就可用（DOM 还没加载完就能点）

    async def handle(self, route, request):
        u = urlparse(request.url)
        host, path, m = u.netloc, u.path, request.method
        form = dict(parse_qsl(request.post_data or "")) if m == "POST" else {}

        def html(body, status=200):
            return route.fulfill(status=status, content_type="text/html; charset=utf-8",
                                 body="<html><head><meta name='csrf-token' content='CSRF'></head>"
                                      f"<body>{body}</body></html>")
        if host == "testshop.booth.pm":
            if path == "/cart" and m == "POST":
                await asyncio.sleep(LAT["cart_add"])
                v = int(form["cart_item[variation_id]"])
                self.cart[v] = 1
                return await html("cart")
            if path == "/cart.json":
                await asyncio.sleep(LAT["cart_json"])
                if m == "PUT":
                    j = json.loads(request.post_data)["cart_item"]
                    if j["quantity"] == 0:
                        self.cart.pop(j["variation_id"], None)
                    return await route.fulfill(status=200, content_type="application/json", body="{}")
                items = [{"quantity": q, "variation": {"id": v, "full_name": str(v)}} for v, q in self.cart.items()]
                return await route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps({"carts": [{"shop": {"subdomain": "testshop"},
                                                                       "cart_items": items}]}))
            return await html("item")
        if host == "checkout.booth.pm":
            if path == "/robots.txt":
                return await route.fulfill(status=200, content_type="text/plain", body="User-agent: *")
            if path == "/checkout/step3":
                await asyncio.sleep(LAT["step3"])
                amt = len(self.cart) * PRICE + SHIPPING
                return await html(
                    f"<form class=recaptcha-form data-action='booth/checkout_order' data-site-key='{RC_KEY}' "
                    f"action='{PAY_URL}' method=post><input type=hidden name=authenticity_token value='CSRF'>"
                    f"<input type=hidden name=amount_of_customer_payment value='{amt}'>"
                    "<input type=hidden name='g-recaptcha-response' value=''>"
                    "<input type=submit name=commit value='确认'></form>")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/v2/confirm" and m == "POST":
            self.creates += 1
            if self.hang_creates > 0:
                self.hang_creates -= 1
                await asyncio.sleep(60)          # 服务器收到了，但响应一直没回来
                return await route.abort()
            await asyncio.sleep(LAT["create"])
            # 响应头立刻可用（commit），但页面脚本很慢；按钮在脚本就绪后才可点
            slow, en = "<script src='/slow.js'></script>", ""
            if self.btn_early:
                slow, en = "", "<script src='/slow.js'></script>"
            return await html("<div id=payment-confirm><button type=button id=b disabled>確認する</button></div>"
                              + slow +
                              "<script>const b=document.getElementById('b');setTimeout(()=>b.disabled=false,200);"
                              "b.onclick=()=>{const f=document.createElement('form');f.method='post';"
                              "f.action='/paypal/advancedCheckout/authorization3d';document.body.appendChild(f);"
                              "f.submit();};</script>" + en)
        if host == "payment.pixiv.net" and path == "/slow.js":
            await asyncio.sleep(LAT["pay_script"])
            return await route.fulfill(status=200, content_type="application/javascript", body="1")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/authorization3d":
            self.pay_clicks += 1
            await asyncio.sleep(LAT["auth3d"])
            return await html("<script>location.replace('https://www.paypal.com/heliosnext/threeDS')</script>")
        if host == "www.paypal.com":
            return await html("3DS")
        if host == "www.google.com" and path.startswith("/recaptcha/enterprise.js"):
            return await route.fulfill(status=200, content_type="application/javascript", body=(
                "window.__n=0;window.grecaptcha={enterprise:{ready(cb){setTimeout(cb,5)},"
                "execute(k,o){const d=(window.__n++===0&&window.__cold)?%d:%d;"
                "return new Promise(r=>setTimeout(()=>r('TOKEN'),d))}}};"
                % (LAT["token_cold"] * 1000, LAT["token"] * 1000)))
        return await route.fulfill(status=404, body="")


def cfg_for(variant: str, dry: bool, payment: str = "ucc") -> Config:
    c = Config(cdp_url="", items=[ItemCfg(id=1)], window_start=None, window_end=None, lead_seconds=0,
               poll_interval=0.25, idle_poll_interval=10, payment_type=payment, route="direct_step3",
               warmup_item=0, max_extra_yen=3000, dry_run=dry, auto_click_create=True, fast_create=True,
               keepalive_seconds=10, discord_webhook="", telegram_bot_token="", telegram_chat_id="", raw={},
               engine="http", time_sync=False)
    c.legacy_dom_wait = variant == "A"
    c.legacy_cookie_sync = variant in ("A", "B")
    return c


async def one_run(ctx, mock: Mock, variant: str, n_items: int, cold: bool, dry: bool, cookie_ms: float) -> dict:
    mock.cart.clear()
    shop = await ctx.new_page()
    await shop.goto("https://testshop.booth.pm/items/1")
    lp = await ctx.new_page()
    await ck.open_launchpad_page(lp, timeout=5)
    if cold:
        await lp.evaluate("() => { window.__cold = true; }")
    await ck.preload_recaptcha(lp)
    if not cold:
        await ck.recaptcha_token(lp)      # 热：首个令牌已在开售前生成过
    cfg = cfg_for(variant, dry)
    syncs = []

    async def cookie_sync():
        t = time.perf_counter()
        await ctx.cookies()
        await asyncio.sleep(cookie_ms / 1000)     # 实测 ctx.cookies() 在真实浏览器里要几百 ms ~ 2 秒
        syncs.append((time.perf_counter() - t) * 1000)

    vids = [101, 102][:n_items]
    t_det = time.perf_counter()                 # ① 收到有货响应
    for v in vids:
        await shop.evaluate(JS_CART_ADD, {"vid": v})
        if cfg.legacy_cookie_sync:
            await cookie_sync()
    t_cart = time.perf_counter()                # ② 加购完成
    expected = {str(v): 1 for v in vids}
    ens = asyncio.ensure_future(shop.evaluate(JS_CART_ENSURE, {"expected": expected}))

    async def pre():
        r = await ens
        return "ok" if r["clean"] else "abort: mismatch"
    res = await ck.run_checkout(lp, UUID, cfg, tag=f"bench-{variant}", pre_create=pre,
                                expected_total=PRICE * n_items, token="CSRF")
    if not cfg.legacy_cookie_sync:
        await cookie_sync()                     # C：之后需要时同步一次（不在关键路径上，不计入时间点）
    T = res.timings or {}

    def rel(k):
        v = T.get(k)
        return (res.t0 + v / 1000 - t_det) * 1000 if isinstance(v, (int, float)) else None
    out = {"status": res.status, "cart_done": (t_cart - t_det) * 1000, "create_sent": rel("create_sent"),
           "create_commit": rel("create_commit"), "pay_ready": rel("pay_ready"), "locked": rel("pay_locked"),
           "ready": (res.t0 - t_det) * 1000 + max([v for k, v in T.items() if isinstance(v, (int, float))
                                                   and not k.endswith("_ms")] or [0]),
           "syncs": len(syncs), "sync_ms": sum(syncs)}
    for p in (shop, lp):
        try:
            await p.close()
        except Exception:
            pass
    for p in ctx.pages:                      # 支付流程里新开/跳转的页面
        try:
            await p.close()
        except Exception:
            pass
    return out


def stat(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return "-"
    xs = sorted(xs)
    p95 = xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]
    return f"{statistics.median(xs):6.0f} / {p95:6.0f}"


async def ambiguous_case(ctx, mock: Mock) -> list[str]:
    """服务器收到了提交、客户端没等到响应：
    - 银行卡（ucc）：在点 pixiv 支付确认之前不会锁单，商品还在购物车 → 核对购物车后重新提交是安全的；
      旧的那个标签页不会被点击确认 → 最多只有一次锁单。
    - coban：结果不明确 → 不重试，交给人工（去订单列表确认）。"""
    lines = []
    real = ck._nav_create

    async def short(*a, **k):
        k["timeout"] = 3000
        return await real(*a, **k)
    ck._nav_create = short
    try:
        for payment in ("ucc", "pixivcoban"):
            mock.cart.clear()
            mock.creates = mock.pay_clicks = 0
            mock.hang_creates = 1
            cfg = cfg_for("C", False, payment)
            shop = await ctx.new_page()
            await shop.goto("https://testshop.booth.pm/items/1")
            await shop.evaluate(JS_CART_ADD, {"vid": 101})
            statuses = []
            for attempt in range(3):
                lp = await ctx.new_page()
                await ck.open_launchpad_page(lp, timeout=5)
                await ck.preload_recaptcha(lp)
                ens = await shop.evaluate(JS_CART_ENSURE, {"expected": {"101": 1}})
                if not ens["clean"]:
                    statuses.append("购物车里没有了 → 中止")
                    break

                async def pre():
                    return "ok"
                res = await ck.run_checkout(lp, UUID, cfg, tag="bench-ambiguous", pre_create=pre,
                                            expected_total=PRICE, token="CSRF")
                statuses.append(res.status)
                if not res.retryable:
                    break
            lines.append(f"  {payment:10} 结果序列 {statuses}；服务器收到提交 {mock.creates} 次，"
                         f"点击 pixiv 确认 {mock.pay_clicks} 次")
            for p in ctx.pages:
                await p.close()
    finally:
        ck._nav_create = real
    return lines


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--cookie-ms", type=float, default=600, help="模拟一次 Cookie 同步的耗时（ms）")
    a = ap.parse_args()
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    kw = {}
    cands = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
    if cands:
        kw["executable_path"] = str(cands[-1])
    mock = Mock()
    import sys as _s
    _s.path.insert(0, str(Path(__file__).resolve().parent))
    from mock_proxy import MockProxy          # 302 之后的导航也留在本机（见 tests/mock_proxy.py）
    px = await MockProxy().start()
    px.handler = mock.handle
    kw.update(px.launch_kw)
    browser = await pw.chromium.launch(**kw)
    ctx = await browser.new_context()
    await ctx.route("**/*", mock.handle)

    print(f"模拟延迟（秒）：{LAT}；Cookie 同步 {a.cookie_ms:.0f}ms；每组 {a.n} 次（三组交替运行）")
    print("单位 ms，格式「中位数 / P95」，起点 = 收到有货响应\n")
    scen = [("单件·热", 1, False, False, False), ("同店两件·热", 2, False, False, False),
            ("单件·冷", 1, True, False, False), ("单件·热·支付按钮先于 DOM 可用", 1, False, False, True),
            ("演练·单件（到 READY）", 1, False, True, False)]
    for name, n_items, cold, dry, early in scen:
        mock.btn_early = early
        runs = {v: [] for v in "ABC"}
        for _ in range(a.n):
            for v in "ABC":                       # 交替，避免顺序偏差
                try:
                    runs[v].append(await asyncio.wait_for(one_run(ctx, mock, v, n_items, cold, dry, a.cookie_ms), 60))
                except Exception as e:
                    runs[v].append({"status": f"ERROR {type(e).__name__}"})
        print(f"== {name}")
        if dry:
            print(f"   {'':3} {'②加购完成':>15} {'到 READY':>15}  失败")
        else:
            print(f"   {'':3} {'②加购完成':>15} {'③提交发出':>15} {'④提交响应':>15} {'⑤按钮可点':>15} "
                  f"{'锁单':>15}  失败/不明确  Cookie同步(关键路径内)")
        for v in "ABC":
            rs = runs[v]
            ok_status = ck.READY if dry else ck.LOCKED
            fail = sum(r.get("status") != ok_status for r in rs)
            amb = sum(r.get("status") == ck.NEED_HUMAN for r in rs)
            col = lambda k: stat([r.get(k) for r in rs])   # noqa: E731
            if dry:
                print(f"   {v:3} {col('cart_done'):>15} {col('ready'):>15}  {fail}/{len(rs)}")
            else:
                inpath = sum(r.get("syncs", 0) for r in rs) if v != "C" else 0
                print(f"   {v:3} {col('cart_done'):>15} {col('create_sent'):>15} {col('create_commit'):>15} "
                      f"{col('pay_ready'):>15} {col('locked'):>15}  {fail}/{amb}        {inpath} 次")
        print()
    print("== 服务器收到提交但客户端没等到响应（提交等待超时设为 3 秒）")
    for line in await ambiguous_case(ctx, mock):
        print(line)
    await browser.close()
    await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
