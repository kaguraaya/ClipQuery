"""结算流程。

三种到达「最终确认页（step3）」的路线：
  standard     : GET step1 → POST step2 → POST step3            （和人工操作一致）
  skip_step2   : GET step1 → POST step3（把 step1 表单直接提交到 step3）
  direct_step3 : 在已预热的 checkout 标签页里，直接 POST step3   （用预先读取的地址/支付字段）

最后一步 create 由页面自己的 JS 生成 reCAPTCHA 令牌，我们只点击「确认订单」，且只点一次。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urlparse

from .common import Config, log, snapshot

CHECKOUT = "https://checkout.booth.pm"
# 「起跳页」：任意一个 checkout.booth.pm 域名下的轻量页面。从这里提交表单，请求来源与正常结算一致。
# 不需要购物车里有东西就能打开，所以可以在开售前为每次下单准备好。
LAUNCHPAD = f"{CHECKOUT}/robots.txt"
ROUTES = ("standard", "skip_step2", "direct_step3")

SUCCESS = "SUCCESS"
READY = "READY_TO_CONFIRM"
NEED_COBAN = "NEED_HUMAN_COBAN"
NEED_3DS = "NEED_HUMAN_3DS"
NEED_LOGIN = "NEED_HUMAN_LOGIN"
NEED_HUMAN = "NEED_HUMAN"
CART_EMPTY = "CART_EMPTY"
ABORTED = "ABORTED"
FAILED = "FAILED"


@dataclass
class CheckoutResult:
    status: str
    url: str = ""
    detail: str = ""
    timings: dict | None = None
    amount: int | None = None


JS_SUBMIT_FORM = """
({selector, action}) => {
  const f = document.querySelector(selector);
  if (!f) return 'no-form';
  if (action) f.setAttribute('action', action);
  const btns = [...f.querySelectorAll('input[type=submit],button[type=submit],button:not([type])')];
  const btn = btns.find(b => b.offsetParent !== null) || btns[0] || null;
  if (f.requestSubmit) { btn ? f.requestSubmit(btn) : f.requestSubmit(); } else { f.submit(); }
  return 'ok';
}
"""

# 用给定字段构造一个表单并以页面跳转方式提交（与浏览器原生提交完全一样）
JS_POST_NAV = """
({action, fields, token}) => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const f = document.createElement('form');
  f.method = 'post'; f.action = action; f.acceptCharset = 'UTF-8';
  const all = Object.assign({authenticity_token: token || (meta ? meta.content : '')}, fields);
  for (const [k, v] of Object.entries(all)) {
    const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i);
  }
  document.body.appendChild(f); f.submit();
}
"""

# 用 fetch 提交表单并分析返回（不跳转），用于测试服务器接受哪些字段组合
JS_POST_FETCH = """
async ({action, fields}) => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const body = new URLSearchParams(Object.assign(
      {authenticity_token: meta ? meta.content : ''}, fields));
  const t0 = performance.now();
  const r = await fetch(action, {method: 'POST', body, credentials: 'include', redirect: 'follow'});
  const html = await r.text();
  const m = html.match(/name="amount_of_customer_payment"[^>]*value="(\\d+)"/) ||
            html.match(/value="(\\d+)"[^>]*name="amount_of_customer_payment"/);
  const err = (html.match(/class="[^"]*(?:error|alert|notice)[^"]*"[^>]*>([^<]{2,120})/) || [])[1] || '';
  return {status: r.status, url: r.url, redirected: r.redirected, ms: Math.round(performance.now() - t0),
          confirm: html.includes('recaptcha-form'), amount: m ? Number(m[1]) : null, err: err.trim()};
}
"""

JS_PAYMENT_OPTIONS = """
() => [...document.querySelectorAll('input[name="order[payment_type]"]')].map(i => ({
  value: i.value, checked: i.checked,
  label: (document.querySelector(`label[for="${i.id}"]`)?.innerText || '').trim().slice(0, 40)}))
"""

# 在 step2 页面读取「已保存地址」表单里的全部隐藏字段
JS_READ_PROFILE = """
() => {
  const f = document.querySelector('form.new_shipping_address');
  if (!f) return null;
  const out = {};
  for (const i of f.querySelectorAll('input[name]')) {
    if (['authenticity_token', 'uuid'].includes(i.name)) continue;
    out[i.name] = i.value;
  }
  return out;
}
"""


def _path(url: str) -> tuple[str, str]:
    u = urlparse(url)
    return u.netloc, u.path


def classify(url: str) -> str | None:
    host, path = _path(url)
    if host.startswith("coban.pixiv.net"):
        return NEED_COBAN
    if host.startswith("payment.pixiv.net") or "paypal.com" in host:
        return NEED_3DS
    if host == "accounts.pixiv.net" or path.startswith("/customers/sign_in"):
        return NEED_LOGIN
    if host.endswith("booth.pm") and path.rstrip("/").endswith("/cart"):
        return CART_EMPTY
    return None


def step3_fields(uuid: str, profile: dict | None, payment_type: str, full: bool = False) -> dict:
    """实测（E4 字段矩阵）：服务器只需要 uuid + payment_type，地址会自动使用已保存的地址。"""
    f = {"uuid": uuid}
    if full and profile:
        f.update(profile)
        f.setdefault("button", "")
    f["order[payment_type]"] = payment_type
    return f


async def _nav(page, coro_fn, timeout: float = 20000) -> None:
    async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
        await coro_fn()


async def submit_form(page, selector: str, action: str | None = None) -> None:
    async def go():
        r = await page.evaluate(JS_SUBMIT_FORM, {"selector": selector, "action": action})
        if r != "ok":
            raise RuntimeError(f"找不到表单 {selector}")
    await _nav(page, go)


async def post_nav(page, action: str, fields: dict, token: str | None = None, timeout: float = 20000) -> None:
    """以表单跳转方式提交，等到目标页面（checkout 域名）加载完成。"""
    target = urlparse(action).netloc or urlparse(page.url).netloc
    async with page.expect_navigation(url=lambda u: urlparse(u).netloc == target or classify(u) is not None,
                                      wait_until="domcontentloaded", timeout=timeout):
        await page.evaluate(JS_POST_NAV, {"action": action, "fields": fields, "token": token})


async def post_fetch(page, action: str, fields: dict) -> dict:
    return await page.evaluate(JS_POST_FETCH, {"action": action, "fields": fields})


async def payment_options(page) -> list[dict]:
    return await page.evaluate(JS_PAYMENT_OPTIONS)


async def read_profile(page) -> dict | None:
    return await page.evaluate(JS_READ_PROFILE)


async def read_amount(page) -> int | None:
    v = await page.evaluate(
        "() => document.querySelector('form.recaptcha-form [name=amount_of_customer_payment]')?.value")
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def capture_profile(page, uuid: str, payment_type: str) -> dict | None:
    """需要该店铺购物车里有商品：走 step1 → step2，读取已保存的地址字段。页面停在 step2（checkout 域名）。"""
    await page.goto(f"{CHECKOUT}/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
    if classify(page.url):
        return None
    radio = f'input[name="order[payment_type]"][value="{payment_type}"]'
    if await page.query_selector(radio):
        await page.check(radio, force=True)
    await submit_form(page, "form#new_order")
    return await read_profile(page)


async def goto_step3(page, uuid: str, cfg: Config, route: str, profile: dict | None,
                     T: dict, t0: float, token: str | None = None) -> CheckoutResult | None:
    """把 page 带到最终确认页。成功返回 None，失败返回结果。"""
    def mark(k: str) -> None:
        while k in T:          # 刷新确认页时不覆盖第一次的计时
            k += "'"
        T[k] = round((time.perf_counter() - t0) * 1000)

    if route == "direct_step3" and urlparse(page.url).netloc != "checkout.booth.pm":
        await page.goto(LAUNCHPAD, wait_until="domcontentloaded")   # 没有准备好的起跳页时现开一个
        mark("launchpad")
    if route == "direct_step3":
        try:
            await post_nav(page, f"{CHECKOUT}/checkout/step3", step3_fields(uuid, profile, cfg.payment_type),
                           token=token)
            mark("direct_step3")
            if classify(page.url) is None and not await page.query_selector("form.recaptcha-form"):
                log(f"direct_step3 未到达确认页（{page.url[:60]}），退回 skip_step2")
                route = "skip_step2"
        except Exception as e:
            log(f"direct_step3 异常 {e!r}，退回 skip_step2")
            route = "skip_step2"
    if route != "direct_step3":
        await page.goto(f"{CHECKOUT}/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
        mark("step1")
        c = classify(page.url)
        if c:
            return CheckoutResult(c, page.url, "step1 被重定向", T)
        if not await page.query_selector("form#new_order"):
            p = await snapshot(page, "step1-unknown")
            return CheckoutResult(FAILED, page.url, f"step1 页面结构未知，快照 {p.name}", T)
        radio = f'input[name="order[payment_type]"][value="{cfg.payment_type}"]'
        if not await page.query_selector(radio):
            return CheckoutResult(FAILED, page.url,
                                  f"没有支付方式 {cfg.payment_type}，可选: {await payment_options(page)}", T)
        await page.check(radio, force=True)
        await submit_form(page, "form#new_order", "/checkout/step3" if route == "skip_step2" else None)
        mark("step1->3" if route == "skip_step2" else "step2")
        if route == "standard" and _path(page.url)[1].endswith("/checkout/step2") \
                and not await page.query_selector("form.recaptcha-form"):
            if not await page.query_selector("form.new_shipping_address"):
                p = await snapshot(page, "step2-unknown")
                return CheckoutResult(FAILED, page.url, f"step2 找不到已保存地址表单，快照 {p.name}", T)
            await submit_form(page, "form.new_shipping_address")
            mark("step3")
    c = classify(page.url)
    if c:
        return CheckoutResult(c, page.url, f"{route} 被重定向", T)
    if not await page.query_selector("form.recaptcha-form"):
        p = await snapshot(page, f"{route}-not-confirm")
        txt = (await page.inner_text("body"))[:200] if await page.query_selector("body") else ""
        return CheckoutResult(FAILED, page.url, f"{route} 没有到达最终确认页，快照 {p.name}；页面: {txt!r}", T)
    return None


PreCreateHook = Callable[[], Awaitable[str]]   # 返回 "ok" / "refresh" / "abort:原因"


async def run_checkout(page, shop_uuid: str, cfg: Config, *, tag: str = "checkout",
                       route: str | None = None, profile: dict | None = None,
                       expected_total: int | None = None, pre_create: PreCreateHook | None = None,
                       stop_before_create: bool | None = None, token: str | None = None) -> CheckoutResult:
    stop = cfg.dry_run if stop_before_create is None else stop_before_create
    route = route or cfg.route
    T: dict[str, float] = {}
    t0 = time.perf_counter()

    r = await goto_step3(page, shop_uuid, cfg, route, profile, T, t0, token)
    if r:
        return r

    # 与加入购物车后的购物车检查并行：这里等它的结论
    if pre_create:
        verdict = await pre_create()
        T["cart_check_wait"] = round((time.perf_counter() - t0) * 1000)
        if verdict.startswith("abort"):
            return CheckoutResult(ABORTED, page.url, verdict, T)
        if verdict == "refresh":  # 购物车被修正过，重新进入 step3 以刷新金额
            r = await goto_step3(page, shop_uuid, cfg, route, profile, T, t0, token)
            if r:
                return r

    amount = await read_amount(page)
    if expected_total is not None and amount is not None:
        if amount < expected_total or amount > expected_total + cfg.max_extra_yen:
            return CheckoutResult(ABORTED, page.url,
                                  f"金额异常：确认页 {amount} 円，商品合计 {expected_total} 円"
                                  f"（允许额外 {cfg.max_extra_yen} 円）。可能混入了其它商品", T, amount)

    if stop:
        return CheckoutResult(READY, page.url, "dry-run：已停在最终确认页，未点击确认订单", T, amount)
    if not cfg.auto_click_create:
        return CheckoutResult(NEED_HUMAN, page.url, "已到最终确认页，等待人工点击「确认订单」", T, amount)

    log(f"点击「确认订单」（金额 {amount} 円；只点一次）", tag=tag)
    try:
        await _nav(page, lambda: page.click('form.recaptcha-form [type="submit"]'), timeout=30000)
    except Exception as e:
        T["create"] = round((time.perf_counter() - t0) * 1000)
        p = await snapshot(page, "create-timeout")
        return CheckoutResult(NEED_HUMAN, page.url,
                              f"点击确认后未检测到跳转（{e!r}），请到订单列表确认是否成交；快照 {p.name}", T, amount)
    T["create"] = round((time.perf_counter() - t0) * 1000)
    c = classify(page.url)
    if c in (NEED_COBAN, NEED_3DS):
        return CheckoutResult(c, page.url, "订单已提交，等待支付确认", T, amount)
    host, path = _path(page.url)
    if host == "checkout.booth.pm" and path.startswith("/checkout/step"):
        p = await snapshot(page, "create-back")
        return CheckoutResult(FAILED, page.url, f"确认后回到结算步骤（库存不足或校验失败），快照 {p.name}", T, amount)
    if c == CART_EMPTY:
        return CheckoutResult(FAILED, page.url, "确认后回到购物车（可能已售罄或支付失败）", T, amount)
    p = await snapshot(page, "create-result")
    ok = bool(re.search(r"complete|thank|orders", path))
    return CheckoutResult(SUCCESS if ok else NEED_HUMAN, page.url, f"确认后的页面已保存为 {p.name}", T, amount)
