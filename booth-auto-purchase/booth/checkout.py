"""结算流程：step1 → (step2) → step3 → create。

全部在真实页面里完成表单提交：
- 最后一步 create 由页面自己的 JS 生成 reCAPTCHA Enterprise 令牌，
  我们只是点击「确认订单」按钮，不伪造令牌。
- create 只点一次。点击后无论结果如何都不自动重试，防止重复下单。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlparse

from .common import Config, log, snapshot

CHECKOUT = "https://checkout.booth.pm"

# 结果状态
SUCCESS = "SUCCESS"                  # 已确认下单完成
READY = "READY_TO_CONFIRM"           # dry-run：停在最终确认页
NEED_COBAN = "NEED_HUMAN_COBAN"      # 已跳到 coban 支付确认页
NEED_3DS = "NEED_HUMAN_3DS"          # 已跳到 PayPal/3DS 验证
NEED_LOGIN = "NEED_HUMAN_LOGIN"      # 结算会话失效，需要重新登录
NEED_HUMAN = "NEED_HUMAN"            # 其它需要人工判断的页面
CART_EMPTY = "CART_EMPTY"            # 购物车为空（被抢光/被移除）
FAILED = "FAILED"


@dataclass
class CheckoutResult:
    status: str
    url: str = ""
    detail: str = ""
    timings: dict | None = None


JS_SUBMIT_FORM = """
({selector, action}) => {
  const f = document.querySelector(selector);
  if (!f) return 'no-form';
  if (action) f.setAttribute('action', action);
  // 优先使用可见的提交按钮，保证提交的字段与人工点击一致
  const btns = [...f.querySelectorAll('input[type=submit],button[type=submit],button:not([type])')];
  const btn = btns.find(b => b.offsetParent !== null) || btns[0] || null;
  if (f.requestSubmit) { btn ? f.requestSubmit(btn) : f.requestSubmit(); } else { f.submit(); }
  return 'ok';
}
"""

JS_PAYMENT_OPTIONS = """
() => [...document.querySelectorAll('input[name="order[payment_type]"]')].map(i => ({
  value: i.value, checked: i.checked,
  label: (document.querySelector(`label[for="${i.id}"]`)?.innerText || '').trim().slice(0, 40)}))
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


async def _submit_and_wait(page, selector: str, action: str | None = None, timeout: float = 20000) -> str:
    async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
        r = await page.evaluate(JS_SUBMIT_FORM, {"selector": selector, "action": action})
        if r != "ok":
            raise RuntimeError(f"找不到表单 {selector}")
    return page.url


async def payment_options(page) -> list[dict]:
    return await page.evaluate(JS_PAYMENT_OPTIONS)


async def run_checkout(page, shop_uuid: str, cfg: Config, *, tag: str = "checkout",
                       stop_before_create: bool | None = None) -> CheckoutResult:
    stop = cfg.dry_run if stop_before_create is None else stop_before_create
    T: dict[str, float] = {}
    t0 = time.perf_counter()

    def mark(k: str) -> None:
        T[k] = round((time.perf_counter() - t0) * 1000)

    # ---- step1
    await page.goto(f"{CHECKOUT}/checkout/step1?uuid={shop_uuid}", wait_until="domcontentloaded")
    mark("step1")
    c = classify(page.url)
    if c:
        return CheckoutResult(c, page.url, "step1 被重定向", T)
    if not await page.query_selector("form#new_order"):
        p = await snapshot(page, "step1-unknown")
        return CheckoutResult(FAILED, page.url, f"step1 页面结构未知，快照 {p.name}", T)

    radio = f'input[name="order[payment_type]"][value="{cfg.payment_type}"]'
    if not await page.query_selector(radio):
        opts = await payment_options(page)
        return CheckoutResult(FAILED, page.url, f"没有支付方式 {cfg.payment_type}，可选: {opts}", T)
    await page.check(radio, force=True)

    # ---- step2（可配置跳过：把 step1 表单直接提交到 step3）
    action = "/checkout/step3" if cfg.skip_step2 else None
    await _submit_and_wait(page, "form#new_order", action)
    mark("step2" if not cfg.skip_step2 else "step1->3")
    c = classify(page.url)
    if c:
        return CheckoutResult(c, page.url, "step2 被重定向", T)

    host, path = _path(page.url)
    if path.endswith("/checkout/step2") and await page.query_selector("form.recaptcha-form") is None:
        # 使用已保存的地址（第一个隐藏字段表单）
        sel = "form.new_shipping_address"
        if not await page.query_selector(sel):
            p = await snapshot(page, "step2-unknown")
            return CheckoutResult(FAILED, page.url, f"step2 找不到已保存地址表单，快照 {p.name}", T)
        await _submit_and_wait(page, sel)
        mark("step3")
        c = classify(page.url)
        if c:
            return CheckoutResult(c, page.url, "step3 被重定向", T)

    # ---- step3：最终确认页
    if not await page.query_selector("form.recaptcha-form"):
        p = await snapshot(page, "step3-unknown")
        err = (await page.inner_text("body"))[:200] if await page.query_selector("body") else ""
        return CheckoutResult(FAILED, page.url, f"没有到达最终确认页，快照 {p.name}；页面: {err!r}", T)

    if stop:
        return CheckoutResult(READY, page.url, "dry-run：已停在最终确认页，未点击确认订单", T)
    if not cfg.auto_click_create:
        return CheckoutResult(NEED_HUMAN, page.url, "已到最终确认页，按配置等待人工点击「确认订单」", T)

    # ---- create：只点一次
    log("点击「确认订单」（只点击一次，不会自动重试）", tag=tag)
    try:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
            await page.click('form.recaptcha-form [type="submit"]')
    except Exception as e:
        mark("create")
        p = await snapshot(page, "create-timeout")
        return CheckoutResult(NEED_HUMAN, page.url,
                              f"点击确认后未检测到跳转（{e!r}），请人工查看订单列表确认是否成交；快照 {p.name}", T)
    mark("create")
    c = classify(page.url)
    if c in (NEED_COBAN, NEED_3DS):
        return CheckoutResult(c, page.url, "订单已提交，等待支付确认", T)
    host, path = _path(page.url)
    if host == "checkout.booth.pm" and path.startswith("/checkout/step"):
        p = await snapshot(page, "create-back")
        return CheckoutResult(FAILED, page.url, f"确认后回到了结算步骤（可能是库存不足或校验失败），快照 {p.name}", T)
    if c == CART_EMPTY:
        return CheckoutResult(FAILED, page.url, "确认后回到购物车（可能已售罄或支付失败）", T)
    # 其它页面：多半是完成页（コンビニ/银行转账等），交给人确认
    p = await snapshot(page, "create-result")
    return CheckoutResult(SUCCESS if "complete" in path or "thank" in path else NEED_HUMAN,
                          page.url, f"确认后的页面已保存为 {p.name}", T)
