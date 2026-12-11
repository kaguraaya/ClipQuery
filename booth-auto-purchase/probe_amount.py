"""运费估错实验（第 14 轮）+ coban 付款页打开速度（控制变量）。只用便宜的测试商品，不要用目标商品。

    run.bat probe_amount 1234567 --delta 0 100 -1             # 对照（金额正确）+ 多写 100 + 少写 1，依次各跑一次
    run.bat probe_amount 1234567 --delta 100                  # 提交时把金额故意多写 100 円（模拟运费估高了）
    run.bat probe_amount 1234567 --delta -50                  # 少写 50 円（模拟运费估低了）
    run.bat probe_amount 1234567 --delta 100 --page-reps 4    # 读完金额后，在这张没付款的 coban 付款页上测 4 轮打开速度
    run.bat probe_amount 1234567 --delta 100 --allow-pay      # 付款页金额正确时，问你要不要自己点「支払う」验证能否正常完成

第 7 轮实测（2026-12-11）：多写 100 円两次都被 BOOTH 退回购物车（没有生成付款单）→ 服务器会核对金额。
之前 E7a「少 1 円也被接受」是误判：那次用 fetch 的 manual 跳转，看不到 302 跳去了哪里（其实很可能也是退回购物车）。
下一步用 --delta 0 100 -1 带对照组再确认一次。

要回答的问题：「预算字段」路线（不读确认页、加购一返回就提交，L5 实测省约 0.4s）只能估运费。估错了会怎样？
  （E7a 当时判为「金额少 1 円也被接受」，已更正为误判，见上面。）
  A = 确认页上的正确金额，S = 这次提交的金额（A + delta），
  P = 付款页上要付的金额（coban：/api/v1/usages/<id> 的 amount 和页面上的「お支払い額」；银行卡：pixiv 支付页上的金额）
  P == A → 服务器自己重新算了金额，提交的数字只是参考 → 估错运费不影响付款金额（下一步：真付一次，看订单能不能正常完成）
  P == S → 服务器照抄了提交的数字 → 估错 = 付错钱，预算字段路线必须先知道准确运费，否则不能用

安全规则：
  - 程序永远不点「支払う」/ pixiv 的确认按钮。
  - P ≠ A 时绝对不付款：银行卡点页面上的取消；coban 付款页不付（coban 付款不能撤销），程序把标签页带回 coban 首页，
    这笔未付款的 coban 付款单 15 分钟后自动失效。
  - 只有 P == A（金额正确）并且加了 --allow-pay 时，才问你要不要「自己在页面上点 支払う」，验证订单能不能正常完成。
  - 购物车里已经有这家店的商品时不跑（不动你的购物车，也免得金额混进别的东西）。
结果：logs/amount-<时间>.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from datetime import datetime
from urllib.parse import urlparse

import httpx

from booth.checkout import (FAILED, NEED_COBAN, PIXIV_CARD_CONFIRM, _submit_create_flag, fast_prepare, make_marker,
                            open_launchpad_page, warm_recaptcha)
from booth.coban_auth import auth_summary, coban_auto_auth, coban_balance_now, coban_me
from booth.common import JS_CART_REMOVE, JS_CART_ADD, LOG_DIR, connect, load_config, log, pick_variations, resolve_proxy
from probe_shipping import JS_SHOP_CART

TRANSPORT = None       # 测试时换成模拟的 httpx transport
COBAN_HOME = "https://coban.pixiv.net/"
PAY_WAIT_S = 120.0     # --allow-pay：你说点了「支払う」之后，最多等多久页面离开 coban

# coban 付款页：「支払う」出现且可点（和 booth.checkout.JS_COBAN_USAGE 的按钮判定一样）
JS_COBAN_READY = r"""
() => {
  if (!location.pathname.startsWith('/usages/')) return false;
  for (const el of document.querySelectorAll('button, [role=button], input[type=submit]')) {
    const t = ((el.innerText || el.value || '') + '').replace(/\s+/g, '');
    if (t === '支払う') {
      const r = el.getBoundingClientRect();
      return !el.disabled && el.getAttribute('aria-disabled') !== 'true' && r.width > 0 && r.height > 0;
    }
  }
  return false;
}
"""

# coban 自己的接口：这张付款单服务器记的金额（和 coban 页面自己发的请求一样，只读）
JS_COBAN_USAGE_API = """
async () => {
  const id = location.pathname.split('/').filter(Boolean).pop();
  try {
    const r = await fetch('/api/v1/usages/' + id, {credentials: 'include', cache: 'no-store'});
    const j = await r.json();
    return {s: r.status, amount: j.amount, status: j.status, service: j.service_name};
  } catch (e) { return {s: 0, err: String(e).slice(0, 80)}; }
}
"""

JS_COBAN_TEXT_AMOUNT = r"""
() => {
  const txt = (document.body && document.body.innerText) || '';
  const m = txt.match(/お支払い額[^0-9]{0,30}([0-9][0-9,，]*)/);
  return m ? parseInt(m[1].replace(/[,，]/g, ''), 10) : null;
}
"""


def amount_verdict(a: int | None, s: int | None, shown: list[int], bounced: bool = False) -> tuple[str, str]:
    """A = 确认页金额，S = 提交的金额，shown = 付款页上看到的金额（可能有好几个数字），bounced = 提交后被退回购物车 / 结算步骤。
    rejected = BOOTH 拒绝了金额不对的提交（没有生成付款单）；recomputed = 付款页是 A（服务器自己算）；
    trusted = 付款页是 S（服务器照抄提交的数字）；control / control_fail = delta 0 的对照组；unclear = 看不出来。"""
    xs = [x for x in shown if x is not None]
    if a is not None and a == s:
        if bounced:
            return "control_fail", ("对照组（金额正确）也被退回了 → 被退回和金额无关（可能是令牌过期、库存或页面问题），"
                                    "这一轮的结论不能用")
        if a in xs:
            return "control", f"对照组：金额正确（{a}）的提交正常到了付款页"
        return "unclear", f"对照组没读到付款页金额（{xs}）"
    if bounced:
        return "rejected", (f"BOOTH 拒绝了金额不对的提交（提交 {s}，正确 {a}）：页面退回购物车，没有生成付款单，商品还在购物车里"
                            " → 估错运费不会付错钱，但这一次提交白费，要重新取确认页再提交")
    if a is None or s is None or not xs:
        return "unclear", f"读不到金额（确认页 {a}，提交 {s}，付款页 {xs}）"
    has_a, has_s = a in xs, s in xs
    if has_a and not has_s:
        return "recomputed", (f"付款页要付 {a}（= 确认页的正确金额），不是提交的 {s} → 服务器自己重新算了金额，"
                              "估错运费不会付错钱")
    if has_s and not has_a:
        return "trusted", (f"⚠ 付款页要付 {s}（= 提交的错误金额），不是正确的 {a} → 服务器照抄了提交的数字，"
                           "估错运费就会付错钱；预算字段路线必须先知道准确运费")
    return "unclear", f"付款页上的数字 {xs} 里{'两个都有' if has_a else '两个都没有'}（确认页 {a}，提交 {s}）"


def med(xs):
    return round(statistics.median(xs)) if xs else None


async def wait_ready(page, timeout: float = 15.0, info: dict | None = None, auth: bool = True,
                     need: int | None = None) -> bool:
    """每 25ms 看一次「支払う」可点。页面跳转（/clearance → /usages）时 evaluate 会报错，忽略继续等。
    第 16 轮：页面跳到 pixiv 登录 / coban /clearance 停在「ログイン」时，先自动授权（auth=True，只点登录和选择账号，
    不输密码、不点付款），授权用的时间不算在 timeout 里；余额比 need 少时「支払う」不会出现（只有チャージ），
    付款页打开 2 秒后就不再等。info 里记下原因（why）和授权结果（auth）。每 5 秒打印一次在等什么。"""
    info = info if info is not None else {}
    end = time.perf_counter() + timeout
    t_note = time.perf_counter() + 5
    t_usage = None
    me_checked = False
    while time.perf_counter() < end:
        try:
            u = urlparse(page.url)
        except Exception:
            info["why"] = "页面不可用"
            return False
        login = u.netloc == "accounts.pixiv.net"
        if u.netloc == "coban.pixiv.net" and u.path.startswith("/clearance") and not me_checked:
            await asyncio.sleep(0.4)
            me_checked = True
            login = await coban_me(page) in (401, 403)
        if login and "auth" not in info:
            if not auth:
                info["why"] = "coban 要求登录（没开自动授权）"
                return False
            log("coban 要求登录 → 自动授权（点「ログイン」→ 选择 pixiv 账号；不输密码、不点付款）…", tag="amount")
            t_a = time.perf_counter()
            r = await coban_auto_auth(page, timeout=45, open_home=False)
            info["auth"] = auth_summary(r)
            log(f"自动授权：{info['auth']}", tag="amount")
            end += time.perf_counter() - t_a
            if not r.get("ok"):
                info["why"] = "自动授权没成功"
                return False
            continue
        if u.netloc == "coban.pixiv.net" and u.path.startswith("/usages/"):
            t_usage = t_usage or time.perf_counter()
            if need is not None and info.get("balance") is not None and info["balance"] < need \
                    and time.perf_counter() - t_usage > 2:
                info["why"] = f"coban 余额 {info['balance']} 不够付 {need}：付款页上没有「支払う」（只能チャージ），不再等"
                return False
        try:
            if await page.evaluate(JS_COBAN_READY):
                return True
        except Exception:
            pass
        if time.perf_counter() > t_note:
            t_note = time.perf_counter() + 5
            log(f"还在等 coban「支払う」可点：现在在 {u.netloc}{u.path[:24]}（最多再等 {end - time.perf_counter():.0f} 秒）",
                tag="amount")
        await asyncio.sleep(0.025)
    info["why"] = info.get("why") or f"{timeout:.0f} 秒内「支払う」没有变成可点"
    return False


async def coban_page_reps(ctx, page, url: str, reps: int, rnd: random.Random) -> dict:
    """同一张（没付款的）coban 付款单，换几种打开方式，量「开始 → 支払う 可点」（只读，不点）：
    goto   = 预开的 coban 标签页（停在 coban 首页）里直接打开付款页 URL（现在 bot 的做法）
    spa    = 同一个标签页在 coban 首页，用页面自己的前端路由切到付款页（不整页刷新；页面没有 next.router 时跳过）
    reload = 已经在付款页上，整页刷新
    newtab = 新开一个标签页打开
    每轮随机打乱顺序，goto / spa 每次先回 coban 首页（不计时），保证起点一样。"""
    path = urlparse(url).path
    out: dict = {k: [] for k in ("goto", "spa", "reload", "newtab")}
    fails: dict = {k: 0 for k in out}
    gone: set = set()
    for _ in range(reps):
        order = [k for k in out if k not in gone]
        rnd.shuffle(order)
        for v in order:
            p = page
            try:
                if v in ("goto", "spa"):
                    await page.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
                    await asyncio.sleep(0.5)
                elif v == "reload" and urlparse(page.url).path != path:
                    await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    await wait_ready(page)
                t0 = time.perf_counter()
                if v == "goto":
                    await page.goto(url, wait_until="commit", timeout=20000)
                elif v == "spa":
                    ok = await page.evaluate("(p) => { const r = window.next && window.next.router;"
                                             " if (!r || !r.push) return false; r.push(p); return true; }", path)
                    if not ok:
                        gone.add(v)
                        continue
                elif v == "reload":
                    await page.reload(wait_until="commit", timeout=20000)
                else:
                    p = await ctx.new_page()
                    await p.goto(url, wait_until="commit", timeout=20000)
                ok = await wait_ready(p)
                if ok:
                    out[v].append(round((time.perf_counter() - t0) * 1000))
                else:
                    fails[v] += 1
            except Exception as e:
                fails[v] += 1
                log(f"打开方式 {v} 出错：{e!r}"[:120], tag="amount")
            finally:
                if p is not page:
                    try:
                        await p.close()
                    except Exception:
                        pass
            await asyncio.sleep(0.3)
    for k in gone:
        out.pop(k, None)
        fails.pop(k, None)
    return {"ms": out, "p50": {k: med(v) for k, v in out.items()}, "fails": fails,
            "skipped": sorted(gone)}


async def cancel_pixiv(page, info: dict) -> str:
    """银行卡：点 pixiv 支付页上的「取消 / 返回」，让这笔没付款的订单作废（和 probe_lab L7 一样）。"""
    if PIXIV_CARD_CONFIRM not in page.url:
        return "不在 pixiv 支付页"
    for c in info.get("cancel") or []:
        try:
            loc = page.get_by_text(c["text"], exact=True).first
            async with page.expect_navigation(wait_until="commit", timeout=15000):
                await loc.click(timeout=5000)
            return f"点了「{c['text']}」→ {urlparse(page.url).netloc}"
        except Exception as e:
            log(f"点「{c.get('text')}」失败 {e!r}"[:120], tag="amount")
    return "没找到取消链接（这笔订单没有付款，请到 BOOTH 订单列表确认它会自动作废）"


async def coban_precheck(ctx, price: int) -> dict:
    """提交前先看 coban：没登录就自动授权（第 16 轮，按你的要求）；读余额。余额不够只影响「支払う」出不出现，
    金额照样能从 coban 接口读到，所以实验照常进行，只是提醒你。"""
    cp = await ctx.new_page()
    res: dict = {}
    try:
        await cp.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
        me = await coban_me(cp)
        res["me"] = me
        if me in (401, 403):
            log("coban 授权已失效 → 先自动授权（点「ログイン」→ 选择 pixiv 账号；不输密码、不点付款）…", tag="amount")
            r = await coban_auto_auth(cp, timeout=45)
            res["auth"] = auth_summary(r)
            res["auth_ms"] = r.get("ms")
            log(f"自动授权：{res['auth']}", tag="amount")
            if not r.get("ok"):
                log("⚠ 自动授权没成功：请在 Chrome 的 coban 页面上自己登录后再跑（付款页会要求登录）", tag="amount")
                return res
            if urlparse(cp.url).path not in ("", "/"):
                await cp.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
        res["balance"] = await coban_balance_now(cp)
        b = res["balance"]
        log(f"coban：{'已登录' if res.get('auth') is None else '授权完成'}，余额 {b if b is not None else '读不到'}", tag="amount")
        if b is not None and b < price:
            log(f"⚠ coban 余额 {b} 不够付这件商品（{price} 円 + 运费）：付款页上不会出现「支払う」，"
                "实验照样能读金额，但 --allow-pay 用不了；正式开售前一定要充够（4 件 + 运费）", tag="amount")
    except Exception as e:
        res["err"] = repr(e)[:120]
    finally:
        try:
            await cp.close()
        except Exception:
            pass
    return res


async def probe(ctx, t: dict, cfg, delta: int, ask, page_reps: int = 0, allow_pay: bool = False,
                seed: int | None = None) -> dict:
    """t = {item, sub, uuid, vid, price}。ask(提示) → 你输入的文字（测试时换成假的）。"""
    out: dict = {"item": t["item"], "price": t["price"], "delta": delta, "payment": cfg.payment_type}
    shop = await ctx.new_page()
    lp = await ctx.new_page()
    added = False
    try:
        await shop.goto(f"https://{t['sub']}.booth.pm/items/{t['item']}", wait_until="domcontentloaded", timeout=30000)
        cart = await shop.evaluate(JS_SHOP_CART)
        if cart.get("err") or cart.get("items"):
            out["err"] = (f"读不到购物车（{cart.get('err')}）" if cart.get("err") else
                          f"购物车里已经有这家店的商品 {cart.get('items')}：先清空再跑（不动你的购物车）")
            return out
        csrf = await shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        if not await open_launchpad_page(lp, timeout=20):
            out["err"] = "结算起跳页打不开（Cloudflare 验证没通过？在 Chrome 里打开 checkout.booth.pm 完成后重试）"
            return out
        await warm_recaptcha(lp)
        if cfg.payment_type == "pixivcoban":
            out["coban_pre"] = await coban_precheck(ctx, t["price"])
        ans = (await ask(f"\n[金额实验] 测试商品 {t['item']}（{t['price']} 円 + 运费），提交时金额改成「确认页金额 {delta:+d}」，"
                         f"停在付款页、程序不会点付款。按回车开始，输入 q 取消：")).strip().lower()
        if ans == "q":
            out["err"] = "你取消了"
            return out
        add = await shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True})
        if not (200 <= (add.get("status") or 0) < 400):
            out["err"] = f"加购失败 {add.get('status')}"
            return out
        added = True
        p = await fast_prepare(lp, t["uuid"], cfg.payment_type, csrf, max_tries=2, token_mode="new")
        a = p.get("amount")
        if a is None or not p.get("pairs") or not p.get("action"):
            out["err"] = f"确认页没取到金额 / 字段：{p.get('err')}"
            return out
        s = a + delta
        if s <= 0:
            out["err"] = f"提交金额 {s} 不合理"
            return out
        pairs = [[k, str(s) if k == "amount_of_customer_payment" else v] for k, v in p["pairs"]]
        if not any(k == "amount_of_customer_payment" for k, _ in pairs):
            out["err"] = "确认页字段里没有 amount_of_customer_payment（页面结构变了？）"
            return out
        out.update(A=a, S=s, shipping=a - t["price"])
        log(f"确认页金额 A = {a} 円（运费 {a - t['price']}），提交 S = {s} 円", tag="amount")
        old = (cfg.pay_no_click, cfg.auto_confirm_payment)
        cfg.pay_no_click, cfg.auto_confirm_payment = True, True     # 银行卡：读 pixiv 支付页金额，不点确认
        T: dict = {}
        t0 = time.perf_counter()
        try:
            res = await _submit_create_flag(lp, cfg, T, make_marker(T, t0), p["action"], pairs, s, "amount-probe")
        finally:
            cfg.pay_no_click, cfg.auto_confirm_payment = old
        added = False             # 已经提交：购物车由 BOOTH 处理，最后再看一次
        out.update(status=res.status, detail=res.detail[:160], create_sent=T.get("create_sent"),
                   create_commit=T.get("create_commit"), url_host=urlparse(lp.url).netloc)
        shown: list[int] = []
        if res.status == NEED_COBAN or urlparse(lp.url).netloc == "coban.pixiv.net":
            t_c = time.perf_counter()
            wi = {"balance": (out.get("coban_pre") or {}).get("balance")}
            ready = await wait_ready(lp, 20, wi, need=s)
            out["coban_wait"] = wi
            if not ready:
                log(f"「支払う」没有变成可点：{wi.get('why')}（金额照样从 coban 接口读）", tag="amount")
            # 提交发出 → 「支払う」可点（T 里的时间都是相对 t0 的毫秒）
            out["coban_ready_ms"] = round((time.perf_counter() - t0) * 1000 - (T.get("create_sent") or 0)) \
                if ready else None
            out["coban_wait_ms"] = round((time.perf_counter() - t_c) * 1000)
            out["coban_path_ok"] = urlparse(lp.url).path.startswith("/usages/")
            if out["coban_path_ok"]:
                api = await lp.evaluate(JS_COBAN_USAGE_API)
                txt = await lp.evaluate(JS_COBAN_TEXT_AMOUNT)
                out.update(coban_api=api, coban_text=txt)
                shown = [x for x in (api.get("amount"), txt) if isinstance(x, int)]
            else:
                out["coban_where"] = urlparse(lp.url).netloc + urlparse(lp.url).path[:20]
        elif res.pay_info:
            shown = list(res.pay_info.get("amounts") or [])
            out["pay_amounts"] = shown
        u_now = urlparse(lp.url)
        bounced = (res.status == FAILED and ("回到购物车" in res.detail or "回到结算步骤" in res.detail)) or \
            (u_now.netloc.endswith("booth.pm") and (u_now.path.rstrip("/").endswith("/cart")
                                                    or u_now.path.startswith("/checkout/step")))
        out["bounced"] = bounced
        out["url_path"] = "/cart" if u_now.path.rstrip("/").endswith("/cart") else u_now.path[:20]
        v, msg = amount_verdict(a, s, shown, bounced)
        out.update(verdict=v, verdict_text=msg, shown=shown)
        log(f"结论：{msg}", tag="amount")
        coban = out.get("coban_path_ok")
        usage_url = lp.url if coban else None
        short = ((out.get("coban_wait") or {}).get("why") or "").startswith("coban 余额")
        if coban and page_reps > 0 and short:
            log("余额不够、付款页上没有「支払う」：跳过打开速度测试（充值后再测）", tag="amount")
        elif coban and page_reps > 0:
            log(f"在这张没付款的 coban 付款单上测 {page_reps} 轮打开速度（只打开、不点）…", tag="amount")
            out["coban_reps"] = await coban_page_reps(ctx, lp, usage_url, page_reps, random.Random(seed))
            log(f"打开到「支払う」可点 P50：{out['coban_reps']['p50']}（失败 {out['coban_reps']['fails']}）", tag="amount")
        paid = False
        if coban and v == "recomputed" and allow_pay and delta != 0:
            if urlparse(lp.url).path != urlparse(usage_url).path:
                await lp.goto(usage_url, wait_until="domcontentloaded", timeout=20000)
                await wait_ready(lp)
            await lp.bring_to_front()
            ans = (await ask(f"\n[金额实验] 付款页金额正确（{a}）。要验证「提交金额写错但付款金额正确」的订单能不能正常完成，"
                             f"请你自己在 coban 页面上点「支払う」（会真实扣 {a} コバン，不能撤销），点完按回车；"
                             "不付就输入 n：")).strip().lower()
            if ans != "n":
                t_w = time.perf_counter()
                while time.perf_counter() - t_w < PAY_WAIT_S and urlparse(lp.url).netloc == "coban.pixiv.net":
                    await asyncio.sleep(0.5)
                u = urlparse(lp.url)
                paid = u.netloc != "coban.pixiv.net"
                out["after_pay"] = {"host": u.netloc, "path": u.path.split("/")[1] if u.path.count("/") else u.path,
                                    "wait_s": round(time.perf_counter() - t_w, 1), "left_coban": paid}
                if paid:
                    log(f"付款后页面到了 {u.netloc}/{out['after_pay']['path']}：请到 BOOTH 订单列表看这笔订单是否正常"
                        "（状态、金额），把结果告诉我", tag="amount")
                else:
                    log("页面一直停在 coban：没有检测到付款完成（如果你没点就当作没付款）", tag="amount")
        if not paid:
            if urlparse(lp.url).netloc == "coban.pixiv.net":
                await lp.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
                out["cleanup"] = "coban 付款单没有付款（标签页已带回 coban 首页），15 分钟后自动失效"
            elif res.pay_info:
                out["cleanup"] = await cancel_pixiv(lp, res.pay_info)
            elif bounced:
                out["cleanup"] = "被退回购物车：没有订单、没有付款单"
            log(f"收尾：{out.get('cleanup')}", tag="amount")
        try:
            cart = await shop.evaluate(JS_SHOP_CART)
            out["cart_after"] = cart.get("items")
            if t["vid"] in (cart.get("items") or []):
                await shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
                out["cart_after"] = "测试商品还在购物车里 → 已移出"
        except Exception:
            pass
        return out
    finally:
        if added:
            try:
                await shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
            except Exception:
                pass
        for pg in (shop, lp):
            try:
                await pg.close()
            except Exception:
                pass


async def main() -> None:
    ap = argparse.ArgumentParser(description="运费估错实验：提交错误金额，停在付款页读要付多少（不付款）")
    ap.add_argument("item", type=int, help="便宜的测试商品 ID（不要用目标商品）")
    ap.add_argument("--variation", type=int, default=0)
    ap.add_argument("--delta", type=int, nargs="+", default=[100],
                    help="提交金额 = 确认页金额 + delta（默认 +100；负数 = 估低了；0 = 对照组：金额正确，停在付款页不付款）。"
                         "可以写几个，按顺序各跑一次，如 --delta 0 100 -1")
    ap.add_argument("--page-reps", type=int, default=0, help="coban：读完金额后在这张付款单上测几轮打开速度（默认 0）")
    ap.add_argument("--allow-pay", action="store_true", help="coban 付款页金额正确时，问你要不要自己点「支払う」")
    ap.add_argument("--payment", default=None, help="支付方式（默认 config.yaml 里的）")
    ap.add_argument("--config", default="config.yaml")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    async with httpx.AsyncClient(proxy=None if TRANSPORT else resolve_proxy(cfg), timeout=10, trust_env=False,
                                 transport=TRANSPORT) as c:
        d = (await c.get(f"https://booth.pm/ja/items/{a.item}.json", headers={"accept": "application/json"})).json()
    picks = pick_variations(d, [a.variation] if a.variation else [])
    if not picks:
        raise SystemExit(f"商品 {a.item} 现在不能购买（没库存 / 未公开）")
    t = {"item": a.item, "sub": d["shop"]["subdomain"], "uuid": d["shop"]["uuid"], "vid": picks[0]["id"],
         "price": int(picks[0].get("price") or 0)}
    pw, browser, ctx = await connect(cfg.cdp_url)
    outs = []
    try:
        for i, dl in enumerate(a.delta):
            if i:
                await asyncio.sleep(3)
            out = await probe(ctx, t, cfg, dl, lambda q: asyncio.to_thread(input, q), a.page_reps if dl else 0,
                              a.allow_pay)
            outs.append(out)
            if out.get("err"):
                log(f"delta {dl:+d} 没有完成：{out['err']}", tag="amount")
    finally:
        await pw.stop()       # 只断开，不关闭你的 Chrome
    log("===== 汇总 =====", tag="amount")
    for o in outs:
        log(f"  delta {o['delta']:+d}：{o.get('verdict')}  {o.get('verdict_text') or o.get('err')}"
            + (f"  提交→返回 {o.get('create_commit')}ms" if o.get("create_commit") else ""), tag="amount")
    LOG_DIR.mkdir(exist_ok=True)
    f = LOG_DIR / f"amount-{datetime.now():%Y%m%d-%H%M%S}.json"
    f.write_text(json.dumps(outs if len(outs) > 1 else outs[0], ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"已保存 {f}（把这个文件发给我）", tag="amount")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已中断（Ctrl+C）。如果已经提交到了 coban 付款页：那张付款单没有付款，15 分钟后自动失效；"
              "BOOTH 订单列表里可能有一条未付款订单，会自动取消。测试商品如果还在购物车里请手动移出。")
