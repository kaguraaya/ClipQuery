"""真实网站上的重复演练（不下单）：比较几种做法下「发现有货 → 可以提交」的耗时分布。

    python probe_drill.py --item <有货的测试商品ID> [--variation <购买项ID>] [--reps 5] [--idle 25]

每一次演练和正式抢购的关键路径完全一样，停在「可以提交」：
  加入购物车（预开的店铺页）→ 并行：购物车核对 ∥ 取确认页数据 ∥ 生成令牌（预开的起跳页）→ 核对一致、金额正确 = 可以提交
然后把测试商品移出购物车。不会提交订单。

对比的做法（--variants 可选，默认全部）：
  follow-warm   加购后跟随跳转，浏览器连接是热的（开售前持续保活）
  manual-warm   加购后不跟随跳转（现在的默认），连接是热的
  follow-cold   跟随跳转，开始前浏览器到店铺/结算域名闲置 --idle 秒（没有保活时的情况）
  manual-cold   不跟随跳转 + 闲置
  early-warm    （实验）不跟随跳转 + 加购请求发出后 --early-delays 毫秒（可以给几个，如 30 90）各试一次取确认页，
                不等加购完成；第一个拿到订单表单和金额的就用（命中）。加购完成时还没命中就不再试，
                改为加购完成后正常取一次。所有尝试共用一个 reCAPTCHA 令牌（第一次尝试时开始生成）。
                可以在同一次运行里交替比较几种时刻：early-warm@10+40+90  early-warm@30+90  early-warm@60+120
                （@ 后面用 + 分隔毫秒数；不写 @ 就用 --early-delays）。正式流程里对应 checkout.early_confirm_ms。
先跑一轮热身（不计入），之后每轮按随机顺序把各做法各跑一次，共 --reps 轮。

报告：每种做法的成功数、P50、P95、P95−P50、失败/超时，以及并行三项里最后完成的是谁、比倒数第二晚多少；
逐次结果和汇总保存在 logs/drill-*.json（不含 Cookie / 地址 / 令牌）。
样本少时 P95 ≈ 最慢的一次，请结合逐次结果看。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import statistics
import time
from datetime import datetime

from booth.checkout import (amount_stop, cart_verdict, early_hit_ok, fast_prepare, open_launchpad_page, start_early_probes,
                            warm_recaptcha)
from booth.common import (JS_CART_ADD, JS_CART_ADD_FORM, JS_CART_ENSURE, JS_CART_REMOVE, LOG_DIR, connect, fetch_json,
                          is_cf_challenge_html, load_config, log, pick_variations)

ALL = ["follow-warm", "manual-warm", "follow-cold", "manual-cold", "early-warm"]
DEFAULT_VARIANTS = ["follow-warm", "manual-warm", "follow-cold", "manual-cold"]

# 往返基线（只在 warm 做法的准备阶段测，不在计时区间内）：同一个结算域名上的极小请求，
# edge = 可以由 Cloudflare 边缘缓存直接回答；origin = 带随机参数、强制穿透到 BOOTH 服务器。
# 「确认页等响应头」减去 origin 往返 ≈ 服务器生成确认页的时间（换网络线路省不掉这部分）。
JS_RTT = """
async () => {
  try { performance.setResourceTimingBufferSize(2000); } catch (e) {}
  const one = async (bust) => {
    const u = new URL('/robots.txt' + (bust ? '?rtt=' + Date.now() + Math.random().toString(36).slice(2) : ''),
                      location.href).href;
    const t = performance.now();
    try {
      const r = await fetch(u, {cache: 'no-store', credentials: 'include'});
      await r.text();
      const e = performance.getEntriesByName(u).pop();
      const ttfb = e && e.responseStart && e.requestStart ? e.responseStart - e.requestStart : performance.now() - t;
      return {ttfb: Math.round(ttfb), cache: r.headers.get('cf-cache-status'), status: r.status};
    } catch (e) { return {err: String(e).slice(0, 60)}; }
  };
  const edge = await one(false);
  const origin = await one(true);
  return {edge, origin};
}
"""
PING = ("() => fetch('/robots.txt', {method: 'HEAD', cache: 'no-store', credentials: 'include'})"
        ".then(r => r.status).catch(() => 0)")


def parse_variant(v: str) -> tuple[str, list[float] | None]:
    """early-warm@30+90 → ("early-warm", [30.0, 90.0])；其它 → (v, None)。
    结尾可以加 /sent（只对 early 有效）= 按发出顺序等待的旧做法，用 early_order() 读出。"""
    sent = v.endswith("/sent")
    v = v.removesuffix("/sent")
    base, _, sched = v.partition("@")
    if sent and not base.startswith("early"):
        raise ValueError(f"只有 early-warm 可以加 /sent：{v}/sent")
    if not sched:
        return base, None
    if not base.startswith("early"):
        raise ValueError(f"只有 early-warm 可以带 @时刻：{v}")
    ds = sorted({float(x) for x in sched.replace(",", "+").split("+") if x.strip()})
    if not ds or any(d <= 0 or d > 2000 for d in ds):
        raise ValueError(f"@ 后面要写 0~2000 的毫秒数，用 + 分隔：{v}")
    return base, ds


def early_order(v: str) -> str:
    """early-warm@30+90 → "done"（按返回先后核对，正式流程的做法）；early-warm@30+90/sent → "sent"（旧做法）。"""
    return "sent" if v.endswith("/sent") else "done"


def sign_test_p(wins: int, n: int) -> float:
    """双侧符号检验：n 轮里一方快 wins 次，若两者其实一样快，出现这么偏的结果的概率。"""
    if n == 0:
        return 1.0
    k = min(wins, n - wins)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


async def one(shop, lp, cfg, uuid, vid, price, csrf, variant: str, idle: float,
              early_delays: list[float] | None = None) -> dict:
    base, sched_ds = parse_variant(variant)
    early_delays = sched_ds or early_delays
    manual = base.startswith(("manual", "early"))
    early = base.startswith("early")
    r: dict = {"variant": variant}
    if base.endswith("cold"):
        await asyncio.sleep(idle)                     # 不发任何请求，让浏览器的连接闲置
    else:
        await asyncio.gather(shop.evaluate(PING), lp.evaluate(PING))   # 相当于开售前的保活
        try:
            r["rtt"] = await asyncio.wait_for(lp.evaluate(JS_RTT), 10)
        except Exception:
            pass
        await asyncio.sleep(0.5)

    async def prep(max_tries: int = 3, token_mode: str = "new"):
        p = await fast_prepare(lp, uuid, cfg.payment_type, csrf, max_tries=max_tries, token_mode=token_mode)
        return p, time.perf_counter()

    t0 = time.perf_counter()                          # = 收到「有货」响应
    add_task = asyncio.ensure_future(asyncio.wait_for(shop.evaluate(JS_CART_ADD, {"vid": vid, "manual": manual}), 15))
    early_t = None
    if early:
        delays = sorted(early_delays or [60])
        r["early_delays"], r["early_order"] = delays, early_order(variant)
        # 和正式流程（bot.start_early_confirm）是同一个函数：按返回先后核对、金额相符才采用
        early_t = start_early_probes(lp, uuid, cfg.payment_type, csrf, delays, add_task,
                                     accept=lambda p: early_hit_ok(p, price or None, cfg), order=early_order(variant))
    try:
        add = await add_task
    except Exception as e:
        if early_t:
            early_t.add_done_callback(lambda t: t.cancelled() or t.exception())
        return {**r, "result": "timeout" if isinstance(e, asyncio.TimeoutError) else "fail", "err": repr(e)[:100]}
    t_add = time.perf_counter()
    r["add_sent"] = round((t_add - t0) * 1000 - (add.get("ms") or 0))
    r["add_done"] = round((t_add - t0) * 1000)
    r["add_status"] = add.get("status")
    r["add_redirected"] = add.get("redirected")
    if add.get("status") == 403 or add.get("cf"):
        # 和正式流程一样：用真实表单提交加购（页面跳转），让浏览器在正常的页面加载里完成 Cloudflare 检查
        t_cf = time.perf_counter()
        ok = False
        try:
            async with shop.expect_navigation(wait_until="domcontentloaded", timeout=15000):
                await shop.evaluate(JS_CART_ADD_FORM, {"vid": vid})
        except Exception:
            pass
        end = time.time() + 60
        while time.time() < end:
            try:
                if "/cart" in shop.url and not is_cf_challenge_html(await shop.content()):
                    ok = True
                    break
            except Exception:
                pass
            await asyncio.sleep(0.3)
        r["cf_recover_ms"] = round((time.perf_counter() - t_cf) * 1000)
        try:   # 回到商品页，供后面的演练使用
            await shop.go_back(wait_until="domcontentloaded", timeout=15000)
        except Exception:
            pass
        return {**r, "result": "cf_challenge", "err": f"加购遇到 Cloudflare 验证 → 页面跳转方式{'通过' if ok else '未通过'}，"
                                                      f"用时 {r['cf_recover_ms']}ms（不计入耗时统计）"}
    if not (200 <= (add.get("status") or 0) < 400):
        return {**r, "result": "fail", "err": f"加购 {add.get('status')} {add.get('error', '')}"}

    async def cart():
        res = await shop.evaluate(JS_CART_ENSURE, {"expected": {str(vid): 1}})
        return res, time.perf_counter()

    async def prep_main():
        if not early:
            return await prep()
        e = await early_t
        r["probes"] = e.get("probes")
        r["early_tries"] = e.get("early_tries", 0)
        if early_hit_ok(e, price or None, cfg):
            r["early"], r["early_hit_at"], r["early_rank"] = "hit", e.get("early_at"), e.get("early_rank")
            return e, e.get("t_done") or time.perf_counter()
        r["early"] = "miss"      # 都没命中（或加购太快、没来得及试）：加购完成后再取一次
        return await prep(token_mode="share" if r["early_tries"] else "new")
    try:
        (ens, t_cart), (p, t_prep) = await asyncio.wait_for(asyncio.gather(cart(), prep_main()), 20)
    except Exception as e:
        return {**r, "result": "timeout" if isinstance(e, asyncio.TimeoutError) else "fail", "err": repr(e)[:100]}
    t_prep0 = t_prep - (p.get("totalMs") or 0) / 1000
    ends = {"购物车核对": t_cart}
    if p.get("step3Ms") is not None:
        ends["确认页数据"] = t_prep0 + p["step3Ms"] / 1000
    if p.get("tokenMs") is not None:
        ends["令牌"] = t_prep0 + p["tokenMs"] / 1000
    order = sorted(ends.items(), key=lambda kv: kv[1])
    r["branches"] = {k: round((v - t0) * 1000) for k, v in order}
    if len(order) >= 2:
        r["last"], r["last_margin"] = order[-1][0], round((order[-1][1] - order[-2][1]) * 1000)
    r["step3_tries"], r["token_tries"], r["step3_errs"] = p.get("stTries"), p.get("tokTries"), p.get("stErrs")
    st3 = p.get("st3") or {}
    if st3:
        # 确认页请求拆分：换算成「距收到有货响应」的毫秒数，另算各段耗时
        rel = {k: round((t_prep0 + v / 1000 - t0) * 1000) for k, v in st3.items()
               if k in ("call", "sent", "head", "headJs", "netEnd", "body", "parse", "ready")
               and isinstance(v, (int, float)) and not isinstance(v, bool)}
        seg = {}
        n = {k: v for k, v in st3.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if "sent" in n and "call" in n:
            seg["排队"] = n["sent"] - n["call"]
        if "head" in n and "sent" in n:
            seg["等响应头"] = n["head"] - n["sent"]
        if "body" in n:
            seg["读正文"] = n["body"] - n.get("head", n.get("headJs", n["body"]))
        # 读正文再拆两段（需要 responseEnd）：网络把正文收完用了多久 / 收完之后页面（主线程）过了多久才拿到
        # 后者大 = 页面忙（比如 reCAPTCHA 脚本占着主线程），不是网络慢
        if "netEnd" in n and "head" in n:
            seg["网络收正文"] = n["netEnd"] - n["head"]
        if "netEnd" in n and "body" in n:
            seg["页面晚拿到"] = max(0, n["body"] - n["netEnd"])
        if "parse" in n and "body" in n:
            seg["解析"] = n["parse"] - n["body"]
        if "ready" in n and "parse" in n:
            seg["等令牌"] = n["ready"] - n["parse"]      # 确认页解析完以后还在等令牌的时间（0 = 确认页是最后一项）
        r["st3"] = {"at": rel, "seg": seg, "newConn": st3.get("newConn"), "proto": st3.get("proto"),
                    "bytes": st3.get("bytes")}
    # 就绪判定与正式流程相同：购买项和数量核对一致、确认页有金额且在范围内
    verdict = cart_verdict(ens, {str(vid): 1})
    if not verdict.startswith(("ok", "refresh")):
        return {**r, "result": "fail", "err": verdict}
    if not p.get("ok"):
        return {**r, "result": "fail", "err": f"确认页数据 {p.get('err')}"}
    if verdict == "refresh":       # 购物车被修正过：和正式流程一样重新取确认页
        p, t_prep = await prep()
        r["refetched"] = True
        if not p.get("ok"):
            return {**r, "result": "fail", "err": f"刷新确认页 {p.get('err')}"}
    stop_r = amount_stop(p.get("amount"), price or None, cfg, "", {})
    if stop_r:
        return {**r, "result": "fail", "err": stop_r.detail}
    r["ready"] = round((max(t_cart, t_prep) - t0) * 1000)
    # 「除了平台确认（确认页）以外都好了」的时刻：加购返回 + 购物车核对（令牌在正式流程里事先滚动生成，不算）。
    # ready − other_ready = 如果事先就有一份有效的确认页数据（预算字段），这一轮最多能省多少
    r["other_ready"] = round((max(t_cart, t_add) - t0) * 1000)
    r["gain_max"] = max(0, r["ready"] - r["other_ready"])
    # 同上，但把令牌实际生成完的时刻也算进去（不假设令牌事先备好）
    t_tok = ends.get("令牌")
    r["other_ready_tok"] = round((max(t_cart, t_add, t_tok or 0) - t0) * 1000)
    r["gain_max_tok"] = max(0, r["ready"] - r["other_ready_tok"])
    r["amount"] = p.get("amount")
    r["result"] = "ready" if (r.get("step3_tries") or 1) == 1 and (r.get("token_tries") or 1) == 1 \
        and not r.get("refetched") else "ready_after_retry"
    return r


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--item", type=int, required=True, help="有货的测试商品 ID（便宜的实体商品）")
    ap.add_argument("--variation", type=int, default=0)
    ap.add_argument("--payment", default="")
    ap.add_argument("--reps", type=int, default=5, help="每种做法计入结果的次数")
    ap.add_argument("--idle", type=float, default=25, help="cold 做法开始前闲置的秒数")
    # nargs="+"：Windows 的 cmd 会把逗号当成参数分隔符，「a,b」到 Python 这里可能变成两个参数，两种写法都接受
    ap.add_argument("--early-delays", "--early-delay", nargs="+", default=["30", "90"],
                    help="early-warm：加购发出后第几毫秒各试一次取确认页，空格或逗号分隔，如 30 90")
    ap.add_argument("--variants", nargs="+", default=list(DEFAULT_VARIANTS),
                    help=f"要对比的做法，空格或逗号分隔，可选：{' '.join(ALL)}")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    asked = [v.strip() for x in a.variants for v in x.split(",") if v.strip()]
    bad = []
    for v in asked:
        try:
            if parse_variant(v)[0] not in ALL:
                bad.append(v)
        except ValueError as e:
            ap.error(str(e))
    if bad:
        ap.error(f"不认识的做法 {bad}，可选：{' '.join(ALL)}（early-warm 可以写成 early-warm@30+90）")
    variants = list(dict.fromkeys(asked))
    try:
        early_delays = sorted({float(v) for x in a.early_delays for v in str(x).split(",") if v.strip()})
    except ValueError:
        ap.error("--early-delays 要写数字（毫秒），如 30 90")
    pw, browser, ctx = await connect(cfg.cdp_url)
    shop = lp = None
    vid = None
    out: dict = {"time": datetime.now().isoformat(), "item": a.item, "payment": cfg.payment_type,
                 "reps": a.reps, "idle": a.idle, "variants": variants, "runs": []}
    try:
        mon = await ctx.new_page()
        await mon.goto("https://booth.pm/ja", wait_until="domcontentloaded")
        d = (await fetch_json(mon, f"https://booth.pm/ja/items/{a.item}.json")).get("data") or {}
        await mon.close()
        picks = pick_variations(d, [a.variation] if a.variation else [])
        if not picks:
            log("测试商品当前不可购买（或 --item 填的不是商品 ID）", tag="drill")
            return
        sub, uuid = d["shop"]["subdomain"], d["shop"]["uuid"]
        vid, price = picks[0]["id"], int(picks[0].get("price") or 0)
        shop = await ctx.new_page()
        await shop.goto(f"https://{sub}.booth.pm/items/{a.item}", wait_until="domcontentloaded")
        csrf = await shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        lp = await ctx.new_page()
        if not await open_launchpad_page(lp):
            log("起跳页打不开（Cloudflare 验证？）", tag="drill")
            return
        w = await warm_recaptcha(lp)
        log(f"准备完成：店铺 {sub}，购买项 {vid}（{price}円），reCAPTCHA 首个令牌 {w.get('first_token_ms')}ms", tag="drill")
        await shop.evaluate(JS_CART_REMOVE, {"vid": vid})
        cj = (await fetch_json(shop, "/cart.json")).get("data") or {}
        others = [ci.get("variation", {}).get("id") for cc in cj.get("carts", [])
                  if (cc.get("shop") or {}).get("subdomain") == sub for ci in cc.get("cart_items", [])]
        if others:
            log(f"这家店的购物车里还有其它商品 {others}：演练会核对并清理同店购物车，结果会受影响。"
                f"请先在浏览器里清空这家店的购物车再运行", tag="drill")
            return

        plan = [("warmup", "follow-warm")]
        for i in range(a.reps):
            vs = list(variants)
            random.shuffle(vs)
            plan += [(i + 1, v) for v in vs]
        est = sum(a.idle for _, v in plan if parse_variant(v)[0].endswith("cold")) + 4 * len(plan)
        log(f"共 {len(plan)} 次演练（含 1 次热身），预计约 {est / 60:.0f} 分钟；不会提交订单", tag="drill")
        for rnd, v in plan:
            try:
                r = await one(shop, lp, cfg, uuid, vid, price, csrf, v, a.idle, early_delays)
            except Exception as e:
                r = {"variant": v, "result": "fail", "err": repr(e)[:120]}
            try:
                await shop.evaluate(JS_CART_REMOVE, {"vid": vid})
            except Exception:
                pass
            r["round"] = rnd
            label = "热身（不计入）" if rnd == "warmup" else f"#{rnd}"
            log(f"{v:12} {label}: {r['result']}  加购发出 {r.get('add_sent')} 完成 {r.get('add_done')} → "
                f"可以提交 {r.get('ready')}ms  {r.get('branches', '')}"
                f"{'  最后：' + r['last'] + ' +' + str(r['last_margin']) + 'ms' if r.get('last') else ''}"
                f"{'  确认页 ' + str(r['st3']['seg']) + (' 新连接' if r['st3'].get('newConn') else '') if r.get('st3') else ''}"
                f"{'  提前取确认页：' + ('命中@' + str(r.get('early_hit_at')) + 'ms' if r['early'] == 'hit' else '未命中') if r.get('early') else ''}"
                f"{'  往返(到服务器) ' + str(r['rtt']['origin'].get('ttfb')) + 'ms' if (r.get('rtt') or {}).get('origin') else ''}"
                f"{'  ' + r['err'] if r.get('err') else ''}", tag="drill")
            if rnd != "warmup":
                out["runs"].append(r)
            await asyncio.sleep(1.5)

        log("===== 汇总（ms，起点 = 收到有货响应；P95 在样本少时 ≈ 最慢一次）=====", tag="drill")
        summ = {}
        for v in variants:
            rs = [r for r in out["runs"] if r["variant"] == v]
            ok = [r for r in rs if r["result"].startswith("ready")]
            row = {"n": len(rs), "ok": len(ok),
                   "retry": sum(r["result"] == "ready_after_retry" for r in rs),
                   "fail": sum(r["result"] == "fail" for r in rs), "timeout": sum(r["result"] == "timeout" for r in rs),
                   "cf": sum(r["result"] == "cf_challenge" for r in rs)}
            for k in ("add_done", "ready"):
                xs = [r[k] for r in ok if r.get(k) is not None]
                if xs:
                    row[k] = {"p50": round(statistics.median(xs)), "p95": pct(xs, 0.95),
                              "spread": pct(xs, 0.95) - round(statistics.median(xs))}
            adds = [r["add_done"] for r in rs if r.get("add_done") is not None]
            row["slow_add"] = sum(x > 400 for x in adds)          # 加购超过 400ms 的次数（看提前请求会不会拖慢加购）
            lasts = {}
            for r in ok:
                if r.get("last"):
                    lasts.setdefault(r["last"], []).append(r["last_margin"])
            row["last"] = {k: {"count": len(m), "median_margin": round(statistics.median(m))} for k, m in lasts.items()}
            segs: dict = {}
            for r in ok:
                for k, x in ((r.get("st3") or {}).get("seg") or {}).items():
                    segs.setdefault(k, []).append(x)
            row["step3_seg"] = {k: {"p50": round(statistics.median(xs)), "p95": pct(xs, 0.95)} for k, xs in segs.items()}
            row["step3_newconn"] = sum(bool((r.get("st3") or {}).get("newConn")) for r in ok)
            row["step3_proto"] = sorted({(r.get("st3") or {}).get("proto") or "?" for r in ok if r.get("st3")})
            # 往返基线与服务器处理估计
            rtt_e = [r["rtt"]["edge"]["ttfb"] for r in rs if (r.get("rtt") or {}).get("edge", {}).get("ttfb") is not None]
            rtt_o = [r["rtt"]["origin"]["ttfb"] for r in rs if (r.get("rtt") or {}).get("origin", {}).get("ttfb") is not None]
            srv = [r["st3"]["seg"]["等响应头"] - r["rtt"]["origin"]["ttfb"] for r in ok
                   if (r.get("st3") or {}).get("seg", {}).get("等响应头") is not None
                   and (r.get("rtt") or {}).get("origin", {}).get("ttfb") is not None]
            if rtt_o:
                row["rtt"] = {"edge_p50": round(statistics.median(rtt_e)) if rtt_e else None,
                              "origin_p50": round(statistics.median(rtt_o)), "origin_p95": pct(rtt_o, 0.95),
                              "cache": sorted({str((r.get("rtt") or {}).get(k, {}).get("cache")) for r in rs
                                               for k in ("edge", "origin") if r.get("rtt")})}
            if srv:
                row["server_est"] = {"p50": round(statistics.median(srv)), "p95": pct(srv, 0.95)}
            if any(r.get("early") for r in rs):
                hits_at: dict = {}
                for r in rs:
                    if r.get("early") == "hit":
                        hits_at[r["early_hit_at"]] = hits_at.get(r["early_hit_at"], 0) + 1
                row["early"] = {"hit": sum(r.get("early") == "hit" for r in rs),
                                "miss": sum(r.get("early") == "miss" for r in rs),
                                "delays": rs[0].get("early_delays"), "hit_at": hits_at,
                                "extra_requests": sum(r.get("early_tries", 0) - (r.get("early") == "hit") for r in rs)}
            summ[v] = row
            fmt = lambda x: f"{x['p50']:5} / {x['p95']:5} / ±{x['spread']:<4}" if x else "-"   # noqa: E731
            log(f"{v:12} 就绪 {row['ok']}/{row['n']}（重试后就绪 {row['retry']}，失败 {row['fail']}，超时 {row['timeout']}，"
                f"遇到验证 {row['cf']}）"
                f"  加购完成 P50/P95/差 {fmt(row.get('add_done'))}（>400ms {row['slow_add']} 次）"
                f"  可以提交 {fmt(row.get('ready'))}"
                f"  最后完成 {row['last']}", tag="drill")
            if row["step3_seg"]:
                log(f"{'':12} 确认页请求各段 P50/P95：" + "  ".join(f"{k} {x['p50']}/{x['p95']}" for k, x in row["step3_seg"].items())
                    + f"  新建连接 {row['step3_newconn']} 次  协议 {row['step3_proto']}", tag="drill")
            if row.get("rtt"):
                x = row["rtt"]
                log(f"{'':12} 往返基线 P50：边缘 {x['edge_p50']}ms / 到 BOOTH 服务器 {x['origin_p50']}ms（P95 {x['origin_p95']}）"
                    f"  缓存状态 {x['cache']}"
                    + (f"  → 服务器生成确认页 ≈ {row['server_est']['p50']} / {row['server_est']['p95']}ms（P50/P95）"
                       if row.get("server_est") else ""), tag="drill")
            if row.get("early"):
                e = row["early"]
                log(f"{'':12} 提前取确认页（加购发出后 {e['delays']}ms 各试一次）：命中 {e['hit']} 次 {e['hit_at']}，"
                    f"未命中 {e['miss']} 次；没用上的额外确认页请求共 {e['extra_requests']} 个", tag="drill")
        out["summary"] = summ
        best = min((v for v in summ if summ[v].get("ready")),
                   key=lambda v: (-summ[v]["ok"], summ[v]["ready"]["p95"], summ[v]["ready"]["spread"]), default=None)
        if best:
            log(f"成功率相同时 P95 最低的做法：{best}（只是描述；差别是否可信看下面的逐轮对比）", tag="drill")
        # 逐轮配对比较（同一轮里两种做法相邻运行，网络状况接近）+ 符号检验：差别是否超出随机波动
        out["paired"] = {}
        for metric, mname in (("ready", "可以提交"), ("add_done", "加购完成")):
            for i, va in enumerate(variants):
                for vb in variants[i + 1:]:
                    if metric == "add_done" and not (parse_variant(va)[0].startswith("early")
                                                     or parse_variant(vb)[0].startswith("early")):
                        continue        # 加购耗时只在「有没有提前请求」之间比较（看提前请求会不会拖慢加购）
                    ra = {r["round"]: r.get(metric) for r in out["runs"] if r["variant"] == va and r.get(metric)
                          and r["result"].startswith("ready")}
                    rb = {r["round"]: r.get(metric) for r in out["runs"] if r["variant"] == vb and r.get(metric)
                          and r["result"].startswith("ready")}
                    common = sorted(set(ra) & set(rb))
                    wa = sum(ra[k] < rb[k] for k in common)
                    wb = sum(rb[k] < ra[k] for k in common)
                    n = wa + wb
                    p = sign_test_p(wa, n)
                    diffs = [rb[k] - ra[k] for k in common]
                    med = round(statistics.median(diffs)) if diffs else 0
                    verdict = (f"{va if wa > wb else vb} 更快（p={p:.2f}）" if n and p < 0.1
                               else f"差别不显著（p={p:.2f}），不足以据此切换默认")
                    out["paired"][f"{mname} {va} vs {vb}"] = {"rounds": len(common), "wins": [wa, wb], "median_diff": med,
                                                              "p": round(p, 3)}
                    log(f"逐轮对比（{mname}）{va} vs {vb}：{len(common)} 轮，各快 {wa} / {wb} 次，"
                        f"中位差 {med:+}ms（正数 = {va} 快）→ {verdict}", tag="drill")
    finally:
        p = LOG_DIR / f"drill-{datetime.now():%Y%m%d-%H%M%S}.json"
        p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"报告已保存: {p}", tag="drill")
        for pg in (shop, lp):
            try:
                if pg and vid and pg is shop:
                    await pg.evaluate(JS_CART_REMOVE, {"vid": vid})
                if pg:
                    await pg.close()
            except Exception:
                pass
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
