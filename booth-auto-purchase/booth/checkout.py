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
from dataclasses import dataclass, field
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
LOCKED = "LOCKED_PAY_IN_APP"      # 银行卡：已点 pixiv 支付确认，进入 3D 验证（不是锁单：付款完成才占库存），约 5 分钟内在发卡行 App 确认


@dataclass
class CheckoutResult:
    status: str
    url: str = ""
    detail: str = ""
    timings: dict | None = None
    amount: int | None = None
    retryable: bool = False   # 可以安全重试（确定还没进入 3D 验证）：例如网络错误、错误页、提交被拒绝
    page: object = field(default=None, repr=False)   # 结果所在的浏览器标签页（进入 3D / coban 后用来观察支付是否完成）
    t0: float = 0.0           # 本次结算开始的 perf_counter（timings 都是相对它的毫秒数）
    submitted: bool = False   # 已经发出过订单提交（之后的 NEED_HUMAN = 结果不明确，服务器可能已受理）
    not_sent: bool = False    # 调用了提交，但浏览器没有发出请求（服务器不可能收到）
    pay_info: dict | None = None   # pixiv 支付页上读到的金额 / 取消链接（核对用）


def make_marker(T: dict, t0: float):
    """打点：T[名字] = 相对 t0 的毫秒数；同名重复打点时名字后面加 '。at 可以传入事件发生时的 perf_counter。"""
    def mark(k: str, at: float | None = None) -> None:
        while k in T:
            k += "'"
        T[k] = round(((at if at is not None else time.perf_counter()) - t0) * 1000)
    return mark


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


# 页面状态：区分「正常页面」和「错误页 / 白屏 / 验证页 / 排队页」，出错时刷新或重走这一步，而不是直接报错。
# BOOTH 的错误页（500/503、访问集中时）是一个纸片人插画 + 「エラーが発生しました」等文字。
JS_PAGE_STATE = """
() => {
  const body = document.body;
  const text = body ? (body.innerText || '').slice(0, 3000) : '';
  const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 20000) : '';
  const title = document.title || '';
  const vis = el => !!el && el.offsetParent !== null && !el.disabled;
  const sub = document.querySelector('form.recaptcha-form [type="submit"], form.recaptcha-form button');
  const errRe = /エラーが発生しました|ページが見つかりません|アクセスが集中|しばらく時間をおいて|ただいまメンテナンス|Something went wrong|Internal Server Error|Service Unavailable|Bad Gateway|Gateway Time-out|Error 50[0-9]/;
  return {
    url: location.href, title: title.slice(0, 80), len: text.length,
    cf: /challenge-platform|cf-turnstile|Just a moment/.test(html),
    waiting_room: /cf-waiting-room|__cfwaitingroom|お待ちください.*順番/.test(html),
    error: errRe.test(title) || (errRe.test(text) && !document.querySelector('form.recaptcha-form')),
    blank: text.trim().length < 20 && !document.querySelector('form, img, button'),
    confirm_form: !!document.querySelector('form.recaptcha-form'),
    submit_visible: vis(sub),
    text: text.replace(/\\s+/g, ' ').slice(0, 160),
  };
}
"""


async def page_state(page) -> dict:
    try:
        return await page.evaluate(JS_PAGE_STATE)
    except Exception as e:      # 页面正在跳转 / 已关闭
        return {"url": getattr(page, "url", ""), "error": False, "blank": False, "nav": True, "exc": repr(e)[:80]}


def describe_state(st: dict) -> str:
    for k, txt in (("cf", "Cloudflare 验证页"), ("waiting_room", "排队页"), ("error", "错误页"),
                   ("blank", "白屏/没加载出来"), ("nav", "页面正在跳转")):
        if st.get(k):
            return f"{txt}「{st.get('title') or st.get('text', '')[:40]}」"
    return f"非预期页面「{st.get('title', '')}」{st.get('url', '')[:60]}"


# 起跳页是 checkout.booth.pm/robots.txt（结算域名下最小的页面，开着它浏览器就和结算域名保持连接、
# 同源提交订单）。在页面上标注一下，免得以为脚本卡在了一个奇怪的页面。
JS_LAUNCHPAD_BANNER = """
(msg) => {
  try {
    document.title = 'BOOTH bot 起跳页 - ' + msg;
    let d = document.getElementById('booth-bot-banner');
    if (!d) {
      d = document.createElement('div'); d.id = 'booth-bot-banner';
      d.style.cssText = 'font:14px/1.6 sans-serif;padding:10px 12px;margin:0 0 10px;background:#fff7d6;' +
                        'border:1px solid #e0c060;border-radius:6px;color:#333;white-space:normal';
      (document.body || document.documentElement).prepend(d);
    }
    d.textContent = 'BOOTH 抢购脚本的结算起跳页（这里显示 robots.txt 是正常的，请不要关闭）：' + msg;
  } catch (e) {}
}
"""


async def launchpad_banner(page, msg: str) -> None:
    try:
        await page.evaluate(JS_LAUNCHPAD_BANNER, msg)
    except Exception:
        pass


async def open_launchpad_page(page, timeout: float = 20.0) -> bool:
    """打开起跳页并确认它是正常页面（不是 Cloudflare 验证页）。
    如果出现验证页，等浏览器自动/人工通过；超时返回 False。"""
    deadline = time.time() + timeout
    for i in range(3):                      # 网络错误时重试（起跳页只是一个静态文件，可以随便刷新）
        try:
            await page.goto(LAUNCHPAD, wait_until="domcontentloaded", timeout=max(3000, timeout * 1000 / 2))
            break
        except Exception:
            if i == 2 or time.time() > deadline:
                return False
            await asyncio.sleep(0.3 * (i + 1))
    while time.time() < deadline:
        try:
            html = await page.content()
            if urlparse(page.url).netloc == "checkout.booth.pm" and not is_cf_challenge_html(html) \
                    and "Just a moment" not in html:
                await launchpad_banner(page, "等待开售（发现有货后会在这里直接提交订单）")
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
    if host in ("accounts.pixiv.net", "oauth.secure.pixiv.net") or path.startswith(("/customers/sign_in", "/users/sign_in",
                                                                                     "/users/auth/")):
        return NEED_LOGIN       # 第 12 轮：BOOTH 结算的登录页是 checkout.booth.pm/users/sign_in（之前只认 /customers/sign_in）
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


async def _nav_create(page, coro_fn, mark=None, timeout: float = 30000, legacy_dom_wait: bool = False,
                      sent_out: dict | None = None) -> int | None:
    """提交订单：只等到新页面的响应头到达（commit：URL 和状态码已确定 = 服务器已经处理完 create）就返回，
    不等页面加载。后面要操作哪个页面，就各自等哪个控件（支付页等按钮，错误页才等正文）。
    打点：create_call（调用提交）→ create_sent（浏览器实际发出 create 请求）→ create_commit（收到跳转响应）。
    返回新页面的 HTTP 状态码。注意：commit 只说明收到了响应，不代表付款成功。"""
    sent: dict = sent_out if sent_out is not None else {}

    def on_req(req) -> None:
        if "t" not in sent and req.method == "POST" and "/checkout/create" in req.url:
            sent["t"] = time.perf_counter()
    page.on("request", on_req)
    try:
        if mark:
            mark("create_call")
        async with page.expect_navigation(wait_until="commit", timeout=timeout) as nav:
            await coro_fn()
    finally:
        try:
            page.remove_listener("request", on_req)
        except Exception:
            pass
    if mark:
        if "t" in sent:
            mark("create_sent", sent["t"])
        mark("create_commit")
    status = None
    try:
        resp = await nav.value
        status = resp.status if resp else None
    except Exception:
        pass
    if legacy_dom_wait:      # 旧行为（对照测试用）：无条件等页面加载
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        if mark:
            mark("create_dom")
    return status


async def submit_form(page, selector: str, action: str | None = None) -> None:
    async def go():
        r = await page.evaluate(JS_SUBMIT_FORM, {"selector": selector, "action": action})
        if r != "ok":
            raise RuntimeError(f"找不到表单 {selector}")
    await _nav(page, go)


async def post_nav(page, action: str, fields: dict, token: str | None = None, timeout: float = 20000) -> int | None:
    """以表单跳转方式提交，等到目标页面（checkout 域名）加载完成。返回 HTTP 状态码。"""
    target = urlparse(action).netloc or urlparse(page.url).netloc
    async with page.expect_navigation(url=lambda u: urlparse(u).netloc == target or classify(u) is not None,
                                      wait_until="domcontentloaded", timeout=timeout) as nav:
        await page.evaluate(JS_POST_NAV, {"action": action, "fields": fields, "token": token})
    try:
        resp = await nav.value
        return resp.status if resp else None
    except Exception:
        return None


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
                     T: dict, t0: float, token: str | None = None, tries: int = 3) -> CheckoutResult | None:
    """把 page 带到最终确认页。成功返回 None，失败返回结果。
    遇到网络错误 / 错误页 / 白屏 / 按钮没加载出来：从起跳页重新提交 step3（只是读取确认页，不会下单），最多 tries 次。"""
    def mark(k: str) -> None:
        while k in T:          # 刷新确认页时不覆盖第一次的计时
            k += "'"
        T[k] = round((time.perf_counter() - t0) * 1000)

    last = ""
    for attempt in range(tries):
        if attempt:
            log(f"确认页异常（{last}）→ 第 {attempt + 1} 次重新进入确认页")
            mark("step3_retry")
            await asyncio.sleep(0.3 * attempt)
        r, last = await _goto_step3_once(page, uuid, cfg, route, profile, mark, token)
        if r is not None:
            r.timings = T
            return r
        if not last:
            return None
        T["step3_retries"] = attempt + 1
    p = await snapshot(page, f"{route}-not-confirm")
    return CheckoutResult(FAILED, page.url, f"{tries} 次都没有到达正常的最终确认页（{last}），快照 {p.name}", T,
                          retryable=True)


async def _confirm_ready(page, wait_s: float = 6.0) -> tuple[bool, str]:
    """确认页是否正常：有订单表单、按钮已显示。返回 (正常?, 异常描述)。"""
    deadline = time.time() + wait_s
    st: dict = {}
    while True:
        st = await page_state(page)
        if st.get("confirm_form") and st.get("submit_visible"):
            return True, ""
        if st.get("error") or st.get("cf") or st.get("waiting_room") or time.time() > deadline:
            break
        await asyncio.sleep(0.15)
    if st.get("confirm_form") and not st.get("submit_visible"):
        return False, "确认页的订单表单在，但按钮没有显示出来"
    return False, describe_state(st)


async def _goto_step3_once(page, uuid, cfg, route, profile, mark, token) -> tuple[CheckoutResult | None, str]:
    """一次尝试。返回 (结果, 可重试的异常描述)；两者都为空 = 已到达正常确认页。"""
    status = None
    if route == "direct_step3" and urlparse(page.url).netloc != "checkout.booth.pm":
        if not await open_launchpad_page(page, timeout=5):   # 没有准备好的起跳页时现开一个
            log("起跳页不可用（可能是 Cloudflare 验证页），退回 skip_step2")
            route = "skip_step2"
        mark("launchpad")
    if route == "direct_step3":
        try:
            status = await post_nav(page, f"{CHECKOUT}/checkout/step3", step3_fields(uuid, profile, cfg.payment_type),
                                    token=token)
            mark("direct_step3")
        except Exception as e:
            mark("direct_step3")
            await _back_to_launchpad(page)
            return None, f"提交 step3 网络异常 {type(e).__name__}"
    else:
        try:
            resp = await page.goto(f"{CHECKOUT}/checkout/step1?uuid={uuid}", wait_until="domcontentloaded")
            status = resp.status if resp else None
        except Exception as e:
            return None, f"打开 step1 网络异常 {type(e).__name__}"
        mark("step1")
        c = classify(page.url)
        if c:
            return CheckoutResult(c, page.url, "step1 被重定向", {}), ""
        if not await page.query_selector("form#new_order"):
            st = await page_state(page)
            if st.get("error") or st.get("blank") or (status or 0) >= 500:
                return None, f"step1 {describe_state(st)} status={status}"
            p = await snapshot(page, "step1-unknown")
            return CheckoutResult(FAILED, page.url, f"step1 页面结构未知，快照 {p.name}", {}), ""
        radio = f'input[name="order[payment_type]"][value="{cfg.payment_type}"]'
        if not await page.query_selector(radio):
            return CheckoutResult(FAILED, page.url,
                                  f"没有支付方式 {cfg.payment_type}，可选: {await payment_options(page)}", {}), ""
        await set_payment(page, cfg.payment_type)
        try:
            await submit_form(page, "form#new_order", "/checkout/step3" if route == "skip_step2" else None)
        except Exception as e:
            return None, f"提交 step1 网络异常 {type(e).__name__}"
        mark("step1->3" if route == "skip_step2" else "step2")
        if route == "standard" and _path(page.url)[1].endswith("/checkout/step2") \
                and not await page.query_selector("form.recaptcha-form"):
            if not await page.query_selector("form.new_shipping_address"):
                p = await snapshot(page, "step2-unknown")
                return CheckoutResult(FAILED, page.url, f"step2 找不到已保存地址表单，快照 {p.name}", {}), ""
            try:
                await submit_form(page, "form.new_shipping_address")
            except Exception as e:
                return None, f"提交 step2 网络异常 {type(e).__name__}"
            mark("step3")
    c = classify(page.url)
    if c:
        return CheckoutResult(c, page.url, f"{route} 被重定向", {}), ""
    # 4xx/5xx 的页面不会自己变成确认页：看一眼就判定，不要等满 6 秒（503 页面不一定有可识别的标题）
    # 页面已经加载完（domcontentloaded）还看不到订单表单 / 按钮：hedge_ms（默认 1.5 秒）后就重新进入确认页（第 13 轮，原来等 6 秒）
    ok, why = await _confirm_ready(page, wait_s=0.0 if (status or 0) >= 400 else
                                   (max(1.5, cfg.hedge_ms / 1000) if getattr(cfg, "hedge_ms", 0) else 6.0))
    if ok:
        return None, ""
    if status and status >= 500:
        why = f"{why} status={status}"
    if route == "direct_step3":
        await _back_to_launchpad(page)
    return None, why


async def _back_to_launchpad(page) -> None:
    """direct_step3 重试前回到起跳页（在错误页上提交表单不可靠）。"""
    try:
        await open_launchpad_page(page, timeout=6)
    except Exception:
        pass


PreCreateHook = Callable[[], Awaitable[str]]   # 返回 "ok" / "refresh" / "abort:原因" / "unverified:原因"


def verdict_stop(verdict: str, url: str, T: dict) -> CheckoutResult | None:
    """购物车核对结论 → 是否必须在提交前停下。只有「核对一致」(ok/refresh) 才允许提交：
    abort = 购物车与预期不符（可能被抢走 / 混入其它购买项）；
    unverified = 购物车读不到、无法确认 → 不提交（还没提交任何东西，可以安全重试）。"""
    if verdict.startswith("soldout"):      # 预期的商品不在购物车：被别人买走 / 售罄 → 本次结束，不重试
        return CheckoutResult(FAILED, url, verdict, T, retryable=False)
    if verdict.startswith("abort"):
        return CheckoutResult(ABORTED, url, verdict, T)
    if verdict.startswith("unverified"):
        return CheckoutResult(FAILED, url, verdict + "（未提交）", T, retryable=True)
    return None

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
async ({uuid, payment, csrf, siteKey, action, maxTries, tokenMode, hedgeMs}) => {
  const t0 = performance.now();
  // 卡住重发（第 13 轮）：确认页请求 hedgeMs 毫秒还没回来 → 再发一个一样的（第一个不取消），谁先回来用谁。
  // 只是读取确认页，不会下单；最坏情况多 1 个请求。只试一次的「提前取确认页」不用（它本来就发好几个）。
  const HEDGE = (maxTries || 3) > 1 ? (hedgeMs === undefined ? 1500 : hedgeMs) : 0;
  const MAX = maxTries || 3;      // 取确认页最多尝试几次（提前取确认页的实验只试 1 次：没取到就等加购完成再取）
  let stTries = 0, tokTries = 1, stErrs = [], hedges = 0;   // 放在 try 外面：出错时也能报告原始错误和尝试次数
  try {
    const g = window.grecaptcha && window.grecaptcha.enterprise;
    if (!g && tokenMode !== 'none') return {ok: false, err: 'recaptcha 未加载'};   // 只读确认页（none）不需要
    const tokOnce = () => Promise.race([
        new Promise((res, rej) => g.ready(() => g.execute(siteKey, {action}).then(res, rej))),
        new Promise((_, rej) => setTimeout(() => rej(new Error('reCAPTCHA 令牌超时 8s')), 8000))]);
    // tokenMode：new = 本次自己生成一个令牌（默认）；share-new = 生成并存起来；share = 用存起来的那个（没有就生成）；
    // none = 不要令牌（只读确认页的字段和金额，用来核对）。
    // 同一次下单尝试里的多次「提前取确认页」共用一个令牌，避免短时间内反复调用 reCAPTCHA。令牌只能用一次，
    // 每次下单尝试的第一次调用必须用 new / share-new。
    const mk = () => tokOnce().catch(() => { tokTries++; return tokOnce(); })   // 失败/超时再生成一次
      .then(t => ({t, done: performance.now()}));
    let tokRaw = null, tokShared = false, tokPremint = false;
    // 备用令牌（checkout.token_premint）：bot 事先生成好、放在 window.__bpPremint = {t, at}（at = Date.now()）。
    // 只用一次（取走就清掉），超过 100 秒不用（reCAPTCHA 令牌 2 分钟过期）。
    const pmRec = (tokenMode !== 'none' && window.__bpPremint) || null;
    const pm = pmRec && pmRec.t && Date.now() - pmRec.at < 100000 ? pmRec.t : null;
    if (tokenMode === 'none') {          // 只读确认页（核对用），不生成令牌
      tokRaw = Promise.resolve({t: '', done: performance.now()});
    } else if (tokenMode === 'share' && window.__bpTok && performance.now() - window.__bpTok.at < 90000) {
      tokRaw = window.__bpTok.p; tokShared = true;
    } else if (pm) {
      window.__bpPremint = null;
      tokPremint = true;
      tokRaw = Promise.resolve({t: pm, done: performance.now()});
      if (tokenMode === 'share' || tokenMode === 'share-new') window.__bpTok = {p: tokRaw, at: performance.now()};
    } else {
      tokRaw = mk();
      if (tokenMode === 'share' || tokenMode === 'share-new') {
        const rec = {p: tokRaw, at: performance.now()};
        window.__bpTok = rec;
        tokRaw.catch(() => { if (window.__bpTok === rec) window.__bpTok = null; });
      }
    }
    const tokP = tokRaw.then(x => ({t: x.t, ms: Math.max(0, x.done - t0)}));
    const meta = document.querySelector('meta[name="csrf-token"]');
    const body = new URLSearchParams({authenticity_token: csrf || (meta ? meta.content : ''),
                                      uuid, 'order[payment_type]': payment});
    // 取确认页：每次 6 秒超时；网络错误 / 5xx / 429 / 页面里没有订单表单时重试，最多 3 次
    // （只是读取确认页，不会下单，可以放心重试）
    // 正常情况下 step3 直接返回确认页（200）。售罄 / 购物车被清空时服务器会跳转到购物车（另一个域名），
    // 浏览器的 fetch 跟随跨域跳转会报 "Failed to fetch"——这时下一次改成不跟随跳转，直接确认「被跳走了」，
    // 不再白白重试几秒。
    // 只试一次时（提前取确认页）一开始就不跟随跳转：任何跳转都说明「还没准备好」，立刻知道，不去跟随跨域跳转
    let manual = MAX === 1;
    // 确认页请求拆成几个时刻（相对 t0，ms）：call 调用 fetch / sent 请求实际发出 / head 收到响应头 /
    // body 正文读完 / parse 解析完成。sent/head 来自浏览器的 Resource Timing（同源，精确到网络层），
    // 另记 newConn（是否新建了连接）、proto（h2/h3）——用来判断慢在网络/服务器还是本地。
    try { performance.setResourceTimingBufferSize(2000); performance.clearResourceTimings(); } catch (e) {}
    const rt = (since) => {
      try {
        const e = performance.getEntriesByType('resource')
          .filter(x => x.name.includes('/checkout/step3') && x.startTime >= since - 1).pop();
        if (!e) return {};
        return {sent: e.requestStart ? e.requestStart - t0 : null, head: e.responseStart ? e.responseStart - t0 : null,
                netEnd: e.responseEnd ? e.responseEnd - t0 : null,
                newConn: e.connectEnd > e.connectStart, proto: e.nextHopProtocol || '',
                dns: e.domainLookupEnd > e.domainLookupStart};
      } catch (e) { return {}; }
    };
    const post = () => {
      const ac = new AbortController(); const tm = setTimeout(() => ac.abort(), 6000);
      const call = performance.now();
      return fetch('/checkout/step3', {method: 'POST', body, credentials: 'include', signal: ac.signal,
                                       redirect: manual ? 'manual' : 'follow'})
        .then(async r => {
          const headJs = performance.now() - t0;
          if (r.type === 'opaqueredirect')
            return {url: '(跳转)', status: 302, html: '', redirected: true, ms: performance.now() - t0};
          const html = await r.text();
          const ms = performance.now() - t0;
          return {url: r.url, status: r.status, html, ms,
                  tm: {call: call - t0, headJs, body: ms, bytes: html.length, redir: r.redirected, ...rt(call)}};
        })
        .finally(() => clearTimeout(tm));
    };
    const hedged = () => new Promise((res, rej) => {
      let done = false, fails = 0, n = 1;
      const fin = (ok, v) => {
        if (done) return;
        if (ok) { done = true; res(v); } else if (++fails >= n) { done = true; rej(v); }
      };
      const go = () => post().then(v => fin(true, v), e => fin(false, e));
      go();
      if (HEDGE > 0) setTimeout(() => { if (!done) { n++; hedges++; go(); } }, HEDGE);
    });
    const stP = (async () => {
      let last = null;
      for (let i = 0; i < MAX; i++) {
        stTries = i + 1;
        try {
          const r = await hedged();
          if (r.redirected) return r;
          const bad = r.status >= 500 || r.status === 429 ||
                      (r.status === 200 && !r.html.includes('recaptcha-form') && !(r.url.includes('/cart') || r.url.includes('sign_in')));
          if (!bad) return r;
          last = r;
          stErrs.push(`status ${r.status}`);
        } catch (e) {
          last = e; stErrs.push(String(e).slice(0, 80));
          if (e && e.name === 'TypeError' && !manual && i < MAX - 1) { manual = true; continue; }   // 可能是跨域跳转：马上用不跟随方式再问一次
        }
        if (i < MAX - 1) await new Promise(res => setTimeout(res, 250 * (i + 1)));   // 最后一次失败后不再空等
      }
      if (last instanceof Error) throw last;
      return last;
    })();
    // 确认页一到就解析（不等令牌）：令牌偶尔比确认页慢时，解析和令牌重叠；「解析完成」也只算解析本身
    const parse = (st) => {
      const doc = new DOMParser().parseFromString(st.html, 'text/html');
      const f = doc.querySelector('form.recaptcha-form');
      if (!f) return {st};
      if ((f.dataset.siteKey && f.dataset.siteKey !== siteKey) || (f.dataset.action && f.dataset.action !== action))
        return {st, err: `reCAPTCHA 参数已变化 ${f.dataset.siteKey} ${f.dataset.action}`};
      const pairs = [];
      for (const el of f.elements) {
        if (!el.name || el.disabled) continue;
        if (['submit', 'button', 'image', 'reset'].includes(el.type)) continue;
        if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
        pairs.push([el.name, el.value]);
      }
      const sub = f.querySelector('input[type=submit][name], button[type=submit][name]');
      if (sub) pairs.push([sub.name, sub.value]);
      return {st, pairs, action: new URL(f.getAttribute('action'), st.url).href, parse: performance.now() - t0};
    };
    // 先等确认页：拿不到订单表单时立刻返回，不必再等令牌（令牌在后台继续生成，不影响）
    const pr = await stP.then(parse);
    const st = pr.st;
    if (pr.err) return {ok: false, err: pr.err};
    if (!pr.pairs) return {ok: false, err: `确认页没有订单表单（status ${st.status}，试了 ${stTries} 次）`, url: st.url,
                           login: ['/users/sign_in', '/users/auth/pixiv', 'accounts.pixiv.net'].some(k => ((st.url || '') + ' ' + (st.html || '').slice(0, 200000)).includes(k)),
                           status: st.status, step3Ms: Math.round(st.ms), stTries, stErrs, hedges,
                           toCart: st.url.includes('/cart') || !!st.redirected, totalMs: Math.round(performance.now() - t0)};
    const tok = await tokP;
    const pairs = pr.pairs;
    const k = pairs.findIndex(p => p[0] === 'g-recaptcha-response');
    if (k >= 0) pairs[k][1] = tok.t; else pairs.push(['g-recaptcha-response', tok.t]);
    const amt = pairs.find(p => p[0] === 'amount_of_customer_payment');
    const st3 = {};
    for (const [k2, v] of Object.entries({...(st.tm || {}), parse: pr.parse, ready: performance.now() - t0}))
      st3[k2] = typeof v === 'number' ? Math.round(v) : v;
    return {ok: true, pairs, action: pr.action,
            amount: amt ? Number(amt[1]) : null, step3Ms: Math.round(st.ms), tokenMs: Math.round(tok.ms),
            stTries, tokTries, tokShared, tokPremint, hedges, st3, totalMs: Math.round(performance.now() - t0)};
  } catch (e) {
    return {ok: false, err: String(e), stTries, tokTries, stErrs, totalMs: Math.round(performance.now() - t0)};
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


async def set_premint(page, token: str | None) -> bool:
    """把备用令牌放进起跳页（window.__bpPremint），下一次取确认页时直接用；token=None 清掉。"""
    try:
        await asyncio.wait_for(page.evaluate(
            "(t) => { window.__bpPremint = t ? {t, at: Date.now()} : null; return true; }", token), 3)
        return True
    except Exception:
        return False


async def has_premint(page) -> bool:
    try:
        return bool(await asyncio.wait_for(page.evaluate("() => !!(window.__bpPremint && window.__bpPremint.t)"), 3))
    except Exception:
        return False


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


async def fast_prepare(page, uuid: str, payment_type: str, csrf: str | None, max_tries: int = 3,
                       token_mode: str = "new", hedge_ms: int = 1500) -> dict:
    t_call = time.perf_counter()
    try:
        r = await page.evaluate(JS_FAST_PREPARE, {"uuid": uuid, "payment": payment_type, "csrf": csrf,
                                                  "siteKey": RECAPTCHA_SITE_KEY, "action": RECAPTCHA_ACTION,
                                                  "maxTries": max_tries, "tokenMode": token_mode, "hedgeMs": hedge_ms})
    except Exception as e:      # 页面崩溃/被跳走：退回普通路线
        r = {"ok": False, "err": f"页面异常 {e!r}"[:200]}
    if isinstance(r, dict):
        r["t_call"], r["t_done"] = t_call, time.perf_counter()     # 本机时钟（换算页面内计时用）
    return r


def early_hit_ok(prep: dict | None, expected_total, cfg) -> bool:
    """提前取到的确认页能不能直接用：取到了订单字段和金额，且金额与这次要买的商品相符。
    金额不符（比如加购还没生效时看到了购物车里的旧内容）不当作「中止」，只当作没命中、加购后再正常取一次。"""
    return bool(prep and prep.get("ok") and prep.get("amount") is not None and prep.get("pairs")
                and not _amount_bad(prep.get("amount"), expected_total, cfg))


def start_early_probes(page, uuid: str, payment_type: str, csrf: str | None, delays, add_t,
                       accept=None, order: str = "done") -> asyncio.Task:
    """提前取确认页：加购请求发出后（调用时刻 = 起点）按 delays 毫秒各试一次取确认页（只试一次、不跟随跳转、
    第一次开始生成令牌，之后的共用）；加购完成后不再发新的。正式流程（bot）和试验（probe_lab / probe_drill）共用。

    accept(r)：这份确认页能不能直接用（正式流程 = 有订单字段、金额和这次要买的商品相符）。默认只要求有字段和金额。
    order="done"（默认）：按「哪个先返回」核对，第一份通过 accept 的立刻采用；已经有能用的结果时不再发后面的。
      它取到结果的时刻 ≤ 按发出顺序等待的做法（后者采用的那份也在候选里，只可能更晚），而且不会因为第一份
      「有金额但不对」就整体判为没命中。
    order="sent"：旧做法（按发出顺序逐个等），只留给试验对照。
    结果 = 采用的那份（附 early_at / early_tries / probes），都不能用返回 {"early_tries": n, "probes": [...]}；
    probes = 每一次试探的记录 {at, sent, done, ok, valid}（毫秒，相对起点），用来离线比较两种顺序、算多发了几个请求。"""
    t0 = time.perf_counter()
    accept = accept or (lambda r: bool(r.get("ok") and r.get("amount") is not None))

    def rel(x) -> int | None:
        return round((x - t0) * 1000) if isinstance(x, (int, float)) else None

    async def run() -> dict:
        probes: list = []          # [(delay, task)]，按发出顺序
        recs: dict = {}
        found: list = []

        async def one(i: int, d: float) -> tuple:
            r = await fast_prepare(page, uuid, payment_type, csrf, max_tries=1,
                                   token_mode="share-new" if i == 0 else "share")
            try:
                ok = bool(accept(r))
            except Exception:
                ok = False
            recs[d] = {"at": d, "sent": rel(r.get("t_call")), "done": rel(r.get("t_done")),
                       "ok": bool(r.get("ok")), "valid": ok}
            return d, r, ok

        def take(d, r) -> dict:
            for _, rest in probes:   # 后面的结果不再需要
                if not rest.done():
                    rest.add_done_callback(lambda f: f.cancelled() or f.exception())
            n = [x for x, _ in probes].index(d) + 1
            return {**r, "early_at": d, "early_tries": len(probes), "early_rank": n,
                    "probes": [recs.get(x, {"at": x}) for x, _ in probes]}

        def harvest(done) -> None:
            if order != "done":
                return
            fin = [f.result() for f in done if not f.cancelled() and f.exception() is None]
            fin = [x for x in fin if x[2]]
            if fin and not found:
                found.append(min(fin, key=lambda x: x[1].get("t_done") or 0))

        for i, d in enumerate(delays):
            while not found and not add_t.done():
                wait = t0 + d / 1000 - time.perf_counter()
                if wait <= 0:
                    break
                live = {t for _, t in probes if not t.done()} if order == "done" else set()
                done, _ = await asyncio.wait({add_t} | live, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                harvest(done - {add_t})
            if found or add_t.done():
                break                      # 已经有能用的 / 加购已经完成：不再发新的
            probes.append((d, asyncio.ensure_future(one(i, d))))
        if order == "done":
            live = {t for _, t in probes}
            while not found and live:
                done, live = await asyncio.wait(live, return_when=asyncio.FIRST_COMPLETED)
                harvest(done)
            if found:
                return take(found[0][0], found[0][1])
        else:
            for d, p in probes:        # 旧做法：第一份「有字段和金额」的就交出去（能不能用由调用方再判断）
                _, r, _ok = await p
                if r.get("ok") and r.get("amount") is not None:
                    return take(d, r)
        return {"early_tries": len(probes), "probes": [recs.get(x, {"at": x}) for x, _ in probes]}
    return asyncio.ensure_future(run())


# 预算字段提前提交（试验）：确认页里每次都会变的只有这两个字段，其余字段（地址、店铺 uuid、金额 = 商品价 + 运费、
# 付款方式…）对同一件商品是固定的。用之前取到的确认页字段当模板，换上新的 CSRF 和令牌即可提交。
SPEC_VOLATILE = ("authenticity_token", "g-recaptcha-response")


def spec_pairs(template: list, csrf: str | None, token: str) -> list:
    out = []
    for k, v in template:
        if k == "authenticity_token" and csrf:
            v = csrf
        elif k == "g-recaptcha-response":
            v = token
        out.append([k, v])
    if not any(k == "g-recaptcha-response" for k, _ in out):
        out.append(["g-recaptcha-response", token])
    return out


def pairs_diff(a: list | None, b: list | None) -> list[str]:
    """两组订单字段（不看每次都会变的 CSRF / 令牌）有哪些字段名不同；[] = 完全一致。"""
    if not a or not b:
        return ["(缺少字段)"]
    from collections import Counter
    ca = Counter((k, v) for k, v in a if k not in SPEC_VOLATILE)
    cb = Counter((k, v) for k, v in b if k not in SPEC_VOLATILE)
    return sorted({k for k, _ in (ca - cb) + (cb - ca)})


PIXIV_CARD_CONFIRM = "payment.pixiv.net/paypal/advancedCheckout/v2/confirm"

# 表单里读出订单字段（确认页按钮没加载出来时，用页面上的表单 + 官方脚本生成的令牌提交）
JS_FORM_PAIRS = """
() => {
  const f = document.querySelector('form.recaptcha-form');
  if (!f) return null;
  const pairs = [];
  for (const el of f.elements) {
    if (!el.name || el.disabled) continue;
    if (['submit', 'button', 'image', 'reset'].includes(el.type)) continue;
    if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
    if (el.name !== 'g-recaptcha-response') pairs.push([el.name, el.value]);
  }
  const sub = f.querySelector('input[type=submit][name], button[type=submit][name]');
  if (sub) pairs.push([sub.name, sub.value]);
  return {pairs, action: new URL(f.getAttribute('action'), location.href).href};
}
"""


def is_locked_url(url: str) -> bool:
    """点了 pixiv 支付确认之后进入 PayPal / 发卡行的 3D 验证页（开始约 5 分钟付款时限；库存要到付款完成才占住）。"""
    u = urlparse(url)
    host = u.netloc
    # 只认真实网页：浏览器的网络错误页（chrome-error://chromewebdata/）、about:blank 等不是 3D 验证页
    if u.scheme not in ("http", "https") or not host:
        return False
    if "paypal.com" in host:
        return True
    return not (host.endswith("pixiv.net") or host.endswith("booth.pm") or host in ("about:blank",))


PAY_BTN = "#payment-confirm button:not([disabled]), #payment-confirm [type=submit]:not([disabled])"
JS_PAY_BTN_READY = """
(sel) => {
  const b = document.querySelector(sel);
  if (!b) return false;
  const r = b.getBoundingClientRect(), cs = getComputedStyle(b);
  return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
}
"""


# 鼠标直接点击（pay_click: mouse）用：按钮滚到视口中央，返回中心坐标
JS_PAY_BTN_BOX = """
(sel) => {
  const b = document.querySelector(sel);
  if (!b) return null;
  b.scrollIntoView({block: 'center', inline: 'center'});
  const r = b.getBoundingClientRect(), cs = getComputedStyle(b);
  if (!(r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none')) return null;
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
}
"""


# pixiv 支付确认页：读页面上显示的金额（¥1,270 / 1,270円 / JPY 1,270 等写法）和「取消 / 返回」链接。
# 只返回数字和金额前面几个字（数字打码），不返回整页内容（页面上可能有姓名 / 卡号尾数）。
JS_PAY_PAGE_INFO = """
(expected) => {
  const txt = ((document.body && document.body.innerText) || '').slice(0, 20000);
  const re = /[¥￥]\\s*([\\d,]{1,9})|([\\d,]{1,9})\\s*(?:円|JPY)|JPY\\s*([\\d,]{1,9})/g;
  const amounts = [], ctx = [];
  let m;
  while ((m = re.exec(txt)) && ctx.length < 20) {
    const n = Number((m[1] || m[2] || m[3] || '').replace(/,/g, ''));
    if (!Number.isFinite(n) || n <= 0) continue;
    if (!amounts.includes(n)) amounts.push(n);
    ctx.push(txt.slice(Math.max(0, m.index - 14), m.index).replace(/\\s+/g, ' ').replace(/\\d/g, '#') + ' → ' + n);
  }
  const cancel = [];
  for (const el of document.querySelectorAll('a, button, input[type=submit], input[type=button]')) {
    const t = ((el.innerText || el.value || '') + '').trim();
    if (!/キャンセル|戻る|もどる|cancel|back|取消|返回/i.test(t) || t.length > 40) continue;
    let path = '';
    try { if (el.href) { const u = new URL(el.href); path = u.host + u.pathname; } } catch (e) {}
    cancel.push({text: t.slice(0, 30), tag: el.tagName.toLowerCase(), path, form: !!el.form});
    if (cancel.length >= 6) break;
  }
  return {amounts, ctx, cancel, hit: expected != null && amounts.includes(Number(expected))};
}
"""


# coban 支付页（还没见过真实页面）：只记录按钮 / 表单的文字和去向（不含金额以外的数字、不读输入框），
# 下一轮据此写准确的自动点击。
JS_PAGE_BUTTONS = """
() => {
  const out = [];
  for (const el of document.querySelectorAll('button, input[type=submit], input[type=button], a[role=button], form')) {
    let t = el.tagName === 'FORM' ? '' : ((el.innerText || el.value || '') + '').trim().replace(/\\s+/g, ' ').slice(0, 30);
    t = t.replace(/\\d/g, '#');
    let to = '';
    try {
      const a = el.tagName === 'FORM' ? el.getAttribute('action') : (el.form ? el.form.getAttribute('action') : el.getAttribute('href'));
      if (a) { const u = new URL(a, location.href); to = u.host + u.pathname.replace(/\\d{3,}/g, '#'); }
    } catch (e) {}
    out.push({tag: el.tagName.toLowerCase(), t, to, dis: !!el.disabled, id: el.id || '', cls: (el.className || '').toString().slice(0, 40)});
    if (out.length >= 15) break;
  }
  return {host: location.host, path: location.pathname.replace(/\\d{3,}/g, '#'), title: document.title.slice(0, 40), els: out};
}
"""


async def page_buttons(page) -> dict:
    try:
        return await asyncio.wait_for(page.evaluate(JS_PAGE_BUTTONS), 3)
    except Exception as e:
        return {"err": repr(e)[:80]}


# coban 付款页（coban.pixiv.net/usages/<id>，标题「利用内容の確認」）：读「お支払い額」「残高」和「支払う」按钮。
# 第 4 轮录屏：BOOTH 提交后先到 /clearance（过渡页，按钮都没有文字），没登录时跳 accounts.pixiv.net 授权再回来，
# 然后前端路由到 /usages/<id>：支付服务 BOOTH、应付 100 コバン、余额、底部「支払う」。
JS_COBAN_USAGE = r"""
() => {
  const txt = (document.body && document.body.innerText) || '';
  const num = (re) => { const m = txt.match(re); return m ? parseInt(m[1].replace(/[,，]/g, ''), 10) : null; };
  let btn = null, charge = false;
  for (const el of document.querySelectorAll('button, [role=button], input[type=submit], a')) {
    const t = ((el.innerText || el.value || '') + '').replace(/\s+/g, '');
    if (t === '支払う' && !btn) btn = el;
    if (t === 'チャージする') charge = true;
  }
  const rem = txt.match(/([0-9]{1,2}:[0-9]{2})\s*以内/);
  const r = btn ? btn.getBoundingClientRect() : null;
  return {
    host: location.host, path: location.pathname.replace(/[0-9a-f-]{16,}/gi, '#'), title: document.title.slice(0, 40),
    amount: num(/お支払い額[^0-9]{0,30}([0-9][0-9,，]*)/),
    balance: num(/(?:総保有コバン|残高)[^0-9]{0,30}([0-9][0-9,，]*)/),
    short: num(/([0-9][0-9,，]*)\s*コバン足りません/), charge, remain: rem ? rem[1] : null,
    btn: btn ? {dis: !!btn.disabled || btn.getAttribute('aria-disabled') === 'true', vis: !!(r && r.width > 0 && r.height > 0),
                cls: (btn.className || '').toString().slice(0, 40)} : null,
    ctx: ((txt.match(/お支払い額[\s\S]{0,30}/) || [''])[0] + ' | ' +
          (txt.match(/(?:総保有コバン|残高)[\s\S]{0,30}/) || [''])[0] + ' | ' +
          (txt.match(/[^\n]{0,20}足りません/) || [''])[0]).replace(/\s+/g, ' ')
  };
}
"""


async def coban_usage_info(page) -> dict:
    try:
        return await asyncio.wait_for(page.evaluate(JS_COBAN_USAGE), 3)
    except Exception as e:
        return {"err": repr(e)[:80]}


def coban_verdict(info: dict, expected: int | None) -> tuple[str, str]:
    """coban 付款页能不能点「支払う」：
    ready = 按钮可点、金额 = 确认页金额、余额够；wait = 按钮还没出来 / 还不能点；
    mismatch = 金额对不上（不点）；short = 余额不够（不点，赶紧充值）；unknown = 读不到金额（自动点击不点）。"""
    b = info.get("btn")
    am, bal = info.get("amount"), info.get("balance")
    if info.get("short") or (info.get("charge") and not b):
        # 第 26 轮实测：余额不够时付款页照样打开（订单已锁住），没有「支払う」，写「支払いには N コバン足りません」+「チャージする」
        need = info.get("short") or (am - bal if am is not None and bal is not None else None)
        return "short", (f"⚠ coban 余额 {bal if bal is not None else '?'} 不够付 {am if am is not None else '?'}"
                         + (f"（还差 {need} コバン）" if need else ""))
    if not b or b.get("dis") or not b.get("vis"):
        return "wait", "「支払う」还不能点"
    if am is None:
        return "unknown", f"没读到お支払い額（{info.get('ctx', '')[:40]}）"
    if expected is not None and am != expected:
        return "mismatch", f"⚠ coban 应付 {am} 和确认页金额 {expected} 円对不上"
    if bal is not None and bal < am:
        return "short", f"⚠ coban 余额 {bal} 不够付 {am}"
    return "ready", f"お支払い額 {am}" + (f" / 残高 {bal}" if bal is not None else "")


async def click_coban_pay(page) -> str:
    """只点一次「支払う」（页面上的按钮，和手点一样）。"""
    try:
        await page.get_by_role("button", name="支払う", exact=True).first.click(timeout=3000)
        return "clicked"
    except Exception as e:
        return f"点击失败 {e!r}"[:100]


async def pay_page_info(page, expected) -> dict:
    try:
        return await asyncio.wait_for(page.evaluate(JS_PAY_PAGE_INFO, expected), 3)
    except Exception as e:
        return {"amounts": [], "ctx": [], "cancel": [], "hit": False, "err": repr(e)[:80]}


def pay_amount_verdict(info: dict, expected) -> tuple[str, str]:
    """ok = 页面上有这个金额；unknown = 没读到任何金额（照常点）；mismatch = 有金额但都对不上。"""
    am = info.get("amounts") or []
    if expected is None:
        return "unknown", f"pixiv 支付页金额 {am or '读不到'}（没有可比的确认页金额）"
    if not am:
        return "unknown", f"pixiv 支付页上没读到金额（应为 {expected} 円）"
    if info.get("hit"):
        return "ok", f"pixiv 支付页金额 {expected} 円 ✔"
    return "mismatch", f"⚠ pixiv 支付页显示的金额 {am} 和确认页 {expected} 円对不上"


async def _click_pay(page, btn, mode: str) -> None:
    """pw = Playwright 的 click（先做可见/稳定/可点击检查，和以前一样）；
    mouse = 直接在按钮中心发一次真实的鼠标点击事件（浏览器里和人手点完全一样，是可信事件），省掉那几项检查。"""
    if mode == "mouse":
        box = await page.evaluate(JS_PAY_BTN_BOX, PAY_BTN)
        if box:
            await page.mouse.click(box["x"], box["y"])
            return
    await btn.first.click()


async def wait_pay_button(page, timeout_s: float) -> bool:
    """每 30ms 查一次按钮是否可点。Playwright 的 wait_for 等得越久重试间隔越大（最后 500ms 一次），
    提交后立刻开始等时反而发现得晚；这里通过 CDP 直接查询，后台标签页也不受定时器节流影响。"""
    end = time.perf_counter() + timeout_s
    n = 0
    while time.perf_counter() < end:
        try:
            if await page.evaluate(JS_PAY_BTN_READY, PAY_BTN):
                return True
            n += 1
            if n % 30 == 0:     # 约每秒看一次是不是错误页（纸片人等）：是就不必等满超时，直接去刷新
                st = await page_state(page)
                if st.get("error"):
                    return False
        except Exception:
            pass        # 页面正在切换文档：下一轮再查
        await asyncio.sleep(0.03)
    return False


async def confirm_pixiv_payment(page, timeout: float = 20.0, max_clicks: int = 2,
                                max_reloads: int = 3, mark=None, click_mode: str = "pw",
                                expected_amount: int | None = None, amount_check: str = "warn",
                                no_click: bool = False, info_out: dict | None = None) -> tuple[str, str]:
    """银行卡（ucc）：BOOTH 提交订单后会跳到 pixiv 自己的支付确认页（payment.pixiv.net），
    点了这里的确认按钮才会进入 PayPal 3D 验证（发卡行 App 收到确认请求，约 5 分钟时限）。
    返回 (状态, 说明)：状态 = locked（已进入 3D 验证页）/ unknown（点了但没确认到跳转）/ failed（没能点）/
    mismatch（页面金额对不上且 amount_check=stop，没点）/ ready（no_click：试验用，停在按钮可点，没点）。
    - 点之前读页面上显示的金额和 expected_amount 核对（结果写进 info_out）。
    - 按钮没加载出来、错误页、白屏：刷新这个确认页（GET，安全）后再等按钮，最多 max_reloads 次。
    - 点击后没有跳转、仍停在确认页且按钮可用：再点一次（还没进入 3D 验证，安全），最多 max_clicks 次。"""
    deadline = time.time() + 90
    clicks = reloads = 0
    btn = page.locator(PAY_BTN)
    while time.time() < deadline:
        if is_locked_url(page.url):
            return "locked", f"已进入 3D 验证页（{urlparse(page.url).netloc}）"
        if PIXIV_CARD_CONFIRM not in page.url:
            st = await page_state(page)
            if clicks:
                p = await snapshot(page, "pixiv-confirm-after")
                return "unknown", f"点击 pixiv 支付确认后到了{describe_state(st)}，请查看浏览器；快照 {p.name}"
            return "failed", f"不在 pixiv 支付确认页：{describe_state(st)}"
        if not await wait_pay_button(page, timeout if not reloads else 10):
            st = await page_state(page)
            if reloads >= max_reloads:
                p = await snapshot(page, "pixiv-confirm-nobutton")
                return "failed", f"pixiv 支付确认按钮没有出现（{describe_state(st)}，已刷新 {reloads} 次），" \
                                 f"请手动点击；快照 {p.name}"
            reloads += 1
            log(f"pixiv 支付确认页异常（{describe_state(st)}）→ 刷新（第 {reloads} 次）", tag="pay")
            try:
                await page.reload(wait_until="domcontentloaded", timeout=20000)
            except Exception:
                pass
            continue
        if clicks >= max_clicks:
            return "unknown", f"已点击 {clicks} 次 pixiv 支付确认，仍没有进入 3D 验证页，请查看浏览器"
        if not clicks:
            if mark:
                mark("pay_ready")            # 支付页按钮可以点了
            if amount_check != "off" or no_click:
                info = await pay_page_info(page, expected_amount)
                verdict, vmsg = pay_amount_verdict(info, expected_amount)
                info["verdict"] = verdict
                if info_out is not None:
                    info_out.update(info)
                log(vmsg + (f"（页面上的金额：{info.get('ctx')[:4]}）" if verdict == "mismatch" else ""), tag="pay")
                if verdict == "mismatch" and amount_check == "stop":
                    return "mismatch", f"{vmsg}，按设置（pay_amount_check: stop）没有点击，请在浏览器里查看后决定"
            if no_click:
                return "ready", "停在 pixiv 支付确认页（按钮可点，试验模式未点击）"
        clicks += 1
        t0 = time.perf_counter()
        try:
            async with page.expect_navigation(url=lambda u: PIXIV_CARD_CONFIRM not in u, wait_until="commit",
                                              timeout=25000):
                await _click_pay(page, btn, click_mode)
                if mark and clicks == 1:
                    mark("pay_click")      # 点击事件已经发出
        except Exception as e:
            log(f"点击 pixiv 支付确认后 25 秒没有跳转（{type(e).__name__}）", tag="pay")
            continue          # 回到循环开头：已进入 3D 就返回；还在确认页、按钮可用就再点一次
        if not is_locked_url(page.url):      # 中间可能经过 pixiv 的跳转页：再等一下 3D 验证页
            try:
                await page.wait_for_url(lambda u: is_locked_url(u), timeout=10000, wait_until="commit")
            except Exception:
                pass
        ms = (time.perf_counter() - t0) * 1000
        if is_locked_url(page.url):
            if mark:
                mark("pay_locked")
            return "locked", f"已点击 pixiv 支付确认，{ms:.0f}ms 后进入 3D 验证页（{urlparse(page.url).netloc}）"
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
    st = await page_state(page)
    if is_locked_url(page.url):
        return "locked", f"已进入 3D 验证页（{urlparse(page.url).netloc}）"
    p = await snapshot(page, "pixiv-confirm-result")
    return "unknown", f"点击 pixiv 支付确认后到了 {describe_state(st)}，请查看浏览器；快照 {p.name}"


async def _after_create(page, T: dict, amount: int | None, cfg: Config | None = None,
                        status: int | None = None, mark=None) -> CheckoutResult:
    """根据 commit 时已经确定的 URL 分类；只有需要读正文才能判断的页面才等 DOM。"""
    c = classify(page.url)
    if c == NEED_3DS and PIXIV_CARD_CONFIRM in page.url and (cfg is None or cfg.auto_confirm_payment):
        t0 = time.perf_counter()
        info: dict = {}
        state, msg = await confirm_pixiv_payment(
            page, mark=mark, click_mode=getattr(cfg, "pay_click", "pw") if cfg else "pw", expected_amount=amount,
            amount_check=getattr(cfg, "pay_amount_check", "warn") if cfg else "warn",
            no_click=bool(getattr(cfg, "pay_no_click", False)) if cfg else False, info_out=info)
        T["pay_confirm_ms"] = round((time.perf_counter() - t0) * 1000)
        log(msg, tag="pay")
        if state == "locked":
            r = CheckoutResult(LOCKED, page.url, f"已进入 3D，等待确认：{msg}。请立刻到手机发卡行 App 确认付款（约 5 分钟时限；付款完成前库存没被占住）", T, amount)
        else:
            r = CheckoutResult(NEED_3DS, page.url, f"BOOTH 订单已提交，但还没进入 3D 验证：{msg}", T, amount)
        r.pay_info = info or None
        return r
    if c in (NEED_COBAN, NEED_3DS):
        msg = ("已锁单：订单已生成、库存已占住（coban 未付款 15 分钟后自动取消），请在 coban 付款页点「支払う」"
               if c == NEED_COBAN else "订单已提交，等待支付确认（银行卡：付款完成才占住库存，请马上确认）")
        return CheckoutResult(c, page.url, msg, T, amount, page=page)
    host, path = _path(page.url)
    if host == "checkout.booth.pm" and path.startswith("/checkout/step"):
        p = await snapshot(page, "create-back")
        return CheckoutResult(FAILED, page.url, f"确认后回到结算步骤（库存不足或校验失败，未成交），快照 {p.name}", T,
                              amount, retryable=True)
    if c == CART_EMPTY:
        return CheckoutResult(FAILED, page.url, "确认后回到购物车（可能已售罄或支付失败）", T, amount)
    try:      # 不是已知的支付页：要读正文才能判断（错误页 / 仍是确认页 / 完成页）
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    st = await page_state(page)
    if st.get("confirm_form") and not st.get("error"):
        p = await snapshot(page, "create-rejected")
        return CheckoutResult(FAILED, page.url, f"提交后仍是确认页（金额/字段校验未通过，未成交），快照 {p.name}", T,
                              amount, retryable=True)
    if st.get("error") or st.get("blank") or (status or 0) >= 500:
        p = await snapshot(page, "create-error-page")
        return CheckoutResult(NEED_HUMAN, page.url, f"提交后到了{describe_state(st)}（HTTP {status}），结果不明确；"
                                                    f"快照 {p.name}", T, amount, retryable=_pre_lock(cfg))
    p = await snapshot(page, "create-result")
    ok = bool(re.search(r"complete|thank|orders", path))
    return CheckoutResult(SUCCESS if ok else NEED_HUMAN, page.url, f"确认后的页面已保存为 {p.name}", T, amount)


def cart_verdict(res: dict, expected: dict) -> str:
    """购物车核对结论（正式流程和演练共用）：按购买项 ID + 数量核对，不是只看金额。
    ok = 一致；refresh = 修正后一致（需要重新取确认页刷新金额）；soldout = 预期的商品不在了；
    abort = 有移除不掉的其它商品等；unverified = 读不到。"""
    if res.get("verified") is False:
        return f"unverified: 购物车连续读取失败（{str(res.get('error', ''))[:60]}），无法确认内容"
    if not res.get("clean"):
        missing = [v for v in expected if v not in {str(i["vid"]) for i in res.get("after", [])}]
        if missing:
            return f"soldout: {missing} 不在购物车（已被别人买走或售罄）"
        return f"abort: 购物车与预期不符 {res.get('after')}（预期 {expected}）"
    return "refresh" if res.get("changed") else "ok"


def amount_stop(amount, expected_total, cfg, url: str, T: dict) -> CheckoutResult | None:
    """金额核对（正式流程和演练共用）：读不到金额 = 无法核对 → 不提交（可重试）；超出范围 = 中止。"""
    if amount is None:
        return CheckoutResult(FAILED, url, "确认页金额读取失败，无法核对（未提交）", T, None, retryable=True)
    bad = _amount_bad(amount, expected_total, cfg)
    if bad:
        return CheckoutResult(ABORTED, url, bad, T, amount)
    return None


def _pre_lock(cfg: Config | None) -> bool:
    """银行卡（ucc）在点 pixiv 支付确认之前不会进入 3D 验证，商品还在购物车里：提交结果不明确时可以安全地重走结算。"""
    return bool(cfg and cfg.payment_type == "ucc" and cfg.checkout_retries > 0)


def _probe_note(p: dict | None) -> str:
    """每次提前试探：@发出时刻→返回时刻（✔能用 / ✘不能用）。"""
    ps = (p or {}).get("probes") or []
    if not ps:
        return ""
    return " " + " ".join(f"@{x.get('at'):g}→{x.get('done', '?')}ms{'✔' if x.get('valid') else '✘'}" for x in ps)


def _amount_bad(amount, expected_total, cfg) -> str | None:
    if expected_total is not None and amount is not None:
        if amount < expected_total or amount > expected_total + cfg.max_extra_yen:
            return (f"金额异常：确认页 {amount} 円，商品合计 {expected_total} 円"
                    f"（允许额外 {cfg.max_extra_yen} 円）。可能混入了其它商品")
    return None


async def _fast_path(page, shop_uuid, cfg, *, tag, T, t0, token, expected_total, pre_create, stop,
                     early=None):
    """返回 CheckoutResult；返回 None 表示快速路线走不通，需要退回普通路线（此时尚未下单）。
    early：加购请求发出后就开始的「提前取确认页」任务（结果是 fast_prepare 的返回值，或 None）。
    命中（取到的确认页里已经是这次的商品、金额相符）就直接用；没命中再正常取一次（共用它已经开始生成的令牌）。"""
    mark = make_marker(T, t0)

    async def prepare() -> dict:
        if early is not None:
            try:
                p = await early
            except (Exception, asyncio.CancelledError):
                p = None
            if early_hit_ok(p, expected_total, cfg):
                T["early"] = (f"命中@{p.get('early_at')}ms（共发 {p.get('early_tries')} 个，采用第 {p.get('early_rank', '?')} 个）"
                              + _probe_note(p))
                return p
            T["early"] = f"未命中（试了 {(p or {}).get('early_tries', 0)} 次）" + _probe_note(p)
            return await fast_prepare(page, shop_uuid, cfg.payment_type, token,
                                      token_mode="share" if (p or {}).get("early_tries") else "new", hedge_ms=cfg.hedge_ms)
        return await fast_prepare(page, shop_uuid, cfg.payment_type, token, hedge_ms=cfg.hedge_ms)

    prep_t = asyncio.ensure_future(prepare())
    if pre_create:
        # 购物车核对通常比确认页数据先出结论：如果它已经确定「商品不在购物车 / 购物车不对」，
        # 不必再等确认页（售罄时确认页请求可能要失败重试好几秒）——立刻结束，尽早回到监控。
        ver_t = asyncio.ensure_future(pre_create())
        await asyncio.wait({prep_t, ver_t}, return_when=asyncio.FIRST_COMPLETED)
        if ver_t.done() and not prep_t.done() and not ver_t.exception():
            v = ver_t.result()
            if v.startswith(("soldout", "abort")):
                mark("cart_check_wait")
                prep_t.add_done_callback(lambda t: t.cancelled() or t.exception())   # 后台读确认页，结果不再需要
                return verdict_stop(v, page.url, T)
    prep = await prep_t
    mark("fast_prepare")
    T["fast_tries"] = f"{prep.get('stTries', 1)}/{prep.get('tokTries', 1)}"
    if prep.get("hedges"):
        T["fast_hedges"] = prep["hedges"]
        log(f"确认页请求 {cfg.hedge_ms}ms 没回来，又发了 {prep['hedges']} 个（谁先回来用谁）", tag=tag)
    if not prep.get("ok") and prep.get("login"):      # 结算登录失效：退回普通路线也一样，马上让人处理
        return CheckoutResult(NEED_LOGIN, prep.get("url") or page.url,
                              "BOOTH 结算要求重新登录（Sign in by pixiv）：在 Chrome 里点登录、选账号后程序会继续", T)
    if not prep.get("ok") and prep.get("toCart"):     # 确认页跳回购物车：多半是刚售罄，退回普通路线也没用
        return CheckoutResult(FAILED, page.url, f"确认页被跳转走（回购物车，可能刚售罄）{prep.get('stErrs') or ''}", T,
                              retryable=True)
    if not prep.get("ok"):
        log(f"快速路线准备失败：{prep.get('err')} {prep.get('stErrs') or ''}，退回普通路线", tag=tag)
        return None
    T["fast_step3_ms"], T["fast_token_ms"] = prep.get("step3Ms"), prep.get("tokenMs")
    if prep.get("tokPremint"):
        T["fast_tok_premint"] = True
    T["fast_st3"], T["fast_total_ms"] = prep.get("st3"), prep.get("totalMs")   # 确认页请求拆分时刻（相对页面内起点）
    T["fast_js0_perf"] = prep.get("t_call")      # 本机时钟：这次确认页请求在页面内的计时起点
    if pre_create:
        verdict = await pre_create()
        mark("cart_check_wait")
        stop_r = verdict_stop(verdict, page.url, T)
        if stop_r:
            return stop_r
        if verdict == "refresh":
            prep = await fast_prepare(page, shop_uuid, cfg.payment_type, token, hedge_ms=cfg.hedge_ms)
            mark("fast_prepare")
            if not prep.get("ok"):
                return None
            T["fast_st3"], T["fast_total_ms"], T["fast_js0_perf"] = prep.get("st3"), prep.get("totalMs"), prep.get("t_call")
    amount = prep.get("amount")
    stop_r = amount_stop(amount, expected_total, cfg, page.url, T)
    if stop_r:
        return stop_r
    if stop:
        return CheckoutResult(READY, page.url,
                              f"dry-run（快速路线）：订单字段 {len(prep['pairs'])} 个与令牌已就绪，未提交", T, amount)
    if not cfg.auto_click_create:
        return None   # 需要人工点击：退回普通路线显示确认页
    log(f"快速提交订单（金额 {amount} 円；只提交一次）", tag=tag)
    res = await _submit_create_flag(page, cfg, T, mark, prep["action"], prep["pairs"], amount, "fast-create-timeout")
    res.detail = "[快速路线] " + res.detail
    return res


async def _submit_create(page, cfg, T, mark, action, pairs, amount, snap_name) -> CheckoutResult:
    sent: dict = {}
    try:
        status = await _nav_create(page, lambda: page.evaluate(JS_POST_PAIRS_NAV, {"action": action, "pairs": pairs}),
                                   mark=mark, legacy_dom_wait=cfg.legacy_dom_wait, sent_out=sent)
    except Exception as e:
        mark("create")
        if "t" not in sent:
            # 浏览器根本没有发出 create 请求：服务器不可能收到 → 未成交，可以放心重试
            return CheckoutResult(FAILED, page.url, f"提交请求没有发出（{type(e).__name__}），未成交", T, amount,
                                  retryable=True, not_sent=True)
        mark("create_sent", sent["t"])
        p = await snapshot(page, snap_name)
        return CheckoutResult(NEED_HUMAN, page.url,
                              f"提交后未检测到跳转（{type(e).__name__}，请求已发出，结果未知），快照 {p.name}", T, amount,
                              retryable=_pre_lock(cfg))
    mark("create")
    return await _after_create(page, T, amount, cfg, status, mark=mark)


async def _submit_create_flag(*a, **k) -> CheckoutResult:
    r = await _submit_create(*a, **k)
    r.submitted = not r.not_sent
    return r


async def run_checkout(page, shop_uuid: str, cfg: Config, *, tag: str = "checkout",
                       route: str | None = None, profile: dict | None = None,
                       expected_total: int | None = None, pre_create: PreCreateHook | None = None,
                       stop_before_create: bool | None = None, token: str | None = None,
                       fast: bool | None = None, early=None) -> CheckoutResult:
    stop = cfg.dry_run if stop_before_create is None else stop_before_create
    route = route or cfg.route
    fast = cfg.fast_create if fast is None else fast
    T: dict[str, float] = {}
    t0 = time.perf_counter()
    mark = make_marker(T, t0)

    def done(r: CheckoutResult) -> CheckoutResult:
        r.t0 = t0
        if r.timings is None:
            r.timings = T
        return r

    if fast and route == "direct_step3" and urlparse(page.url).netloc == "checkout.booth.pm":
        asyncio.ensure_future(launchpad_banner(page, "发现有货，正在结算…"))   # 不等它
        res = await _fast_path(page, shop_uuid, cfg, tag=tag, T=T, t0=t0, token=token,
                               expected_total=expected_total, pre_create=pre_create, stop=stop, early=early)
        if res is not None and res.status == FAILED and "未成交" in res.detail:
            # 服务器明确拒绝（回到结算步骤 / 仍是确认页）= 没有成交，可以安全地再试一次。
            # 先在同一页面里重新取确认页 + 新令牌（约 0.2s）：如果此时已被跳回购物车（刚售罄）马上就知道，
            # 不必整页跳转（约 1.3s）才发现。取不到时才退回普通路线。
            log("快速提交被服务器拒绝（未成交），重新取确认页再试一次", tag=tag)
            res = await _fast_path(page, shop_uuid, cfg, tag=tag, T=T, t0=t0, token=None,
                                   expected_total=expected_total, pre_create=None, stop=stop)
            pre_create = None
        if res is not None:
            return done(res)
        pre_create = None if "cart_check_wait" in T else pre_create

    r = await goto_step3(page, shop_uuid, cfg, route, profile, T, t0, token)
    if r:
        return done(r)

    # 与加入购物车后的购物车检查并行：这里等它的结论
    if pre_create:
        verdict = await pre_create()
        T["cart_check_wait"] = round((time.perf_counter() - t0) * 1000)
        stop_r = verdict_stop(verdict, page.url, T)
        if stop_r:
            return done(stop_r)
        if verdict == "refresh":  # 购物车被修正过，重新进入 step3 以刷新金额
            r = await goto_step3(page, shop_uuid, cfg, route, profile, T, t0, token)
            if r:
                return done(r)

    amount = await read_amount(page)
    stop_r = amount_stop(amount, expected_total, cfg, page.url, T)
    if stop_r:
        return done(stop_r)

    if stop:
        return done(CheckoutResult(READY, page.url, "dry-run：已停在最终确认页，未点击确认订单", T, amount))
    if not cfg.auto_click_create:
        return done(CheckoutResult(NEED_HUMAN, page.url, "已到最终确认页，等待人工点击「确认订单」", T, amount))

    st = await page_state(page)
    if st.get("submit_visible"):
        log(f"点击「确认订单」（金额 {amount} 円；只点一次）", tag=tag)
        go = lambda: page.click('form.recaptcha-form [type="submit"]')   # noqa: E731
    else:
        # 按钮没加载出来（页面脚本失败）：用页面上的订单表单 + 官方脚本生成的令牌提交，效果与点击相同
        form = await page.evaluate(JS_FORM_PAIRS)
        tok = await recaptcha_token(page)
        if not tok.get("ok"):
            await preload_recaptcha(page)
            tok = await recaptcha_token(page)
        if not form or not tok.get("ok"):
            p = await snapshot(page, "confirm-no-button")
            return done(CheckoutResult(FAILED, page.url, f"确认页按钮没加载出来，令牌也生成失败（{tok.get('err')}），"
                                                         f"快照 {p.name}", T, amount, retryable=True))
        log(f"确认页按钮没加载出来 → 用页面表单 + 令牌提交（金额 {amount} 円；只提交一次）", tag=tag)
        pairs = form["pairs"] + [["g-recaptcha-response", tok["token"]]]
        go = lambda: page.evaluate(JS_POST_PAIRS_NAV, {"action": form["action"], "pairs": pairs})   # noqa: E731
    sent: dict = {}
    try:
        status = await _nav_create(page, go, mark=mark, legacy_dom_wait=cfg.legacy_dom_wait, sent_out=sent)
    except Exception as e:
        mark("create")
        if "t" not in sent:
            return done(CheckoutResult(FAILED, page.url, f"提交请求没有发出（{type(e).__name__}），未成交", T, amount,
                                       retryable=True, not_sent=True))
        mark("create_sent", sent["t"])
        p = await snapshot(page, "create-timeout")
        r = done(CheckoutResult(NEED_HUMAN, page.url,
                                f"提交后未检测到跳转（{type(e).__name__}，请求已发出，结果未知），快照 {p.name}", T, amount,
                                retryable=_pre_lock(cfg)))
        r.submitted = True
        return r
    mark("create")
    r = done(await _after_create(page, T, amount, cfg, status, mark=mark))
    r.submitted = True
    return r
