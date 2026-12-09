"""代理线路体检（只读、不登录、不下单）：同一个代理模式 / 节点下，
① 出口 IP 有几个（每次新建连接都可能换 = 节点那边有多个出口 IP 在轮换）；
② 新建连接的第一个请求要多久（≈ 握手 + 一个往返）、连接复用时一个请求要多久（≈ 一个往返）；
③ 到的是哪个 Cloudflare 机房。

在 V2RayN 每种用法下各跑一次，用 --label 标明，结果会累积到 logs/egress-summary.txt，方便对比：

    run.bat probe_egress --label tun-节点1
    run.bat probe_egress --label 系统代理-节点1
    run.bat probe_egress --label tun-节点2 --browser      # 同时用浏览器（Chrome 调试端口）看各域名的出口 IP

HTTP 部分和 bot 的 HTTP 引擎走同一条路（config.yaml 的 http_proxy；auto = 跟随系统代理，TUN 模式下就是直连被 TUN 接管）。
IP 只记前两段 + 一个短标记（完整 IP 的哈希），日志可以直接发出来。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

import httpx

from booth.common import LOG_DIR, load_config, log, resolve_proxy

HOSTS = ["booth.pm", "checkout.booth.pm", "accounts.booth.pm", "www.pixiv.net"]


def mask_ip(ip: str | None) -> str:
    if not ip:
        return "?"
    sep = ":" if ":" in ip else "."
    parts = ip.split(sep)
    keep = 3 if sep == ":" else 2
    return sep.join(parts[:keep] + ["x"] * max(0, min(2, len(parts) - keep))) + "#" + \
        hashlib.sha1(ip.encode()).hexdigest()[:2]


def parse_trace(txt: str) -> dict:
    return dict(line.split("=", 1) for line in (txt or "").splitlines() if "=" in line)


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


async def one(host: str, proxy: str | None, timeout: float) -> dict:
    """新建一个客户端（= 新连接），连发两次 trace：第一次含握手，第二次复用连接。"""
    url = f"https://{host}/cdn-cgi/trace"
    r: dict = {"host": host}
    try:
        async with httpx.AsyncClient(http2=True, proxy=proxy, timeout=timeout, trust_env=False,
                                     headers={"cache-control": "no-store"}) as c:
            t = time.perf_counter()
            a = await c.get(url)
            r["first_ms"] = round((time.perf_counter() - t) * 1000)
            t = time.perf_counter()
            b = await c.get(url)
            r["reuse_ms"] = round((time.perf_counter() - t) * 1000)
            ta, tb = parse_trace(a.text), parse_trace(b.text)
            r.update(ip=mask_ip(ta.get("ip")), ip2=mask_ip(tb.get("ip")), colo=ta.get("colo"), loc=ta.get("loc"),
                     http=a.http_version)
    except Exception as e:
        r["err"] = repr(e)[:80]
    return r


async def browser_part(cdp: str) -> list[dict]:
    """浏览器里依次打开各域名的 /cdn-cgi/trace（同源页面才能读到内容）。每个域名一条连接。"""
    from booth.common import connect
    out = []
    pw, browser, ctx = await connect(cdp)
    page = await ctx.new_page()
    try:
        for h in HOSTS:
            t = time.perf_counter()
            try:
                await page.goto(f"https://{h}/cdn-cgi/trace", wait_until="domcontentloaded", timeout=15000)
                tr = parse_trace(await page.evaluate("() => document.body ? document.body.innerText : ''"))
                out.append({"host": h, "ip": mask_ip(tr.get("ip")), "colo": tr.get("colo"),
                            "ms": round((time.perf_counter() - t) * 1000)})
            except Exception as e:
                out.append({"host": h, "err": repr(e)[:80]})
    finally:
        await page.close()
        await pw.stop()       # 只断开，不关闭你的 Chrome
    return out


def summarize(label: str, proxy: str | None, rows: list[dict], brs: list[dict]) -> list[str]:
    ok = [r for r in rows if "err" not in r]
    ips: dict = {}
    for r in ok:
        for k in ("ip", "ip2"):
            ips[r[k]] = ips.get(r[k], 0) + 1
    first = [r["first_ms"] for r in ok]
    reuse = [r["reuse_ms"] for r in ok]
    colos = sorted({r.get("colo") for r in ok if r.get("colo")})
    same_conn_change = sum(1 for r in ok if r["ip"] != r["ip2"])
    L = [f"[{label}] {datetime.now():%Y-%m-%d %H:%M}  HTTP 代理={proxy or '直连（TUN 模式下由 TUN 接管）'}",
         f"  新连接 {len(rows)} 次，失败 {len(rows) - len(ok)} 次；出口 IP {len(ips)} 个 {ips}；机房 {colos}",
         f"  新连接第一个请求（≈握手+往返）P50 {statistics.median(first) if first else '-'} / P95 {pct(first, .95)} ms；"
         f"复用连接 P50 {statistics.median(reuse) if reuse else '-'} / P95 {pct(reuse, .95)} ms",
         f"  同一条连接前后两次 IP 不同：{same_conn_change} 次（应该是 0）"]
    if brs:
        bips = {b.get("ip") for b in brs if b.get("ip")}
        L.append(f"  浏览器：{', '.join(f'{b['host']}={b.get('ip') or b.get('err')}' for b in brs)} → {len(bips)} 个 IP；"
                 f"和 HTTP 引擎 {'有重合' if bips & set(ips) else '没有重合'}")
    if len(ips) > 1:
        nets = {k.split("#")[0] for k in ips}
        L.append("  → 每次新建连接可能换出口 IP：节点那边有多个出口（机场的中转 / 负载均衡在服务器侧），V2RayN 里改不了；"
                 "想要固定 IP 只能换一个单出口的节点（自建 VPS / 固定 IP 落地）"
                 + ("。这几个 IP 前两段相同（同一个机房的 IP 池），风险较小" if len(nets) == 1 else ""))
    else:
        L.append("  → 出口 IP 固定")
    return L


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="这次的代理用法，如 tun-节点1 / 系统代理-节点1")
    ap.add_argument("--n", type=int, default=12, help="新建连接的次数（默认 12，轮流打 4 个域名）")
    ap.add_argument("--gap", type=float, default=1.0, help="每次之间隔几秒")
    ap.add_argument("--browser", action="store_true", help="同时用浏览器看（需要 Chrome 已用调试端口启动）")
    ap.add_argument("--config", default="config.yaml")
    a = ap.parse_args()
    cfg = None
    try:
        cfg = load_config(a.config)
    except (SystemExit, Exception):
        pass
    proxy = resolve_proxy(cfg)
    rows = []
    for i in range(a.n):
        r = await one(HOSTS[i % len(HOSTS)], proxy, 8.0)
        rows.append(r)
        log(f"{r['host']:<20} {r.get('ip', '')} 第一次 {r.get('first_ms')}ms 复用 {r.get('reuse_ms')}ms "
            f"{r.get('colo') or ''} {r.get('err') or ''}", tag="egress")
        await asyncio.sleep(a.gap)
    brs = await browser_part(cfg.cdp_url if cfg else "http://127.0.0.1:9222") if a.browser else []
    L = summarize(a.label, proxy, rows, brs)
    for line in L:
        log(line, tag="egress")
    LOG_DIR.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    Path(LOG_DIR / f"egress-{stamp}.jsonl").write_text(
        "\n".join(json.dumps({"label": a.label, **r}, ensure_ascii=False) for r in rows + brs), encoding="utf-8")
    with open(LOG_DIR / "egress-summary.txt", "a", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n\n")
    log(f"已追加到 {LOG_DIR / 'egress-summary.txt'}（每种用法跑一次，最后一起看）", tag="egress")


if __name__ == "__main__":
    asyncio.run(main())
