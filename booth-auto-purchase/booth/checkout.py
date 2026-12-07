"""结算流程。

三种到达「最终确认页（step3）」的路线：
  standard     : GET step1 → POST step2 → POST step3            （和人工操作一致）
  skip_step2   : GET step1 → POST step3（把 step1 表单直接提交到 step3）
  direct_step3 : 在已预热的 checkout 标签页里，直接 POST step3   （用预先读取的地址/支付字段）

最后一步 create 由页面自己的 JS 生成 reCAPTCHA 令牌，我们只点击「确认订单」，且只点一次。
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import urlparse

from .common import Config, is_cf_challenge_html, log, snapshot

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


async def open_launchpad_page(page, timeout: float = 20.0) -> bool:
    """打开起跳页并确认它是正常页面（不是 Cloudflare 验证页）。
    如果出现验证页，等浏览器自动/人工通过；超时返回 False。"""
    try:
        await page.goto(LAUNCHPAD, wait_until="domcontentloaded")
    except Exception:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            html = await page.content()
            if urlparse(page.url).netloc == "checkout.booth.pm" and not is_cf_challenge_html(html) \
                    and "Just a moment" not in html:
                return True
        except Exception:
            pass  # 验证通过后页面会刷新
        await asyncio.sleep(0.3)
    return False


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


async def _nav(page, coro_fn, timeout: float = 20000, wait_until: str = "domcontentloaded") -> None:
    async with page.expect_navigation(wait_until=wait_until, timeout=timeout):
        await coro_fn()


async def _nav_create(page, coro_fn, timeout: float = 30000) -> None:
    """提交订单后的跳转：只等到新页面的响应头到达（URL 已确定 = 服务器已经处理完 create），
    不等页面脚本加载，这样结果判断和后续动作更早开始。"""
    async with page.expect_navigation(wait_until="commit", timeout=timeout):
        await coro_fn()
    try:   # 支付页需要它自己的脚本，给它一点时间（不影响结果判断）
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass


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


JS_SET_PAYMENT = """
(value) => {
  const r = document.querySelector(`input[name="order[payment_type]"][value="${value}"]`);
  if (!r) return false;
  // 有些支付方式（如 ucc）的单选框在页面上是隐藏的，直接设置选中状态并触发页面脚本
  r.checked = true;
  r.dispatchEvent(new Event('input', {bubbles: true}));
  r.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}
"""

JS_RC_TOKEN = """
async ({siteKey, action}) => {
  const t0 = performance.now();
  const g = window.grecaptcha && window.grecaptcha.enterprise;
  if (!g) return {ok: false, err: 'recaptcha 未加载'};
  try {
    const t = await new Promise((res, rej) => g.ready(() => g.execute(siteKey, {action}).then(res, rej)));
    return {ok: true, token: t, ms: performance.now() - t0};
  } catch (e) { return {ok: false, err: String(e), ms: performance.now() - t0}; }
}
"""


async def set_payment(page, value: str) -> bool:
    return await page.evaluate(JS_SET_PAYMENT, value)


async def capture_profile(page, uuid: str, payment_type: str) -> dict | None:
    """需要该店铺购物车里有商品：走 step1 → step2，读取已保存的地址字段。页面停在 step2（checkout 域名）。"""
    await page.goto(f"{CHECKOUT}/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
    if classify(page.url):
        return None
    radio = f'input[name="order[payment_type]"][value="{payment_type}"]'
    if await page.query_selector(radio):
        await set_payment(page, payment_type)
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
        if not await open_launchpad_page(page, timeout=5):   # 没有准备好的起跳页时现开一个
            log("起跳页不可用（可能是 Cloudflare 验证页），退回 skip_step2")
            route = "skip_step2"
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
        await set_payment(page, cfg.payment_type)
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

# ---------------------------------------------------------------- 快速下单（fast_create）
# 普通路线：跳转到确认页（完整加载页面和 reCAPTCHA 脚本）→ 点击确认 → 页面 JS 生成令牌 → 提交。
# 快速路线：在预先打开、已加载好 reCAPTCHA 的 checkout 起跳页上，
#           「取确认页数据」和「生成 reCAPTCHA 令牌」同时进行，然后直接提交 create。
# 令牌仍由真实浏览器里的官方 reCAPTCHA 脚本、按同样的 site key 和 action 生成，不伪造任何东西。
RECAPTCHA_SITE_KEY = "6LfF1dcZAAAAAOHQX8v16MX5SktDwmQINVD_6mBF"
RECAPTCHA_ACTION = "booth/checkout_order"
RECAPTCHA_SRC = f"https://www.google.com/recaptcha/enterprise.js?render={RECAPTCHA_SITE_KEY}"

JS_PRELOAD_RECAPTCHA = """
async ({src}) => {
  const t0 = performance.now();
  if (!(window.grecaptcha && window.grecaptcha.enterprise)) {
    if (!document.querySelector('script[data-booth-rc]')) {
      const sc = document.createElement('script'); sc.src = src; sc.async = true; sc.dataset.boothRc = '1';
      (document.head || document.documentElement).appendChild(sc);
    }
    for (let i = 0; i < 200 && !(window.grecaptcha && window.grecaptcha.enterprise); i++)
      await new Promise(r => setTimeout(r, 50));
  }
  const g = window.grecaptcha && window.grecaptcha.enterprise;
  if (!g) return {ok: false, ms: performance.now() - t0};
  await new Promise(r => g.ready(r));
  return {ok: true, ms: performance.now() - t0};
}
"""

JS_FAST_PREPARE = """
async ({uuid, payment, csrf, siteKey, action}) => {
  const t0 = performance.now();
  try {
    const g = window.grecaptcha && window.grecaptcha.enterprise;
    if (!g) return {ok: false, err: 'recaptcha 未加载'};
    const tokP = Promise.race([
        new Promise((res, rej) => g.ready(() => g.execute(siteKey, {action}).then(res, rej))),
        new Promise((_, rej) => setTimeout(() => rej(new Error('reCAPTCHA 令牌超时 10s')), 10000))])
      .then(t => ({t, ms: performance.now() - t0}));
    const meta = document.querySelector('meta[name="csrf-token"]');
    const body = new URLSearchParams({authenticity_token: csrf || (meta ? meta.content : ''),
                                      uuid, 'order[payment_type]': payment});
    // 取确认页：8 秒超时，网络错误/超时重试一次（只是读取确认页，不会下单）
    const post = () => {
      const ac = new AbortController(); const tm = setTimeout(() => ac.abort(), 8000);
      return fetch('/checkout/step3', {method: 'POST', body, credentials: 'include', signal: ac.signal})
        .then(async r => ({url: r.url, status: r.status, html: await r.text(), ms: performance.now() - t0}))
        .finally(() => clearTimeout(tm));
    };
    const stP = post().catch(() => post());
    const [tok, st] = await Promise.all([tokP, stP]);
    const doc = new DOMParser().parseFromString(st.html, 'text/html');
    const f = doc.querySelector('form.recaptcha-form');
    if (!f) return {ok: false, err: '确认页没有订单表单', url: st.url, status: st.status,
                    step3Ms: Math.round(st.ms), tokenMs: Math.round(tok.ms)};
    if ((f.dataset.siteKey && f.dataset.siteKey !== siteKey) || (f.dataset.action && f.dataset.action !== action))
      return {ok: false, err: `reCAPTCHA 参数已变化 ${f.dataset.siteKey} ${f.dataset.action}`};
    const pairs = [];
    for (const el of f.elements) {
      if (!el.name || el.disabled) continue;
      if (['submit', 'button', 'image', 'reset'].includes(el.type)) continue;
      if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
      pairs.push([el.name, el.value]);
    }
    const sub = f.querySelector('input[type=submit][name], button[type=submit][name]');
    if (sub) pairs.push([sub.name, sub.value]);
    const k = pairs.findIndex(p => p[0] === 'g-recaptcha-response');
    if (k >= 0) pairs[k][1] = tok.t; else pairs.push(['g-recaptcha-response', tok.t]);
    const amt = pairs.find(p => p[0] === 'amount_of_customer_payment');
    return {ok: true, pairs, action: new URL(f.getAttribute('action'), st.url).href,
            amount: amt ? Number(amt[1]) : null, step3Ms: Math.round(st.ms), tokenMs: Math.round(tok.ms),
            totalMs: Math.round(performance.now() - t0)};
  } catch (e) {
    return {ok: false, err: String(e), totalMs: Math.round(performance.now() - t0)};
  }
}
"""

JS_POST_PAIRS_NAV = """
({action, pairs}) => {
  const f = document.createElement('form');
  f.method = 'post'; f.action = action; f.acceptCharset = 'UTF-8';
  for (const [k, v] of pairs) {
    const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i);
  }
  (document.body || document.documentElement).appendChild(f); f.submit();
}
"""

# 读取真实确认页上订单表单会提交的字段（用于和快速路线拼出的字段对比）
JS_CONFIRM_FIELDS = """
() => {
  const f = document.querySelector('form.recaptcha-form');
  if (!f) return null;
  return [...new FormData(f).keys()].concat(
    [...f.querySelectorAll('input[type=submit][name]')].map(b => b.name));
}
"""


async def preload_recaptcha(page) -> dict:
    """在起跳页加载官方 reCAPTCHA 脚本（开售前做，顺便预热到 google 的连接）。"""
    try:
        return await page.evaluate(JS_PRELOAD_RECAPTCHA, {"src": RECAPTCHA_SRC})
    except Exception as e:
        return {"ok": False, "err": repr(e)}


async def warm_recaptcha(page) -> dict:
    """加载 reCAPTCHA 脚本并生成一次（不使用的）令牌：实测第一次生成可能要 10 秒以上，
    之后约 0.2~0.3 秒。开售前做一次，开售时就是快的那种。"""
    rc = await preload_recaptcha(page)
    if not rc.get("ok"):
        return rc
    t = await recaptcha_token(page)
    return {"ok": bool(t.get("ok")), "ms": rc.get("ms"), "first_token_ms": t.get("ms"), "err": t.get("err")}


async def recaptcha_token(page) -> dict:
    """在已预加载 reCAPTCHA 的起跳页上，用官方脚本生成一次令牌（与确认页按钮触发的完全相同）。"""
    try:
        return await page.evaluate(JS_RC_TOKEN, {"siteKey": RECAPTCHA_SITE_KEY, "action": RECAPTCHA_ACTION})
    except Exception as e:
        return {"ok": False, "err": repr(e)}


async def fast_prepare(page, uuid: str, payment_type: str, csrf: str | None) -> dict:
    return await page.evaluate(JS_FAST_PREPARE, {"uuid": uuid, "payment": payment_type, "csrf": csrf,
                                                 "siteKey": RECAPTCHA_SITE_KEY, "action": RECAPTCHA_ACTION})


PIXIV_CARD_CONFIRM = "payment.pixiv.net/paypal/advancedCheckout/v2/confirm"


async def confirm_pixiv_payment(page, timeout: float = 20.0) -> tuple[bool, str]:
    """银行卡（ucc）：BOOTH 提交订单后会跳到 pixiv 自己的支付确认页（payment.pixiv.net），
    页面上还有一个确认按钮，点了才会进入 PayPal 3D 验证（发卡行 App 推送确认）。
    这里替你点这一下（只点一次）。按钮由页面自己的脚本处理：它会生成 reCAPTCHA 令牌、等 PayPal 风控脚本就绪。"""
    if PIXIV_CARD_CONFIRM not in page.url:
        return False, "不在 pixiv 支付确认页"
    btn = page.locator("#payment-confirm button:not([disabled]), #payment-confirm [type=submit]:not([disabled])")
    try:
        await btn.first.wait_for(state="visible", timeout=timeout * 1000)
    except Exception:
        return False, "没有找到 pixiv 支付确认按钮（页面结构变化？）请手动点击"
    t0 = time.perf_counter()
    try:
        async with page.expect_navigation(url=lambda u: PIXIV_CARD_CONFIRM not in u, wait_until="commit",
                                          timeout=30000):
            await btn.first.click()
    except Exception as e:
        return True, f"已点击 pixiv 支付确认，但 30 秒内没有跳转（{type(e).__name__}），请查看浏览器"
    return True, f"已点击 pixiv 支付确认（{(time.perf_counter() - t0) * 1000:.0f}ms 后跳转到 {urlparse(page.url).netloc}）"


async def _after_create(page, T: dict, amount: int | None, cfg: Config | None = None) -> CheckoutResult:
    c = classify(page.url)
    if c == NEED_3DS and PIXIV_CARD_CONFIRM in page.url and (cfg is None or cfg.auto_confirm_payment):
        t0 = time.perf_counter()
        clicked, msg = await confirm_pixiv_payment(page)
        T["pay_confirm_ms"] = round((time.perf_counter() - t0) * 1000)
        log(msg, tag="pay")
        return CheckoutResult(NEED_3DS, page.url, f"订单已提交；{msg}。请在手机发卡行 App 中确认（约 5 分钟内）",
                              T, amount)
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


def _amount_bad(amount, expected_total, cfg) -> str | None:
    if expected_total is not None and amount is not None:
        if amount < expected_total or amount > expected_total + cfg.max_extra_yen:
            return (f"金额异常：确认页 {amount} 円，商品合计 {expected_total} 円"
                    f"（允许额外 {cfg.max_extra_yen} 円）。可能混入了其它商品")
    return None


async def _fast_path(page, shop_uuid, cfg, *, tag, T, t0, token, expected_total, pre_create, stop):
    """返回 CheckoutResult；返回 None 表示快速路线走不通，需要退回普通路线（此时尚未下单）。"""
    def mark(k):
        while k in T:
            k += "'"
        T[k] = round((time.perf_counter() - t0) * 1000)

    prep = await fast_prepare(page, shop_uuid, cfg.payment_type, token)
    mark("fast_prepare")
    if not prep.get("ok"):
        log(f"快速路线准备失败：{prep.get('err')}，退回普通路线", tag=tag)
        return None
    T["fast_step3_ms"], T["fast_token_ms"] = prep.get("step3Ms"), prep.get("tokenMs")
    if pre_create:
        verdict = await pre_create()
        mark("cart_check_wait")
        if verdict.startswith("abort"):
            return CheckoutResult(ABORTED, page.url, verdict, T)
        if verdict == "refresh":
            prep = await fast_prepare(page, shop_uuid, cfg.payment_type, token)
            mark("fast_prepare")
            if not prep.get("ok"):
                return None
    amount = prep.get("amount")
    bad = _amount_bad(amount, expected_total, cfg)
    if bad:
        return CheckoutResult(ABORTED, page.url, bad, T, amount)
    if stop:
        return CheckoutResult(READY, page.url,
                              f"dry-run（快速路线）：订单字段 {len(prep['pairs'])} 个与令牌已就绪，未提交", T, amount)
    if not cfg.auto_click_create:
        return None   # 需要人工点击：退回普通路线显示确认页
    log(f"快速提交订单（金额 {amount} 円；只提交一次）", tag=tag)
    try:
        await _nav_create(page, lambda: page.evaluate(JS_POST_PAIRS_NAV,
                                                      {"action": prep["action"], "pairs": prep["pairs"]}))
    except Exception as e:
        mark("create")
        p = await snapshot(page, "fast-create-timeout")
        return CheckoutResult(NEED_HUMAN, page.url,
                              f"快速提交后未检测到跳转（{e!r}），请到订单列表确认是否成交；快照 {p.name}", T, amount)
    mark("create")
    res = await _after_create(page, T, amount, cfg)
    res.detail = "[快速路线] " + res.detail
    return res


async def run_checkout(page, shop_uuid: str, cfg: Config, *, tag: str = "checkout",
                       route: str | None = None, profile: dict | None = None,
                       expected_total: int | None = None, pre_create: PreCreateHook | None = None,
                       stop_before_create: bool | None = None, token: str | None = None,
                       fast: bool | None = None) -> CheckoutResult:
    stop = cfg.dry_run if stop_before_create is None else stop_before_create
    route = route or cfg.route
    fast = cfg.fast_create if fast is None else fast
    T: dict[str, float] = {}
    t0 = time.perf_counter()

    if fast and route == "direct_step3" and urlparse(page.url).netloc == "checkout.booth.pm":
        res = await _fast_path(page, shop_uuid, cfg, tag=tag, T=T, t0=t0, token=token,
                               expected_total=expected_total, pre_create=pre_create, stop=stop)
        if res is not None:
            # 服务器明确拒绝（回到结算步骤）时没有成交，可以安全地用普通路线再试一次
            if res.status == FAILED and "回到结算步骤" in res.detail:
                log("快速提交被服务器拒绝（未成交），改用普通路线再试一次", tag=tag)
                pre_create = None
            else:
                return res
        else:
            pre_create = None if "cart_check_wait" in T else pre_create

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
    bad = _amount_bad(amount, expected_total, cfg)
    if bad:
        return CheckoutResult(ABORTED, page.url, bad, T, amount)

    if stop:
        return CheckoutResult(READY, page.url, "dry-run：已停在最终确认页，未点击确认订单", T, amount)
    if not cfg.auto_click_create:
        return CheckoutResult(NEED_HUMAN, page.url, "已到最终确认页，等待人工点击「确认订单」", T, amount)

    log(f"点击「确认订单」（金额 {amount} 円；只点一次）", tag=tag)
    try:
        await _nav_create(page, lambda: page.click('form.recaptcha-form [type="submit"]'))
    except Exception as e:
        T["create"] = round((time.perf_counter() - t0) * 1000)
        p = await snapshot(page, "create-timeout")
        return CheckoutResult(NEED_HUMAN, page.url,
                              f"点击确认后未检测到跳转（{e!r}），请到订单列表确认是否成交；快照 {p.name}", T, amount)
    T["create"] = round((time.perf_counter() - t0) * 1000)
    return await _after_create(page, T, amount, cfg)
