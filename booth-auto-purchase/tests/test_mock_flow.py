"""离线回归测试：用模拟的 BOOTH 页面（按真实抓包的页面结构简化）跑通主流程。

    python tests/test_mock_flow.py

不会访问真实网站。覆盖：开售前轮询 → 开售 → 加入购物车 → step1/2/3 → dry-run / coban 跳转 /
Cloudflare 验证回退 / 跳过 step2。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import booth.common as common  # noqa: E402
import bot as botmod  # noqa: E402
from booth.checkout import NEED_COBAN, READY  # noqa: E402

SHOP, UUID, ITEM, VID = "testshop", "00000000-0000-0000-0000-000000000001", 111, 999


class MockBooth:
    def __init__(self, *, available_after: int = 3, cf_once: bool = False):
        self.polls = 0
        self.available_after = available_after
        self.cf_pending = cf_once
        self.cart: set[int] = set()
        self.log: list[str] = []
        self.created = 0

    def item_json(self):
        self.polls += 1
        st = "addable_to_cart" if self.polls > self.available_after else "before_sale"
        return {"id": ITEM, "name": "テスト商品", "is_sold_out": False,
                "shop": {"subdomain": SHOP, "uuid": UUID},
                "variations": [{"id": VID, "status": st, "is_empty_stock": False}]}

    async def handle(self, route, request):
        u = urlparse(request.url)
        host, path, m = u.netloc, u.path, request.method
        self.log.append(f"{m} {host}{path}")
        html = lambda body, extra="": route.fulfill(  # noqa: E731
            status=200, content_type="text/html; charset=utf-8",
            body=f"<html><head><meta name='csrf-token' content='CSRF'>"
                 f"<meta name='js_const_user_signed_in' content='true'>{extra}</head><body>{body}</body></html>")
        redirect = lambda loc: route.fulfill(status=302, headers={"Location": loc}, body="")  # noqa: E731

        if host == "booth.pm" and path.endswith(".json"):
            return await route.fulfill(status=200, content_type="application/json", body=json.dumps(self.item_json()))
        if host == "booth.pm":
            return await html("top")
        if host == f"{SHOP}.booth.pm":
            if path == "/cart" and m == "POST":
                form = dict(parse_qsl(request.post_data or ""))
                if "cf_passed" in form:
                    self.cf_pending = False  # 验证通过（真实情况下浏览器获得 cf_clearance）
                if self.cf_pending:
                    # 模拟 Cloudflare 验证页：1 秒后「人」完成验证，浏览器重新提交表单
                    vid = form.get("cart_item[variation_id]", "")
                    return await route.fulfill(
                        status=403, headers={"cf-mitigated": "challenge"}, content_type="text/html",
                        body=f"<html><body>Just a moment <div class='cf-turnstile'></div>"
                             f"<script src='/cdn-cgi/challenge-platform/x'></script>"
                             f"<form id=f method=post action='/cart?added_to_cart=true'>"
                             f"<input name='cart_item[variation_id]' value='{vid}'><input name='cf_passed' value=1></form>"
                             f"<script>setTimeout(()=>document.getElementById('f').submit(),1000)</script></body></html>")
                if form.get("authenticity_token") != "CSRF" and "cf_passed" not in form:
                    return await route.fulfill(status=422, body="bad token")
                self.cart.add(int(form["cart_item[variation_id]"]))
                return await html("<h1>cart</h1>")
            if path == "/cart.json":
                items = [{"id": 1, "variation": {"id": v, "full_name": f"v{v}"}} for v in self.cart]
                return await route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps({"carts": [{"cart_items": items}] if items else []}))
            if path == "/cart":
                return await html("<h1>cart</h1>")
            return await html("item page")
        if host == "checkout.booth.pm":
            if path == "/checkout/step1":
                if not self.cart:
                    return await redirect(f"https://{SHOP}.booth.pm/cart")
                radios = "".join(f"<input type=radio name='order[payment_type]' value='{p}'>"
                                 for p in ("pixivcoban", "ucc", "econtext"))
                return await html(f"<form id=new_order class=new_order action='https://checkout.booth.pm/checkout/step2' "
                                  f"method=post><input type=hidden name=uuid value='{UUID}'>{radios}"
                                  f"<input type=submit name=commit value='Next'></form>")
            if path == "/checkout/step2":
                return await html("<form class=new_shipping_address action='/checkout/step3' method=post>"
                                  "<input type=hidden name='shipping_address[name]' value='x'>"
                                  "<button name=button type=submit>next</button></form>")
            if path == "/checkout/step3":
                return await html(
                    "<form class=recaptcha-form action='/checkout/create' method=post>"
                    "<input type=hidden name='g-recaptcha-response' value=''>"
                    "<input type=submit name=commit value='确认订单'></form>"
                    "<script>document.querySelector('.recaptcha-form').addEventListener('submit',e=>{"
                    "const f=e.target; if(f.dataset.ok)return; e.preventDefault();"
                    "setTimeout(()=>{f.querySelector('[name=g-recaptcha-response]').value='TOKEN';"
                    "f.dataset.ok=1; f.submit();},200);});</script>")
            if path == "/checkout/create":
                form = dict(parse_qsl(request.post_data or ""))
                assert form.get("g-recaptcha-response") == "TOKEN", "create 缺少 reCAPTCHA 令牌"
                self.created += 1
                self.cart.clear()
                return await redirect("https://coban.pixiv.net/clearance?token=T")
        if host == "coban.pixiv.net":
            return await html("coban confirm")
        return await route.fulfill(status=404, body="")


async def run_case(name: str, mock: MockBooth, **cfg_over) -> str:
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    exe = "/opt/pw-browsers/chromium" if os.path.exists("/opt/pw-browsers/chromium") else None
    kw = {}
    if exe:
        cands = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
        if cands:
            kw["executable_path"] = str(cands[-1])
    browser = await pw.chromium.launch(**kw)
    ctx = await browser.new_context()
    await ctx.route("**/*", mock.handle)

    async def fake_connect(_):
        return pw, browser, ctx
    botmod.connect = fake_connect
    common.LOG_DIR.mkdir(exist_ok=True)

    cfg = common.Config(cdp_url="", items=[common.ItemCfg(id=ITEM)], window_start=None, window_end=None,
                        lead_seconds=0, poll_interval=0.5, idle_poll_interval=10, payment_type="pixivcoban",
                        skip_step2=False, dry_run=True, auto_click_create=True, discord_webhook="",
                        telegram_bot_token="", telegram_chat_id="", raw={})
    for k, v in cfg_over.items():
        setattr(cfg, k, v)
    results: list[str] = []
    orig = botmod.run_checkout

    async def spy(*a, **k):
        r = await orig(*a, **k)
        results.append(r.status)
        return r
    botmod.run_checkout = spy
    await asyncio.wait_for(botmod.Bot(cfg).run(), timeout=60)
    botmod.run_checkout = orig
    status = results[-1] if results else "NONE"
    print(f"[{name}] polls={mock.polls} created={mock.created} result={status}")
    return status


async def main() -> None:
    ok = True
    m = MockBooth()
    ok &= await run_case("dry-run 标准链路", m) == READY and m.created == 0
    m = MockBooth()
    ok &= await run_case("live + coban", m, dry_run=False) == NEED_COBAN and m.created == 1
    m = MockBooth()
    ok &= await run_case("跳过 step2", m, skip_step2=True) == READY and not any("step2" in x for x in m.log)
    m = MockBooth(cf_once=True)
    ok &= (await run_case("Cloudflare 验证回退", m, dry_run=False) == NEED_COBAN and m.created == 1
           and sum("cart" in x and x.startswith("POST") for x in m.log) == 3)
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    asyncio.run(main())
