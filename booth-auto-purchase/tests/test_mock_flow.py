"""离线回归测试：用模拟的 BOOTH 页面（按真实抓包的页面结构简化）跑通主流程。

    python tests/test_mock_flow.py

不会访问真实网站。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import booth.common as common  # noqa: E402
import bot as botmod  # noqa: E402
from booth.checkout import ABORTED, NEED_COBAN, READY  # noqa: E402

SHOP, UUID = "testshop", "00000000-0000-0000-0000-000000000001"
ITEM, VID, PRICE = 111, 999, 1000
WARM_ITEM, WARM_VID = 222, 888
LEFTOVER_VID = 777
VID2, VID3 = 1001, 1002
SHIPPING = 500
RC_KEY = "6LfF1dcZAAAAAOHQX8v16MX5SktDwmQINVD_6mBF"


class MockBooth:
    def __init__(self, *, available_after=3, cf_once=False, leftover=False, sticky_leftover=False,
                 two_vars=False, lp_challenge=False):
        self.two_vars = two_vars
        self.lp_challenge = lp_challenge
        self.polls = 0
        self.available_after = available_after
        self.cf_pending = cf_once
        self.cart: dict[int, int] = {LEFTOVER_VID: 1} if leftover else {}
        self.sticky = sticky_leftover
        self.log: list[str] = []
        self.created = 0

    def item_json(self, iid):
        if iid == WARM_ITEM:
            st, vid = "addable_to_cart", WARM_VID
        else:
            self.polls += 1
            st = "addable_to_cart" if self.polls > self.available_after else "before_sale"
            vid = VID
        vs = [{"id": vid, "name": "A", "status": st, "price": PRICE}]
        if self.two_vars and iid == ITEM:
            vs += [{"id": VID2, "name": "B", "status": st, "price": PRICE},
                   {"id": VID3, "name": "C", "status": st, "price": PRICE}]   # C 不在配置里，不应被买
        return {"id": iid, "name": "テスト商品", "shop": {"subdomain": SHOP, "uuid": UUID}, "variations": vs}

    def amount(self):
        return sum(q * PRICE for q in self.cart.values()) + SHIPPING

    async def handle(self, route, request):
        u = urlparse(request.url)
        host, path, m = u.netloc, u.path, request.method
        self.log.append(f"{m} {host}{path}")

        def html(body):
            return route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                 body="<html><head><meta name='csrf-token' content='CSRF'>"
                                      "<meta name='js_const_user_signed_in' content='true'></head>"
                                      f"<body>{body}</body></html>")

        def redirect(loc):
            return route.fulfill(status=302, headers={"Location": loc}, body="")

        form = dict(parse_qsl(request.post_data or "")) if m == "POST" else {}
        if host == "booth.pm" and path.endswith(".json"):
            iid = int(path.split("/")[-1].split(".")[0])
            return await route.fulfill(status=200, content_type="application/json",
                                       body=json.dumps(self.item_json(iid)))
        if host == "booth.pm":
            return await html("top")
        if host == f"{SHOP}.booth.pm":
            if path.startswith("/items/") and path.endswith(".json"):
                self.shop_polls = getattr(self, "shop_polls", 0) + 1
                iid = int(path.split("/")[-1].split(".")[0])
                return await route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps(self.item_json(iid)))
            if path == "/cart" and m == "POST":
                if "cf_passed" in form:
                    self.cf_pending = False
                if self.cf_pending:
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
                v = int(form["cart_item[variation_id]"])
                self.cart[v] = self.cart.get(v, 0) + 1
                return await html("<h1>cart</h1>")
            if path == "/cart.json" and m == "PUT":
                j = json.loads(request.post_data)["cart_item"]
                if self.sticky and j["variation_id"] == LEFTOVER_VID:
                    return await route.fulfill(status=422, body="{}")
                if j["quantity"] == 0:
                    self.cart.pop(j["variation_id"], None)
                else:
                    self.cart[j["variation_id"]] = j["quantity"]
                return await route.fulfill(status=200, content_type="application/json", body="{}")
            if path == "/cart.json":
                items = [{"id": 1, "quantity": q, "variation": {"id": v, "full_name": f"v{v}"}}
                         for v, q in self.cart.items()]
                carts = [{"shop": {"subdomain": SHOP}, "cart_items": items}] if items else []
                return await route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps({"carts": carts}))
            return await html("<h1>cart</h1>" if path == "/cart" else "item page")
        if host == "checkout.booth.pm":
            if path == "/robots.txt" and self.lp_challenge:
                return await route.fulfill(status=403, headers={"cf-mitigated": "challenge"}, content_type="text/html",
                                           body="<html><head><title>Just a moment...</title></head><body>"
                                                "<div class='cf-turnstile'></div><script src='/cdn-cgi/challenge-platform/x'>"
                                                "</script></body></html>")
            if path == "/robots.txt":
                return await route.fulfill(status=200, content_type="text/plain", body="User-agent: *")
            if path == "/checkout/step3" and form.get("authenticity_token") != "CSRF":
                return await route.fulfill(status=422, content_type="text/html", body="<html><body>422</body></html>")
            if not self.cart and path in ("/checkout/step1", "/checkout/step3"):
                return await redirect(f"https://{SHOP}.booth.pm/cart")
            if path == "/checkout/step1":
                radios = "".join(f"<input type=radio name='order[payment_type]' value='{p}'>"
                                 for p in ("pixivcoban", "ucc", "econtext"))
                return await html(f"<form id=new_order class=new_order action='https://checkout.booth.pm/checkout/step2' "
                                  f"method=post><input type=hidden name=authenticity_token value='CSRF'>"
                                  f"<input type=hidden name=uuid value='{UUID}'>{radios}"
                                  f"<input type=submit name=commit value='Next'></form>")
            if path == "/checkout/step2":
                return await html("<form class=new_shipping_address action='/checkout/step3' method=post>"
                                  "<input type=hidden name=authenticity_token value='CSRF'>"
                                  "<input type=hidden name='order[warehouse_shipping_method]' value='box'>"
                                  "<input type=hidden name='shipping_address[name]' value='TEST'>"
                                  "<input type=hidden name='save_address' value=''>"
                                  "<button name=button type=submit>next</button></form>")
            if path == "/checkout/step3":
                return await html(
                    f"<form class=recaptcha-form data-action='booth/checkout_order' data-site-key='{RC_KEY}' "
                    "action='/checkout/create' method=post>"
                    "<input type=hidden name=authenticity_token value='CSRF'>"
                    "<input type=hidden name='order[save_address]' value=''>"
                    "<input type=checkbox name=follow_shop value=true checked>"
                    f"<input type=hidden name=amount_of_customer_payment value='{self.amount()}'>"
                    "<input type=hidden name='g-recaptcha-response' value=''>"
                    "<input type=submit name=commit value='确认订单'></form>"
                    "<script>document.querySelector('.recaptcha-form').addEventListener('submit',e=>{"
                    "const f=e.target; if(f.dataset.ok)return; e.preventDefault();"
                    "setTimeout(()=>{f.querySelector('[name=g-recaptcha-response]').value='TOKEN';"
                    "f.dataset.ok=1; f.submit();},200);});</script>")
            if path == "/checkout/create":
                assert form.get("g-recaptcha-response") == "TOKEN", "create 缺少 reCAPTCHA 令牌"
                assert form.get("authenticity_token") == "CSRF" and form.get("amount_of_customer_payment"), form
                self.create_forms = getattr(self, "create_forms", []) + [form]
                self.created += 1
                self.cart.clear()
                return await redirect("https://coban.pixiv.net/clearance?token=T")
        if host == "www.google.com" and path.startswith("/recaptcha/enterprise.js"):
            self.rc_loads = getattr(self, "rc_loads", 0) + 1
            return await route.fulfill(status=200, content_type="application/javascript", body=(
                "window.grecaptcha={enterprise:{ready(cb){setTimeout(cb,10)},"
                "execute(k,o){return new Promise(r=>setTimeout(()=>r(k==='%s'&&o.action==='booth/checkout_order'"
                "?'TOKEN':'BAD'),150))}}};" % RC_KEY))
        if host == "coban.pixiv.net":
            return await html("coban confirm")
        return await route.fulfill(status=404, body="")


def make_cfg(**over) -> common.Config:
    cfg = common.Config(cdp_url="", items=over.pop("items", None) or [common.ItemCfg(id=ITEM)], window_start=None, window_end=None,
                        lead_seconds=0, poll_interval=0.5, idle_poll_interval=10, payment_type="pixivcoban",
                        route="standard", warmup_item=0, max_extra_yen=3000, dry_run=True,
                        auto_click_create=True, fast_create=False, keepalive_seconds=10, discord_webhook="", telegram_bot_token="",
                        telegram_chat_id="", raw={})
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


async def run_case(name: str, mock: MockBooth, **over) -> str:
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    kw = {}
    cands = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
    if cands:
        kw["executable_path"] = str(cands[-1])
    browser = await pw.chromium.launch(**kw)
    ctx = await browser.new_context()
    await ctx.route("**/*", mock.handle)

    async def fake_connect(_):
        return pw, browser, ctx
    botmod.connect = fake_connect
    import tempfile
    botmod.PROFILE_FILE = Path(tempfile.mkdtemp()) / "profile.json"
    results = []
    orig = botmod.run_checkout

    async def spy(*a, **k):
        r = await orig(*a, **k)
        results.append(r)
        return r
    botmod.run_checkout = spy
    await asyncio.wait_for(botmod.Bot(make_cfg(**over)).run(assume_yes=True), timeout=60)
    botmod.run_checkout = orig
    r = results[-1] if results else None
    print(f"[{name}] polls={mock.polls} created={mock.created} result={r and r.status} "
          f"amount={r and r.amount} timings={r and r.timings}")
    return r.status if r else "NONE"


async def main() -> None:
    checks = []

    m = MockBooth()
    checks.append(("dry-run 标准链路（经店铺域名轮询）", await run_case("dry-run 标准链路", m) == READY
                   and m.created == 0 and getattr(m, "shop_polls", 0) >= 3))

    m = MockBooth()
    checks.append(("live + coban", await run_case("live + coban", m, dry_run=False) == NEED_COBAN
                   and m.created == 1))

    m = MockBooth()
    checks.append(("跳过 step2", await run_case("跳过 step2", m, route="skip_step2") == READY
                   and not any("step2" in x for x in m.log)))

    m = MockBooth(cf_once=True)
    checks.append(("Cloudflare 验证回退", await run_case("Cloudflare 验证回退", m, dry_run=False) == NEED_COBAN
                   and m.created == 1 and sum(x.startswith("POST") and x.endswith("/cart") for x in m.log) == 3))

    m = MockBooth(leftover=True)
    st = await run_case("预热 + direct_step3 + 清理同店铺残留", m, route="direct_step3",
                        warmup_item=WARM_ITEM, dry_run=False)
    checks.append(("预热 + direct_step3 + 清理同店铺残留",
                   st == NEED_COBAN and m.created == 1 and LEFTOVER_VID not in m.cart
                   and sum("checkout/step1" in x for x in m.log) == 1))  # 只有预热时访问过 step1

    m = MockBooth()
    st = await run_case("direct_step3 无预热（起跳页 + 店铺令牌）", m, route="direct_step3", dry_run=False)
    checks.append(("direct_step3 无预热（起跳页 + 店铺令牌）",
                   st == NEED_COBAN and m.created == 1 and sum("checkout/step1" in x for x in m.log) <= 1
                   and any("robots.txt" in x for x in m.log)))

    m = MockBooth()
    st = await run_case("快速下单 dry-run", m, route="direct_step3", fast_create=True)
    checks.append(("快速下单 dry-run", st == READY and m.created == 0 and getattr(m, "rc_loads", 0) >= 1))

    m = MockBooth(leftover=True)
    st = await run_case("快速下单 live（含购物车清理）", m, route="direct_step3", fast_create=True, dry_run=False)
    cf = getattr(m, "create_forms", [{}])[-1]
    checks.append(("快速下单 live（含购物车清理）",
                   st == NEED_COBAN and m.created == 1 and LEFTOVER_VID not in m.cart
                   and cf.get("follow_shop") == "true" and cf.get("amount_of_customer_payment") == str(PRICE + SHIPPING)
                   and cf.get("commit") == "确认订单"))

    m = MockBooth(lp_challenge=True)
    st = await run_case("起跳页被 Cloudflare 拦截 → 退回 skip_step2", m, route="direct_step3",
                        fast_create=True, dry_run=False)
    checks.append(("起跳页被 Cloudflare 拦截 → 退回 skip_step2", st == NEED_COBAN and m.created == 1
                   and any("checkout/step1" in x for x in m.log)))

    m = MockBooth(leftover=True, sticky_leftover=True)
    checks.append(("残留无法移除 → 中止", await run_case("残留无法移除 → 中止", m, dry_run=False) == ABORTED
                   and m.created == 0))

    m = MockBooth(two_vars=True)
    seen = {}
    orig_create = m.handle

    async def spy_handle(route, request):
        if request.url.endswith("/checkout/create"):
            seen.update(m.cart)
        return await orig_create(route, request)
    m.handle = spy_handle
    items = [common.ItemCfg(id=ITEM, variation_ids=[VID]), common.ItemCfg(id=ITEM, variation_ids=[VID2])]
    st = await run_case("buy: all（同一商品两个购买项）", m, items=items, dry_run=False)
    checks.append(("buy: all（同一商品两个购买项）",
                   st == NEED_COBAN and m.created == 1 and seen == {VID: 1, VID2: 1}))

    for n, ok in checks:
        print(("PASS " if ok else "FAIL ") + n)
    allok = all(ok for _, ok in checks)
    print("ALL PASS" if allok else "SOME FAILED")
    sys.exit(0 if allok else 1)


if __name__ == "__main__":
    asyncio.run(main())
