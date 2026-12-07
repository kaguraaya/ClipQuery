"""单库存竞争 + 服务器异常的离线测试：模拟服务端只有 1 件库存、原子地只接受一笔订单，
其他购买者在不同时刻抢走它；同时注入库存状态延迟更新、503、429、回包丢失。

    python tests/test_contention.py

关注的不是「抢到的概率」（真实平台在哪一步分配库存、对手何时到达都未知），而是：
  - 正常路径有没有多等一次往返；
  - 售罄时多久识别出来、有没有无意义的重试；
  - 服务端写请求数、有没有重复提交；
  - 回包丢失时会不会把「可能已经买到」误报成「没买到」。
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import booth.checkout as ck  # noqa: E402
import test_mock_flow as T  # noqa: E402
from booth.checkout import CART_EMPTY, FAILED, LOCKED, NEED_HUMAN  # noqa: E402


class ContentionBooth(T.MockBooth):
    """stock=1。competitor_at：开始有货后多少秒被别人买走（None = 没有对手）。
    json_lag：被买走后商品接口还显示「有货」多少秒（状态延迟更新）。
    burst_503：开始有货后这么多秒内，step3/create 返回 503。lose_response：我们第一次成功提交时，
    服务器受理了（库存归我们），但响应丢失。"""

    def __init__(self, *, competitor_at=None, json_lag=0.0, burst_503=0.0, lose_response=False, mon_429=0,
                 add_lost=False, drop_create=False, **kw):
        super().__init__(available_after=2, http_write_cf=True, card=True, **kw)
        self.competitor_at, self.json_lag, self.burst_503 = competitor_at, json_lag, burst_503
        self.lose_response, self.mon_429, self.add_lost = lose_response, mon_429, add_lost
        self.drop_create = drop_create   # 第一次提交：服务器没收到/没受理，连接卡住后断开（库存仍在）
        self.t_avail = None
        self.owner = None          # 库存归谁：None / "competitor" / "us"
        self.t_owned = None
        self.writes = {"cart": 0, "step3": 0, "create": 0}

    def _tick(self):
        if (self.owner is None and self.t_avail is not None and self.competitor_at is not None
                and time.perf_counter() - self.t_avail >= self.competitor_at):
            self.owner, self.t_owned = "competitor", time.perf_counter()

    def sold(self, for_json=False):
        self._tick()
        if self.owner is None:
            return False
        return not (for_json and time.perf_counter() - self.t_owned < self.json_lag)

    def item_json(self, iid):
        d = super().item_json(iid)
        if any(v["status"] == "addable_to_cart" for v in d["variations"]) and self.t_avail is None:
            self.t_avail = time.perf_counter()
        if self.sold(for_json=True):
            for v in d["variations"]:
                v["status"] = "sold_out"
        return d

    async def handle(self, route, request):
        u = urlparse(request.url)
        host, path, m = u.netloc, u.path, request.method
        in_burst = self.t_avail is not None and time.perf_counter() - self.t_avail < self.burst_503
        if host.endswith(".booth.pm") and path.endswith(".json") and "/items/" in path and self.mon_429 > 0:
            self.mon_429 -= 1
            return await route.fulfill(status=429, headers={"Retry-After": "1"}, body="slow down")
        if host == f"{T.SHOP}.booth.pm" and path == "/cart" and m == "POST":
            self.writes["cart"] += 1
            if self.sold():                      # 售罄：加购不生效（真实网站会显示提示）
                return await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                                           body="<html><body>在庫がありません</body></html>")
            if self.add_lost:                    # 服务器已经加入购物车，但响应一直没回来（客户端 5 秒超时）
                self.add_lost = False
                v = int(dict(T.parse_qsl(request.post_data or "")).get("cart_item[variation_id]", "0"))
                self.cart[v] = self.cart.get(v, 0) + 1
                self.log.append("CART-ADDED-RESPONSE-LOST")
                await asyncio.sleep(6)
                return await route.abort("timedout")
        if host == "checkout.booth.pm" and path == "/checkout/step3":
            self.writes["step3"] += 1
            if in_burst:
                return await route.fulfill(status=503, content_type="text/html", body="busy")
            if self.sold() and self.owner != "us":
                return await route.fulfill(status=302, headers={"Location": f"https://{T.SHOP}.booth.pm/cart"},
                                           body="")
        if host == "checkout.booth.pm" and path == "/checkout/create":
            self.writes["create"] += 1
            if in_burst:
                self.create_requests += 1
                return await route.fulfill(status=503, content_type="text/html; charset=utf-8",
                                           body="<html><head><title>Service Unavailable</title></head><body>503</body></html>")
            self._tick()
            if self.drop_create and self.owner is None:
                self.drop_create = False
                self.log.append("CREATE-DROPPED")
                await asyncio.sleep(6)
                return await route.abort("connectionreset")
            if self.owner is not None:           # 库存已经不在了（被别人或我们之前的提交拿走）：不成交，重新显示确认页
                self.create_requests += 1
                self.log.append("CREATE-SOLDOUT")
                return await route.fulfill(
                    status=200, content_type="text/html; charset=utf-8",
                    body="<html><body><p>在庫がありません</p><form class=recaptcha-form action='/checkout/create' "
                         "method=post><input type=hidden name=authenticity_token value='CSRF'>"
                         "<input type=submit name=commit value='确认订单'></form></body></html>")
            self.owner, self.t_owned = "us", time.perf_counter()
            if self.lose_response:
                self.lose_response = False
                self.create_requests += 1
                self.created += 1
                self.log.append("CREATE-ACCEPTED-RESPONSE-LOST")
                await asyncio.sleep(6)
                return await route.abort("timedout")
        return await super().handle(route, request)


async def run(name, **kw):
    m = ContentionBooth(**kw)
    st = await T.run_case(name, m, engine="http", route="direct_step3", fast_create=True, dry_run=False,
                          payment_type="ucc", settle=3.0)
    mo = m.bot.moments[-1] if m.bot.moments else {}
    r = m.bot.results[-1] if m.bot.results else None
    return m, st, mo, r


async def main() -> None:
    real_confirm, real_nav = ck.confirm_pixiv_payment, ck._nav_create

    async def stub_confirm(page, *a, **k):
        return "locked", "（测试桩）已进入 3D 验证页"

    async def short_nav(*a, **k):        # 回包丢失时不必等满 30 秒
        k["timeout"] = 3000
        return await real_nav(*a, **k)
    ck.confirm_pixiv_payment, ck._nav_create = stub_confirm, short_nav
    rows, checks = [], []
    # 浏览器网络错误页不是 3D 验证页（之前会被误判成「已锁单」）
    checks.append(("网络错误页不会被当成已锁单", not ck.is_locked_url("chrome-error://chromewebdata/")
                   and not ck.is_locked_url("about:blank") and ck.is_locked_url("https://www.paypal.com/x")
                   and ck.is_locked_url("https://acs.example-bank.co.jp/3ds")))
    try:
        cases = [
            ("没有对手", {}, lambda m, st, r: st == LOCKED and m.owner == "us" and m.writes["create"] == 1),
            ("对手在我们加购前抢走（商品接口 1 秒后才显示售罄）", {"competitor_at": 0.0, "json_lag": 1.0},
             lambda m, st, r: st == FAILED and m.writes["create"] == 0 and m.writes["cart"] == 1),
            ("对手在加购后、提交前抢走", {"competitor_at": 0.06},
             lambda m, st, r: st in (FAILED, CART_EMPTY) and m.writes["create"] <= 1 and m.writes["cart"] == 1
             and m.owner == "competitor"),
            ("加购后被抢走 + 商品接口延迟 3 秒才显示售罄", {"competitor_at": 0.06, "json_lag": 3.0},
             lambda m, st, r: st in (FAILED, CART_EMPTY) and m.writes["cart"] == 1 and m.owner == "competitor"),
            ("开售瞬间 1.5 秒 503", {"burst_503": 1.5},
             lambda m, st, r: st == LOCKED and m.owner == "us" and m.created == 1),
            ("监控遇到 429（Retry-After: 1）", {"mon_429": 3},
             lambda m, st, r: st == LOCKED and m.bot.hmon.pause_until > 0),
            ("加购已生效但回包丢失（超时）", {"add_lost": True},
             lambda m, st, r: st == LOCKED and m.writes["cart"] == 1 and m.created == 1),
            ("提交已受理但回包丢失（库存被我们这笔占住）", {"lose_response": True},
             lambda m, st, r: st == NEED_HUMAN and m.writes["create"] == 1 and "购买记录" in r.detail),
            ("提交没被受理、连接断开（库存仍在）", {"drop_create": True},
             lambda m, st, r: st == LOCKED and m.writes["create"] == 2 and m.created == 1),
        ]
        for name, kw, ok in cases:
            m, st, mo, r = await run(name, **kw)
            passed = ok(m, st, r)
            checks.append((name, passed))
            rows.append((name, st, m.owner, dict(m.writes), m.create_requests, mo.get("end"),
                         (r.detail[:70] if r else "")))
    finally:
        ck.confirm_pixiv_payment, ck._nav_create = real_confirm, real_nav

    print("\n场景 | 结果 | 库存归属 | 服务端收到的写请求 | create 次数 | 从发现到结论(ms) | 说明")
    for row in rows:
        print(" | ".join(str(x) for x in row))
    print()
    for n, ok in checks:
        print(("PASS " if ok else "FAIL ") + n)
    allok = all(ok for _, ok in checks)
    print("ALL PASS" if allok else "SOME FAILED")
    sys.exit(0 if allok else 1)


if __name__ == "__main__":
    asyncio.run(main())
