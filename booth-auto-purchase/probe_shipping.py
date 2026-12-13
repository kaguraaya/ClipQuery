"""看目标店铺的运费（不下单）：用店里现在有货的「参考商品」，在你的 Chrome 里加购 → 读一次确认页上的总金额 → 移出购物车。
运费 = 确认页金额 − 商品价格。几件参考商品的运费一样，说明这家店大概率统一设置；不一样就说明是按商品设置的。

    run.bat probe_shipping 1234567 2345678            # 参考商品的 ID（同一家店里现在能买的）
    run.bat probe_shipping 1234567 --payment pixivcoban

注意：
- 只读确认页，不提交订单；结束时把加进去的商品移出购物车。
- 购物车里已经有这家店的商品时跳过（不动你的购物车，也免得金额混进别的商品）。
- 不要在开售当天、开售前几分钟跑：开售时 bot 会核对购物车，多出来的东西会被清理，但没必要冒险。前一天跑一次就够了。
- 运费不知道也不影响正式抢购：bot 每次都读 BOOTH 确认页上的真实总金额，超过「商品价 + checkout.max_extra_yen」才停下。
  这里测到的运费只用来把 max_extra_yen 设得更贴近（比如运费 800 円就设 1500），以及以后决定能不能用「预算字段」提速。
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime

import httpx

from booth.checkout import fast_prepare, open_launchpad_page
from booth.template import KIND_NAME, compare_template, kind_of, load_template, save_template
from booth.common import (JS_CART_ADD, JS_CART_REMOVE, LOG_DIR, connect, load_config, log, pick_variations,
                          resolve_proxy)

TRANSPORT = None       # 测试时换成模拟的 httpx transport

JS_SHOP_CART = """
async () => {
  const sub = location.hostname.split('.')[0];
  const r = await fetch('/cart.json', {credentials: 'include', cache: 'no-store', headers: {'Accept': 'application/json'}});
  if (!r.ok) return {err: r.status};
  const j = await r.json();
  return {items: (j.carts || []).filter(c => !c.shop || c.shop.subdomain === sub)
            .flatMap(c => (c.cart_items || []).map(ci => ci.variation ? ci.variation.id : null))};
}
"""


def shipping_verdict(rows: list[dict]) -> list[str]:
    fees = [r["shipping"] for r in rows if r.get("shipping") is not None]
    if not fees:
        return ["没有测到任何运费（参考商品都不能买、或者确认页没读到金额）"]
    uniq = sorted(set(fees))
    if len(uniq) == 1:
        f = uniq[0]
        return [f"{len(fees)} 件参考商品的运费都是 {f} 円 → 这家店大概率统一设置（目标商品也很可能是 {f} 円）",
                f"建议 checkout.max_extra_yen 设为 {max(500, f * 2)}（运费的 2 倍左右；真实金额每次都会从确认页读）"]
    return [f"参考商品的运费不一样：{uniq} → 按商品设置，目标商品的运费没法提前确定",
            f"建议 checkout.max_extra_yen 设为 {max(uniq) * 2}（最高运费的 2 倍左右），正式抢购照常读确认页金额"]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items", nargs="+", type=int, help="同一家店里现在有货的参考商品 ID")
    ap.add_argument("--payment", default=None, help="支付方式（默认用 config.yaml 里的）")
    ap.add_argument("--config", default="config.yaml")
    a = ap.parse_args()
    cfg = load_config(a.config)
    payment = a.payment or cfg.payment_type
    proxy = resolve_proxy(cfg)
    pw, browser, ctx = await connect(cfg.cdp_url)
    rows = []
    lp = await ctx.new_page()
    try:
        if not await open_launchpad_page(lp, timeout=20):
            raise SystemExit("结算域名起跳页打不开（Cloudflare 验证没通过？）请在 Chrome 里打开 checkout.booth.pm 完成验证后重试")
        async with httpx.AsyncClient(proxy=None if TRANSPORT else proxy, timeout=10, trust_env=False,
                                     transport=TRANSPORT) as c:
            for iid in a.items:
                r: dict = {"item": iid}
                rows.append(r)
                try:
                    d = (await c.get(f"https://booth.pm/ja/items/{iid}.json",
                                     headers={"accept": "application/json"})).json()
                except Exception as e:
                    r["err"] = f"读不到商品信息 {e!r}"[:80]
                    continue
                picks = pick_variations(d, [])
                if not picks:
                    r["err"] = "现在不能购买（没库存 / 未公开），换一件有货的"
                    continue
                v = picks[0]
                sub, uuid, price = d["shop"]["subdomain"], d["shop"]["uuid"], int(v.get("price") or 0)
                r.update(shop=sub, vid=v["id"], price=price, name=(d.get("name") or "")[:30])
                page = await ctx.new_page()
                try:
                    await page.goto(f"https://{sub}.booth.pm/items/{iid}", wait_until="domcontentloaded", timeout=30000)
                    cart = await page.evaluate(JS_SHOP_CART)
                    if cart.get("err") or cart.get("items"):
                        r["err"] = (f"读不到购物车（{cart.get('err')}）" if cart.get("err") else
                                    f"购物车里已经有这家店的商品 {cart.get('items')}，为了不动你的购物车，跳过")
                        continue
                    csrf = await page.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
                    add = await page.evaluate(JS_CART_ADD, {"vid": v["id"], "manual": True})
                    if not (200 <= (add.get("status") or 0) < 400):
                        r["err"] = f"加购失败 {add.get('status')}"
                        continue
                    try:
                        p = await fast_prepare(lp, uuid, payment, csrf, max_tries=2, token_mode="none")
                        amt = p.get("amount")
                        r.update(amount=amt, shipping=(amt - price) if amt is not None else None,
                                 fields=len(p.get("pairs") or []), err=None if amt is not None else p.get("err"))
                        if p.get("pairs"):         # 第 23 轮：顺便核对订单模板能不能用在这家店（不下单）
                            k = kind_of(p["pairs"])
                            saved, _ = load_template(payment, kind=k if k == "physical" else None)
                            r["template_ok"], r["template"] = compare_template(saved, p["pairs"])
                            r["template"] = f"{KIND_NAME[k]}：" + r["template"]
                            saved_k, info_k = load_template(payment, kind=k)
                            if (saved_k is None or info_k.get("fallback")) and \
                                    save_template(p["pairs"], payment, source=f"{sub} 的确认页（测运费时）"):
                                r["template"] += f"；本机还没有{KIND_NAME[k]}模板 → 已用这次读到的字段保存"
                    finally:
                        r["removed"] = await page.evaluate(JS_CART_REMOVE, {"vid": v["id"]})
                finally:
                    await page.close()
                log(f"商品 {iid}（{r.get('shop')}）价格 {r.get('price')} 円 → 确认页 {r.get('amount')} 円，"
                    f"运费 {r.get('shipping')} 円 {r.get('err') or ''}", tag="shipping")
                if r.get("template"):
                    log(f"   订单模板：{'✔ ' if r.get('template_ok') else '✘ ' if r.get('template_ok') is False else ''}"
                        f"{r['template']}", tag="shipping")
    finally:
        await lp.close()
        await pw.stop()       # 只断开，不关闭你的 Chrome
    for r in rows:
        if r.get("err"):
            log(f"商品 {r['item']}：{r['err']}", tag="shipping")
    shops = {r.get("shop") for r in rows if r.get("shop")}
    if len(shops) > 1:
        log(f"⚠ 这些商品来自不同的店铺 {shops}：运费要按店铺分开看", tag="shipping")
    for line in shipping_verdict(rows):
        log(line, tag="shipping")
    LOG_DIR.mkdir(exist_ok=True)
    out = LOG_DIR / f"shipping-{datetime.now():%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps({"payment": payment, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"已保存 {out}", tag="shipping")


if __name__ == "__main__":
    asyncio.run(main())
