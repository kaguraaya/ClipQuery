"""节点一键测速（只读、不登录、不下单）。双击 node_test_windows.bat，或：

    run.bat node_test
    run.bat node_test --relabel "2026-12-11 19:35" JP04     # 名字填错了：把那个时间测的那一次改成 JP04（会先备份）

1. 输入节点名字或编号 → 回车
2. 确认页：显示现在的出口 IP / 机房、要测的内容和大约多久；一切就绪直接回车（L = 加上 10 分钟长时间稳定性并直接开始，r = 重新检测，q = 返回）
3. 自动测完一整套，打印这个节点的结果和所有测过的节点的排行
4. 在 V2RayN 里换下一个节点，输入名字继续；直接回车退出

测的内容（都是抢购时真实会用到的域名）：
  A 新建连接：BOOTH 商品 / 店铺 / 结算 / 账号、coban、pixiv、pixiv 支付、reCAPTCHA（google / recaptcha.net）各 3 次
  B 到 BOOTH 服务器的延时和波动：同一条连接连续 100 次取商品 JSON（P50 / P95 / P99 / 最大 / 尖刺次数 / 失败）
    —— 选节点主要看这一项；/cdn-cgi/trace 只到离你最近的 Cloudflare 机房，香港节点在那里会显得很快，但 BOOTH 的服务器在日本
  C 连接空闲多久会被断开：店铺域名和结算域名，空闲 5 / 10 / 20 / 30 / 45 / 60 秒后再发请求，看连接还在不在
  D 出口 IP：整个测试过程中出现过几个（多个 = 节点那边轮换出口）
  F 普通 HTTP 请求（不是浏览器）访问结算域名 / 店铺页会不会被 Cloudflare 拦（被拦 = 这个 IP 分数不高）
  E 浏览器（Chrome 用调试端口开着时）：起跳页能不能直接打开（Cloudflare 有没有要求验证）、reCAPTCHA 令牌生成 7 次的耗时
  G （可选，填了测试商品时）结算链路：在你的 Chrome 里 加购 → 取确认页 → 移出购物车，6 轮（不下单）。
    这是抢购真正走的路（浏览器 → 节点 → BOOTH），用来验证 B 项的排名和真实链路是否一致
  L （可选）10 分钟长时间：每秒 1 次，看会不会中途卡顿 / 断开 / 换 IP

同一个节点多测几次时，名字可以写成 JP05、JP05-round2、JP05-r3：排行时都算作 JP05，取最近 3 次的中位数。

结果：logs/node-results.jsonl（每个节点一行）、logs/node-<名字>-<时间>.json（明细）。IP 只记前两段 + 标记。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import time
from datetime import datetime
from pathlib import Path

import httpx

from booth.common import LOG_DIR, done_sound, load_config, log, resolve_proxy
from probe_egress import mask_ip, parse_trace, pct

IDLE_GAPS = [5, 10, 20, 30, 45, 60]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
RESULTS = "node-results.jsonl"


def hosts_for(shop: str | None) -> list[tuple[str, str]]:
    h = [("booth.pm", "https://booth.pm/robots.txt")]
    if shop:
        h.append((f"{shop}.booth.pm", f"https://{shop}.booth.pm/robots.txt"))
    h += [("checkout.booth.pm", "https://checkout.booth.pm/cdn-cgi/trace"),
          ("accounts.booth.pm", "https://accounts.booth.pm/robots.txt"),
          ("coban.pixiv.net", "https://coban.pixiv.net/robots.txt"),
          ("www.pixiv.net", "https://www.pixiv.net/robots.txt"),
          ("payment.pixiv.net", "https://payment.pixiv.net/robots.txt"),
          ("www.google.com", "https://www.google.com/robots.txt"),
          ("www.recaptcha.net", "https://www.recaptcha.net/robots.txt")]
    return h


def client(proxy: str | None, timeout: float = 8.0) -> httpx.AsyncClient:
    # keepalive_expiry：httpx 默认空闲 5 秒就自己关连接（第 12 轮「10 秒就被断」其实是这个）；这里放长，测的才是节点 / 服务器
    return httpx.AsyncClient(http2=True, proxy=proxy, timeout=timeout, trust_env=False,
                             limits=httpx.Limits(keepalive_expiry=180),
                             headers={"user-agent": UA, "cache-control": "no-store"})


def conn_ids(c: httpx.AsyncClient) -> set:
    """这个客户端现在有哪些连接（用来判断下一个请求是不是新建了连接）。读不到时返回空集合。
    存连接对象本身（不是 id()）：旧连接被回收后 id 可能被新连接复用，会误判成「还是同一条」。"""
    pools = []
    try:
        pools.append(c._transport._pool)
        pools += [t._pool for t in c._mounts.values() if t is not None]
    except Exception:
        return set()
    out = set()
    for p in pools:
        for x in getattr(p, "connections", []) or []:
            out.add(x)
    return out


def stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    p50 = statistics.median(xs)
    return {"n": len(xs), "p50": round(p50), "p95": round(pct(xs, .95)), "p99": round(pct(xs, .99)), "max": round(max(xs)),
            "sd": round(statistics.pstdev(xs)), "spikes": sum(1 for x in xs if x > 2 * p50 + 50)}


async def timed_get(c: httpx.AsyncClient, url: str, **kw) -> tuple[float | None, httpx.Response | None, str]:
    t = time.perf_counter()
    try:
        r = await c.get(url, **kw)
        return (time.perf_counter() - t) * 1000, r, ""
    except Exception as e:
        return None, None, type(e).__name__


# ------------------------------------------------------------------ A 新建连接
async def test_new_conn(proxy, hosts) -> dict:
    out = {}
    for name, url in hosts:
        first, reuse, errs = [], [], []
        for _ in range(3):
            async with client(proxy) as c:
                a, _, e1 = await timed_get(c, url)
                b, _, e2 = await timed_get(c, url)
            if a is not None:
                first.append(a)
            if b is not None:
                reuse.append(b)
            errs += [e for e in (e1, e2) if e]
        out[name] = {"first": stats(first), "reuse": stats(reuse), "errors": errs}
        log(f"  {name:<22} 新建连接 {out[name]['first'].get('p50', '-')}ms  复用 {out[name]['reuse'].get('p50', '-')}ms"
            + (f"  失败 {errs}" if errs else ""), tag="node")
    return out


# ------------------------------------------------------------------ B 到 BOOTH 服务器的延时和波动
async def test_origin(proxy, url, n=100, rps=4.0) -> dict:
    ms, net, errs = [], [], []
    async with client(proxy) as c:
        await timed_get(c, url, headers={"accept": "application/json"})          # 先建好连接
        for i in range(n):
            t0 = time.perf_counter()
            x, r, e = await timed_get(c, url, headers={"accept": "application/json"})
            if x is None or r is None or r.status_code >= 400:
                errs.append(e or str(r.status_code if r is not None else "?"))
            else:
                ms.append(x)
                try:
                    net.append(x - float(r.headers.get("x-runtime", "")) * 1000)
                except ValueError:
                    pass
            await asyncio.sleep(max(0.0, 1 / rps - (time.perf_counter() - t0)))
    s = stats(ms)
    s.update(errors=len(errs), err_kinds=sorted(set(errs)), net_p50=round(statistics.median(net)) if net else None)
    return s


async def test_edge(proxy, n=20) -> tuple[dict, list[str], list[str]]:
    ms, ips, colos = [], [], []
    async with client(proxy) as c:
        for _ in range(n):
            x, r, _ = await timed_get(c, "https://checkout.booth.pm/cdn-cgi/trace")
            if x is not None and r is not None:
                ms.append(x)
                tr = parse_trace(r.text)
                ips.append(mask_ip(tr.get("ip")))
                colos.append(tr.get("colo") or "?")
            await asyncio.sleep(1.0)
    return stats(ms[1:]), ips, colos


# ------------------------------------------------------------------ C 空闲多久会断
async def idle_one(proxy, url, gap) -> dict:
    async with client(proxy, timeout=10) as c:
        a, _, e = await timed_get(c, url)
        if a is None:
            return {"gap": gap, "err": "warm " + e}
        before = conn_ids(c)
        await asyncio.sleep(gap)
        b, r, e = await timed_get(c, url)
        after = conn_ids(c)
        if b is None:
            return {"gap": gap, "alive": False, "err": e}
        new = bool(after - before) if before else None
        return {"gap": gap, "alive": (not new) if new is not None else None, "ms": round(b)}


async def test_idle(proxy, shop_url) -> dict:
    urls = {"店铺": shop_url, "结算": "https://checkout.booth.pm/cdn-cgi/trace"}
    jobs = {(k, g): idle_one(proxy, u, g) for k, u in urls.items() for g in IDLE_GAPS}
    rs = await asyncio.gather(*jobs.values())
    out = {}
    for (k, g), r in zip(jobs, rs):
        out.setdefault(k, []).append(r)
    dead = [r["gap"] for v in out.values() for r in v if r.get("alive") is False]
    return {"rows": out, "first_dead": min(dead) if dead else None}


# ------------------------------------------------------------------ F 普通 HTTP 请求会不会被 Cloudflare 拦
async def test_gate(proxy, shop_url: str) -> dict:
    """用普通 HTTP 客户端（不是浏览器）访问结算域名和店铺页。只作参考，不计入评分（第 14 轮）：
    2026-12 起 BOOTH 对结算域名 checkout.booth.pm 的「非浏览器」请求一律返回 403 + cf-mitigated=challenge
    （你的日本节点和我这边的美国机房结果一样，和节点无关；你手动用浏览器抓包时没有 403，因为浏览器能过 Cloudflare 的检查）。
    程序在预检时发现这一点会自动改用浏览器结算。店铺页（xxx.booth.pm）的普通请求目前仍是 200。"""
    out = {}
    async with client(proxy) as c:
        for k, u in (("结算", "https://checkout.booth.pm/robots.txt"), ("店铺", shop_url)):
            _, r, e = await timed_get(c, u)
            out[k] = {"status": r.status_code if r is not None else 0, "cf": (r.headers.get("cf-mitigated") if r is not None else None),
                      "err": e}
    out["blocked"] = [k for k, v in out.items() if v["status"] in (403, 503) or v["cf"]]
    return out


async def cdp_alive(cdp: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2, trust_env=False) as c:
            return (await c.get(cdp.rstrip("/") + "/json/version")).status_code == 200
    except Exception:
        return False


# ------------------------------------------------------------------ E 浏览器
async def test_browser(cdp: str, n=6) -> dict:
    from booth.checkout import open_launchpad_page, recaptcha_token, warm_recaptcha
    from booth.common import connect
    if not await cdp_alive(cdp):
        return {"skipped": "Chrome 没有用调试端口打开（先双击 start_chrome_windows.bat，再测才有令牌数据）"}
    try:
        pw, browser, ctx = await connect(cdp)
    except (Exception, SystemExit) as e:
        return {"skipped": f"连不上 Chrome：{str(e).strip()[:80]}"}
    page = await ctx.new_page()
    out: dict = {}
    try:
        t = time.perf_counter()
        ok = await open_launchpad_page(page, timeout=20)
        out["launchpad_ms"] = round((time.perf_counter() - t) * 1000)
        out["launchpad_ok"] = ok
        if not ok:
            out["note"] = "起跳页没能直接打开（Cloudflare 要求验证或打不开）"
            return out
        w = await warm_recaptcha(page)
        out["first_token_ms"] = w.get("first_token_ms")
        ms, fails = [], 0
        for _ in range(n):
            await asyncio.sleep(2.0)
            r = await recaptcha_token(page)
            if r.get("ok"):
                ms.append(r.get("ms") or 0)
            else:
                fails += 1
        out["token"] = stats(ms)
        out["token_fails"] = fails
    finally:
        try:
            await page.close()
        except Exception:
            pass
        await pw.stop()          # 只断开，不关你的 Chrome
    return out


# ------------------------------------------------------------------ G 结算链路（浏览器里，不下单）
JS_TIMED_FETCH = """
async ({u}) => {
  const t = performance.now();
  try { const r = await fetch(u, {cache: 'no-store', credentials: 'include'}); await r.text();
        return {ok: r.ok, ms: performance.now() - t, rt: r.headers.get('x-runtime')}; }
  catch (e) { return {ok: false, ms: performance.now() - t}; }
}
"""


async def test_chain(cdp: str, test_item: int, proxy, rounds: int = 6) -> dict:
    """测试商品：加购 → 取确认页（和抢购时一样在结算起跳页里取）→ 移出购物车。只在这家店购物车为空时跑。"""
    from booth.checkout import fast_prepare, open_launchpad_page
    from booth.common import JS_CART_ADD, JS_CART_REMOVE, connect, fetch_json, pick_variations
    async with client(proxy) as c:
        _, rr, e = await timed_get(c, f"https://booth.pm/ja/items/{test_item}.json", headers={"accept": "application/json"})
    if rr is None or rr.status_code != 200:
        return {"skipped": f"读不到测试商品 {test_item}（{e or rr.status_code}）"}
    d = rr.json()
    picks = pick_variations(d, [])
    if not picks:
        return {"skipped": "测试商品现在不能买（没库存）"}
    sub, uuid, vid = d["shop"]["subdomain"], d["shop"]["uuid"], picks[0]["id"]
    if not await cdp_alive(cdp):
        return {"skipped": "Chrome 没开"}
    pw, browser, ctx = await connect(cdp)
    shop = await ctx.new_page()
    lp = await ctx.new_page()
    out: dict = {"add": [], "step3": [], "base": [], "step3_srv": []}
    try:
        await shop.goto(f"https://{sub}.booth.pm/items/{test_item}", wait_until="domcontentloaded", timeout=30000)
        cj = (await fetch_json(shop, "/cart.json")).get("data") or {}
        if any((cc.get("shop") or {}).get("subdomain") == sub and cc.get("cart_items") for cc in cj.get("carts", [])):
            return {"skipped": "这家店的购物车里有东西（为了不动你的购物车，跳过）"}
        csrf = await shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        if not await open_launchpad_page(lp, timeout=20):
            return {"skipped": "结算起跳页打不开"}
        for i in range(rounds + 1):               # 第 0 轮预热，不计
            b = await lp.evaluate(JS_TIMED_FETCH, {"u": f"/robots.txt?nt={time.time_ns()}"})
            t = time.perf_counter()
            r = await shop.evaluate(JS_CART_ADD, {"vid": vid, "manual": True})
            t_add = (time.perf_counter() - t) * 1000
            if not (200 <= (r.get("status") or 0) < 400):
                out["err"] = f"加购 {r.get('status')}"
                break
            try:
                t = time.perf_counter()
                p = await fast_prepare(lp, uuid, "pixivcoban", csrf, max_tries=1, token_mode="none")
                t_s3 = (time.perf_counter() - t) * 1000
            finally:
                await shop.evaluate(JS_CART_REMOVE, {"vid": vid})
            if i and p.get("ok"):
                out["add"].append(t_add)
                out["step3"].append(t_s3)
                out["base"].append(b.get("ms") or 0)
            await asyncio.sleep(1.0)
    finally:
        for pg in (shop, lp):
            try:
                await pg.close()
            except Exception:
                pass
        await pw.stop()
    return {"add": stats(out["add"]), "step3": stats(out["step3"]), "base": stats(out["base"]), "err": out.get("err")}


# ------------------------------------------------------------------ L 长时间
async def test_long(proxy, url, minutes=10.0) -> dict:
    per_min, ips, t_end, k = [], set(), time.time() + minutes * 60, 0
    async with client(proxy) as c:
        while time.time() < t_end:
            ms, errs, t_min = [], 0, time.time() + 60
            while time.time() < min(t_min, t_end):
                t0 = time.perf_counter()
                x, r, _ = await timed_get(c, url, headers={"accept": "application/json"})
                if x is None or r is None or r.status_code >= 400:
                    errs += 1
                else:
                    ms.append(x)
                k += 1
                if k % 15 == 1:
                    _, tr, _ = await timed_get(c, "https://checkout.booth.pm/cdn-cgi/trace")
                    if tr is not None:
                        ips.add(mask_ip(parse_trace(tr.text).get("ip")))
                await asyncio.sleep(max(0.0, 1.0 - (time.perf_counter() - t0)))
            s = stats(ms)
            s["errors"] = errs
            per_min.append(s)
            log(f"  长时间 第 {len(per_min)} 分钟：P50 {s.get('p50')} / P95 {s.get('p95')} ms，尖刺 {s.get('spikes')}，失败 {errs}",
                tag="node")
    return {"minutes": per_min, "ips": sorted(ips), "bad_minutes": sum(1 for m in per_min
                                                                       if m.get("errors") or (m.get("p95") or 0) > 1000)}


# ------------------------------------------------------------------ 评分 / 排行
def score(r: dict) -> int:
    """估算「一次抢购关键路径上网络多花的时间」（ms，越小越好）：抢购约 6 个串行的 BOOTH 请求 + 波动 + 出错 / 断连的代价。"""
    o = r.get("origin") or {}
    if not o.get("p50"):
        return 99999
    n = max(1, o.get("n") or 1)
    s = 6 * o["p50"] + 2 * ((o.get("p95") or o["p50"]) - o["p50"])
    s += 500 * (o.get("spikes", 0) / n) * 6 + 3000 * (o.get("errors", 0) / (n + o.get("errors", 0)))
    fd = (r.get("idle") or {}).get("first_dead")
    if fd is not None and fd <= 10:
        s += 300          # 5 秒保活之间也可能被断
    if len(set(r.get("ips") or [])) > 1:
        s += 100
    g = r.get("gate") or {}
    if (g.get("店铺") or {}).get("status") in (403, 503) or (g.get("店铺") or {}).get("cf"):
        s += 200          # 店铺页的普通请求也被拦（监控要靠它）才扣分；结算域名对所有非浏览器请求都 403，不扣分
    tok = ((r.get("browser") or {}).get("token") or {}).get("p50")
    if tok:
        s += 0.5 * tok    # 令牌和确认页并行，只算一半
    if (r.get("browser") or {}).get("launchpad_ok") is False:
        s += 2000
    lg = r.get("long") or {}
    s += 300 * lg.get("bad_minutes", 0)
    return round(s)


def summary(r: dict) -> list[str]:
    o, e, idle, b = r.get("origin") or {}, r.get("edge") or {}, r.get("idle") or {}, r.get("browser") or {}
    ips = sorted(set(r.get("ips") or []))
    L = [f"===== 节点 {r['name']}  {r['time']}  代理={r['proxy'] or '直连 / TUN'} =====",
         f"  ★ BOOTH 服务器（商品 JSON，同一条连接 {o.get('n', 0)} 次）：P50 {o.get('p50')} / P95 {o.get('p95')} / "
         f"P99 {o.get('p99')} / 最大 {o.get('max')} ms，波动 sd {o.get('sd')}，尖刺 {o.get('spikes')} 次，失败 {o.get('errors')}"
         + (f"（{o.get('err_kinds')}）" if o.get("errors") else "")
         + (f"；去掉服务器处理后的纯网络 P50 {o.get('net_p50')} ms" if o.get("net_p50") is not None else ""),
         f"  Cloudflare 机房 {sorted(set(r.get('colos') or []))}：trace P50 {e.get('p50')} ms（只到机房，不代表 BOOTH）；"
         f"出口 IP {len(ips)} 个 {ips}"]
    g = r.get("gate") or {}
    if g:
        L.append("  普通 HTTP 请求（非浏览器）：" + "，".join(f"{k} {v['status']}{' ' + v['cf'] if v.get('cf') else ''}"
                                                   for k, v in g.items() if k != "blocked")
                 + ("  （结算 403 是 BOOTH 对所有非浏览器请求的规定，和节点无关，不扣分；程序会改走浏览器结算）"
                    if g.get("blocked") == ["结算"] else "  ✘ 店铺页也被拦：监控会受影响" if g.get("blocked") else "  ✔"))
    nc = r.get("new_conn") or {}
    if nc:
        slow = sorted(((v["first"].get("p50") or 0, k) for k, v in nc.items()), reverse=True)[:3]
        bad = [k for k, v in nc.items() if v["errors"]]
        L.append(f"  新建连接最慢的 3 个：{', '.join(f'{k} {ms}ms' for ms, k in slow)}"
                 + (f"；连不上 / 出错：{bad}" if bad else ""))
    rows = idle.get("rows") or {}
    if rows:
        parts = []
        for k, v in rows.items():
            parts.append(k + " " + " ".join(f"{x['gap']}s{'✔' if x.get('alive') else ('✘' if x.get('alive') is False else '?')}"
                                           for x in sorted(v, key=lambda x: x["gap"])))
        fd = idle.get("first_dead")
        L.append(f"  空闲后连接还在不在（✔ 在 / ✘ 被断）：{'；'.join(parts)} → "
                 + (f"最早 {fd} 秒就被断（程序每 5 秒保活）" if fd is not None else "60 秒内都没被断"))
    if b.get("skipped"):
        L.append(f"  浏览器：跳过（{b['skipped']}）")
    elif b:
        t = b.get("token") or {}
        L.append(f"  浏览器：起跳页 {'✔' if b.get('launchpad_ok') else '✘ ' + str(b.get('note'))} {b.get('launchpad_ms')}ms；"
                 f"reCAPTCHA 第一个令牌 {b.get('first_token_ms')}ms，之后 {t.get('n', 0)} 次 P50 {t.get('p50')} / 最大 {t.get('max')} ms，"
                 f"失败 {b.get('token_fails', 0)}")
    ch = r.get("chain") or {}
    if ch.get("skipped"):
        L.append(f"  G 结算链路：跳过（{ch['skipped']}）")
    elif ch:
        L.append(f"  G 结算链路（浏览器，{(ch.get('step3') or {}).get('n', 0)} 轮）：加购 P50 {(ch.get('add') or {}).get('p50')} / "
                 f"确认页 P50 {(ch.get('step3') or {}).get('p50')} P95 {(ch.get('step3') or {}).get('p95')} ms；"
                 f"浏览器到结算域名的极小请求 P50 {(ch.get('base') or {}).get('p50')} ms"
                 + (f"；{ch['err']}" if ch.get("err") else ""))
    lg = r.get("long")
    if lg:
        L.append(f"  10 分钟长时间：异常分钟 {lg['bad_minutes']} / {len(lg['minutes'])}（有失败或 P95 > 1 秒），出口 IP {lg['ips']}")
    L.append(f"  综合（估算一次抢购网络多花的时间，越小越好）：{r['score']} ms")
    return L


def base_name(name: str) -> str:
    """JP05-round2 / JP05_r3 / JP05 2次 / JP05 (2) → JP05（同一个节点的重复测试）。KR03 这种名字本身不动。"""
    n = name.strip()
    n = re.sub(r"\s*[\(（]\d+[\)）]$", "", n)
    n = re.sub(r"[-_ ]+(round|rnd|run|try|r|第)\s*\d+\s*(次|轮)?$", "", n, flags=re.I)
    n = re.sub(r"[-_ ]+\d+\s*(次|轮)$", "", n)
    return n or name


def relabel(path: Path, when: str, new_name: str) -> list[str]:
    """把 node-results.jsonl 里「时间以 when 开头」的那一次测试改名（测的时候节点名写错了）。改之前先备份。
    when 写到分钟，如 "2026-12-11 19:35"；同一分钟有多次就都列出来、不改。"""
    if not path.exists():
        return [f"没找到 {path}"]
    lines = path.read_text(encoding="utf-8").splitlines()
    hits = []
    for i, line in enumerate(lines):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if str(d.get("time", "")).startswith(when.strip()):
            hits.append((i, d))
    if not hits:
        return [f"没有时间以「{when}」开头的测试记录（时间格式如 2026-12-11 19:35，可以在排行或 node-*.json 文件名里看到）"]
    if len(hits) > 1:
        return [f"「{when}」对应 {len(hits)} 次测试：" + "、".join(f"{d['name']} {d['time']}" for _, d in hits) + "，请把时间写得更精确"]
    i, d = hits[0]
    old = d.get("name")
    d["name"] = new_name
    d["relabeled_from"] = old
    lines[i] = json.dumps(d, ensure_ascii=False)
    bak = path.with_suffix(".jsonl.bak")
    bak.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [f"已把 {d['time']} 那一次从「{old}」改成「{new_name}」（原文件备份为 {bak.name}）"]


def ranking(path: Path) -> list[str]:
    runs: dict = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                runs.setdefault(base_name(d["name"]), []).append(d)
            except Exception:
                continue
    # 同一个节点测过几次：综合取最近 3 次的中位数（一次 2 分钟的测试受当时网络影响大），其它列显示最近一次
    rows = []
    for name, ds in runs.items():
        d = dict(ds[-1], name=name)
        last3 = [score(x) if x.get("origin") else x.get("score", 99999) for x in ds[-3:]]   # 按现在的评分规则重算
        d["rank_score"], d["n_runs"] = round(statistics.median(last3)), len(ds)
        d["last3"] = last3
        ch = [((x.get("chain") or {}).get("step3") or {}).get("p50") for x in ds[-3:]]
        ch = [c for c in ch if c]
        d["chain_p50"] = round(statistics.median(ch)) if ch else None
        d["spread"] = (max(last3) - min(last3)) if len(last3) > 1 else None
        rows.append(d)
    rows.sort(key=lambda d: d["rank_score"])
    L = ["===== 所有测过的节点（综合 = 最近 3 次的中位数，越小越好；确认页 = G 项结算链路最近 3 次的中位数；其它列是最近一次）=====",
         f"  {'节点':<14}{'综合':>7}{'次数':>5}{'BOOTH P50':>10}{'P95':>6}{'尖刺':>5}{'失败':>5}{'最早断开':>8}{'IP':>4}{'店铺HTTP':>6}{'令牌':>6}{'确认页':>7}  最近几次综合 / 时间"]
    for d in rows:
        o = d.get("origin") or {}
        fd = (d.get("idle") or {}).get("first_dead")
        tok = ((d.get("browser") or {}).get("token") or {}).get("p50")
        gate = (d.get("gate") or {})
        http = "-" if not gate else ("拦" if "店铺" in (gate.get("blocked") or []) else "✔")
        L.append(f"  {d['name'][:13]:<14}{d['rank_score']:>7}{d['n_runs']:>5}{o.get('p50', '-'):>10}{o.get('p95', '-'):>6}"
                 f"{o.get('spikes', '-'):>5}{o.get('errors', '-'):>5}{(str(fd) + 's') if fd else '无':>8}"
                 f"{len(set(d.get('ips') or [])):>4}{http:>6}{tok if tok else '-':>6}{d.get('chain_p50') or '-':>7}"
                 f"  {'/'.join(map(str, d.get('last3') or []))}  {d.get('time', '')}")
    gated = [d for d in rows if d.get("gate")]
    if len(gated) >= 2 and all(d["gate"].get("blocked") for d in gated):
        L.append("  （所有节点访问结算域名的普通 HTTP 请求都是 403 → 是 BOOTH 那边对非浏览器请求收紧了，不是节点的问题；"
                 "程序会自动改走浏览器结算）")
    if rows:
        top = rows[0]
        L.append(f"  → 推荐：{top['name']}（开售当天固定它，不要开自动选节点）")
        close = [d["name"] for d in rows[1:4] if d["rank_score"] - top["rank_score"] < 250]
        sp = [d for d in rows if len(d.get("last3") or []) >= 2]
        if sp:
            spread = statistics.median(max(d["last3"]) - min(d["last3"]) for d in sp)
            L.append(f"  （同一个节点几次测试的综合分相差中位 {round(spread)}：差距小于这个数的节点之间，排名先后不代表真的更好）")
        if close or top["n_runs"] < 2:
            L.append(f"  （{'和 ' + '、'.join(close) + ' 差不到 250，' if close else ''}"
                     f"{'第一名只测过 1 次，' if top['n_runs'] < 2 else ''}建议前几名各再测 1~2 次、换个时间段，再看排名稳不稳）")
    return L


# ------------------------------------------------------------------ 主流程
async def quick_check(proxy) -> str:
    async with client(proxy) as c:
        x, r, e = await timed_get(c, "https://checkout.booth.pm/cdn-cgi/trace")
    if r is None:
        return f"✘ 连不上 BOOTH（{e}）：检查 V2RayN 是否开着、节点是否可用"
    tr = parse_trace(r.text)
    return f"出口 {mask_ip(tr.get('ip'))}（{tr.get('loc')}），Cloudflare 机房 {tr.get('colo')}，{x:.0f}ms"


async def run_suite(name: str, proxy, item: int, shop: str | None, cdp: str | None, long: bool,
                    test_item: int = 0) -> dict:
    origin_url = f"https://{shop}.booth.pm/items/{item}.json" if shop else f"https://booth.pm/ja/items/{item}.json"
    r: dict = {"name": name, "time": f"{datetime.now():%Y-%m-%d %H:%M}", "proxy": proxy}
    log("A 新建连接（每个域名 3 次）…", tag="node")
    r["new_conn"] = await test_new_conn(proxy, hosts_for(shop))
    r["gate"] = await test_gate(proxy, origin_url.replace(".json", ""))
    log(f"F 普通 HTTP 请求：结算 {r['gate']['结算']['status']} / 店铺 {r['gate']['店铺']['status']}"
        + ("（结算 403 = BOOTH 对非浏览器请求的规定，和节点无关，只作参考）" if r["gate"]["blocked"] == ["结算"]
           else f"  ✘ 被拦：{r['gate']['blocked']}" if r["gate"]["blocked"] else "  ✔ 没被拦"), tag="node")
    log("B 延时 / 波动（100 次）+ C 空闲断连（最长 60 秒）+ 浏览器令牌，同时进行，约 70 秒 …", tag="node")
    jobs = [test_origin(proxy, origin_url), test_edge(proxy), test_idle(proxy, origin_url)]
    if cdp:
        jobs.append(test_browser(cdp))
    res = await asyncio.gather(*jobs)
    r["origin"] = res[0]
    r["edge"], r["ips"], r["colos"] = res[1]
    r["idle"] = res[2]
    r["browser"] = res[3] if cdp else {"skipped": "没有 Chrome 地址"}
    if cdp and test_item:
        log("G 结算链路：加购 → 确认页 → 移出，6 轮（不下单）…", tag="node")
        try:
            r["chain"] = await test_chain(cdp, test_item, proxy)
        except Exception as e:
            r["chain"] = {"skipped": f"出错 {e!r}"[:100]}
    if long:
        log("L 10 分钟长时间稳定性 …（Ctrl+C 可提前结束这一项）", tag="node")
        try:
            r["long"] = await test_long(proxy, origin_url)
            r["ips"] += r["long"]["ips"]
        except asyncio.CancelledError:
            pass
    r["score"] = score(r)
    return r


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--item", type=int, default=0, help="测 BOOTH 服务器用的商品 ID（默认 config.yaml 里第一个商品）")
    ap.add_argument("--name", default="", help="直接测这个节点（不进交互，测完退出）")
    ap.add_argument("--long", action="store_true", help="加测 10 分钟长时间稳定性")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--test-item", type=int, default=-1, help="G 结算链路用的有货测试商品 ID（0 = 不测）")
    ap.add_argument("--relabel", nargs=2, metavar=("时间", "新名字"),
                    help='测的时候名字写错了：--relabel "2026-12-11 19:35" JP04 → 改名后打印排行并退出')
    a = ap.parse_args()
    if a.relabel:
        for line in relabel(LOG_DIR / RESULTS, a.relabel[0], a.relabel[1]) + [""] + ranking(LOG_DIR / RESULTS):
            print(line)
        return
    cfg = None
    try:
        cfg = load_config(a.config)
    except (SystemExit, Exception):
        pass
    proxy = resolve_proxy(cfg)
    item = a.item or (cfg.items[0].id if cfg and cfg.items else 0)
    while not item:
        v = ask("测 BOOTH 服务器要用一个商品 ID（任意公开商品，最好是目标店铺的）：")
        item = int(v) if v.isdigit() else 0
    shop = None
    async with client(proxy) as c:
        _, rr, _ = await timed_get(c, f"https://booth.pm/ja/items/{item}.json", headers={"accept": "application/json"})
        if rr is not None and rr.status_code == 200:
            shop = (rr.json().get("shop") or {}).get("subdomain")
    cdp = None if a.no_browser else (cfg.cdp_url if cfg else "http://127.0.0.1:9222")
    LOG_DIR.mkdir(exist_ok=True)
    ti_file = LOG_DIR / "node_test_item.txt"
    test_item = a.test_item
    if test_item < 0:
        last = ti_file.read_text(encoding="utf-8").strip() if ti_file.exists() else ""
        if a.name:
            test_item = int(last) if last.isdigit() else 0
        else:
            v = ask("（可选）G 结算链路用的测试商品 ID：有货、便宜、购物车里没有它那家店的东西；只加购再移出，不下单。"
                    + (f"直接回车 = 用上次的 {last}；" if last.isdigit() else "")
                    + "输入 0 = 不测：")
            test_item = int(v) if v.isdigit() else (int(last) if (not v and last.isdigit()) else 0)
    if test_item:
        ti_file.write_text(str(test_item), encoding="utf-8")
    res_path = LOG_DIR / RESULTS
    if res_path.exists():
        print("\n".join(ranking(res_path)))
    while True:
        name = a.name or ask("\n节点名字或编号（直接回车退出）：")
        if not name:
            return
        long = a.long
        while True:
            print(f"\n================ 确认：测速节点「{name}」 ================")
            print(f"  HTTP 代理：{proxy or '直连（TUN 模式下由 TUN 接管）'}")
            print(f"  现在：{await quick_check(proxy)}")
            chrome = "不测" if not cdp else ("Chrome ✔（会测起跳页和令牌）" if await cdp_alive(cdp)
                                             else "Chrome 没开 → 只测网络（要测令牌先双击 start_chrome_windows.bat，再按 r）")
            print(f"  BOOTH 服务器测试用商品 {item}（店铺 {shop or '?'}）；浏览器：{chrome}")
            print("  内容：新建连接（9~10 个域名）/ 普通请求会不会被 Cloudflare 拦 / BOOTH 延时波动 100 次 / 空闲断连 5~60 秒 / 出口 IP / 浏览器令牌"
                  + (f" / 结算链路（测试商品 {test_item}，不下单）" if test_item and cdp else "")
                  + (" / 10 分钟长时间" if long else ""))
            if base_name(name) != name:
                print(f"  （排行时算作「{base_name(name)}」的第 N 次测试）")
            print(f"  大约 {'12 分钟' if long else '2 分钟'}。测试期间不要切换节点。")
            if a.name:
                v = ""
            else:
                v = ask("  一切就绪按回车开始；L 回车 = 加上 10 分钟长时间并直接开始；r 回车 = 重新检测；q 回车 = 返回：").lower()
            if v == "q":
                break
            if v == "r":
                continue
            if v == "l":
                long = True                     # 加上长测后直接开始（以前是回到确认页，还要再按一次回车，容易以为卡住）
                print("  → 已加上 10 分钟长时间，现在开始（约 12 分钟；Ctrl+C 可提前结束长时间这一项）")
            t0 = time.time()
            try:
                r = await run_suite(name, proxy, item, shop, cdp, long, test_item)
            except KeyboardInterrupt:
                print("已中止")
                break
            r["seconds"] = round(time.time() - t0)
            lines = summary(r)
            for x in lines:
                log(x, tag="node")
            stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
            safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)[:40]
            (LOG_DIR / f"node-{safe}-{stamp}.json").write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
            with open(res_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({k: v for k, v in r.items() if k != "new_conn"}, ensure_ascii=False) + "\n")
            for x in ranking(res_path):
                log(x, tag="node")
            if not a.name:
                done_sound()                    # 这个节点测完了（提示你切换下一个节点）
            break
        if a.name:
            return
        print("\n在 V2RayN 里切换到下一个节点后，输入它的名字继续。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
