"""节点一键测速（只读、不登录、不下单）。双击 node_test_windows.bat，或：

    run.bat node_test

1. 输入节点名字或编号 → 回车
2. 确认页：显示现在的出口 IP / 机房、要测的内容和大约多久；一切就绪直接回车（L = 加测 10 分钟长时间稳定性，q = 返回）
3. 自动测完一整套，打印这个节点的结果和所有测过的节点的排行
4. 在 V2RayN 里换下一个节点，输入名字继续；直接回车退出

测的内容（都是抢购时真实会用到的域名）：
  A 新建连接：BOOTH 商品 / 店铺 / 结算 / 账号、coban、pixiv、pixiv 支付、reCAPTCHA（google / recaptcha.net）各 3 次
  B 到 BOOTH 服务器的延时和波动：同一条连接连续 60 次取商品 JSON（P50 / P95 / P99 / 最大 / 尖刺次数 / 失败）
    —— 选节点主要看这一项；/cdn-cgi/trace 只到离你最近的 Cloudflare 机房，香港节点在那里会显得很快，但 BOOTH 的服务器在日本
  C 连接空闲多久会被断开：店铺域名和结算域名，空闲 5 / 10 / 20 / 30 / 45 / 60 秒后再发请求，看连接还在不在
  D 出口 IP：整个测试过程中出现过几个（多个 = 节点那边轮换出口）
  E 浏览器（Chrome 用调试端口开着时）：起跳页能不能直接打开（Cloudflare 有没有要求验证）、reCAPTCHA 令牌生成 7 次的耗时
  L （可选）10 分钟长时间：每秒 1 次，看会不会中途卡顿 / 断开 / 换 IP

结果：logs/node-results.jsonl（每个节点一行）、logs/node-<名字>-<时间>.json（明细）。IP 只记前两段 + 标记。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

import httpx

from booth.common import LOG_DIR, load_config, log, resolve_proxy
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
    return httpx.AsyncClient(http2=True, proxy=proxy, timeout=timeout, trust_env=False,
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
async def test_origin(proxy, url, n=60, rps=4.0) -> dict:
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


# ------------------------------------------------------------------ E 浏览器
async def test_browser(cdp: str, n=6) -> dict:
    from booth.checkout import open_launchpad_page, recaptcha_token, warm_recaptcha
    from booth.common import connect
    try:
        pw, browser, ctx = await connect(cdp)
    except (Exception, SystemExit) as e:
        return {"skipped": f"Chrome 没有用调试端口打开（{str(e)[:40]}）"}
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
    lg = r.get("long")
    if lg:
        L.append(f"  10 分钟长时间：异常分钟 {lg['bad_minutes']} / {len(lg['minutes'])}（有失败或 P95 > 1 秒），出口 IP {lg['ips']}")
    L.append(f"  综合（估算一次抢购网络多花的时间，越小越好）：{r['score']} ms")
    return L


def ranking(path: Path) -> list[str]:
    latest: dict = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                latest[d["name"]] = d
            except Exception:
                continue
    rows = sorted(latest.values(), key=lambda d: d.get("score", 99999))
    L = ["===== 所有测过的节点（每个节点取最近一次，按综合排序）=====",
         f"  {'节点':<24}{'综合':>7}{'BOOTH P50':>10}{'P95':>6}{'尖刺':>5}{'失败':>5}{'最早断开':>8}{'IP':>4}{'令牌':>6}  时间"]
    for d in rows:
        o = d.get("origin") or {}
        fd = (d.get("idle") or {}).get("first_dead")
        tok = ((d.get("browser") or {}).get("token") or {}).get("p50")
        L.append(f"  {d['name'][:22]:<24}{d.get('score', '-'):>7}{o.get('p50', '-'):>10}{o.get('p95', '-'):>6}"
                 f"{o.get('spikes', '-'):>5}{o.get('errors', '-'):>5}{(str(fd) + 's') if fd else '无':>8}"
                 f"{len(set(d.get('ips') or [])):>4}{tok if tok else '-':>6}  {d.get('time', '')}")
    if rows:
        L.append(f"  → 推荐：{rows[0]['name']}（开售当天固定它，不要开自动选节点）")
    return L


# ------------------------------------------------------------------ 主流程
async def quick_check(proxy) -> str:
    async with client(proxy) as c:
        x, r, e = await timed_get(c, "https://checkout.booth.pm/cdn-cgi/trace")
    if r is None:
        return f"✘ 连不上 BOOTH（{e}）：检查 V2RayN 是否开着、节点是否可用"
    tr = parse_trace(r.text)
    return f"出口 {mask_ip(tr.get('ip'))}（{tr.get('loc')}），Cloudflare 机房 {tr.get('colo')}，{x:.0f}ms"


async def run_suite(name: str, proxy, item: int, shop: str | None, cdp: str | None, long: bool) -> dict:
    origin_url = f"https://{shop}.booth.pm/items/{item}.json" if shop else f"https://booth.pm/ja/items/{item}.json"
    r: dict = {"name": name, "time": f"{datetime.now():%Y-%m-%d %H:%M}", "proxy": proxy}
    log("A 新建连接（每个域名 3 次）…", tag="node")
    r["new_conn"] = await test_new_conn(proxy, hosts_for(shop))
    log("B 延时 / 波动（60 次）+ C 空闲断连（最长 60 秒）+ 浏览器令牌，同时进行，约 70 秒 …", tag="node")
    jobs = [test_origin(proxy, origin_url), test_edge(proxy), test_idle(proxy, origin_url)]
    if cdp:
        jobs.append(test_browser(cdp))
    res = await asyncio.gather(*jobs)
    r["origin"] = res[0]
    r["edge"], r["ips"], r["colos"] = res[1]
    r["idle"] = res[2]
    r["browser"] = res[3] if cdp else {"skipped": "没有 Chrome 地址"}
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
    a = ap.parse_args()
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
            print(f"  BOOTH 服务器测试用商品 {item}（店铺 {shop or '?'}）；浏览器：{cdp or '不测'}")
            print("  内容：新建连接（9~10 个域名）/ BOOTH 延时波动 60 次 / 空闲断连 5~60 秒 / 出口 IP / 浏览器令牌"
                  + (" / 10 分钟长时间" if long else ""))
            print(f"  大约 {'12 分钟' if long else '2 分钟'}。测试期间不要切换节点。")
            if a.name:
                v = ""
            else:
                v = ask("  一切就绪按回车开始；L 回车 = 加测 10 分钟长时间；r 回车 = 重新检测；q 回车 = 返回：").lower()
            if v == "q":
                break
            if v == "r":
                continue
            if v == "l":
                long = True
                continue
            t0 = time.time()
            try:
                r = await run_suite(name, proxy, item, shop, cdp, long)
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
            break
        if a.name:
            return
        print("\n在 V2RayN 里切换到下一个节点后，输入它的名字继续。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
