"""离线回归测试：用模拟的 BOOTH 页面（按真实抓包的页面结构简化）跑通主流程。

    python tests/test_mock_flow.py

不会访问真实网站。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import booth.common as common  # noqa: E402
import bot as botmod  # noqa: E402
import httpx  # noqa: E402

from booth.checkout import ABORTED, FAILED, LOCKED, NEED_COBAN, NEED_HUMAN, NEED_LOGIN, READY  # noqa: E402

SHOP, UUID = "testshop", "00000000-0000-0000-0000-000000000001"
ITEM, VID, PRICE = 111, 999, 1000
WARM_ITEM, WARM_VID = 222, 888
LEFTOVER_VID = 777
VID2, VID3 = 1001, 1002
VID_SAME_PRICE = 1003          # 同价格的另一个购买项（只看金额发现不了）
SHIPPING = 500
RC_KEY = "6LfF1dcZAAAAAOHQX8v16MX5SktDwmQINVD_6mBF"


class MockBooth:
    def __init__(self, *, available_after=3, cf_once=False, leftover=False, sticky_leftover=False,
                 two_vars=False, lp_challenge=False, create_reject=0, create_500=False,
                 http_write_cf=False, card=False, pay_error_loads=0, create_500_n=0, step3_500_n=0,
                 cart_abort_n=0, mon_503=False, unpublished_polls=0, cart_read_fail_n=0, cart_swap=False,
                 cart_double=False, check_amount=False, cart_302=False, add_resp_delay=0.0, add_commit_delay=0.0,
                 coban_login=True, coban_balance=5000, coban_amount_delta=0, coban_blank_n=0,
                 signed_out_s=0.0, checkout_signin=False, add_stall_n=0, step3_stall_n=0,
                 coban_out_s=0.0, recompute_amount=False, amount_bounce=False,
                 pixiv_pw=False, coban_drop_on_create=False, pixiv_security=None, coban_cookie=False,
                 digital=False, digital_reject_address=False):
        self.digital = digital                      # 第 24 轮：目标是数字商品（没有运费、确认页没有地址字段）
        self.digital_reject_address = digital_reject_address   # 数字商品的订单带了地址字段 → 退回（BOOTH 真实行为待实测）
        self.coban_cookie = coban_cookie            # 第 24 轮：coban 登录绑在 coban.pixiv.net 的 Cookie 上（测开售前刷新授权）
        self.coban_reauths = 0
        self.pixiv_security = pixiv_security        # 第 18 轮：选完账号后插一页「セキュリティ確認」（"skip" 有跳过按钮 / "noskip" 没有）
        self.pixiv_pw = pixiv_pw                    # pixiv 本身也退出了：选择账号页变成要输密码的登录页
        self.coban_drop_on_create = coban_drop_on_create  # 下单（create）的一刻 coban 授权过期 → 付款页 /clearance 显示「ログイン」
        self.pixiv_selected = False
        self.coban_return = "/"
        self.coban_auth_clicks = []                 # 自动授权点了哪些按钮（按钮 id）
        self.amount_bounce = amount_bounce          # 金额对不上 → 302 回购物车（第 7 轮实测的真实行为），商品留在购物车
        self.recompute_amount = recompute_amount    # True = 服务器按购物车重新算金额（不照抄提交的 amount_of_customer_payment）
        self.coban_login = coban_login              # coban 已登录（/api/v1/users/me 200）；False = 401，过渡页跳 pixiv 登录
        self.coban_balance = coban_balance
        self.coban_amount_delta = coban_amount_delta  # coban 付款页显示的金额比订单金额多这么多（测金额核对）
        self.coban_pays = 0
        self.coban_out_until = time.monotonic() + coban_out_s      # 这段时间里 coban users/me 返回 401（测授权恢复）
        self.signed_out_until = time.monotonic() + signed_out_s   # 这段时间里 BOOTH 显示未登录（测登录检查 / 恢复）
        self.checkout_signin = checkout_signin      # 结算页（step1 / step3）跳到 /users/sign_in（pixiv 授权过期）
        self.add_stall_n = add_stall_n              # 前 N 次加购卡 2.5 秒才处理（测卡住重发）
        self.step3_stall_n = step3_stall_n          # 前 N 次确认页请求卡 2.5 秒（测卡住重发）
        self.adds = 0
        self.coban_blank_n = coban_blank_n          # coban 付款页前 N 次打开是白屏（没有按钮），测看门狗刷新
        self.coban_usage_loads = 0
        self.order_amount = None
        self.cart_302 = cart_302                    # 加购成功后像真实网站一样 302 跳到购物车页
        self.add_resp_delay = add_resp_delay        # 加购：立刻写进购物车，但响应晚这么多秒才回来
        self.add_commit_delay = add_commit_delay    # 加购：这么多秒之后才写进购物车（并返回响应）
        self.cart_read_fail_n = cart_read_fail_n    # 读购物车前 N 次返回 503（读不到）
        self.cart_swap = cart_swap                  # 加购时实际进购物车的是另一个同价购买项
        self.cart_double = cart_double              # 加购时数量变成 2
        self.check_amount = check_amount            # create 校验金额：不对就重新显示确认页（拒绝，不成交）
        self.step3_requests = 0
        self.pay_error_loads = pay_error_loads      # pixiv 支付确认页前 N 次加载是错误页（没有按钮）
        self.create_500_n = create_500_n            # create 前 N 次返回 500（网络/服务器错误，未成交）
        self.step3_500_n = step3_500_n              # step3 前 N 次返回 500 错误页
        self.cart_abort_n = cart_abort_n            # 浏览器加购前 N 次网络中断（Failed to fetch）
        self.mon_503 = mon_503                      # 监控：每隔一次返回 503
        self.unpublished_polls = unpublished_polls  # 前 N 次商品 JSON 返回 404（还没公开）
        self.http_write_cf = http_write_cf
        self.card = card
        self.pay_clicks = 0
        self.create_reject = create_reject
        self.create_500 = create_500
        self.create_requests = 0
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
        if self.digital and iid == ITEM:
            vs[0]["type"] = "digital"
        if self.two_vars and iid == ITEM:
            vs += [{"id": VID2, "name": "B", "status": st, "price": PRICE},
                   {"id": VID3, "name": "C", "status": st, "price": PRICE}]   # C 不在配置里，不应被买
        return {"id": iid, "name": "テスト商品", "shop": {"subdomain": SHOP, "uuid": UUID}, "variations": vs}

    def amount(self):
        return sum(q * PRICE for q in self.cart.values()) + (0 if self.digital and VID in self.cart else SHIPPING)

    async def handle(self, route, request):
        u = urlparse(request.url)
        host, path, m = u.netloc, u.path, request.method
        self.log.append(f"{m} {host}{path}")

        def html(body):
            return route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                 body="<html><head><meta name='csrf-token' content='CSRF'>"
                                      "<meta name='js_const_user_signed_in' "
                                      f"content='{'false' if time.monotonic() < self.signed_out_until else 'true'}'></head>"
                                      f"<body>{body}</body></html>")

        def redirect(loc):
            return route.fulfill(status=302, headers={"Location": loc}, body="")

        form = dict(parse_qsl(request.post_data or "")) if m == "POST" else {}
        if path.endswith(".json") and "/items/" in path and self.unpublished_polls > 0:
            self.unpublished_polls -= 1
            return await route.fulfill(status=404, content_type="text/html", body="not found")
        if host == "booth.pm" and path.endswith(".json"):
            iid = int(path.split("/")[-1].split(".")[0])
            return await route.fulfill(status=200, content_type="application/json",
                                       body=json.dumps(self.item_json(iid)))
        if host == "booth.pm":
            return await html("top")
        if host == f"{SHOP}.booth.pm":
            if path.startswith("/items/") and path.endswith(".json"):
                self.shop_polls = getattr(self, "shop_polls", 0) + 1
                if self.mon_503 and self.shop_polls % 2:
                    return await route.fulfill(status=503, content_type="text/html", body="busy")
                iid = int(path.split("/")[-1].split(".")[0])
                return await route.fulfill(status=200, content_type="application/json",
                                           body=json.dumps(self.item_json(iid)))
            if path == "/cart" and m == "POST" and self.cart_abort_n > 0:
                self.cart_abort_n -= 1
                self.log.append("CART-ABORT")
                return await route.abort("connectionreset")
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
                self.adds += 1
                if self.add_stall_n > 0:
                    self.add_stall_n -= 1
                    self.log.append("ADD-STALL")
                    await asyncio.sleep(2.5)
                if self.add_commit_delay:
                    await asyncio.sleep(self.add_commit_delay)
                if self.cart_swap and v == VID:
                    v = VID_SAME_PRICE
                self.cart[v] = self.cart.get(v, 0) + (2 if self.cart_double else 1)
                self.add_commit_at = time.perf_counter()
                if self.add_resp_delay:
                    await asyncio.sleep(self.add_resp_delay)
                if self.cart_302:
                    self.log.append("CART-302")
                    return await redirect(f"https://{SHOP}.booth.pm/cart")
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
            if path == "/cart.json" and self.cart_read_fail_n > 0:
                self.cart_read_fail_n -= 1
                self.log.append("CART-READ-FAIL")
                return await route.fulfill(status=503, content_type="text/html", body="busy")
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
            if path == "/users/sign_in":
                self.log.append("SIGN-IN-PAGE")
                return await html("<h1>Sign in</h1><form action='/users/auth/pixiv' method=post>"
                                  "<button type=submit>Sign in by pixiv</button></form>")
            if self.checkout_signin and path in ("/checkout/step1", "/checkout/step3"):
                return await redirect(f"https://checkout.booth.pm/users/sign_in?uuid={UUID}")
            if not self.cart and path in ("/checkout/step1", "/checkout/step3"):
                return await redirect(f"https://{SHOP}.booth.pm/cart")
            if path == "/checkout/step1":
                # 真实页面上 ucc 的单选框是隐藏的（之前 page.check 在这里报 Element is not visible）
                radios = "".join(f"<input type=radio name='order[payment_type]' value='{p}'"
                                 f"{' style=display:none' if p == 'ucc' else ''}>"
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
            if path == "/checkout/create":
                self.create_requests += 1
                if self.create_500:
                    return await route.fulfill(status=500, body="error")
                if self.create_500_n > 0:
                    self.create_500_n -= 1
                    return await route.fulfill(status=500, content_type="text/html; charset=utf-8",
                                               body="<html><head><title>エラー</title></head><body>"
                                                    "<img src='/paper.png'>エラーが発生しました</body></html>")
            if path == "/checkout/step3" and self.step3_stall_n > 0:
                self.step3_stall_n -= 1
                self.log.append("STEP3-STALL")
                await asyncio.sleep(2.5)
            if path == "/checkout/step3" and self.step3_500_n > 0:
                self.step3_500_n -= 1
                self.log.append("STEP3-500")
                return await route.fulfill(status=500, content_type="text/html; charset=utf-8",
                                           body="<html><head><title>エラー</title></head><body>"
                                                "<img src='/paper.png'>エラーが発生しました</body></html>")
            if path == "/checkout/step3":
                self.step3_requests += 1
            bad_amount = (path == "/checkout/create" and self.check_amount
                          and form.get("amount_of_customer_payment") != str(self.amount()))
            if bad_amount:
                self.log.append(f"CREATE-BAD-AMOUNT {form.get('amount_of_customer_payment')}")
            if path == "/checkout/step3" or (path == "/checkout/create" and (self.create_reject > 0 or bad_amount)):
                if path == "/checkout/create" and not bad_amount:
                    self.create_reject -= 1          # 服务器拒绝：重新显示确认页，不成交
                return await html(
                    f"<form class=recaptcha-form data-action='booth/checkout_order' data-site-key='{RC_KEY}' "
                    "action='/checkout/create' method=post>"
                    "<input type=hidden name=authenticity_token value='CSRF'>"
                    + ("" if self.digital and VID in self.cart else
                       "<input type=hidden name='order[warehouse_shipping_method]' value=''>"
                       "<input type=hidden name='shipping_address[name]' value='TEST'>"
                       "<input type=hidden name='shipping_address[zip_code]' value='0000000'>") +
                    "<input type=hidden name='order[save_address]' value=''>"
                    "<input type=checkbox name=follow_shop value=true checked>"
                    f"<input type=hidden name=amount_of_customer_payment value='{self.amount()}'>"
                    "<input type=hidden name='g-recaptcha-response' value=''>"
                    "<input type=submit name=commit value='确认订单'></form>"
                    "<script>document.querySelector('.recaptcha-form').addEventListener('submit',e=>{"
                    "const f=e.target; if(f.dataset.ok)return; e.preventDefault();"
                    "setTimeout(()=>{f.querySelector('[name=g-recaptcha-response]').value='TOKEN';"
                    "f.dataset.ok=1; f.submit();},200);});</script>")
            if path == "/checkout/create" and self.digital_reject_address and self.digital \
                    and any(k.startswith("shipping_address") for k in form):
                self.log.append("CREATE-BOUNCE digital+address")
                return await redirect(f"https://{SHOP}.booth.pm/cart")
            if path == "/checkout/create" and self.amount_bounce \
                    and form.get("amount_of_customer_payment") != str(self.amount()):
                self.log.append(f"CREATE-BOUNCE {form.get('amount_of_customer_payment')}")
                return await redirect(f"https://{SHOP}.booth.pm/cart")
            if path == "/checkout/create":
                assert form.get("g-recaptcha-response") == "TOKEN", "create 缺少 reCAPTCHA 令牌"
                assert form.get("authenticity_token") == "CSRF" and form.get("amount_of_customer_payment"), form
                self.create_forms = getattr(self, "create_forms", []) + [form]
                self.created += 1
                if self.coban_drop_on_create:
                    self.coban_login = False
                self.order_amount = self.amount() if self.recompute_amount else \
                    int(form.get("amount_of_customer_payment") or 0)
                self.cart.clear()
                if self.card:
                    return await redirect("https://payment.pixiv.net/paypal/advancedCheckout/v2/confirm?token=T")
                return await redirect("https://coban.pixiv.net/clearance?token=TKSECRET99")
        if host in ("payment.pixiv.net", "www.paypal.com") and path == "/robots.txt":
            return await route.fulfill(status=200, content_type="text/plain", body="User-agent: *")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/cancel":
            self.pay_cancels = getattr(self, "pay_cancels", 0) + 1
            return await html(f"<script>location.replace('https://{SHOP}.booth.pm/cart')</script>")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/v2/confirm" and self.pay_error_loads > 0:
            self.pay_error_loads -= 1
            return await html("<img src='/paper.png'><p>エラーが発生しました</p>")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/v2/confirm":
            # pixiv 自己的银行卡支付确认页：按钮在页面脚本就绪后才可点击
            return await html(f"<p>お支払い金額 ¥{PRICE + SHIPPING:,}</p><a href='/paypal/advancedCheckout/cancel?token=T'>"
                              "キャンセルして戻る</a>"
                              "<div id=payment-confirm><button type=button id=b disabled>確認する</button></div>"
                              "<script>const b=document.getElementById('b');setTimeout(()=>b.disabled=false,300);"
                              "b.onclick=()=>{const f=document.createElement('form');f.method='post';"
                              "f.action='/paypal/advancedCheckout/authorization3d?token=T';"
                              "document.body.appendChild(f);f.submit();};</script>")
        if host == "payment.pixiv.net" and path == "/paypal/advancedCheckout/authorization3d" and m == "POST":
            self.pay_clicks += 1
            # 真实是 303 跳到 PayPal；Playwright 的 route 不拦截重定向后的请求，这里用页面脚本跳转模拟
            return await html("<script>location.replace('https://www.paypal.com/heliosnext/threeDS')</script>")
        if host == "www.paypal.com":
            return await html("3DS: 请在发卡行 App 中确认")
        if host == "www.google.com" and path.startswith("/recaptcha/enterprise.js"):
            self.rc_loads = getattr(self, "rc_loads", 0) + 1
            return await route.fulfill(status=200, content_type="application/javascript", body=(
                "window.grecaptcha={enterprise:{ready(cb){setTimeout(cb,10)},"
                "execute(k,o){return new Promise(r=>setTimeout(()=>r(k==='%s'&&o.action==='booth/checkout_order'"
                "?'TOKEN':'BAD'),150))}}};" % RC_KEY))
        if host == "coban.pixiv.net":
            return await self.coban(route, path, m, html)
        if host == "oauth.secure.pixiv.net" and path == "/v2/auth/authorize":
            # 抓包：先去 accounts.pixiv.net 选择账号，选完再回到这里 → coban /auth/callback
            if self.pixiv_selected:
                self.pixiv_selected = False
                return await route.fulfill(status=302, headers={"location": "https://coban.pixiv.net/auth/callback?code=C"})
            return await route.fulfill(status=302, headers={
                "location": "https://accounts.pixiv.net/login?prompt=select_account&source=coban"})
        if host == "accounts.pixiv.net" and path == "/account-selected" and m == "POST":
            self.coban_auth_clicks.append("account")
            self.pixiv_selected = True
            if self.pixiv_security:
                return await route.fulfill(status=302, headers={"location": "https://accounts.pixiv.net/security-confirmation"})
            return await route.fulfill(status=302, headers={"location": "https://oauth.secure.pixiv.net/v2/auth/authorize?x=2"})
        if host == "accounts.pixiv.net" and path == "/security-confirmation":
            # 真实页面（web.dev 的 pixiv 案例）：登录后推荐パスキー / 确认安全设置；有「スキップ」。设置类按钮绝不能点
            skip = ("<a id=skip href=\"/security-skip\">スキップ</a>" if self.pixiv_security == "skip" else "")
            return await html("<title>セキュリティ確認</title><div id=root></div><script>setTimeout(()=>{"
                              "document.getElementById('root').innerHTML='<h1>セキュリティ確認</h1>"
                              "<p>パスキーを設定すると、パスワードなしで安全にログインできます</p>"
                              "<button onclick=\"fetch(\\'/security-bad\\')\">パスキーを試す</button>"
                              "<button onclick=\"fetch(\\'/security-bad\\')\">2段階認証を設定する</button>"
                              + skip + "'},200)</script>")
        if host == "accounts.pixiv.net" and path == "/security-bad":
            self.coban_auth_clicks.append("security-setup")
            return await route.fulfill(status=200, body="")
        if host == "accounts.pixiv.net" and path == "/security-skip":
            self.coban_auth_clicks.append("skip")
            return await route.fulfill(status=302, headers={"location": "https://oauth.secure.pixiv.net/v2/auth/authorize?x=3"})
        if host == "accounts.pixiv.net" and path == "/login":
            if self.pixiv_pw:
                return await html("<h1>ログイン</h1><input type=text name=id><input type=password name=pw>"
                                  "<button>ログイン</button>")
            # 选择账号页（React 300ms 后才渲染出来）：「別のアカウント」不能点
            return await html("<div id=root></div><script>setTimeout(()=>{document.getElementById('root').innerHTML="
                              "'<a href=\"/login?other=1\" onclick=\"window.__bad=1\">別のアカウントでログイン</a>"
                              "<form method=post action=\"/account-selected\"><input type=hidden name=tt value=x>"
                              "<button type=submit>テストユーザー</button></form>'},300)</script>")
        if host == "accounts.pixiv.net":
            return await html("pixiv ログイン")
        if host == "accounts.booth.pm" and path.startswith("/orders"):
            return await html("ご注文ありがとうございます")
        return await route.fulfill(status=404, body="")


    async def coban(self, route, path, m, html):
        """coban：/clearance 过渡页（两个没文字的按钮）→ 前端路由到 /usages/<id>（「お支払い額」「残高」、
        「支払う」200ms 后才能点）→ 点了发 POST /api/v1/usages/<id>/payment → 跳到 BOOTH 订单页。"""
        J = lambda st, d: route.fulfill(status=st, content_type="application/json", body=json.dumps(d))   # noqa: E731
        uid = "59ae4b82-a8ef-4b88-af96-55f181db3f01"
        logged = self.coban_login and time.monotonic() >= self.coban_out_until
        if self.coban_cookie:
            try:
                ck = (await route.request.all_headers()).get("cookie") or ""
            except Exception:
                ck = ""
            logged = logged and "cobansess=" in ck
        if path == "/api/v1/users/me":
            self.log.append("COBAN-ME")
            return await J(200 if logged else 401, {"id": 1} if logged else {"error": "unauthorized"})
        if path == "/api/v1/balance":
            return await J(200, {"total": self.coban_balance, "paid": self.coban_balance, "free": 0})
        if path.startswith("/api/v1/usages/") and m == "GET":
            return await J(200, {"amount": (self.order_amount or 0) + self.coban_amount_delta, "status": "created",
                                 "service_name": "booth"})
        if path == "/charge-clicked":
            self.log.append("COBAN-CHARGE-CLICK")
            return await J(200, {})
        if path.startswith("/api/v1/usages/") and m == "POST":
            self.coban_pays += 1
            self.log.append("COBAN-PAY")
            return await J(200, {"ok": True})
        login_page = ("<title>pixivcoban - ログイン</title><a href='/signup'>新規登録</a>"
                      "<button id=login onclick=\"fetch('/api/v1/auth/url',{method:'POST'}).then(r=>r.json())"
                      ".then(j=>location.href=j.url)\">pixiv IDでログイン</button>")
        if path == "/api/v1/auth/url" and m == "POST":
            self.coban_auth_clicks.append("login")
            # 真实 coban 把「登录完回到哪」记在这次授权里：从付款页 /clearance 发起的回到付款单，否则回首页
            ref = urlparse(route.request.headers.get("referer") or "").path
            self.coban_return = f"/usages/{uid}" if ref.startswith("/clearance") else "/"
            return await J(200, {"url": "https://oauth.secure.pixiv.net/v2/auth/authorize?x=1"})
        if path == "/auth/callback":
            self.coban_login, self.coban_out_until = True, 0.0
            self.coban_reauths += 1
            self.log.append("COBAN-AUTHED")
            if self.coban_cookie:
                return await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                           headers={"set-cookie": f"cobansess=S{self.coban_reauths}; Path=/; Secure"},
                                           body=f"<script>setTimeout(()=>location.replace('{self.coban_return}'),100)</script>")
            return await html(f"<script>setTimeout(()=>location.replace('{self.coban_return}'),100)</script>")
        if path == "/clearance":
            if not logged:          # 真实页面：没登录时停在 /clearance，显示「ログイン」（抓包 2026-12-11）
                return await html(login_page)
            return await html("<button class='AccountWidget_badgeAnchor__x'></button><button></button>"
                              f"<script>setTimeout(()=>location.replace('/usages/{uid}'),150)</script>")
        if path.startswith("/usages/"):
            self.coban_usage_loads += 1
            if self.coban_usage_loads <= self.coban_blank_n:
                self.log.append("COBAN-BLANK")
                return await html("")
            amt = (self.order_amount or 0) + self.coban_amount_delta
            if self.coban_balance < amt:
                # 真实页面（第 26 轮截图）：余额不够时订单照样锁住，没有「支払う」，显示差多少 +「チャージする」
                self.log.append("COBAN-SHORT")
                return await html(
                    "<h1>利用内容の確認</h1><p>お支払いはまだ完了していません</p><p>14:51 以内にお支払いを完了してください。</p>"
                    f"<div>お支払い額</div><div>{amt:,} コバン</div><div>総保有コバン</div><div>{self.coban_balance:,}</div>"
                    f"<p>支払いには{amt - self.coban_balance:,}コバン足りません</p>"
                    "<button onclick=\"fetch('/charge-clicked')\">チャージする</button>")
            can = "false"
            return await html(
                f"<h1>利用内容の確認</h1><div>支払いサービス BOOTH</div><div>お支払い額</div><div>{amt:,} コバン</div>"
                f"<div>総保有コバン</div><div>{self.coban_balance:,}</div><button id=pay disabled>支払う</button>"
                f"<script>setTimeout(()=>{{document.getElementById('pay').disabled={can}}},200);"
                f"document.getElementById('pay').onclick=()=>fetch('/api/v1/usages/{uid}/payment',{{method:'POST'}})"
                ".then(()=>location.replace('https://accounts.booth.pm/orders/123'))</script>")
        if not logged:
            return await html(login_page)
        return await html("coban top")


class _Req:
    """把 httpx 请求包装成 MockBooth.handle 需要的样子（与 Playwright 的 route.request 相同的字段）。"""
    def __init__(self, req: httpx.Request):
        self.url = str(req.url)
        self.method = req.method
        self.post_data = req.content.decode() if req.content else None


class _Route:
    resp: httpx.Response | None = None

    async def fulfill(self, status=200, headers=None, content_type=None, body=""):
        h = dict(headers or {})
        if content_type:
            h["content-type"] = content_type
        self.resp = httpx.Response(status, headers=h, content=body.encode() if isinstance(body, str) else body)

    async def abort(self, *_):
        raise httpx.ReadError("mock connection reset")


def transport_for(mock: "MockBooth") -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        host = request.url.host
        if mock.http_write_cf and (host == "checkout.booth.pm" or
                                   (request.method not in ("GET", "HEAD") and host.endswith("booth.pm"))):
            # 模拟真实情况：Cloudflare 放行 HTTP 客户端的读请求，拦截写请求和整个结算域名
            mock.log.append(f"HTTP-CF {request.method} {host}{request.url.path}")
            return httpx.Response(403, headers={"cf-mitigated": "challenge", "content-type": "text/html"},
                                  content=b"<html>Just a moment<script src='/cdn-cgi/challenge-platform/x'></script></html>")
        r = _Route()
        await mock.handle(r, _Req(request))
        return r.resp
    return httpx.MockTransport(handler)


def make_cfg(**over) -> common.Config:
    over.setdefault("netlog", False)    # 对话记录会在每次下单后多等 8 秒，单独的用例里测
    over.setdefault("early_confirm_ms", [])   # 其它用例按「不提前取」写的请求计数；提前取单独测
    over.setdefault("tab_keepalive_seconds", 10.0)
    over.setdefault("spec", "off")      # 第 22 轮：普通路线成交后会自动存模板；其它用例按普通路线写的，模板提交单独测
    cfg = common.Config(cdp_url="", items=over.pop("items", None) or [common.ItemCfg(id=ITEM)], window_start=None, window_end=None,
                        lead_seconds=0, poll_interval=0.5, idle_poll_interval=10, payment_type="pixivcoban",
                        route="standard", warmup_item=0, max_extra_yen=3000, dry_run=True,
                        auto_click_create=True, fast_create=False, keepalive_seconds=10, discord_webhook="", telegram_bot_token="",
                        telegram_chat_id="", raw={}, engine="browser", time_sync=False)
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


async def run_case(name: str, mock: MockBooth, drill: float = 0.0, settle: float | None = None, watch: float = 1.5,
                   **over) -> str:
    """settle：拿到第一个结算结果后再观察这么多秒就停止（用于售罄后机器人会继续监控的场景）。"""
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = await _launch(pw, mock.handle)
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
    botmod.HTTP_TRANSPORT = transport_for(mock)
    bot = botmod.Bot(make_cfg(**over), drill=drill)
    bot.watch_seconds = bot.coban_watch_seconds = watch
    t0 = time.perf_counter()
    if settle is None:
        await asyncio.wait_for(bot.run(assume_yes=True), timeout=60)
    else:
        task = asyncio.create_task(bot.run(assume_yes=True))
        t_first = None
        while not task.done() and time.perf_counter() - t0 < 60:
            await asyncio.sleep(0.05)
            if t_first is None and bot.results:     # 以最终结论为准（中间的结算结果之后可能还有恢复/重试）
                t_first = time.perf_counter()
            if t_first is not None and time.perf_counter() - t_first >= settle:
                break
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    mock.elapsed = time.perf_counter() - t0
    botmod.run_checkout = orig
    mock.bot = bot
    r = bot.results[-1] if bot.results else (results[-1] if results else None)
    print(f"[{name}] polls={mock.polls} created={mock.created} result={r and r.status} "
          f"amount={r and r.amount} timings={r and r.timings}")
    return r.status if r else "NONE"


async def pay_confirm_unit(error_loads: int = 0, click_mode: str = "pw", expected=None, check: str = "warn",
                           no_click: bool = False, want: str = "locked", info_check=None) -> bool:
    from playwright.async_api import async_playwright
    from booth.checkout import confirm_pixiv_payment
    m = MockBooth(pay_error_loads=error_loads)
    pw = await async_playwright().start()
    browser = await _launch(pw, m.handle)
    ctx = await browser.new_context()
    await ctx.route("**/*", m.handle)
    p = await ctx.new_page()
    await p.goto("https://payment.pixiv.net/paypal/advancedCheckout/v2/confirm?token=T")
    info: dict = {}
    state, msg = await confirm_pixiv_payment(p, timeout=3, click_mode=click_mode, expected_amount=expected,
                                             amount_check=check, no_click=no_click, info_out=info)
    print(f"[pay_confirm_unit error_loads={error_loads} {click_mode} exp={expected} {check} no_click={no_click}]",
          state, msg, p.url, info)
    await browser.close()
    await pw.stop()
    if info_check and not info_check(info):
        return False
    if want == "locked":
        return state == "locked" and m.pay_clicks == 1 and "paypal.com" in p.url
    return state == want and m.pay_clicks == 0


PROXY = None


async def _launch(pw, handler=None):
    """启动测试浏览器：代理指向本机的 MockProxy（tests/mock_proxy.py）。route 拦不住的「302 之后的导航」
    也由同一个 mock 处理，没有 handler 时回 404——测试浏览器的任何请求都不会连到真实网站。"""
    global PROXY
    from mock_proxy import MockProxy
    loop = asyncio.get_running_loop()
    if PROXY is None or PROXY.loop is not loop:
        PROXY = await MockProxy().start()
        PROXY.loop = loop
    PROXY.handler = handler
    kw = dict(PROXY.launch_kw)
    cands = sorted(Path("/opt/pw-browsers").glob("chromium-*/chrome-linux*/chrome"))
    if cands:
        kw["executable_path"] = str(cands[-1])
    return await pw.chromium.launch(**kw)


async def _browser(handler=None):
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    return pw, await _launch(pw, handler)


async def slow_dom_unit() -> tuple[bool, str]:
    """提交后：响应头很快到达（commit），但页面脚本很慢（DOM 1.5 秒后才就绪）。
    新行为在 commit 就返回；旧行为（legacy_dom_wait）要等 DOM。两个时刻都输出。"""
    from booth.checkout import _nav_create, make_marker
    pw, browser = await _browser()
    ctx = await browser.new_context()

    async def handle(route, request):
        u = urlparse(request.url)
        if u.path == "/robots.txt":
            return await route.fulfill(status=200, content_type="text/plain", body="User-agent: *")
        if u.path == "/checkout/create":
            return await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                       body="<html><head><script src='/slow.js'></script></head><body>pay</body></html>")
        if u.path == "/slow.js":
            await asyncio.sleep(1.5)
            return await route.fulfill(status=200, content_type="application/javascript", body="1")
        return await route.fulfill(status=404, body="")
    await ctx.route("**/*", handle)
    out = {}
    for legacy in (False, True):
        p = await ctx.new_page()
        await p.goto("https://checkout.booth.pm/robots.txt")
        T: dict = {}
        t0 = time.perf_counter()
        mark = make_marker(T, t0)
        js = ("() => { const f = document.createElement('form'); f.method = 'post'; "
              "f.action = '/checkout/create'; document.body.appendChild(f); f.submit(); }")
        await _nav_create(p, lambda: p.evaluate(js), mark=mark, legacy_dom_wait=legacy)
        T["returned"] = round((time.perf_counter() - t0) * 1000)
        out["legacy" if legacy else "new"] = T
        await p.close()
    await browser.close()
    await pw.stop()
    new, old = out["new"], out["legacy"]
    msg = (f"新：发出 {new.get('create_sent')}ms → commit {new.get('create_commit')}ms → 返回 {new['returned']}ms；"
           f"旧：commit {old.get('create_commit')}ms → DOM {old.get('create_dom')}ms → 返回 {old['returned']}ms")
    print("[慢脚本支付页]", msg)
    ok = ("create_sent" in new and new["returned"] < 800 and old["returned"] >= 1400
          and new["create_sent"] <= new["create_commit"])
    return ok, msg


async def beep_unit() -> bool:
    """提示音放到后台线程：A 店铺响铃（模拟 750ms）期间，事件循环照常运行（B 店铺继续走流程）。"""
    real = common._beep_blocking
    common._beep_blocking = lambda: time.sleep(0.75)
    try:
        lag = 0.0
        t_end = time.perf_counter() + 0.9
        common.beep()
        while time.perf_counter() < t_end:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lag = max(lag, time.perf_counter() - t - 0.01)
        print(f"[提示音] 响铃期间事件循环最大卡顿 {lag * 1000:.0f}ms")
        return lag < 0.1
    finally:
        common._beep_blocking = real


async def poll_order_unit() -> bool:
    """浏览器引擎轮询：A 店铺 100ms 返回、B 店铺 900ms 返回 → A 先处理；同店铺两件商品一起处理（一次）。"""
    items = [common.ItemCfg(id=1), common.ItemCfg(id=2), common.ItemCfg(id=3)]
    b = botmod.Bot(make_cfg(items=items))
    subs = {1: "shopa", 2: "shopa", 3: "shopb"}
    for st in b.items.values():
        st.shop_sub = subs[st.cfg.id]
    delay = {1: 0.1, 2: 0.12, 3: 0.9}
    calls = []
    t0 = time.perf_counter()

    async def fetch_item(i, sub):
        await asyncio.sleep(delay[i])
        return {"status": 200, "data": None}

    def handle_poll(pending, by_id, t):
        calls.append((round((t - t0) * 1000), sorted(by_id)))
    b.fetch_item, b.handle_poll = fetch_item, handle_poll
    await b.poll_once()
    print(f"[浏览器轮询] 处理顺序 {calls}")
    return len(calls) == 2 and calls[0][1] == [1, 2] and calls[0][0] < 400 and calls[1][1] == [3]


async def early_order_unit() -> tuple[bool, str]:
    """提前确认的核对顺序：按返回先后核对、金额对不上的不采用、已经有能用的就不再发后面的。"""
    from booth.checkout import start_early_probes

    class FakePage:
        def __init__(self, plan):
            self.plan, self.n = plan, 0

        async def evaluate(self, js, arg=None):
            i = self.n
            self.n += 1
            d, r = self.plan[i]
            await asyncio.sleep(d)
            return dict(r)
    ok_r = {"ok": True, "amount": 1000, "pairs": [["a", "1"]]}
    bad_r = {"ok": True, "amount": 9999, "pairs": [["a", "1"]]}
    acc = lambda r: bool(r.get("ok") and r.get("amount") == 1000)   # noqa: E731
    notes = []

    async def run(plan, order):
        pg = FakePage(plan)
        add_t = asyncio.ensure_future(asyncio.sleep(5))
        t0 = time.perf_counter()
        r = await start_early_probes(pg, "u", "ucc", None, [30.0, 90.0], add_t, accept=acc, order=order)
        add_t.cancel()
        return r, (time.perf_counter() - t0) * 1000, pg.n
    # A：先发的慢（300ms）、后发的快（40ms），两个都能用 → 按返回先后在 ~130ms 拿到；按发出顺序要等到 ~330ms
    a_done, ta_done, _ = await run([(0.30, ok_r), (0.04, ok_r)], "done")
    a_sent, ta_sent, _ = await run([(0.30, ok_r), (0.04, ok_r)], "sent")
    A = a_done.get("early_at") == 90.0 and ta_done < 250 and ta_sent > 280 and len(a_done.get("probes") or []) == 2
    notes.append(f"A done@{a_done.get('early_at')} {ta_done:.0f}ms / sent {ta_sent:.0f}ms")
    # B：第一个很快返回但金额对不上 → 按返回先后会等第二个（能用）；旧做法把第一个交出去（调用方判为没命中）
    b_done, _, _ = await run([(0.02, bad_r), (0.05, ok_r)], "done")
    b_sent, _, _ = await run([(0.02, bad_r), (0.05, ok_r)], "sent")
    B = b_done.get("early_at") == 90.0 and b_sent.get("amount") == 9999
    notes.append(f"B done@{b_done.get('early_at')} sent amount {b_sent.get('amount')}")
    # C：第一个在第二个该发之前就返回、能用 → 不再发第二个
    c_done, tc, n = await run([(0.02, ok_r), (0.02, ok_r)], "done")
    C = c_done.get("early_at") == 30.0 and n == 1 and c_done.get("early_tries") == 1 and tc < 85
    notes.append(f"C n={n} {tc:.0f}ms")
    # D：都不能用 → 返回 early_tries 和每次的记录
    d_done, _, _ = await run([(0.02, bad_r), (0.02, bad_r)], "done")
    D = "early_at" not in d_done and d_done.get("early_tries") == 2 and all(not p["valid"] for p in d_done["probes"])
    return A and B and C and D, "; ".join(notes)


def ka_delay_unit() -> bool:
    """计划开售时刻附近的保活安排：开售前 2 秒补一次，开售前 0.5 秒到开售后 8 秒不发。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    sale = 1_800_000_000.0

    def at(now, iv=5.0, drill=False, start=True):
        me = SimpleNamespace(cfg=SimpleNamespace(window_start=datetime.fromtimestamp(sale, timezone.utc) if start else None),
                             drill=drill, clock=SimpleNamespace(now=lambda: now),
                             KA_PRE_FIRE=2.0, KA_QUIET_BEFORE=0.5, KA_QUIET_AFTER=8.0)
        return botmod.Bot.ka_delay(me, iv)
    return (abs(at(sale - 60) - 5.0) < 1e-6                 # 远离开售：照常
            and abs(at(sale - 4.0) - 2.0) < 1e-6            # 下一次会越过「开售前 2 秒」→ 正好落在那一刻
            and abs(at(sale - 2.0) - 10.0) < 1e-6           # 开售前 2 秒那次之后：跳过安静期，开售后 8 秒再继续
            and abs(at(sale + 1.0) - 7.0) < 1e-6            # 安静期内
            and abs(at(sale + 9.0) - 5.0) < 1e-6            # 安静期后：照常
            and abs(at(sale - 4.0, start=False) - 5.0) < 1e-6
            and abs(at(sale - 4.0, drill=True) - 5.0) < 1e-6)


def reconnect_unit() -> bool:
    """保活时 ≥2 个标签页、且超过一半同时新建连接 → 记一次「所有连接同时重建」。"""
    from types import SimpleNamespace
    me = SimpleNamespace()
    f = lambda ncs: botmod.Bot.note_reconnects(me, ncs)   # noqa: E731
    return (f([False, False, False]) is False and f([True, False, False]) is False
            and f([True, True, False]) is True and f([True, True, True, True]) is True
            and f([True, True, False, False, False]) is False and me.conn_resets == 2)


def release_report_unit() -> bool:
    """放货报告：取「发现有货之前最后一个收到响应的卖家写请求」为起点；放货之后发出的轮询仍是无货 → 接口滞后。"""
    import release_report as RR
    from booth.timeline import Timeline
    tl = Timeline("buy:t")
    t0p, t0w = tl.t0_perf, tl.t0_wall
    tl.mark("上一次「无货」轮询：发出", at=t0p - 0.30)
    tl.mark("「有货」轮询：发出", at=t0p - 0.10)
    tl.mark("发现有货（起点）", at=t0p)
    tl.mark("加购请求发出 vid=1", at=t0p + 0.01)
    tl.mark("浏览器：提交请求实际发出（网络事件）", at=t0p + 0.50)
    d = tl.as_dict()
    writes = [{"kind": "write", "method": "POST", "host": "manage.booth.pm", "path": "/a", "sent": t0w - 5, "head": t0w - 4.9},
              {"kind": "write", "method": "PATCH", "host": "manage.booth.pm", "path": "/b", "sent": t0w - 0.6,
               "head": t0w - 0.5, "status": 200},
              {"kind": "write", "method": "POST", "host": "manage.booth.pm", "path": "/c", "sent": t0w + 3, "head": t0w + 3.1}]
    r = RR.analyze(writes, d)
    ms = dict((n, x) for n, x, _ in r["milestones"])
    lines = RR.report([r])
    return (r["release"]["path"] == "/b" and abs(ms["发现有货"] - 500) <= 2 and abs(ms["订单提交发出"] - 1000) <= 2
            and abs(r.get("api_lag_min", 0) - 200) <= 2 and any("接口比后台晚更新" in x for x in lines)
            and all("epoch" in m for m in d["marks"]) and "start_epoch" in d)


def restore_wording_unit() -> bool:
    """L9 取消后的说明：之前一直有货 → 「取消操作后首次查询仍有货」，不说「恢复」；真没货过才叫恢复。"""
    import probe_lab as PL
    stock = {"seen": [[100, "addable_to_cart"]], "avail_last": True}
    after = {"seen": [[114, "addable_to_cart"]], "avail_last": True, "restored_ms": 114}
    sold = {"seen": [[100, "sold_out"], [600, "sold_out"]], "avail_last": False}
    back = {"seen": [[120, "sold_out"], [650, "addable_to_cart"]], "avail_last": True, "restored_ms": 650}
    a = PL.restore_note(after, PL.obs_had_none(stock))
    b = PL.restore_note(back, PL.obs_had_none(sold))
    c = PL.restore_note(after, True)
    return ("首次查询仍有货" in a and "恢复有货" not in a and "650ms 恢复有货" in b and "已经有货" in c
            and PL.restore_note({"seen": [], "avail_last": False}, False) == ""
            and not PL.obs_had_none({"seen": [[1, "读取失败 x"], [2, "addable_to_cart"]]}))


def egress_unit() -> bool:
    """出口 IP：同一个 / 同网段不同 IP / 不同；日志里打码但能分辨两个 IP 是否相同。"""
    f = botmod.egress_relation
    m1, m2 = botmod.mask_ip("203.0.1.2"), botmod.mask_ip("203.0.9.9")
    return (f("1.2.3.4", "1.2.3.4") == "same" and f("203.0.1.2", "203.0.9.9", "JP", "JP") == "same_net"
            and f("203.0.1.2", "203.0.9.9", "JP", "US") == "different" and f("1.2.3.4", "5.6.7.8") == "different"
            and f(None, "1.2.3.4") == "different" and f("2001:db8:1::1", "2001:db8:1::2") == "same_net"
            and m1.startswith("203.0.x.x#") and m1 != m2 and "1.2" not in m1[7:] and botmod.mask_ip(None) == "?")


def stall_unit() -> bool:
    """轮询网络错误按时间聚成卡顿；两条连接都出错的卡顿单独计数。"""
    from booth.monitor import stall_summary
    e = [(100.0, 0, "ReadTimeout('')"), (101.6, 1, "ReadTimeout('')"), (102.0, 0, "ReadTimeout('')"),
         (200.0, 1, "ConnectError('x')")]
    r = stall_summary(e)
    return (r["errors"] == 4 and r["stalls"] == 2 and r["both_lanes"] == 1 and r["kinds"]["ReadTimeout"] == 3
            and r["longest_s"] == 2.0 and stall_summary([])["stalls"] == 0)


def route_unit() -> bool:
    """报告写实际结算路线：HTTP 结算时提前取确认页不参与。"""
    from types import SimpleNamespace
    cfg = SimpleNamespace(early_confirm_ms=[30.0, 90.0], payment_type="pixivcoban")
    a = botmod.route_note(True, 1, cfg, False)
    b = botmod.route_note(False, 1, cfg, True)
    c = botmod.route_note(False, 2, cfg, False)
    return ("HTTP 结算" in a and "不参与" in a and "@30/90ms" in b and "提前备好" in b and "加购完成后" in c
            and a.endswith("pixivcoban"))


def premint_unit() -> bool:
    """备用令牌：只能用一次；太旧不用；被拒后停用。"""
    from types import SimpleNamespace
    me = SimpleNamespace(PREMINT_MAX_AGE=100.0, premint_off=False)
    take = lambda: botmod.Bot.take_premint(me)    # noqa: E731
    now = time.perf_counter()
    me.premint = {"ok": True, "token": "T", "t1": now - 5}
    a = take()
    b = take()
    me.premint = {"ok": True, "token": "T", "t1": now - 150}
    c = take()
    me.premint, me.premint_off = {"ok": True, "token": "T", "t1": now}, True
    d = take()
    return (a and a["premint"] and a["token"] == "T" and 4 <= a["age_s"] <= 6 and b is None and c is None
            and d is None and me.premint is None)


def premint_roll_unit() -> bool:
    """滚动备用令牌：取走时清掉起跳页里那份并叫醒补令牌的任务；浏览器路线用掉起跳页那份时不重复清。"""
    from types import SimpleNamespace
    spawned = []

    class Pg:
        def is_closed(self):
            return False

    ev = asyncio.Event()
    me = SimpleNamespace(PREMINT_MAX_AGE=100.0, premint_off=False, premint_wake=ev, premint_page=Pg(),
                         spawn=lambda c: (spawned.append(c), c.close()))
    me.premint_used = lambda clear_page=True: botmod.Bot.premint_used(me, clear_page)
    me.premint = {"ok": True, "token": "T", "t1": time.perf_counter() - 3}
    a = botmod.Bot.take_premint(me)
    ok1 = a and a["token"] == "T" and ev.is_set() and len(spawned) == 1 and me.premint_page is None
    ev.clear()
    me.premint, me.premint_page = {"ok": True, "token": "U", "t1": time.perf_counter()}, Pg()
    me.premint_used(clear_page=False)
    ok2 = me.premint is None and me.premint_page is None and len(spawned) == 1 and ev.is_set()
    me.premint = {"ok": True, "token": "V", "t1": time.perf_counter() - 150}
    ev.clear()
    ok3 = botmod.Bot.take_premint(me) is None and ev.is_set()      # 太旧：不用，但照样叫醒补一个新的
    return bool(ok1 and ok2 and ok3)


def schedule_unit() -> bool:
    """开售当天的安排：低频段 / 高频开始 / 备用令牌 / 保活暂停 / 窗口结束；lead 太短、窗口太短、没写 end 都提醒。"""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    T = datetime(2026, 12, 20, 20, 0, tzinfo=timezone(timedelta(hours=9)))
    base = dict(window_start=T, window_end=T + timedelta(minutes=40), poll_interval=0.12, max_rps=8.0,
                idle_poll_interval=3.0, lead_seconds=600, tab_keepalive_seconds=5.0, token_premint=True)
    now = T.timestamp() - 3600
    a = botmod.schedule_lines(SimpleNamespace(**base), now, 4)
    b = botmod.schedule_lines(SimpleNamespace(**{**base, "lead_seconds": 60, "window_end": T + timedelta(minutes=5),
                                                 "token_premint": False}), now, 4)
    c = botmod.schedule_lines(SimpleNamespace(**{**base, "window_end": None}), now, 4)
    d = botmod.schedule_lines(SimpleNamespace(**{**base, "window_start": None}), now, 4)
    j = "\n".join(a)
    return ("低频监控" in j and "各每 0.50s" in j and "备用令牌" in j and "保活暂停" in j and "窗口结束" in j
            and not any(x.startswith("⚠") for x in a)
            and sum(x.startswith("⚠") for x in b) == 2 and not any("备用令牌" in x for x in b)
            and any("没写 window.end" in x for x in c) and len(d) == 1 and "一直高频" in d[0])


def shipping_unit() -> bool:
    """运费体检：参考商品运费一致 → 给出统一运费；不一致 → 提醒按商品设置、用最高的定上限。"""
    import probe_shipping as PS
    a = PS.shipping_verdict([{"shipping": 520}, {"shipping": 520}])
    b = PS.shipping_verdict([{"shipping": 0}, {"shipping": 800}])
    c = PS.shipping_verdict([{"shipping": None}])
    return ("都是 520" in a[0] and "1040" in a[1] and "不一样" in b[0] and "1600" in b[1] and "没有测到" in c[0])


def egress_summary_unit() -> bool:
    """线路体检：多个出口 IP → 提示节点侧多出口；单个 → 固定；同一条连接里换 IP 单独计数。"""
    import probe_egress as PE
    m1, m2 = PE.mask_ip("203.0.1.2"), PE.mask_ip("203.0.9.9")
    rows = [{"host": "booth.pm", "first_ms": 300, "reuse_ms": 110, "ip": m1, "ip2": m1, "colo": "NRT", "origin_ms": 120,
             "origin_net_ms": 90},
            {"host": "booth.pm", "first_ms": 350, "reuse_ms": 120, "ip": m2, "ip2": m2, "colo": "NRT"},
            {"host": "booth.pm", "err": "ConnectTimeout"}]
    a = "\n".join(PE.summarize("t", None, rows, []))
    b = "\n".join(PE.summarize("t", None, rows[:1], []))
    return ("出口 IP 2 个" in a and "多个出口" in a and "失败 1 次" in a and "出口 IP 固定" in b
            and "BOOTH 服务器（商品 JSON，复用连接）P50 120" in a and "网络部分 P50 90" in a
            and "203.0.1" not in a and m1 == botmod.mask_ip("203.0.1.2"))


def coban_units() -> bool:
    """coban：付款页判断、余额解析、日志里的 token 打码、release_report 的 coban 分段。"""
    from booth.checkout import coban_verdict
    from booth.common import redact
    import release_report as RR
    btn = {"dis": False, "vis": True}
    v = [coban_verdict({"btn": None}, 100)[0], coban_verdict({"btn": {"dis": True, "vis": True}}, 100)[0],
         coban_verdict({"btn": btn, "amount": 100, "balance": 600}, 100)[0],
         coban_verdict({"btn": btn, "amount": 150, "balance": 600}, 100)[0],
         coban_verdict({"btn": btn, "amount": 100, "balance": 50}, 100)[0],
         coban_verdict({"btn": btn, "amount": None}, 100)[0]]
    b1 = botmod.coban_balance({"total": 600, "paid": 500, "free": 100})[0]
    b2 = botmod.coban_balance({"data": {"balance": 700}})[0]
    b3 = botmod.coban_balance({"paid_coban": 300, "free_coban": 20})[0]
    r = redact("302 → https://coban.pixiv.net/clearance?token=AbCdEfGhIjKlMn&x=1 code=abcdef")
    mk = lambda step, ms: {"step": step, "epoch": 1000 + ms / 1000, "note": ""}   # noqa: E731
    sp = RR.pay_split([mk("发现有货（起点）", 0), mk("coban「支払う」可点", 2600), mk("coban：付款请求发出（你点了「支払う」）", 4100),
                       mk("coban：付款请求返回", 4400), mk("支付完成（BOOTH 订单确认）", 5200)])
    return (v == ["wait", "wait", "ready", "mismatch", "short", "unknown"] and b1 == 600 and b2 == 700 and b3 == 320
            and "token=AbCd***" in r and "EfGh" not in r and "code=abcd***" in r and "&x=1" in r
            and "2600ms" in sp and "人反应（可点 → 点击）1500ms" in sp and "300ms" in sp and "800ms" in sp
            and RR.pay_split([mk("发现有货", 0)]) == "")


def signin_classify_unit() -> bool:
    """第 12 轮：BOOTH 结算的登录页是 checkout.booth.pm/users/sign_in，之前 classify 只认 /customers/sign_in。"""
    from booth.checkout import classify
    return (classify("https://checkout.booth.pm/users/sign_in?uuid=x") == NEED_LOGIN
            and classify("https://oauth.secure.pixiv.net/v2/auth/authorize?x=1") == NEED_LOGIN
            and classify("https://accounts.pixiv.net/login?prompt=select_account") == NEED_LOGIN
            and classify("https://checkout.booth.pm/checkout/step3") is None)


def coban_watchdog_unit() -> bool:
    """coban 看门狗：只在 /clearance、/usages 卡住超时刷新；每步一次；点过 / 可点之后不刷新。"""
    W, st = botmod.coban_watchdog, botmod.coban_stage
    return (st("coban.pixiv.net", "/clearance") == "clearance" and st("coban.pixiv.net", "/usages/ab") == "usages"
            and st("coban.pixiv.net", "/") is None and st("accounts.pixiv.net", "/login") is None
            and W("usages", 0, 6.1, set(), False, False) and not W("usages", 0, 5.0, set(), False, False)
            and W("clearance", 0, 8.1, set(), False, False) and not W("clearance", 0, 7.0, set(), False, False)
            and not W("usages", 0, 60, {"usages"}, False, False) and not W("usages", 0, 60, set(), True, False)
            and not W("usages", 0, 60, set(), False, True) and not W(None, 0, 60, set(), False, False))


async def notify_units() -> bool:
    """第 18 轮：Server酱³ 推送不拖慢抢购 —— 客户端复用（不在抢购时加载证书）、关键窗口里不急的推送排队、急的马上发。"""
    import booth.common as C
    sent = []
    t0 = time.monotonic()

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append((round(time.monotonic() - t0, 2), json.loads(req.content).get("title"), req.url.host))
        return httpx.Response(200, json={"code": 0})
    cfg = make_cfg()
    cfg.serverchan_sendkey = "sctp123tTESTKEY"
    made = []
    orig = C._notify_client

    def fake_client(c):
        if not made:
            made.append(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return made[0]
    C._notify_client = fake_client
    try:
        C.notify_hold(0.6)
        t1 = time.perf_counter()
        await C.notify(cfg, "发现有货", event="detected", title="detected")
        await C.notify(cfg, "已锁单", event="locked", title="locked")
        call_ms = (time.perf_counter() - t1) * 1000
        await asyncio.sleep(0.3)
        early = list(sent)
        await C.flush_notify(5)
    finally:
        C._notify_client = orig
    print("notify units", early, sent, round(call_ms, 1))
    return (call_ms < 20 and [x[1] for x in early] == ["locked"]
            and [x[1] for x in sent] == ["locked", "detected"] and sent[1][0] >= 0.5
            and all(h == "123.push.ft07.com" for *_, h in sent) and len(made) == 1)


async def suite_units() -> bool:
    """第 19 轮：一键套件的命令（normal 排第一、L7 不逐笔询问）、报告摘取、短时加密轮询（被限制立即停）。"""
    import probe_ratelimit as PR
    import probe_suite as PS
    from types import SimpleNamespace
    a = SimpleNamespace(target_item=1, test_item=2, payment="pixivcoban", skip=[], variants=PS.L7_VARIANTS,
                        lock_reps=2, l5_reps=5, burst_times=3, burst_rps=16)
    steps = PS.build_steps(a)
    l7 = dict(steps)["L7"]
    # 第 20 轮：默认只跑 L7（normal / specfast2 / specfast2-wrong）；L5 / 加密要显式打开
    ok1 = ([n for n, _ in steps] == ["L7"] and "--lock-yes" in l7 and "--yes" in l7
           and l7[l7.index("--lock-variants") + 1] == "normal" and "specfast2" in l7 and "specpipe@60" not in l7)
    a.with_l5 = a.with_burst = True
    ok1 = ok1 and [n for n, _ in PS.build_steps(a)] == ["L5", "L7", "burst"]
    rep = ("===== 速度合集（P50 / P95，ms）=====\n  L7 normal   2098 / 2098   成功 2/2\n"
           "  逐轮对比 normal vs specfast：2 轮，各快 0/2\n  L7 分段（P50）\n    specfast             128 / 138 / 10 / 1053 / 1191（2 次）\n"
           "  理论下限（加购返回就提交）：= 1180ms\n  无关的一行\n")
    picked = PS.pick_lines(rep)
    ok2 = len(picked) == 6 and not any("无关" in x for x in picked)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] > 12:
            return httpx.Response(429, headers={"retry-after": "30"})
        return httpx.Response(200, json={})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        base = PR.summarize(await PR.stage(c, "https://x.test/i.json", 10, 0.3), 0.3)
        r = await PR.burst(c, "https://x.test/i.json", 16, 8, 0.4, 0.3, 5, base)
    lim = any((x.get("burst") or {}).get("limited") or (x.get("after") or {}).get("limited") for x in r["rows"])
    ok3 = lim and len(r["rows"]) < 5          # 被限制（429）后立即停，不再继续加密
    print("suite units", ok1, ok2, ok3, picked, len(r["rows"]))
    return ok1 and ok2 and ok3


def node_units() -> bool:
    """节点测速：评分（尖刺 / 失败 / 早断 / 多 IP / 起跳页失败都加分）、汇总、排行（每个节点取最近一次）。"""
    import node_test as NT
    base = {"name": "A", "time": "t", "proxy": None, "origin": {"n": 60, "p50": 100, "p95": 150, "p99": 200, "max": 300,
                                                               "sd": 10, "spikes": 0, "errors": 0}, "ips": ["1.2.x.x#aa"]}
    s0 = NT.score(base)
    worse = [dict(base, origin=dict(base["origin"], spikes=6)), dict(base, origin=dict(base["origin"], errors=3)),
             dict(base, idle={"first_dead": 5}), dict(base, ips=["1.2.x.x#aa", "1.2.x.x#bb"]),
             dict(base, browser={"launchpad_ok": False}), dict(base, origin=dict(base["origin"], p50=200, p95=250)),
             dict(base, gate={"店铺": {"status": 403, "cf": "challenge"}, "blocked": ["店铺"]})]
    co = dict(base, gate={"结算": {"status": 403, "cf": "challenge"}, "店铺": {"status": 200, "cf": None}, "blocked": ["结算"]})
    ok = s0 == 700 and all(NT.score(w) > s0 for w in worse) and NT.score({"origin": {}}) == 99999 \
        and NT.score(co) == s0          # 第 14 轮：结算域名对所有非浏览器请求都 403，不扣分
    r = dict(base, score=s0, idle={"rows": {"店铺": [{"gap": 5, "alive": True}, {"gap": 10, "alive": False}]},
                                   "first_dead": 10}, browser={"skipped": "x"})
    txt = "\n".join(NT.summary(r))
    ok = ok and "P50 100" in txt and "5s✔ 10s✘" in txt and "最早 10 秒" in txt and "700 ms" in txt
    p = common.LOG_DIR / "unit-node-results.jsonl"
    p.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in
                           [dict(base, name="B", origin=dict(base["origin"], p50=130)),
                            dict(base, name="A", origin=dict(base["origin"], p50=140)),
                            dict(base, name="A-round2", origin=dict(base["origin"], p50=110)),
                            dict(base, name="A_r3", origin=dict(base["origin"], p50=100))]),
                 encoding="utf-8")
    rk = NT.ranking(p)
    # 名字填错了：按时间改名（同一时间前缀有多次时不改）
    rows = [dict(base, name="X", time="2026-12-11 19:31"), dict(base, name="Y", time="2026-12-11 19:35")]
    p2 = common.LOG_DIR / "unit-node-relabel.jsonl"
    p2.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows), encoding="utf-8")
    amb = NT.relabel(p2, "2026-12-11 19:3", "X")
    done = NT.relabel(p2, "2026-12-11 19:35", "X")
    names = [json.loads(x)["name"] for x in p2.read_text(encoding="utf-8").splitlines()]
    ok = ok and "请把时间写得更精确" in amb[0] and "改成「X」" in done[0] and names == ["X", "X"]
    p2.unlink(missing_ok=True)
    p2.with_suffix(".jsonl.bak").unlink(missing_ok=True)
    p.unlink(missing_ok=True)
    ia, ib = next(i for i, x in enumerate(rk) if x.strip().startswith("A")), next(i for i, x in enumerate(rk) if x.strip().startswith("B"))
    return (ok and ia < ib and any("推荐：A" in x for x in rk) and sum(1 for x in rk if x.strip().startswith("A ")) == 1
            and not any(x.strip().startswith("A-round2") for x in rk)          # 重复测试合并成同一个节点
            and NT.base_name("KR03") == "KR03" and NT.base_name("JP05-round3") == "JP05")


async def amount_probe_case(recompute: bool, delta: int = 100, bounce: bool = False, **mk) -> dict:
    """probe_amount：提交「确认页金额 + delta」，停在 coban 付款页读要付多少；绝不点「支払う」。"""
    import probe_amount as PA
    PA.PAY_WAIT_S = 1.5
    m = MockBooth(recompute_amount=recompute, amount_bounce=bounce, **mk)
    m.polls = 99                                   # 测试商品现在就能买
    pw, br = await _browser(m.handle)
    try:
        ctx = await br.new_context()
        await ctx.route("**/*", m.handle)
        cfg = make_cfg(payment_type="pixivcoban")
        asks = []

        async def ask(q):
            asks.append(q)
            return ""
        out = await PA.probe(ctx, {"item": ITEM, "sub": SHOP, "uuid": UUID, "vid": VID, "price": PRICE}, cfg, delta,
                             ask, page_reps=1, allow_pay=True, seed=1)
    finally:
        await br.close()
        await pw.stop()
    out["_pays"], out["_asks"], out["_created"] = m.coban_pays, len(asks), m.created
    out["_cart"] = dict(m.cart)
    out["_auth"] = list(m.coban_auth_clicks)
    print("amount probe", recompute, {k: out.get(k) for k in ("A", "S", "shown", "verdict", "coban_reps", "cleanup")})
    return out


async def lab_stages_case() -> tuple[bool, str]:
    """probe_lab L10（单段计时）：在模拟网站上跑 3 轮，每段都有耗时，报告里有关键路径估算；结束时购物车是空的、没下单。"""
    import probe_lab as PL
    from types import SimpleNamespace
    m = MockBooth()
    m.polls = 99
    pw, br = await _browser(m.handle)
    try:
        ctx = await br.new_context()
        await ctx.route("**/*", m.handle)
        lab = SimpleNamespace(ctx=ctx, cfg=make_cfg(payment_type="pixivcoban"),
                              test={"item": ITEM, "sub": SHOP, "uuid": UUID, "vid": VID, "price": PRICE})
        e = PL.L10Stages(lab)
        await e.setup()
        await e.warmup()
        ts = [dict(await e.trial("seq"), variant="seq") for _ in range(3)]
        await e.teardown()
    finally:
        await br.close()
        await pw.stop()
    txt = "\n".join(PL.stage_lines(ts))
    print(txt)
    keys = {"加购", "读购物车", "确认页", "令牌", "coban接口", "移出购物车"}
    ok = (all(t.get("ok") and keys <= set(t["stages"]) for t in ts) and "关键路径估算" in txt
          and m.created == 0 and not m.cart and all(t.get("amount") == PRICE + SHIPPING for t in ts))
    return ok, txt


async def bot_spec_cases() -> list[tuple[str, bool]]:
    """第 21 轮：正式流程里的模板提交（specfast2）。模板文件写到临时目录（不碰你本机保存的模板）。"""
    import tempfile
    import booth.template as BT
    saved = BT.TEMPLATE_FILE
    BT.TEMPLATE_FILE = Path(tempfile.mkdtemp()) / "order-template.json"
    try:
        return await _bot_spec_cases(BT)
    finally:
        BT.TEMPLATE_FILE = saved     # 其它用例按「没有模板 = 普通路线」写的


async def _bot_spec_cases(BT) -> list[tuple[str, bool]]:
    H = {"engine": "http", "route": "direct_step3", "cart_via": "auto", "fast_create": True, "spec": "auto"}
    out = []

    def creates(m):
        return [x for x in m.log if x.startswith("POST booth.pm/checkout/create") or x.startswith("CREATE-BOUNCE")]
    # 1) 猜对：取模板（模板商品加购 → 读字段 → 移出）→ 加购一返回就用模板提交，一次就锁单
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 猜对", m, dry_run=False, template_item=WARM_ITEM, shipping_yen=SHIPPING, **H)
    b = m.bot
    rec = b.spec_log[0] if b.spec_log else {}
    out.append(("模板提交（猜对）：预检取模板、模板商品移出购物车；加购返回就提交，金额 = 商品 + 运费，一次锁单",
                st == NEED_COBAN and m.created == 1 and rec.get("result") == "猜对" and rec.get("guess") == PRICE + SHIPPING
                and not any("BOUNCE" in x for x in m.log) and WARM_VID not in m.cart
                and BT.TEMPLATE_FILE.exists() and b.template is not None
                and any(n == "模板提交" and ok for n, ok, _ in b.preflight_checks)))
    # 2) 猜错（运费多猜 100）：第一笔被退回 → 第二页真实确认页改提交 → 锁单；学到真实运费
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 猜错", m, dry_run=False, template_item=WARM_ITEM, shipping_yen=SHIPPING + 100, **H)
    b = m.bot
    rec = b.spec_log[0] if b.spec_log else {}
    shop = next(iter(b.shops.values()))
    out.append(("模板提交（猜错运费）：第一笔被退回（不下单）→ 第二页用真实确认页改提交 → 锁单 1 笔；记住真实运费",
                st == NEED_COBAN and m.created == 1 and str(rec.get("result", "")).startswith("猜错")
                and rec.get("real") == PRICE + SHIPPING and shop.ship_learned == SHIPPING
                and sum("BOUNCE" in x for x in m.log) == 1))
    # 3) 不填 template_item：用上次保存的模板
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 已保存的模板", m, dry_run=False, shipping_yen=SHIPPING, **H)
    rec = m.bot.spec_log[0] if m.bot.spec_log else {}
    out.append(("模板提交：没填模板商品时用本机保存的模板", st == NEED_COBAN and m.created == 1 and rec.get("result") == "猜对"
                and WARM_VID not in [int(x) for x in m.cart]))
    # 4) 购物车里有别的东西：金额对不上 → 退回 → 购物车清理后重新取确认页 → 只买目标
    m = MockBooth(amount_bounce=True, leftover=True)
    st = await run_case("[spec] 购物车残留", m, dry_run=False, shipping_yen=SHIPPING, **H)
    rec = m.bot.spec_log[0] if m.bot.spec_log else {}
    out.append(("模板提交：购物车里有别的商品 → 被退回 → 清理后用真实确认页提交，只买目标",
                st == NEED_COBAN and m.created == 1 and m.order_amount == PRICE + SHIPPING
                and str(rec.get("result", "")).startswith("猜错")))
    # 5) 锁单测试：开了自动付款也不点「支払う」，看到付款页就结束
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 锁单测试", m, dry_run=False, lock_only=True, coban_auto_pay=True, shipping_yen=SHIPPING,
                        watch=8, **H)
    out.append(("锁单测试：提交 → 停在 coban 付款页，不付款（自动付款开着也不点）",
                st == NEED_COBAN and m.created == 1 and m.coban_pays == 0 and m.bot.cfg.lock_only))
    # 6) 没有模板（关掉）→ 普通路线照常
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 关闭", m, dry_run=False, shipping_yen=SHIPPING, **{**H, "spec": "off"})
    out.append(("checkout.spec: off → 普通路线照常锁单", st == NEED_COBAN and m.created == 1 and not m.bot.spec_log))
    # 8) 第 24 轮：数字商品 + 本机只有实体模板（带地址）。BOOTH 收 → 一次锁单；不收（退回）→ 兜底锁单，存下数字模板，实体模板不变
    import shutil
    tmp_b = BT.TEMPLATE_FILE.with_suffix(".bak")
    m = MockBooth(amount_bounce=True)
    await run_case("[spec] 实体模板（准备）", m, dry_run=False, shipping_yen=SHIPPING, **H)
    phys0 = BT.load_template("pixivcoban", kind="physical")
    shutil.copy(BT.TEMPLATE_FILE, tmp_b)
    m = MockBooth(amount_bounce=True, digital=True)
    st = await run_case("[spec] 数字商品用实体模板（收）", m, dry_run=False, **H)
    rec = m.bot.spec_log[0] if m.bot.spec_log else {}
    ok8a = (st == NEED_COBAN and m.created == 1 and rec.get("tmpl") == "physical" and rec.get("item_kind") == "digital"
            and rec.get("guess") == PRICE and rec.get("result") == "猜对" and phys0[0] is not None)
    shutil.copy(tmp_b, BT.TEMPLATE_FILE)
    m = MockBooth(amount_bounce=True, digital=True, digital_reject_address=True)
    st = await run_case("[spec] 数字商品用实体模板（不收）", m, dry_run=False, **H)
    await asyncio.sleep(0.5)
    rec = m.bot.spec_log[0] if m.bot.spec_log else {}
    dg, dinfo = BT.load_template("pixivcoban", kind="digital")
    ph, pinfo = BT.load_template("pixivcoban", kind="physical")
    ok8b = (st == NEED_COBAN and m.created == 1 and str(rec.get("result", "")).startswith("猜错")
            and any("digital+address" in x for x in m.log) and dg is not None and not dinfo.get("fallback")
            and BT.kind_of(dg) == "digital" and ph == phys0[0] and pinfo.get("saved_at") == phys0[1].get("saved_at"))
    print("spec digital", ok8a, ok8b, rec, dinfo)
    out.append(("第 24 轮：数字商品 + 只有实体模板 → 用实体模板提交（金额不加运费），收了就一次锁单", ok8a))
    out.append(("第 24 轮：数字商品带地址被退回 → 兜底锁单，存下数字模板；实体模板原样不动", ok8b))
    # 7) 第 22 轮：本机没有模板、也没填模板商品 → 普通路线锁单 → 自动存模板 + 记住运费（下次走模板提交）
    BT.TEMPLATE_FILE = BT.TEMPLATE_FILE.parent / "fresh-template.json"
    m = MockBooth(amount_bounce=True)
    st = await run_case("[spec] 自动存模板", m, dry_run=False, **H)
    await asyncio.sleep(0.3)
    tm, _ = BT.load_template("pixivcoban")
    shop = next(iter(m.bot.shops.values()))
    out.append(("没有模板时普通路线锁单 → 自动保存模板（令牌 / 金额 / uuid 不保存）、记住这家店的运费",
                st == NEED_COBAN and m.created == 1 and not m.bot.spec_log and tm is not None
                and dict(tm).get("authenticity_token") == "" and shop.ship_learned == SHIPPING))
    return out


def round21_units() -> bool:
    """第 21 轮：模板字段替换、卖完后继续盯的节奏、加购次数上限、状态栏。"""
    import booth.template as BT
    tmpl = BT.strip_template([["authenticity_token", "A"], ["uuid", "U"], ["shipping_address[name]", "N"],
                              ["order[payment_type]", "pixivcoban"], ["amount_of_customer_payment", "1500"],
                              ["commit", "x"], ["g-recaptcha-response", ""]])
    pr = BT.build_pairs(tmpl, "U2", "C2", "T2", 1100)
    ok1 = (dict(pr) == {"authenticity_token": "C2", "uuid": "U2", "shipping_address[name]": "N",
                        "order[payment_type]": "pixivcoban", "amount_of_customer_payment": "1100", "commit": "x",
                        "g-recaptcha-response": "T2"} and [k for k, _ in pr][0] == "authenticity_token")
    cfg = make_cfg(cancel_watch_minutes=20, after_sold_rps=2, max_rps=8)
    b = botmod.Bot(cfg)

    class HM:
        rps_override = None
    b.hmon = HM()
    st = next(iter(b.items.values()))
    ok2 = b.cancel_watch_state(1000.0) is None          # 没卖完
    st.sold_at = 1000.0
    s_low = b.cancel_watch_state(1100.0)
    low_rps = b.hmon.rps_override
    s_peak = b.cancel_watch_state(1000.0 + 900)
    peak_rps = b.hmon.rps_override
    s_end = b.cancel_watch_state(1000.0 + 20 * 60 + 1)
    ok2 = ok2 and s_low == "low" and low_rps == 2 and s_peak == "peak" and peak_rps is None and s_end == "ended"
    b.end_cancel_watch()
    ok2 = ok2 and st.done
    # 加购上限：10 分钟内 6 次 → 第 7 次不加购
    cfg2 = make_cfg(max_adds_10min=6)
    b2 = botmod.Bot(cfg2)
    st2 = next(iter(b2.items.values()))
    st2.add_times = [time.monotonic() - 10] * 6
    from booth.timeline import Timeline
    left = b2.within_add_cap([(st2, {"id": VID})], Timeline("t"))
    st2.add_times = [time.monotonic() - 700] * 6
    left2 = b2.within_add_cap([(st2, {"id": VID})], Timeline("t"))
    ok3 = left == [] and len(left2) == 1
    b.hmon = None
    line = b.status_line()
    ok4 = "商品：" in line and "登录✔" in line
    print("round21 units", ok1, ok2, ok3, ok4, line)
    return ok1 and ok2 and ok3 and ok4



def menu_units() -> bool:
    """第 21 轮菜单：开售时间解析、配置保存（程序读得懂）、新的在前、全局推送设置合并进配置。"""
    import tempfile
    import booth_menu as BM
    from datetime import datetime as _dt
    now = _dt(2026, 12, 13, 10, 0, tzinfo=BM.JST)
    t1 = BM.parse_sale_time("17:35", now)
    t2 = BM.parse_sale_time("12-20 20:00", now)
    t3 = BM.parse_sale_time("2026/12/20 20:00", now)
    ok1 = (t1.hour, t1.minute, t1.day) == (17, 35, 13) and (t2.month, t2.day, t2.hour) == (12, 20, 20) and t3 == t2 \
        and BM.parse_sale_time("abc", now) is None
    d0 = tempfile.mkdtemp()
    old = (BM.PROFILES, common.GLOBAL_NOTIFY, BM.GLOBAL_NOTIFY)
    BM.PROFILES = Path(d0) / "profiles"
    common.GLOBAL_NOTIFY = BM.GLOBAL_NOTIFY = Path(d0) / "notify.yaml"
    try:
        base = BM.base_config()
        mk = lambda name, ts: dict(base, name=name, items=[{"id": 1, "label": "a", "shop": "s"}],      # noqa: E731
                                   window={"start": "2026-12-20T20:00:00+09:00", "end": "2026-12-20T20:40:00+09:00",
                                           "lead_seconds": 600},
                                   checkout=dict(base.get("checkout") or {}, shipping_yen=800, template_item=5,
                                                 coban_auto_pay=True),
                                   polling=dict(base.get("polling") or {}, cancel_watch_minutes=20), mode="lock",
                                   dry_run=True, _saved_at=ts)
        BM.save_profile(mk("旧的", 1000.0))
        BM.save_profile(mk("新的", 2000.0))
        fs = BM.profile_files()
        ok2 = [f.stem for f in fs] == ["新的", "旧的"]
        cfg = common.load_config(fs[0])
        ok3 = (cfg.shipping_yen == 800 and cfg.template_item == 5 and cfg.coban_auto_pay and cfg.dry_run
               and cfg.cancel_watch_minutes == 20 and cfg.token_premint and cfg.spec == "auto" and not cfg.serverchan_sendkey)
        common.GLOBAL_NOTIFY.write_text("serverchan_sendkey: sctp1tKEY\nevents: [locked, paid]\n", encoding="utf-8")
        cfg2 = common.load_config(fs[0])
        ok4 = cfg2.serverchan_sendkey == "sctp1tKEY" and cfg2.notify_events == ["locked", "paid"]
        desc = BM.describe(BM.read_profile(fs[0]))
        ok5 = "12-20 20:00" in desc and "锁单测试" in desc
    finally:
        BM.PROFILES, common.GLOBAL_NOTIFY, BM.GLOBAL_NOTIFY = old
    print("menu units", ok1, ok2, ok3, ok4, ok5, desc)
    return ok1 and ok2 and ok3 and ok4 and ok5



def round22_units() -> bool:
    """第 22 轮：时区填错（本机时间被当成日本时间 → 窗口已过 → 每 60 秒才查一次）的防护；成交后自动存模板。"""
    import builtins
    import tempfile
    import booth.template as BT
    import booth_menu as BM
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    d0 = Path(tempfile.mkdtemp())
    old = (BM.MENU_SETTINGS, BM.local_tz, builtins.input)
    UTC8 = _tz(_td(hours=8))
    BM.MENU_SETTINGS = d0 / "menu.yaml"
    BM.local_tz = lambda: UTC8                              # 本机 = UTC+8
    try:
        now = _dt(2026, 12, 13, 22, 4, tzinfo=BM.JST)      # 本机 21:04
        # 1) 按日本时间理解「21:03」→ 已经过去 61 分钟（窗口 40 分钟已结束）→ 第一个选项是「我填的是本机时间」
        answers = iter(["21:03", "1"])
        builtins.input = lambda *_: next(answers)
        t = BM.ask_sale_time(None, 40, now)
        ok1 = t.utcoffset() == _td(hours=8) and (t.hour, t.minute) == (21, 3) and t.astimezone(BM.JST).hour == 22
        # 2) 选「明天」
        answers = iter(["21:03", "2"])
        t2 = BM.ask_sale_time(None, 40, now)
        ok2 = t2.astimezone(BM.JST) == _dt(2026, 12, 14, 21, 3, tzinfo=BM.JST)
        # 3) 窗口内（1 分钟前）直接接受
        answers = iter(["22:03"])
        t3 = BM.ask_sale_time(None, 40, now)
        ok3 = t3 == _dt(2026, 12, 13, 22, 3, tzinfo=BM.JST)
        # 4) 设置成按本机时间输入
        BM.save_menu_settings({"time_zone": "local"})
        answers = iter(["21:03"])
        t4 = BM.ask_sale_time(None, 40, now)
        ok4 = t4 == t
        # 5) 旧配置的 idle_interval 60 → 10
        dd = {"polling": {"idle_interval": 60}}
        ok5 = BM.migrate(dd) and dd["polling"]["idle_interval"] == 10 and not BM.migrate(dd)
    finally:
        BM.MENU_SETTINGS, BM.local_tz, builtins.input = old
    # 6) 窗口已结束时计划表第一条就是大警告；状态栏写明
    from types import SimpleNamespace
    import datetime as _d
    nw = time.time()
    c = SimpleNamespace(window_start=_d.datetime.fromtimestamp(nw - 3600, _d.timezone.utc),
                        window_end=_d.datetime.fromtimestamp(nw - 1200, _d.timezone.utc), lead_seconds=180,
                        tab_keepalive_seconds=5.0, poll_interval=0.25, max_rps=8, idle_poll_interval=10,
                        token_premint=True, cancel_watch_minutes=20, after_sold_rps=2)
    L = botmod.schedule_lines(c, nw, 1)
    ok6 = any("开售窗口已经结束" in x for x in L) and len(L) == 2
    cfg = make_cfg(window_start=c.window_start, window_end=c.window_end, lead_seconds=180, idle_poll_interval=10)
    b = botmod.Bot(cfg)
    b.hmon = None
    ok6 = ok6 and "窗口已结束" in b.status_line()
    # 7) 普通路线成交后：模板 + 运费记住、文件写好
    saved = BT.TEMPLATE_FILE
    BT.TEMPLATE_FILE = d0 / "order-template.json"
    try:
        b2 = botmod.Bot(make_cfg(spec="auto"))
        shop = botmod.Shop(sub="s1", uuid="u1")
        pairs = [["authenticity_token", "A"], ["uuid", "U"], ["shipping_address[name]", "N"],
                 ["order[payment_type]", "pixivcoban"], ["amount_of_customer_payment", "900"],
                 ["g-recaptcha-response", "T"]]

        async def go():
            b2.learn_from_order(shop, pairs, 900, 100)
            await asyncio.sleep(0.3)
        asyncio.run(go())
        tm, info = BT.load_template("pixivcoban")
        ok7 = (shop is not None and shop.ship_learned == 800 and b2.template is not None
               and tm is not None and dict(tm)["authenticity_token"] == "" and dict(tm)["g-recaptcha-response"] == "")
    finally:
        BT.TEMPLATE_FILE = saved
    print("round22 units", ok1, ok2, ok3, ok4, ok5, ok6, ok7)
    return ok1 and ok2 and ok3 and ok4 and ok5 and ok6 and ok7


def round23_units() -> bool:
    """第 23 轮：1 件商品时按 max_rps 查（原来被 interval 0.25 卡成 4 次/秒）；从说明里猜运费；余额日志不带用户 ID。"""
    import booth_menu as BM
    from booth.shipping import guess_from_text as g
    ok1 = (g("ネコポスで発送") == (270, "说明里提到 ネコポス（270 円）") and g("送料込み")[0] == 0
           and g("ゆうパケットポストmini")[0] == 200 and g("ゆうパケットポスト")[0] == 250 and g("ゆうパケット")[0] == 270
           and g("宅急便80サイズ")[0] == 940 and g("ゆうパック170サイズ")[0] == 2140 and g("送料：３７０円")[0] == 370
           and g("ネコポス または 宅急便コンパクト") is None and g("ただの説明") is None)
    bal, shape = botmod.coban_balance({"balance": 400, "paid_coin": 400, "pixiv_user_id": 12345678})
    ok2 = bal == 400 and "12345678" not in shape and "user" not in shape
    bal2, _ = botmod.coban_balance({"coin": 300, "user_id": 99999999})
    ok2 = ok2 and bal2 == 300
    d = {"polling": {"interval": 0.25, "max_rps": 8, "idle_interval": 10}}
    ok3 = BM.migrate(d) and d["polling"]["interval"] == 0.125
    import tempfile
    p = Path(tempfile.mkdtemp()) / "c.yaml"
    p.write_text("items: [{id: 1}]\npolling: {max_rps: 8}\n", encoding="utf-8")
    cfg = common.load_config(p)
    ok3 = ok3 and max(cfg.poll_interval, 1 / cfg.max_rps) == 0.125
    b = botmod.Bot(make_cfg(spec="auto"))
    st = next(iter(b.items.values()))
    st.ship_hint = (270, "说明里提到 ネコポス（270 円）")
    shop = botmod.Shop(sub="s1", uuid="u1")
    ok4 = b.ship_guess(st, shop)[0] == 270
    shop.ship_learned = 440
    ok4 = ok4 and b.ship_guess(st, shop)[0] == 440
    import booth.template as BT
    base = [["authenticity_token", "A"], ["uuid", "U1"], ["order[warehouse_shipping_method]", ""],
            ["shipping_address[name]", "N"], ["order[payment_type]", "pixivcoban"],
            ["amount_of_customer_payment", "100"], ["commit", "x"]]
    saved = BT.strip_template(base)
    other = [["authenticity_token", "B"], ["uuid", "U2"], ["order[warehouse_shipping_method]", ""],
             ["shipping_address[name]", "N"], ["order[payment_type]", "pixivcoban"],
             ["amount_of_customer_payment", "2170"], ["commit", "x"], ["g-recaptcha-response", ""]]
    r1 = BT.compare_template(saved, [p for p in other if p[0] != "g-recaptcha-response"])
    r2 = BT.compare_template(saved, [["order[warehouse_shipping_method]", "anshin"] if p[0].startswith("order[w") else p
                                     for p in other] + [["order[gift]", "0"]])
    r3 = BT.compare_template(None, other)
    ok5 = (r1[0] is True and r2[0] is False and "order[gift]" in r2[1] and "order[warehouse_shipping_method]" in r2[1]
           and "anshin" not in r2[1] and "N" not in r2[1].replace("N", "", 0) and r3[0] is None)
    print("round23 units", ok1, ok2, ok3, ok4, ok5, r1[1][:30], r2[1][:80])
    return ok1 and ok2 and ok3 and ok4 and ok5


def round24_units() -> bool:
    """第 24 轮：模板按实体 / 数字分开存（互不覆盖；数字商品没有数字模板时试实体模板）、旧格式兼容、
    数字商品运费 0、coban 上次授权时刻（从检查记录读）、开售安排里的 coban 刷新一行。"""
    import tempfile
    import booth.template as BT
    from types import SimpleNamespace
    d0 = Path(tempfile.mkdtemp())
    f = d0 / "t.json"
    phys = [["authenticity_token", "A"], ["uuid", "U"], ["order[warehouse_shipping_method]", ""],
            ["shipping_address[name]", "N"], ["order[payment_type]", "pixivcoban"],
            ["amount_of_customer_payment", "900"], ["commit", "x"], ["g-recaptcha-response", "T"]]
    digi = [p for p in phys if not p[0].startswith(("shipping_address", "order[warehouse"))]
    ok1 = (BT.kind_of(phys) == "physical" and BT.kind_of(digi) == "digital"
           and BT.item_kind([{"type": "digital"}]) == "digital" and BT.item_kind([{"downloadable": True}]) == "digital"
           and BT.item_kind([{"type": "digital"}, {"type": "physical"}]) == "physical" and BT.item_kind([]) == "physical")
    # 旧格式（第 21~23 轮：一个文件一个模板）照样读，按字段认出是实体
    f.write_text(json.dumps({"payment_type": "pixivcoban", "saved_at": time.time(), "source": "old",
                             "pairs": BT.strip_template(phys)}), encoding="utf-8")
    t_old, i_old = BT.load_template("pixivcoban", f)
    t_d, i_d = BT.load_template("pixivcoban", f, kind="digital")
    ok2 = (t_old is not None and i_old.get("kind") == "physical" and t_d is not None and i_d.get("fallback") is True
           and BT.load_template("pixivcoban", f, kind="physical")[1].get("fallback") is False)
    # 存数字模板不会覆盖实体模板
    BT.save_template(digi, "pixivcoban", source="digital item", path=f)
    tp, ip = BT.load_template("pixivcoban", f, kind="physical")
    td, idg = BT.load_template("pixivcoban", f, kind="digital")
    ok3 = (tp is not None and ip.get("source") == "old" and td is not None and idg.get("source") == "digital item"
           and not idg.get("fallback") and BT.kind_of(td) == "digital" and BT.kind_of(tp) == "physical"
           and json.loads(f.read_text(encoding="utf-8")).get("v") == 2)
    okm, desc = BT.templates_summary("pixivcoban", f)
    ok3 = ok3 and okm and "实体" in desc and "数字" in desc and "N" not in desc.replace("N", "", 0)
    ok3 = ok3 and BT.load_template("ucc", f)[0] is None
    # 只有数字模板：实体商品不用它
    f2 = d0 / "t2.json"
    BT.save_template(digi, "pixivcoban", path=f2)
    ok3 = ok3 and BT.load_template("pixivcoban", f2, kind="physical")[0] is None
    # 机器人：template_for / 数字商品运费 0
    b = botmod.Bot(make_cfg(spec="auto", shipping_yen=270))
    st = next(iter(b.items.values()))
    shop = botmod.Shop(sub="s1", uuid="u1")
    b.templates = {"physical": BT.strip_template(phys)}
    st.kind = "digital"
    a1 = b.template_for(st)
    g1 = b.ship_guess(st, shop)
    st.kind = "physical"
    a2 = b.template_for(st)
    b.templates = {"digital": BT.strip_template(digi)}
    a3 = b.template_for(st)
    ok4 = (a1[1] == "physical" and g1[0] == 0 and a2[1] == "physical" and a3 == (None, "")
           and b.ship_guess(st, shop)[0] == 270)
    # coban 上次授权：只算真的点过按钮的（clicks>0）和你手动登录恢复的；「本来就是登录的」不算
    al = d0 / "auth.jsonl"
    now = time.time()
    al.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
        {"ts": round(now - 5000), "where": "自动授权（预检）", "coban": True, "clicks": 3},
        {"ts": round(now - 3000), "where": "保活", "coban": True},
        {"ts": round(now - 1000), "where": "自动授权（定时）", "coban": True, "clicks": 0}]) + "\n", encoding="utf-8")
    ok5 = abs(botmod.Bot.last_coban_auth(al) - round(now - 5000)) < 2 and botmod.Bot.last_coban_auth(d0 / "none") is None
    # 开售安排：coban 刷新那一行（高频开始前 45 秒）
    import datetime as _d
    T = _d.datetime.fromtimestamp(now + 3600, _d.timezone.utc)
    base = dict(window_start=T, window_end=T + _d.timedelta(minutes=40), lead_seconds=300, tab_keepalive_seconds=5.0,
                poll_interval=0.125, max_rps=8, idle_poll_interval=10, token_premint=True, cancel_watch_minutes=20,
                after_sold_rps=2, payment_type="pixivcoban", coban_auto_auth=True, coban_refresh=True)
    L1 = botmod.schedule_lines(SimpleNamespace(**base), now, 1)
    L2 = botmod.schedule_lines(SimpleNamespace(**{**base, "payment_type": "ucc"}), now, 1)
    ok6 = any("重新授权" in x for x in L1) and not any("重新授权" in x for x in L2)
    print("round24 units", ok1, ok2, ok3, ok4, ok5, ok6)
    return ok1 and ok2 and ok3 and ok4 and ok5 and ok6


def round25_units() -> bool:
    """第 25 轮：多个购买项时必须选（可写备选、0 = 任意；只有一个时不问）；ID 变了按名字找回；
    预检刚开的页面进入窗口时不刷新（C 轮撞车）；开售安排里标出已经过了的时刻。"""
    import builtins
    import tempfile
    import datetime as _d
    from types import SimpleNamespace
    import booth_menu as BM
    vs = [{"id": 11, "name": "S", "price": 500, "status": "addable_to_cart"},
          {"id": 22, "name": "L", "price": 900, "status": "addable_to_cart", "type": "digital"}]
    old_input = builtins.input
    feed: list = []
    builtins.input = lambda *_a, **_k: feed.pop(0)
    try:
        feed[:] = ["", "7", "2,1"]
        r1 = BM.pick_variations_menu(vs, [])
        feed[:] = [""]
        r2 = BM.pick_variations_menu(vs, [22])
        feed[:] = ["0"]
        r3 = BM.pick_variations_menu(vs, [])
        old_fetch = BM.fetch_item
        try:
            BM.fetch_item = lambda i: {"name": "N", "shop": {"subdomain": "s1"}, "description": "",
                                       "variations": vs[:1]} if i == 5 else {"name": "M", "shop": {"subdomain": "s1"},
                                                                             "description": "", "variations": vs}
            feed[:] = ["5", "6", "2", ""]
            items = BM.ask_items([])
        finally:
            BM.fetch_item = old_fetch
    finally:
        builtins.input = old_input
    ok1 = (r1 == {"variation_ids": [22, 11], "variation_names": ["L", "S"]} and r2.get("variation_ids") == [22]
           and r3 == {} and not feed and "variation_ids" not in items[0] and items[1].get("variation_ids") == [22])
    p = Path(tempfile.mkdtemp()) / "c.yaml"
    p.write_text("items: [{id: 6, variation_ids: [22, 11], variation_names: [L, S]}]\n", encoding="utf-8")
    cfg = common.load_config(p)
    ok2 = cfg.items[0].variation_names == ["L", "S"]
    # ID 变了（卖家重建购买项）：按名字找回；没有名字的照旧跳过
    b = botmod.Bot(make_cfg(items=[common.ItemCfg(id=6, variation_ids=[22, 11], variation_names=["L", "S"])]))
    st = next(iter(b.items.values()))
    b._check_vids(st, {"variations": [{"id": 33, "name": "S"}, {"id": 44, "name": "L"}]})
    b2 = botmod.Bot(make_cfg(items=[common.ItemCfg(id=6, variation_ids=[22])]))
    st2 = next(iter(b2.items.values()))
    b2._check_vids(st2, {"variations": [{"id": 44, "name": "L"}]})
    ok3 = st.cfg.variation_ids == [44, 33] and not st.done and st2.done
    # 预检刚开的页面：进入窗口时不刷新
    calls = []

    class P:
        def is_closed(self):
            return False

        async def reload(self, **_):
            calls.append(1)

        async def content(self):
            return ""
    b3 = botmod.Bot(make_cfg(route="standard"))
    b3.shops["s1"] = botmod.Shop(sub="s1", uuid="u")
    b3.shops["s1"].page = P()
    b3.preflight_done = time.monotonic()
    asyncio.run(b3.refresh_tabs())
    n_fresh = len(calls)
    b3.preflight_done = time.monotonic() - 600
    asyncio.run(b3.refresh_tabs())
    ok4 = n_fresh == 0 and len(calls) == 1
    now = time.time()
    T = _d.datetime.fromtimestamp(now + 30, _d.timezone.utc)
    c = SimpleNamespace(window_start=T, window_end=T + _d.timedelta(minutes=40), lead_seconds=600,
                        tab_keepalive_seconds=5.0, poll_interval=0.125, max_rps=8, idle_poll_interval=10,
                        token_premint=True, cancel_watch_minutes=20, after_sold_rps=2, payment_type="pixivcoban",
                        coban_auto_auth=True, coban_refresh=True)
    L = botmod.schedule_lines(c, now, 1)
    ok5 = any("已过" in x and "进入高频" in x for x in L) and any("不刷新 coban" in x for x in L)
    print("round25 units", ok1, ok2, ok3, ok4, ok5, r1, items)
    return ok1 and ok2 and ok3 and ok4 and ok5


async def coban_short_case() -> tuple[bool, dict]:
    """第 26 轮：余额不够也照样锁单。付款页没有「支払う」、显示差多少 +「チャージする」：
    程序认出「余额不够」→ 提醒你充值（不刷新、不点充值、不付款）；你充值后回到付款页 → 提醒「可以付款了」（也不替你点）。"""
    m = MockBooth(coban_balance=400)
    sent = []
    orig = botmod.notify

    async def spy(cfg, msg, **k):
        sent.append(msg)
    botmod.notify = spy
    try:
        old_run = botmod.Bot.run
        holder = {}

        async def run_spy(self, *a, **k):
            holder["b"] = self
            return await old_run(self, *a, **k)
        botmod.Bot.run = run_spy
        try:
            task = asyncio.create_task(run_case("[coban] 余额不够", m, dry_run=False, coban_auto_pay=True, settle=12,
                                                watch=20, engine="http", route="direct_step3", cart_via="auto"))
            t0 = time.perf_counter()
            while not any("不够付" in x for x in sent) and time.perf_counter() - t0 < 40:
                await asyncio.sleep(0.2)
            await asyncio.sleep(4)                  # 期间不应该刷新付款页
            m.coban_balance = 5000                  # 你在「チャージする」里充好了，回到付款页
            pay = next(p for p in holder["b"].ctx.pages if "/usages/" in p.url)
            await pay.reload()
            while not any("余额已够" in x for x in sent) and time.perf_counter() - t0 < 50:
                await asyncio.sleep(0.2)
            st = await task
        finally:
            botmod.Bot.run = old_run
    finally:
        botmod.notify = orig
    out = {"st": st, "created": m.created, "pays": m.coban_pays, "short_loads": m.log.count("COBAN-SHORT"),
           "charge_clicks": m.log.count("COBAN-CHARGE-CLICK"), "msgs": [x[:60] for x in sent]}
    print("coban short", out)
    ok = (st == NEED_COBAN and m.created == 1 and m.coban_pays == 0 and out["short_loads"] == 1
          and out["charge_clicks"] == 0 and any("不够付" in x and "还差" in x for x in sent)
          and any("余额已够" in x for x in sent)
          and any(x.startswith("💳") and "coban.pixiv.net/usages/" in x and "token" not in x for x in sent))
    return ok, out


async def coban_refresh_case(mode: str = "ok") -> tuple[bool, dict]:
    """第 24 轮：进入高频窗口前刷新 coban 授权。mock 的 coban 登录绑在 coban.pixiv.net 的 Cookie 上：
    ok = 清掉 coban 自己的 Cookie → 自动授权（真实点击）→ 新 Cookie，users/me 200；
    pw = pixiv 本身也退出了（要密码）→ 授权失败 → 原来的 Cookie 放回，coban 仍是登录的；
    fresh = 20 分钟内授权过 → 不动。"""
    import datetime as _d
    import tempfile
    m = MockBooth(coban_cookie=True, pixiv_pw=(mode == "pw"))
    pw, br = await _browser(m.handle)
    old_log = botmod.AUTH_LOG
    botmod.AUTH_LOG = Path(tempfile.mkdtemp()) / "auth.jsonl"
    out: dict = {}
    try:
        ctx = await br.new_context()
        await ctx.route("**/*", m.handle)
        await ctx.add_cookies([{"name": "cobansess", "value": "OLD", "domain": "coban.pixiv.net", "path": "/",
                                "secure": True}])
        await ctx.add_cookies([{"name": "PHPSESSID", "value": "P", "domain": ".pixiv.net", "path": "/", "secure": True}])
        cfg = make_cfg(dry_run=False, coban_auto_auth=True,
                       window_start=_d.datetime.now(_d.timezone.utc) + _d.timedelta(minutes=10))
        b = botmod.Bot(cfg)
        b.ctx = ctx
        if mode == "fresh":
            b.coban_authed_at = time.time() - 300
        r = await asyncio.wait_for(b.coban_refresh_auth(), 60)
        ck = {c["name"]: c["value"] for c in await ctx.cookies("https://coban.pixiv.net/")}
        me = await b.coban_auth_state()
        out = {"r": r, "reauths": m.coban_reauths, "clicks": list(m.coban_auth_clicks), "sess": ck.get("cobansess"),
               "pixiv": ck.get("PHPSESSID"), "me": me[0], "authed_at": b.coban_authed_at}
    finally:
        botmod.AUTH_LOG = old_log
        await br.close()
        await pw.stop()
    print(f"coban refresh [{mode}]", out)
    if mode == "ok":
        ok = (out["r"] == "refreshed" and out["reauths"] == 1 and out["sess"] not in (None, "OLD")
              and out["pixiv"] == "P" and out["me"] is True and time.time() - (out["authed_at"] or 0) < 60
              and "login" in out["clicks"] and "account" in out["clicks"])
    elif mode == "pw":
        ok = (out["r"] == "failed" and out["reauths"] == 0 and out["sess"] == "OLD" and out["pixiv"] == "P"
              and out["me"] is True)
    else:
        ok = out["r"] == "fresh" and out["reauths"] == 0 and out["sess"] == "OLD" and not out["clicks"]
    return ok, out


async def lab_l7_coban_case() -> tuple[bool, list]:
    """probe_lab L7 page 模式 + coban（第 16 轮）：成绩 = 加购发出 → create 返回（coban 已锁单），不再等「支払う」；
    normal / spec（加购 + 购物车核对后直接用模板提交，不等确认页）/ specfast（连购物车核对也不等）各一次，
    模板金额错了的 spec 被退回购物车（记 bounced，没有订单）；余额不够（「支払う」不出现）也照样有成绩；没有付款。"""
    import probe_lab as PL
    from types import SimpleNamespace
    outs = []
    m = MockBooth(amount_bounce=True, coban_balance=100)     # 余额不够：付款页上「支払う」一直不能点
    m.polls = 99
    pw, br = await _browser(m.handle)
    try:
        ctx = await br.new_context()
        await ctx.route("**/*", m.handle)
        args = SimpleNamespace(lock_mode="page", lock_variants=["normal", "spec", "specfast"], lock_reps=1, premint_age=1)
        lab = SimpleNamespace(ctx=ctx, cfg=make_cfg(payment_type="pixivcoban"), args=args,
                              test={"item": ITEM, "sub": SHOP, "uuid": UUID, "vid": VID, "price": PRICE})
        e = PL.L7Lock(lab)
        await e.setup()
        for v in ("normal", "spec", "specfast"):
            outs.append(dict(await e.run(v, live=True), variant=v))
            m.cart.clear()
        good = e.template
        e.template = [[k, str(int(x) + 100) if k == "amount_of_customer_payment" else x] for k, x in good]
        outs.append(dict(await e.run("spec", live=True), variant="spec-wrong"))
        bad_cart = dict(m.cart)
        e.template = good
        # spechedge：猜对 → 和 spec 一样；猜错（--spec-delta 100）→ 被退回后马上用并行取到的确认页走普通提交 → 照样锁单
        outs.append(dict(await e.run("spechedge", live=True), variant="hedge-right"))
        m.cart.clear()
        args.spec_delta = 100
        outs.append(dict(await e.run("spechedge", live=True), variant="hedge-wrong"))
        args.spec_delta = 0
        m.cart.clear()
        # 第 18 轮 spechedge2：第二个起跳页取确认页；猜错时确认页一到就在第二页提交（不等退回）
        outs.append(dict(await e.run("spechedge2", live=True), variant="hedge2-right"))
        m.cart.clear()
        args.spec_delta = 100
        outs.append(dict(await e.run("spechedge2", live=True), variant="hedge2-wrong"))
        args.spec_delta = 0
        m.cart.clear()
        # 第 19 轮：做法名后缀（一键套件里猜对 / 猜错混着跑）+ 流水线提交
        outs.append(dict(await e.run("spechedge2-wrong", live=True), variant="suffix-wrong"))
        m.cart.clear()
        m.add_commit_delay = 0.3            # 加购 0.3 秒后才生效：specpipe@0 的提交先到 → 空购物车 → 退回 → 马上改提交
        outs.append(dict(await e.run("specpipe@0", live=True), variant="pipe-early"))
        m.add_commit_delay = 0.0
        m.cart.clear()
        outs.append(dict(await e.run("specpipe@60", live=True), variant="pipe-ok"))
        m.cart.clear()
        # 第 20 轮 specfast2：不核对购物车 + 第二页兜底；猜对 / 猜错都锁单
        outs.append(dict(await e.run("specfast2", live=True), variant="fast2-right"))
        m.cart.clear()
        outs.append(dict(await e.run("specfast2-wrong", live=True), variant="fast2-wrong"))
        m.cart.clear()
        await e.teardown()
    finally:
        await br.close()
        await pw.stop()
    for o in outs:
        print("L7 coban", o.get("variant"), o.get("ok"), o.get("ms"), o.get("seg"), o.get("bounced"), o.get("guess"),
              o.get("bounce_at"), o.get("verify_at"), o.get("recover_sent_at"), o.get("cancel"))
    norm = outs[:3]
    wrong = outs[3]
    hr, hw = outs[4], outs[5]
    ok = (all(o.get("ok") and o.get("ms") and "coban 首页" in (o.get("cancel") or "") for o in norm)
          and outs[1]["ms"] < outs[0]["ms"]                       # 不等确认页 → 比普通路线快
          and wrong.get("bounced") and not wrong.get("ok") and not bad_cart
          and hr.get("ok") and hr.get("guess") == "对" and hw.get("ok") and hw.get("guess", "").startswith("错")
          and hw.get("bounce_at") and hw.get("recover_sent_at") and hw["ms"] > hr["ms"]
          and outs[6].get("ok") and outs[6].get("guess") == "对"
          and outs[7].get("ok") and outs[7].get("guess", "").startswith("错") and outs[7].get("recover_sent_at")
          and not any(o.get("double") for o in outs)
          and outs[8].get("ok") and outs[8].get("guess", "").startswith("错") and outs[8].get("guess_delta") == 100
          and outs[9].get("ok") and outs[9].get("guess") == "被退回（提交比加购先到）" and outs[9].get("recover_sent_at")
          and outs[10].get("ok") and outs[10].get("guess", "").startswith("对")
          and all(o.get("submit_lag") is not None for o in outs if o.get("ok"))
          and outs[11].get("ok") and outs[11].get("guess") == "对" and "cart_verify_at" not in outs[11]
          and outs[12].get("ok") and outs[12].get("guess", "").startswith("错") and outs[12].get("recover_sent_at")
          and m.created == 12 and m.coban_pays == 0)
    import probe_lab as PL2
    seg = PL2.lock_seg_lines([dict(o, variant=o["variant"]) for o in outs])
    print("\n".join(seg))
    ok = ok and any("理论下限" in x for x in seg)
    return ok, outs


async def node_chain_case() -> tuple[bool, dict]:
    """node_test G 结算链路：测试商品 加购 → 确认页 → 移出 6 轮，不下单、结束时购物车为空。"""
    import node_test as NT
    from types import SimpleNamespace
    m = MockBooth()
    m.polls = 99
    pw, br = await _browser(m.handle)
    old = (NT.client, NT.cdp_alive, common.connect)
    try:
        ctx = await br.new_context()
        await ctx.route("**/*", m.handle)

        async def fake_connect(_):
            return SimpleNamespace(stop=lambda: asyncio.sleep(0)), br, ctx

        async def alive(_):
            return True
        NT.client = lambda proxy, timeout=8.0: httpx.AsyncClient(transport=transport_for(m), timeout=timeout)
        NT.cdp_alive = alive
        common.connect = fake_connect
        r = await NT.test_chain("cdp", ITEM, None, rounds=3)
    finally:
        NT.client, NT.cdp_alive, common.connect = old
        await br.close()
        await pw.stop()
    print("node chain", r)
    ok = ((r.get("step3") or {}).get("n") == 3 and (r.get("add") or {}).get("n") == 3 and not m.cart
          and m.created == 0 and not r.get("err"))
    return ok, r


async def shipping_template_case() -> tuple[bool, list]:
    """第 23 轮「工具 → 测运费 + 核对订单模板」：加购 → 读确认页 → 移出（不下单）；本机没有模板时用读到的字段保存，
    有模板时比较字段（只输出字段名）。"""
    import tempfile
    import probe_shipping as PS
    import booth.template as BT
    from types import SimpleNamespace
    d0 = Path(tempfile.mkdtemp())
    cfgp = d0 / "p.yaml"
    cfgp.write_text("cdp_url: http://127.0.0.1:9\nitems: [{id: 1}]\ncheckout: {payment_type: pixivcoban}\n",
                    encoding="utf-8")
    old = (PS.connect, PS.TRANSPORT, BT.TEMPLATE_FILE, sys.argv)
    BT.TEMPLATE_FILE = d0 / "order-template.json"
    out = []
    try:
        for _ in range(2):
            m = MockBooth()
            m.polls = 99
            pw, br = await _browser(m.handle)
            ctx = await br.new_context()
            await ctx.route("**/*", m.handle)

            async def fake_connect(_, br=br, ctx=ctx):
                return SimpleNamespace(stop=lambda: asyncio.sleep(0)), br, ctx
            PS.connect = fake_connect
            PS.TRANSPORT = transport_for(m)
            sys.argv = ["probe_shipping.py", str(ITEM), "--config", str(cfgp)]
            try:
                await PS.main()
            finally:
                await br.close()
                await pw.stop()
            out.append((BT.TEMPLATE_FILE.exists(), m.created, not m.cart))
    finally:
        PS.connect, PS.TRANSPORT, BT.TEMPLATE_FILE, sys.argv = old
    rows = sorted((common.LOG_DIR).glob("shipping-*.json"))[-1]
    last = json.loads(rows.read_text(encoding="utf-8"))["rows"][0]
    ok = (all(x[0] and x[1] == 0 and x[2] for x in out) and last.get("template_ok") is True
          and last.get("shipping") == SHIPPING)
    print("shipping template", out, last.get("template"), last.get("shipping"))
    return ok, out


def amount_verdict_unit() -> bool:
    import probe_amount as PA
    V = PA.amount_verdict
    return (V(1500, 1600, [], True)[0] == "rejected" and V(1500, 1500, [1500])[0] == "control"
            and V(1500, 1500, [], True)[0] == "control_fail"
            and V(1500, 1600, [1500])[0] == "recomputed" and V(1500, 1600, [1600, 1600])[0] == "trusted"
            and V(1500, 1600, [1500, 1600])[0] == "unclear"
            and V(None, 1600, [1600])[0] == "unclear" and V(1500, 1600, [])[0] == "unclear")


def coban_auth_unit() -> bool:
    """coban 授权：users/me 状态码判定；auth-checks.jsonl 算授权保持时长（只算真的过期了的段）。"""
    V = botmod.coban_auth_verdict
    rows = [{"ts": 0, "coban": True}, {"ts": 3600, "coban": True}, {"ts": 7200, "coban": False},
            {"ts": 8000, "coban": True}, {"ts": 9000, "coban": None}, {"ts": 30000, "coban": True}]
    return (V(200)[0] is True and V(401)[0] is False and V(403)[0] is False and V(0)[0] is None and V(500)[0] is None
            and botmod.auth_lifetimes(rows, "coban") == [1.0])


def timeline_resave_unit() -> bool:
    """支付结果出来后补记一步再保存：覆盖同一个时间线文件，不另开新文件。"""
    from booth.timeline import Timeline
    tl = Timeline("unit:resave")
    tl.mark("a", quiet=True)
    n1 = tl.save()
    tl.mark("支付完成（BOOTH 订单确认）", quiet=True)
    n2 = tl.save()
    p = common.LOG_DIR / n1
    ok = n1 == n2 and "支付完成" in p.read_text(encoding="utf-8")
    p.unlink(missing_ok=True)
    return ok


def race_unit() -> bool:
    """L9 归属实验的结论：回到购物车 = 后付款的被作废；到订单页 = 可能超卖。"""
    import probe_lab as PL
    return ("被作废" in PL.race_verdict("booth.pm/cart", "failure") and "超卖" in PL.race_verdict("accounts.booth.pm/orders", None)
            and "没看到明确结果" in PL.race_verdict(None, None))


def release_group_unit() -> bool:
    """放货报告：交替用不同结算路线时按路线分开汇总。"""
    import release_report as RR
    mk = lambda route, ms: {"name": "x", "route": route + "；支付=ucc；商品 [1]", "last_step": "令牌", "last_margin": 10,  # noqa: E731
                            "milestones": [("发现有货", ms, "s"), ("可以提交（并行步骤都完成）", ms + 900, "s")]}
    rs = [mk("HTTP 结算：a", 100), mk("HTTP 结算：a", 200), mk("浏览器结算：提前取确认页 @30/90ms", 150),
          mk("浏览器结算：提前取确认页 @30/90ms", 160)]
    L = []
    for r in rs:
        r.setdefault("release", None)
    L = RR.report(rs)
    return (any("汇总：HTTP 结算：a" in x for x in L) and any("汇总：浏览器结算" in x for x in L)
            and any(x.startswith("===== 汇总（多次放货）") for x in L))


def release_item_unit() -> bool:
    """放货报告：知道商品 ID 时只认这个商品的 /variations 保存（别的商品的写请求不算）；算出最后完成的并行步骤。"""
    import release_report as RR
    from booth.timeline import Timeline
    tl = Timeline("buy:t")
    t0p, t0w = tl.t0_perf, tl.t0_wall
    tl.mark("结算路线", "HTTP 结算：x；支付=ucc；商品 [42]", at=t0p, quiet=True)
    tl.mark("发现有货（起点）", at=t0p, quiet=True)
    tl.mark("购物车检查/清理", at=t0p + 0.30, quiet=True)
    tl.mark("确认页数据 step3（HTTP）", at=t0p + 0.60, quiet=True)
    tl.mark("reCAPTCHA 令牌（浏览器，并行）", at=t0p + 0.80, quiet=True)
    tl.mark("支付完成（BOOTH 订单确认）", at=t0p + 9.0, quiet=True)
    d = tl.as_dict()
    W = lambda path, dt: {"kind": "write", "method": "POST", "host": "manage.booth.pm", "path": path,   # noqa: E731
                          "sent": t0w + dt - 0.1, "head": t0w + dt, "status": 200}
    writes = [W("/items/42", -0.40), W("/items/42/variations", -0.30), W("/items/7/variations", -0.05)]
    r = RR.analyze(writes, d)
    ms = dict((n, x) for n, x, _ in r["milestones"])
    L = RR.report([r, r])
    return (r["release"]["path"] == "/items/42/variations" and r["last_step"] == "令牌" and r["last_margin"] == 200
            and abs(ms["可以提交（并行步骤都完成）"] - 1100) <= 2 and abs(ms["支付完成（订单确认）"] - 9300) <= 2
            and any("实际结算路线：HTTP 结算" in x for x in L) and any("{'令牌': 2}" in x for x in L)
            and RR.timeline_items(d["marks"]) == [42])


async def main() -> None:
    import tempfile
    import booth.template as BT
    BT.TEMPLATE_FILE = Path(tempfile.mkdtemp()) / "order-template.json"   # 不读本机真实保存的模板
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

    m = MockBooth(leftover=True)
    st = await run_case("ucc（隐藏单选框）+ 预热读取地址", m, payment_type="ucc", warmup_item=WARM_ITEM)
    checks.append(("ucc 隐藏单选框不再报错（预热 + standard）", st == READY))

    # ------------------------------------------------------------ HTTP 引擎
    H = {"engine": "http", "route": "direct_step3", "cart_via": "auto"}   # auto：先试 HTTP 加购

    def posts(m, frag):
        return sum(x.startswith("POST") and frag in x for x in m.log)

    m = MockBooth()
    st = await run_case("[http] dry-run", m, **H)
    await asyncio.sleep(0)
    checks.append(("[http] dry-run：经店铺域名高频轮询 → HTTP 加购/确认页，未下单",
                   st == READY and m.created == 0 and getattr(m, "shop_polls", 0) >= 3
                   and posts(m, "checkout/step3") >= 1 and m.create_requests == 0))

    m = MockBooth(leftover=True)
    st = await run_case("[http] live + coban + 清理残留", m, dry_run=False, **H)
    cf = getattr(m, "create_forms", [{}])[-1]
    checks.append(("[http] live + coban + 清理残留（令牌来自浏览器起跳页）",
                   st == NEED_COBAN and m.created == 1 and LEFTOVER_VID not in m.cart
                   and cf.get("amount_of_customer_payment") == str(PRICE + SHIPPING) and cf.get("commit") == "确认订单"
                   and any(x.startswith("GET coban.pixiv.net") for x in m.log)
                   and not any("checkout/step1" in x for x in m.log)))

    # ---- coban 付款页（第 4 轮录屏）：过渡页 → /usages → 「支払う」可点 → 点击 → 付款请求 → BOOTH 订单页
    def tl_steps(t_start):
        fs = sorted(common.LOG_DIR.glob("timeline-*buy_*.json"), key=lambda f: f.stat().st_mtime)
        fs = [f for f in fs if f.stat().st_mtime >= t_start]
        if not fs:
            return []
        d = json.loads(fs[-1].read_text(encoding="utf-8"))
        for f in fs:
            f.unlink(missing_ok=True)
        return [(x["step"], x["note"]) for x in d["marks"]]

    def has(steps, key, note=""):
        return any(key in a and note in b for a, b in steps)

    t_s = time.time() - 1
    m = MockBooth()
    st = await run_case("[http] coban：自动点「支払う」", m, dry_run=False, coban_auto_pay=True, watch=6, **H)
    S = tl_steps(t_s)
    print("coban auto steps:", [a for a, _ in S if "coban" in a or "支付" in a])
    checks.append(("[http] coban：在预开的 coban 页打开 → /usages 读到金额 → 「支払う」可点 → 程序只点一次 → 付款请求返回 → 订单页；"
                   "HTTP 提交的「提交发出 / 提交响应」有值、链接里的 token 已打码",
                   st == NEED_COBAN and m.coban_pays == 1 and has(S, "预开的 coban 页") and has(S, "coban 付款页打开")
                   and has(S, "coban「支払う」可点", f"お支払い額 {PRICE + SHIPPING}") and has(S, "程序点了「支払う」")
                   and has(S, "付款请求发出（程序") and has(S, "付款请求返回", "200") and has(S, "支付完成")
                   and m.bot.coban_state.get("me") == 200 and m.bot.coban_state.get("balance") == 5000
                   and m.bot.moments[-1]["create_sent"] is not None and m.bot.moments[-1]["create_commit"] is not None
                   and any("token=TKSE***" in b for _, b in S) and not any("SECRET" in b for _, b in S)))

    t_s = time.time() - 1
    m = MockBooth()
    st = await run_case("[http] coban：默认不自动点", m, dry_run=False, watch=2.5, **H)
    S = tl_steps(t_s)
    checks.append(("[http] coban：默认不点「支払う」，只记下可点的时刻（等你点），超时收尾",
                   st == NEED_COBAN and m.coban_pays == 0 and has(S, "coban「支払う」可点") and has(S, "支付观察结束")))

    t_s = time.time() - 1
    m = MockBooth(coban_amount_delta=50)
    st = await run_case("[http] coban：金额对不上", m, dry_run=False, coban_auto_pay=True, watch=2.5, **H)
    S = tl_steps(t_s)
    checks.append(("[http] coban：付款页金额和确认页对不上 → 不自动点",
                   st == NEED_COBAN and m.coban_pays == 0 and has(S, "coban「支払う」可点", "对不上")))

    t_s = time.time() - 1
    m = MockBooth(coban_login=False)
    botmod.Bot.COBAN_WAIT_S = 4.0            # 预检等你登录 coban 的时间（正式 600 秒）；等不到也继续运行
    st = await run_case("[http] coban：没登录", m, dry_run=False, coban_auto_pay=True, coban_auto_auth=False,
                        watch=2.5, **H)
    S = tl_steps(t_s)
    checks.append(("[http] coban 没登录：预检就报出来；下单后跳 pixiv 登录时单独打点、不会点任何东西",
                   st == NEED_COBAN and m.bot.coban_state.get("me") == 401 and m.coban_pays == 0
                   and has(S, "coban：需要登录")))

    m = MockBooth(coban_out_s=4.0)
    t0, t_s = time.monotonic(), time.time() - 1
    st = await run_case("[http] 启动时 coban 授权失效 → 提醒 + 打开 coban 页 → 登录后自动继续", m, dry_run=False,
                        coban_auto_pay=True, coban_auto_auth=False, watch=2.5, **H)
    S = tl_steps(t_s)
    checks.append(("[http] 预检发现 coban 没登录：打开 coban 页、提醒、等你登录 → 恢复后照常下单，付款页不再跳登录",
                   st == NEED_COBAN and m.created == 1 and m.bot.coban_state.get("me") == 200
                   and time.monotonic() - t0 > 4.0 and not has(S, "coban：需要登录")
                   and m.bot.coban_login_tab is None))
    botmod.Bot.COBAN_WAIT_S = 600.0

    # 第 16 轮：coban 自动授权（按 2026-12-11 抓包的流程：「ログイン」→ 选择账号页（表单）→ 回到 coban）
    m = MockBooth(coban_login=False)
    t_s = time.time() - 1
    st = await run_case("[http] 启动时 coban 授权失效 → 自动授权", m, dry_run=False, coban_auto_pay=True, watch=2.5, **H)
    S = tl_steps(t_s)
    checks.append(("[http] 预检发现 coban 没登录 → 自动点「ログイン」→ 选择账号 → 已登录；不打开提醒页、不点「別のアカウント」；"
                   "付款页不再跳登录",
                   st == NEED_COBAN and m.created == 1 and m.bot.coban_state.get("me") == 200
                   and m.coban_auth_clicks == ["login", "account"] and m.bot.coban_login_tab is None
                   and not has(S, "coban：需要登录") and m.coban_pays == 1))

    seen_notes = []
    orig_notify = botmod.notify

    async def spy_notify(cfg, msg, **k):
        seen_notes.append(msg)
        return await orig_notify(cfg, msg, **k)
    botmod.notify = spy_notify
    old_remind = botmod.Bot.coban_remind_min
    botmod.Bot.coban_remind_min = [0.02]      # 正式 5 / 10 / 13 分钟；这里 1.2 秒
    m = MockBooth()
    try:
        st = await run_case("[http] coban 已锁单但没付款 → 按时提醒", m, dry_run=False, watch=2.5, **H)
    finally:
        botmod.notify = orig_notify
        botmod.Bot.coban_remind_min = old_remind
    checks.append(("[http] coban 已锁单：推送写「已锁单、15 分钟内付款」；没付款时按时再提醒（不自动点）",
                   st == NEED_COBAN and m.coban_pays == 0 and any("已锁单" in x for x in seen_notes)
                   and any("⏰" in x and "coban 还没付款" in x for x in seen_notes)))

    m = MockBooth(coban_drop_on_create=True)
    t_s = time.time() - 1
    st = await run_case("[http] 下单时 coban 授权刚好过期 → 付款页上自动授权", m, dry_run=False, coban_auto_pay=True,
                        watch=4.0, **H)
    S = tl_steps(t_s)
    checks.append(("[http] 付款页 /clearance 显示「ログイン」→ 自动授权 → 回到付款单 → 金额核对通过后（auto_pay）点「支払う」",
                   st == NEED_COBAN and has(S, "coban：需要登录") and has(S, "coban：自动授权完成")
                   and m.coban_auth_clicks == ["login", "account"] and m.coban_pays == 1))

    # 第 18 轮：选完账号后 pixiv 插一页「セキュリティ確認」→ 只点「スキップ」，不点パスキー / 2 段階認証设置
    m = MockBooth(coban_drop_on_create=True, pixiv_security="skip")
    t_s = time.time() - 1
    st = await run_case("[http] 付款页授权时 pixiv 弹出安全确认页 → 点スキップ", m, dry_run=False, coban_auto_pay=True,
                        watch=5.0, **H)
    S = tl_steps(t_s)
    checks.append(("[http] pixiv 安全确认页（推荐パスキー）：只点「スキップ」→ 授权完成 → 回到付款单付款；设置按钮一次没点",
                   st == NEED_COBAN and has(S, "coban：自动授权完成")
                   and m.coban_auth_clicks == ["login", "account", "skip"] and m.coban_pays == 1))

    from booth.coban_auth import coban_auto_auth as _caa
    m = MockBooth(coban_login=False, pixiv_security="noskip")
    r_ns = None
    pw_ns, br_ns = await _browser(m.handle)
    try:
        cx = await br_ns.new_context()
        await cx.route("**/*", m.handle)
        pg = await cx.new_page()
        await pg.goto("https://coban.pixiv.net/", wait_until="domcontentloaded")
        r_ns = await _caa(pg, timeout=20)
    except Exception as e:
        print("noskip case error", repr(e))
    finally:
        await br_ns.close()
        await pw_ns.stop()
    print("noskip:", r_ns and r_ns.get("why"), m.coban_auth_clicks)
    checks.append(("[unit] 安全确认页没有跳过按钮：不乱点（パスキー / 设置都不点），约 12 秒后交回、原因写明「安全确认页」",
                   bool(r_ns) and not r_ns.get("ok") and "安全确认页" in str(r_ns.get("why"))
                   and "security-setup" not in m.coban_auth_clicks and r_ns.get("ms", 99999) < 16000))

    m = MockBooth(coban_login=False, pixiv_pw=True)
    botmod.Bot.COBAN_WAIT_S = 3.0
    t_s = time.time() - 1
    st = await run_case("[http] coban 授权失效 + pixiv 也要输密码 → 不输密码，改为提醒", m, dry_run=False,
                        coban_auto_pay=True, watch=2.5, **H)
    botmod.Bot.COBAN_WAIT_S = 600.0
    S = tl_steps(t_s)
    checks.append(("[http] pixiv 要输密码：自动授权停下（不输密码）→ 照旧提醒你登录；没有付款",
                   m.bot.coban_state.get("me") == 401 and m.coban_pays == 0
                   and m.coban_auth_clicks and set(m.coban_auth_clicks) == {"login"}
                   and has(S, "coban：需要登录")))

    m = MockBooth(signed_out_s=4.0)
    t0 = time.monotonic()
    st = await run_case("[http] 启动时 BOOTH 没登录 → 提醒 + 打开登录页 → 登录后自动继续", m, dry_run=False, **H)
    checks.append(("[http] 预检发现 BOOTH 没登录：打开登录页、提醒，等你登录（每 3 秒查一次）→ 恢复后照常下单",
                   st == NEED_COBAN and m.created == 1 and time.monotonic() - t0 > 4.0))

    m = MockBooth(checkout_signin=True)
    t0 = time.monotonic()
    st = await run_case("[http] 下单时结算跳到 Sign in → 马上识别", m, dry_run=False, settle=0.5, **H)
    took = time.monotonic() - t0
    print("signin took", round(took, 1))
    checks.append(("[http] 下单时结算页跳到 /users/sign_in（pixiv 授权过期）→ 立刻判为「需要重新登录」、不提交、不等 6 秒重试",
                   st == NEED_LOGIN and m.created == 0 and took < 12))

    m = MockBooth(checkout_signin=True, http_write_cf=True)      # 结算域名 HTTP 被拦 → 浏览器快速路线
    st = await run_case("[混合] 浏览器快速路线：确认页是 Sign in 页 → 马上识别", m, dry_run=False, fast_create=True,
                        settle=0.5, **H)
    checks.append(("[混合] 浏览器快速路线拿到的「确认页」其实是 Sign in 页 → 判为需要重新登录（不再退回普通路线白等）",
                   st == NEED_LOGIN and m.created == 0))

    m = MockBooth(http_write_cf=True, add_resp_delay=2.5, step3_stall_n=1)
    st = await run_case("[混合] 加购响应慢 / 确认页卡住 → 1.5 秒处理", m, dry_run=False, fast_create=True, **H)
    mo = m.bot.moments[-1] if m.bot.moments else {}
    r = m.bot.results[-1] if m.bot.results else None
    print("hedge moments", mo, "adds", m.adds, "step3", m.step3_requests, r and r.amount)
    checks.append(("[混合] 加购已生效但响应卡住：1.5 秒后读购物车看到已加入 → 不等响应直接继续（不重发加购）；"
                   "确认页卡住：1.5 秒后再发一个、先回来的用；金额正常（1 件）、只下单一次",
                   st == NEED_COBAN and m.created == 1 and m.adds == 1 and m.log.count("STEP3-STALL") == 1
                   and m.step3_requests >= 2 and (mo.get("cart_done") or 9999) < 2300 and r and r.amount == PRICE + SHIPPING))

    m = MockBooth(http_write_cf=True, add_stall_n=1)
    st = await run_case("[混合] 加购卡住（还没生效）→ 不重发", m, dry_run=False, fast_create=True, **H)
    r = m.bot.results[-1] if m.bot.results else None
    checks.append(("[混合] 加购卡住、服务器还没处理：读购物车看不到就继续等原来的请求，不重发加购 → 购物车 1 件、金额正常",
                   st == NEED_COBAN and m.created == 1 and m.adds == 1 and r and r.amount == PRICE + SHIPPING))

    t_s = time.time() - 1
    m = MockBooth(coban_blank_n=1)
    st = await run_case("[http] coban：付款页白屏 → 刷新一次", m, dry_run=False, coban_auto_pay=True, watch=5,
                        coban_stuck_seconds=1.0, **H)          # 默认 3 秒；测试里缩短
    S = tl_steps(t_s)
    checks.append(("[http] coban 付款页白屏（没有按钮）→ 停够时间刷新一次 → 按钮出来 → 只付一次；订单只提交一次",
                   st == NEED_COBAN and m.log.count("COBAN-BLANK") == 1 and m.coban_usage_loads == 2
                   and has(S, "coban：页面卡住，刷新一次", "usages") and m.coban_pays == 1 and m.created == 1))


    m = MockBooth(cf_once=True)
    st = await run_case("[http] 加购被 Cloudflare 拦截 → 浏览器兜底", m, dry_run=False, **H)
    checks.append(("[http] 加购被 Cloudflare 拦截 → 浏览器兜底", st == NEED_COBAN and m.created == 1
                   and m.bot.caps["cart"] is False))

    m = MockBooth(lp_challenge=True)
    st = await run_case("[http] 结算域名拦截 HTTP → 浏览器结算", m, dry_run=False, **H)
    checks.append(("[http] 结算域名拦截 HTTP → 浏览器结算（skip_step2）", st == NEED_COBAN and m.created == 1
                   and m.bot.caps["checkout"] is False and any("checkout/step1" in x for x in m.log)))

    m = MockBooth(leftover=True, sticky_leftover=True)
    st = await run_case("[http] 残留无法移除 → 中止", m, dry_run=False, **H)
    checks.append(("[http] 残留无法移除 → 中止", st == ABORTED and m.created == 0 and m.create_requests == 0))

    m = MockBooth(create_reject=1)
    st = await run_case("[http] create 被拒绝（未成交）→ 浏览器再试一次", m, dry_run=False, **H)
    checks.append(("[http] create 被拒绝（未成交）→ 浏览器再试一次",
                   st == NEED_COBAN and m.created == 1 and m.create_requests == 2))

    m = MockBooth(create_500=True)
    st = await run_case("[http] create 结果不明确 → 不重试", m, dry_run=False, **H)
    checks.append(("[http] create 结果不明确（500）→ 不重试，交给人工", st == NEED_HUMAN and m.create_requests == 1))

    m = MockBooth(two_vars=True)
    items = [common.ItemCfg(id=ITEM, variation_ids=[VID]), common.ItemCfg(id=ITEM, variation_ids=[VID2])]
    seen.clear()
    orig_h = m.handle

    async def spy_handle2(route, request):
        if request.url.endswith("/checkout/create"):
            seen.update(m.cart)
        return await orig_h(route, request)
    m.handle = spy_handle2
    st = await run_case("[http] buy: all", m, items=items, dry_run=False, **H)
    checks.append(("[http] buy: all（同一商品两个购买项，一次结算）",
                   st == NEED_COBAN and m.created == 1 and seen == {VID: 1, VID2: 1}))

    m = MockBooth(available_after=0)
    st = await run_case("[http] 演练 --drill 1.5", m, drill=1.5, warmup_item=WARM_ITEM, **H)
    rep = "\n".join(m.bot.reports)
    checks.append(("[http] 演练：解锁后才触发、链路表完整、演练后移出购物车、预热演练",
                   st == READY and m.created == 0 and not m.cart and m.elapsed >= 1.5
                   and "模拟开售" in rep and "reCAPTCHA 令牌" in rep and "确认页数据" in rep
                   and len(m.bot.reports) == 2))

    # ------------------------------------------------------------ 混合模式（真实环境：HTTP 写请求被拦截）
    m = MockBooth(http_write_cf=True, leftover=True)
    st = await run_case("[混合] HTTP 监控 + 浏览器加购/快速结算", m, dry_run=False, fast_create=True, **H)
    rep = "\n".join(m.bot.reports)
    checks.append(("[混合] HTTP 监控 + 浏览器加购（预开店铺页）+ 起跳页快速结算",
                   st == NEED_COBAN and m.created == 1 and LEFTOVER_VID not in m.cart
                   and m.bot.caps["cart"] is False and m.bot.caps["checkout"] is False
                   and not any("checkout/step1" in x for x in m.log) and "确认页数据 ∥ 令牌" in rep
                   and not any(x.startswith("HTTP-CF") and "/cart" in x and "PUT" not in x for x in m.log)))

    # Playwright 的 route 不拦截重定向后的请求（create 302 → payment.pixiv.net），所以流程测试里把
    # 「点 pixiv 支付确认」换成桩，只验证调用和锁单后的处理；点击本身在下面的单元测试里用模拟页面测
    import booth.checkout as ck
    real_confirm = ck.confirm_pixiv_payment
    calls = []

    async def stub_confirm(page, *a, **k):
        calls.append(page.url)
        return "locked", "（测试桩）已进入 3D 验证页"
    ck.confirm_pixiv_payment = stub_confirm
    try:
        m = MockBooth(http_write_cf=True, card=True)
        st = await run_case("[混合] 银行卡：自动点击 pixiv 支付确认 → 锁单", m, dry_run=False, payment_type="ucc",
                            fast_create=True, **H)
        r = m.bot.results[-1] if m.bot.results else None
        checks.append(("[混合] 银行卡：提交订单 → 自动点 pixiv 支付确认 → 已锁单（LOCKED）",
                       st == LOCKED and m.created == 1 and len(calls) == 1 and r and "pay_confirm_ms" in (r.timings or {})))

        calls.clear()
        m = MockBooth(http_write_cf=True, card=True, create_500_n=1)
        st = await run_case("[混合] 银行卡：提交后错误页（纸片人）→ 未锁单可重试", m, dry_run=False, payment_type="ucc",
                            fast_create=True, **H)
        rep = "\n".join(m.bot.reports)
        checks.append(("[混合] 银行卡：提交后遇到错误页 → 自动重走结算 → 锁单",
                       st == LOCKED and m.create_requests == 2 and m.created == 1 and "重试结算" in rep))

        m = MockBooth(http_write_cf=True, create_500_n=1)
        st = await run_case("[混合] coban：提交后错误页 → 不重试", m, dry_run=False, fast_create=True, **H)
        checks.append(("[混合] coban：提交后结果不明确 → 不自动重试（交给人工）",
                       st == NEED_HUMAN and m.create_requests == 1))
    finally:
        ck.confirm_pixiv_payment = real_confirm
    checks.append(("pixiv 支付确认页：等按钮可用后只点一次 → 进入 3D 验证 = 锁单", await pay_confirm_unit()))
    checks.append(("pixiv 支付确认页：第一次是错误页（按钮没出来）→ 刷新 → 点一次 → 锁单", await pay_confirm_unit(1)))
    T = PRICE + SHIPPING
    checks.append(("pixiv 支付页金额核对：页面金额 = 确认页金额 → ✔，照常点击；同时找到「取消」链接",
                   await pay_confirm_unit(expected=T, info_check=lambda i: i.get("verdict") == "ok" and i.get("hit")
                                          and any("advancedCheckout/cancel" in c.get("path", "") for c in i.get("cancel", [])))))
    checks.append(("pixiv 支付页金额核对：对不上 + stop → 不点击",
                   await pay_confirm_unit(expected=T + 1, check="stop", want="mismatch")))
    checks.append(("pixiv 支付页金额核对：对不上 + warn（默认）→ 只提醒，照常点击",
                   await pay_confirm_unit(expected=T + 1, check="warn",
                                          info_check=lambda i: i.get("verdict") == "mismatch")))
    checks.append(("pixiv 支付页：试验模式 no_click → 停在按钮可点，不点击（不会触发 3D 验证）",
                   await pay_confirm_unit(expected=T, no_click=True, want="ready")))
    from booth.checkout import pay_amount_verdict
    checks.append(("pixiv 支付页金额核对：读不到金额 → unknown（照常点）",
                   pay_amount_verdict({"amounts": []}, 1000)[0] == "unknown"
                   and pay_amount_verdict({"amounts": [1000], "hit": True}, 1000)[0] == "ok"
                   and pay_amount_verdict({"amounts": [999]}, 1000)[0] == "mismatch"))
    checks.append(("pixiv 支付确认页（实验 pay_click: mouse）：直接鼠标点击按钮中心 → 只点一次 → 锁单",
                   await pay_confirm_unit(0, "mouse")))
    eo, note = await early_order_unit()
    print("early_order_unit:", note)
    checks.append(("提前确认：按返回先后核对（后发先到的能用结果立即采用）、第一个金额对不上不误判、已有结果不再多发", eo))
    checks.append(("保活安排：开售前 2 秒补一次、开售前 0.5 秒 ~ 开售后 8 秒不发、没有计划时刻/演练照常", ka_delay_unit()))
    checks.append(("保活发现 ≥2 个标签页同时新建连接 → 记为「所有连接同时重建」（代理 / 网络断连接）", reconnect_unit()))
    checks.append(("放货报告：以发现前最后一个已响应的卖家写请求为起点、算出各段耗时和商品接口滞后", release_report_unit()))
    checks.append(("L9 取消后：之前一直有货 → 写「取消操作后首次查询仍有货」，真没货过才写「恢复」", restore_wording_unit()))
    checks.append(("出口 IP：同 IP / 同网段不同 IP / 不同 三种分开；打码后仍能分辨是否同一个", egress_unit()))
    checks.append(("轮询网络错误聚成卡顿，两条连接同时出错单独计数", stall_unit()))
    checks.append(("时间线写实际结算路线（HTTP 结算时提前取确认页不参与）", route_unit()))
    checks.append(("备用令牌：只用一次、超过 100 秒不用、被拒后停用", premint_unit()))
    checks.append(("滚动备用令牌：取走时清掉起跳页那份并马上补；浏览器路线用掉时不重复清；太旧的不用但照样补", premint_roll_unit()))
    checks.append(("开售当天安排：各时段齐全；lead 太短 / 窗口太短 / 没写 end 会提醒", schedule_unit()))
    checks.append(("运费体检：一致 → 统一运费；不一致 → 按最高运费定上限", shipping_unit()))
    checks.append(("线路体检：多出口 IP / 固定 IP 判断，IP 打码", egress_summary_unit()))
    checks.append(("coban：付款页判断（等待/可点/金额不符/余额不够/读不到）、余额解析、token 打码、程序/人/支付分段", coban_units()))
    checks.append(("结算登录页（/users/sign_in、pixiv 授权、账号选择）都识别为「需要重新登录」", signin_classify_unit()))
    checks.append(("coban 看门狗：过渡页 / 付款页卡住超时刷新一次（默认 3 秒）；每步一次；点过 / 可点后不刷新", coban_watchdog_unit()))
    checks.append(("一键测试套件：命令顺序 / normal 当对照 / L7 不逐笔询问；报告摘取；短时加密被限流立即停", await suite_units()))
    checks.append(("第 21 轮：模板字段替换 / 卖完后继续盯的节奏 / 加购次数上限 / 状态栏", round21_units()))
    checks.append(("第 21 轮菜单：开售时间解析 / 配置保存（程序读得懂）/ 新的在前 / 全局推送设置", menu_units()))
    checks.append(("第 22 轮：时区填错的防护（本机 / 日本时间、明天、窗口内）、旧 idle 60→10、窗口已结束的警告、成交后自动存模板",
                   await asyncio.to_thread(round22_units)))
    checks.append(("第 23 轮：1 件商品按 max_rps 查、从说明里猜运费、余额日志不带用户 ID、模板跨店核对", round23_units()))
    checks.append(("第 24 轮：模板按实体 / 数字分开存、旧格式兼容、数字运费 0、coban 上次授权时刻、开售安排", round24_units()))
    checks.append(("第 25 轮：多个购买项必须选（备选 / 0 = 任意；只有一个不问）、ID 变了按名字找回、预检刚开的页面不刷新、已过的时刻",
                   await asyncio.to_thread(round25_units)))
    for mode, name in (("ok", "清掉 coban 自己的 Cookie → 自动授权（真实点击）→ 新登录；pixiv 的 Cookie 不动"),
                       ("pw", "pixiv 也要密码 → 不输密码，把原来的 coban Cookie 放回，仍是登录的"),
                       ("fresh", "20 分钟内授权过 → 不刷新")):
        okr, _ = await coban_refresh_case(mode)
        checks.append((f"第 24 轮 coban 开售前刷新：{name}", okr))
    oks, _ = await coban_short_case()
    checks.append(("第 26 轮：coban 余额不够照样锁单；付款页认出「足りません / チャージする」→ 提醒充值，不刷新、不点充值、不付款；"
                   "第 27 轮：打印并推送付款页链接（/usages，不推 clearance token）", oks))
    for name, okx in await bot_spec_cases():
        checks.append((name, okx))
    checks.append(("推送（Server酱³）：发出不阻塞；发现有货后的关键窗口里不急的推送排队、已锁单马上发；客户端复用", await notify_units()))
    checks.append(("节点测速：评分、汇总、排行（每个节点取最近 3 次的中位数、推荐第一名；结算域名 403 不扣分）", node_units()))
    checks.append(("coban 授权：状态码判定 + 从检查记录估算授权保持时长", coban_auth_unit()))
    checks.append(("运费估错实验：金额判定（付款页是正确金额 / 提交的金额 / 看不出来）", amount_verdict_unit()))
    okc, _ = await node_chain_case()
    checks.append(("node_test G 结算链路：加购 → 确认页 → 移出（不下单，结束时购物车为空）", okc))
    okst, _ = await shipping_template_case()
    checks.append(("工具「测运费 + 核对订单模板」：不下单、购物车清空；没有模板时保存，第二次核对一致", okst))
    ok7, _ = await lab_l7_coban_case()
    checks.append(("probe_lab L7 + coban：提交到 coban「支払う」可点（normal / 预算字段各一次），金额核对通过，不付款", ok7))
    ok10, _ = await lab_stages_case()
    checks.append(("probe_lab L10 单段计时：各段分开计时、报告关键路径估算；不下单、结束时购物车为空", ok10))
    o1 = await amount_probe_case(recompute=False)
    checks.append(("运费估错实验（服务器照抄提交金额）：判为 trusted，付款页金额不对 → 不问要不要付、不点支払う、带回 coban 首页",
                   o1.get("verdict") == "trusted" and o1.get("S") == o1.get("A", 0) + 100 and o1["_pays"] == 0
                   and o1["_asks"] == 1 and o1["_created"] == 1 and "coban 首页" in (o1.get("cleanup") or "")
                   and (o1.get("coban_reps") or {}).get("p50", {}).get("goto") is not None))
    o3 = await amount_probe_case(recompute=False, delta=100, bounce=True)
    checks.append(("运费估错实验（真实行为：金额不对 → 退回购物车）：判为 rejected，没有订单，测试商品从购物车移出",
                   o3.get("verdict") == "rejected" and o3.get("bounced") and o3["_created"] == 0 and o3["_pays"] == 0
                   and not o3["_cart"] and "没有付款单" in (o3.get("cleanup") or "")))
    o4 = await amount_probe_case(recompute=False, delta=0, bounce=True)
    checks.append(("运费估错实验对照组（delta 0）：正常到 coban 付款页、判为 control，不付款",
                   o4.get("verdict") == "control" and o4["_created"] == 1 and o4["_pays"] == 0))
    o5 = await amount_probe_case(recompute=False, delta=0, bounce=True, coban_login=False, coban_balance=500)
    print("o5", o5.get("coban_pre"), o5.get("coban_wait"))
    checks.append(("金额实验 + coban 授权失效 + 余额不够（第 16 轮你遇到的情况）：提交前自动授权；付款页没有「支払う」时 2 秒就不等了，"
                   "金额照样从接口读到 → control，不付款",
                   o5.get("verdict") == "control" and o5["_auth"] == ["login", "account"]
                   and (o5.get("coban_pre") or {}).get("balance") == 500
                   and "余额" in ((o5.get("coban_wait") or {}).get("why") or "") and o5["_pays"] == 0))
    o6 = await amount_probe_case(recompute=False, delta=0, bounce=True, coban_drop_on_create=True)
    checks.append(("金额实验：提交后付款页才要求登录 → 付款页上自动授权，回到付款单读金额 → control，不付款",
                   o6.get("verdict") == "control" and "auth" in (o6.get("coban_wait") or {}) and o6["_pays"] == 0))
    o2 = await amount_probe_case(recompute=True)
    checks.append(("运费估错实验（服务器重新算金额）：判为 recomputed；--allow-pay 时只问你、程序自己不点（模拟你输入回车但没点 → 没有付款）",
                   o2.get("verdict") == "recomputed" and o2["_pays"] == 0 and o2["_asks"] == 2
                   and o2.get("shown") and o2["shown"][0] == o2.get("A")))
    checks.append(("时间线补记支付结果后覆盖同一个文件", timeline_resave_unit()))
    checks.append(("放货报告：只认同一商品的 /variations 保存；最后完成的并行步骤；支付完成节点", release_item_unit()))
    checks.append(("L9 归属实验：按最后停留的页面给出结论（作废 / 可能超卖 / 不明确）", race_unit()))
    checks.append(("放货报告：交替用不同结算路线时按路线分开汇总", release_group_unit()))

    m = MockBooth(http_write_cf=True, step3_500_n=2)
    st = await run_case("[混合] 确认页两次 500 → 页面内重试", m, dry_run=False, fast_create=True, **H)
    checks.append(("[混合] 确认页数据两次 500（错误页）→ 页面内自动重试 → 下单",
                   st == NEED_COBAN and m.created == 1 and m.log.count("STEP3-500") == 2))

    m = MockBooth(http_write_cf=True, cart_abort_n=3)
    st = await run_case("[混合] 加购网络中断 3 次 → 重试", m, dry_run=False, fast_create=True, **H)
    checks.append(("[混合] 浏览器加购网络中断 3 次 → 自动重试 → 下单",
                   st == NEED_COBAN and m.created == 1 and m.log.count("CART-ABORT") == 3))

    m = MockBooth(mon_503=True)
    st = await run_case("[http] 监控遇到 503 → 不降频", m, dry_run=False, **H)
    checks.append(("[http] 监控遇到 503（服务器繁忙）→ 不当作限流、不降频，照常发现并下单",
                   st == NEED_COBAN and m.created == 1 and m.bot.hmon.stats["limited"] == 0))

    m = MockBooth(unpublished_polls=4, available_after=0)
    st = await run_case("[http] 预检时商品 404（未公开）→ 公开后下单", m, dry_run=False, **H)
    checks.append(("[http] 预检时商品还没公开（404）→ 继续监控 → 公开后立即下单", st == NEED_COBAN and m.created == 1))

    m = MockBooth()
    items = [common.ItemCfg(id=ITEM, variation_ids=[VID]), common.ItemCfg(id=ITEM, variation_ids=[424242])]
    st = await run_case("[http] 配置了不存在的购买项 → 跳过，不会一直等", m, items=items, dry_run=False, **H)
    checks.append(("[http] 配置了不存在的购买项 → 跳过，不会一直等", st == NEED_COBAN and m.created == 1))

    # ------------------------------------------------------------ 第三轮：购物车核对 / 提交等待 / 跳过 step3
    D = {"engine": "http", "route": "direct_step3", "fast_create": True, "dry_run": False}   # 默认：浏览器加购

    m = MockBooth(http_write_cf=True)
    st = await run_case("[默认] 浏览器加购 + 按需同步 Cookie", m, **D)
    rep = "\n".join(m.bot.reports)
    checks.append(("[默认] 浏览器加购（不做 HTTP 写测试）+ 加购后不逐件同步 Cookie",
                   st == NEED_COBAN and m.created == 1 and m.bot.caps["cart"] is False
                   and not any(x.startswith("HTTP-CF") and "/cart" in x for x in m.log)
                   and len(m.bot.cookie_syncs) == 0
                   and m.bot.moments and m.bot.moments[-1]["create_sent"] is not None))

    m = MockBooth(http_write_cf=True, two_vars=True)
    items = [common.ItemCfg(id=ITEM, variation_ids=[VID]), common.ItemCfg(id=ITEM, variation_ids=[VID2])]
    st = await run_case("[默认] 同店铺两件 → 一次结算，Cookie 同步 0 次", m, items=items, **D)
    checks.append(("[默认] 同店铺多件：一次结算，不拆单，Cookie 同步 0 次",
                   st == NEED_COBAN and m.created == 1 and m.create_requests == 1 and len(m.bot.cookie_syncs) == 0))

    m = MockBooth()
    st = await run_case("[默认] 浏览器加购 → HTTP 结算：只同步 1 次 Cookie", m, engine="http", route="direct_step3",
                        dry_run=False)
    checks.append(("[默认] 浏览器加购后走 HTTP 结算：结算前同步 1 次 Cookie（计时）",
                   st == NEED_COBAN and m.created == 1 and len(m.bot.cookie_syncs) == 1))

    m = MockBooth(http_write_cf=True)
    st = await run_case("[旧行为] 每件加购后同步 Cookie", m, legacy_cookie_sync=True, **D)
    checks.append(("[对照] legacy_cookie_sync：每件加购后同步一次（计次）", st == NEED_COBAN
                   and len(m.bot.cookie_syncs) == 1))

    # ------------------------------------------------------------ 提前取确认页（early_confirm_ms，默认关闭）
    m = MockBooth(http_write_cf=True, add_resp_delay=0.25)
    st = await run_case("[提前取确认页] 加购已生效、响应慢 → 命中", m, early_confirm_ms=[30.0, 90.0], **D)
    r = m.bot.results[-1] if m.bot.results else None
    checks.append(("提前取确认页：加购响应慢时提前取到的确认页直接用（命中@30ms，确认页只取 2 次 = 两次提前请求，"
                   "不再补取），正常下单一次",
                   st == NEED_COBAN and m.created == 1 and m.create_requests == 1
                   and "命中@30" in str((r.timings or {}).get("early")) and m.step3_requests == 2))

    m = MockBooth(add_resp_delay=0.25)
    st = await run_case("[结算路线] http_step3: false → HTTP 可用也走浏览器提前取确认页", m,
                        early_confirm_ms=[30.0, 90.0], http_step3=False, **D)
    r = m.bot.results[-1] if m.bot.results else None
    checks.append(("结算路线：http_step3: false（--route early）时 HTTP 结算可用也改走浏览器提前取确认页，命中并只下单一次",
                   st == NEED_COBAN and m.created == 1 and "命中@30" in str((r.timings or {}).get("early"))))

    m = MockBooth(http_write_cf=True, add_commit_delay=0.25)
    st = await run_case("[提前取确认页] 加购还没生效 → 未命中，加购后正常取", m, early_confirm_ms=[30.0, 90.0], **D)
    r = m.bot.results[-1] if m.bot.results else None
    checks.append(("提前取确认页：加购还没生效时（确认页跳回购物车）不当作售罄，加购完成后正常取确认页并下单一次",
                   st == NEED_COBAN and m.created == 1 and m.create_requests == 1
                   and "未命中" in str((r.timings or {}).get("early"))))

    m = MockBooth(http_write_cf=True)
    st = await run_case("[提前取确认页] 加购很快 → 一次都不发", m, early_confirm_ms=[30.0, 90.0], **D)
    checks.append(("提前取确认页：加购在 30ms 内完成时一次提前请求都不发（不增加请求）",
                   st == NEED_COBAN and m.created == 1 and m.step3_requests == 1))

    m = MockBooth(http_write_cf=True, add_resp_delay=0.25)
    st = await run_case("[提前取确认页] 关闭（off）", m, early_confirm_ms=common.parse_ms_list("off"), **D)
    r = m.bot.results[-1] if m.bot.results else None
    checks.append(("提前取确认页：写 off 时完全不启用", st == NEED_COBAN and m.step3_requests == 1
                   and not (r.timings or {}).get("early")))
    import tempfile
    tdir = Path(tempfile.mkdtemp())
    vals = {}
    for k, line in (("missing", ""), ("empty", "  early_confirm_ms: []\n"), ("off", "  early_confirm_ms: off\n"),
                    ("custom", "  early_confirm_ms: [40]\n")):
        f = tdir / f"{k}.yaml"
        f.write_text("items:\n  - id: 1\ncheckout:\n  payment_type: ucc\n" + line, encoding="utf-8")
        vals[k] = common.load_config(str(f)).early_confirm_ms
    checks.append(("early_confirm_ms 默认：不写 / [] = [30, 90]；off = 关闭；[40] = [40]",
                   vals == {"missing": [30.0, 90.0], "empty": [30.0, 90.0], "off": [], "custom": [40.0]}))

    m = MockBooth(http_write_cf=True)
    st = await run_case("[对话记录] 预检 + 下单期间记录浏览器请求", m, netlog=True, **D)
    files = sorted(common.LOG_DIR.glob("netlog-buy_*.jsonl"), key=lambda p: p.stat().st_mtime)
    rows = [json.loads(x) for x in files[-1].read_text(encoding="utf-8").splitlines()] if files else []
    urls = [r.get("url", "") for r in rows]
    checks.append(("对话记录：下单那一段写入 logs/netlog-buy_*.jsonl，含加购 / 确认页 / 提交请求，查询参数只留名字",
                   st == NEED_COBAN and any("/cart" in u for u in urls) and any("/checkout/step3" in u for u in urls)
                   and any("/checkout/create" in u for u in urls) and not any("=" in u for u in urls)))

    from booth.checkout import early_hit_ok
    c = make_cfg()
    checks.append(("提前取到的确认页金额与本次商品不符（看到的是购物车旧内容）→ 当作未命中，不中止",
                   early_hit_ok({"ok": True, "amount": PRICE + SHIPPING, "pairs": [["a", "b"]]}, PRICE, c)
                   and not early_hit_ok({"ok": True, "amount": PRICE + 5000, "pairs": [["a", "b"]]}, PRICE, c)
                   and not early_hit_ok({"ok": True, "amount": 100, "pairs": [["a", "b"]]}, PRICE, c)
                   and not early_hit_ok({"ok": True, "amount": None, "pairs": []}, PRICE, c)
                   and not early_hit_ok(None, PRICE, c)))
    checks.append(("early_confirm_ms 解析：列表 / 逗号 / off",
                   common.parse_ms_list([30, 90]) == [30.0, 90.0] and common.parse_ms_list("90,30 30") == [30.0, 90.0]
                   and common.parse_ms_list("off") == [] and common.parse_ms_list(None) == []))

    m = MockBooth(http_write_cf=True, cart_swap=True)
    st = await run_case("购物车里是同价的另一个购买项", m, settle=2.0, **D)
    checks.append(("购物车核对：同价不同购买项（目标不在购物车）→ 当作已被抢走，不提交",
                   st in (ABORTED, FAILED) and m.create_requests == 0))

    m = MockBooth(http_write_cf=True, cart_double=True)
    st = await run_case("购物车数量变成 2", m, **D)
    cf = getattr(m, "create_forms", [{}])[-1]
    checks.append(("购物车核对：数量不对 → 修正为 1 → 刷新确认页后提交（金额正确）",
                   st == NEED_COBAN and m.create_requests == 1
                   and cf.get("amount_of_customer_payment") == str(PRICE + SHIPPING)))

    m = MockBooth(http_write_cf=True, cart_read_fail_n=999)
    st = await run_case("购物车一直读不到", m, **D)
    checks.append(("购物车核对：连续读取失败 → 不提交（停在提交前，说明原因）",
                   st not in (NEED_COBAN, LOCKED) and m.create_requests == 0 and m.log.count("CART-READ-FAIL") >= 3))

    m = MockBooth(http_write_cf=True, cart_read_fail_n=2)
    st = await run_case("购物车读失败 2 次后恢复", m, **D)
    checks.append(("购物车核对：读失败后恢复 → 核对一致 → 提交一次",
                   st == NEED_COBAN and m.create_requests == 1 and m.log.count("CART-READ-FAIL") == 2))

    m = MockBooth(http_write_cf=True, cart_302=True)
    st = await run_case("加购不跟随跳转（manual）", m, cart_add_redirect="manual", **D)
    rep = "\n".join(m.bot.reports)
    checks.append(("加购不跟随 302 跳转：识别为成功，不去加载购物车页；链路表有「加购请求发出」「并行三项完成」",
                   st == NEED_COBAN and m.created == 1 and "CART-302" in m.log
                   and not any(x == f"GET {SHOP}.booth.pm/cart" for x in m.log)
                   and "加购请求发出" in rep and "并行三项完成" in rep and "最后完成" in rep))

    ok, _ = await slow_dom_unit()
    checks.append(("提交后只等 commit：支付页脚本慢时不被拖住（同时输出 commit / DOM 两个时刻）", ok))
    checks.append(("提示音在后台线程：响铃时事件循环不卡（另一店铺照常进行）", await beep_unit()))
    checks.append(("浏览器引擎轮询：不同店铺谁先回来先处理，同店铺合并处理", await poll_order_unit()))

    for n, ok in checks:
        print(("PASS " if ok else "FAIL ") + n)
    allok = all(ok for _, ok in checks)
    print("ALL PASS" if allok else "SOME FAILED")
    sys.exit(0 if allok else 1)


if __name__ == "__main__":
    asyncio.run(main())
