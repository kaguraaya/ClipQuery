"""轮询频率上限测试：逐级提高公开商品 JSON 的请求频率，找出不被限流的最高频率。

    python probe_ratelimit.py --item 8285350
    python probe_ratelimit.py --item 8285350 --max-rps 10 --stage-seconds 30
    python probe_ratelimit.py --item 8285350 --hold 8 --hold-minutes 15   # 长时间保持 8 次/秒（开售窗口可能半小时）
    python probe_ratelimit.py --item 8285350 --burst 16                   # 平时 8 次/秒、每分钟加密到 16 次/秒 10 秒，5 次

说明：
- 只请求公开的商品 JSON（不需要登录、不带 Cookie），走店铺子域名（和正式监控相同），HTTP/2 长连接。
- 阶梯：1 → 2 → 3 → 4 → 6 → 8 → 10 次/秒（不超过 --max-rps，硬上限 10），每级默认 20 秒。
- 一旦出现 429 / 403 / 503 / Cloudflare 拦截，或延迟明显变高（p90 > 基线 3 倍且 > 600ms），或错误率 > 5%，
  立即停止，并在之后 60 秒低频观察是否恢复。
- 注意：用的是和抢购相同的 IP。请在离开售较远的时间（比如前一天）测试，不要在开售前几分钟测。
- 建议设置：polling.max_rps = 最高「干净」阶梯的一半左右（留余量，因为开售时你还要加购/结算）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime

import httpx

from booth.common import LOG_DIR, log, system_proxy

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
STAGES = [1, 2, 3, 4, 6, 8, 10]
HARD_CAP = 10


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


async def one(c: httpx.AsyncClient, url: str, out: list[dict]) -> None:
    t = time.perf_counter()
    try:
        r = await c.get(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        out.append({"t": t, "ms": (time.perf_counter() - t) * 1000, "status": r.status_code,
                    "cf": r.headers.get("cf-mitigated"), "cache": r.headers.get("cf-cache-status"),
                    "age": r.headers.get("age"), "ray": r.headers.get("cf-ray", "")[-3:],
                    "retry_after": r.headers.get("retry-after"), "http": r.http_version})
    except Exception as e:
        out.append({"t": t, "ms": (time.perf_counter() - t) * 1000, "status": 0, "error": repr(e)[:100]})


async def stage(c: httpx.AsyncClient, url: str, rps: float, seconds: float) -> list[dict]:
    out: list[dict] = []
    tasks = []
    iv = 1.0 / rps
    t0 = time.perf_counter()
    k = 0
    while time.perf_counter() - t0 < seconds:
        tasks.append(asyncio.create_task(one(c, url, out)))
        k += 1
        await asyncio.sleep(max(0.0, t0 + k * iv - time.perf_counter()))
        if any(r["status"] in (403, 429, 503) or r.get("cf") for r in out):
            break     # 一旦被限制立即停
    await asyncio.gather(*tasks)
    return out


def summarize(rs: list[dict], seconds: float) -> dict:
    ok = [r["ms"] for r in rs if r["status"] == 200]
    codes: dict = {}
    for r in rs:
        codes[r["status"]] = codes.get(r["status"], 0) + 1
    cache: dict = {}
    for r in rs:
        if r.get("cache"):
            cache[r["cache"]] = cache.get(r["cache"], 0) + 1
    errs: dict = {}
    for r in rs:
        if r["status"] == 0:
            e = (r.get("error") or "?").split("(")[0]
            errs[e] = errs.get(e, 0) + 1
    return {"errors": errs, "n": len(rs), "rps": len(rs) / seconds if seconds else 0, "p50": statistics.median(ok) if ok else 0,
            "p90": pct(ok, 0.9), "max": max(ok) if ok else 0, "codes": codes, "cache": cache,
            "limited": any(r["status"] in (403, 429, 503) or r.get("cf") for r in rs),
            "err_rate": 1 - len(ok) / len(rs) if rs else 0,
            "retry_after": next((r["retry_after"] for r in rs if r.get("retry_after")), None)}


async def hold(c: httpx.AsyncClient, url: str, rps: float, minutes: float, base: dict) -> None:
    """长时间保持同一频率：每分钟一段，被限制（429/403/503/Cloudflare）立即停。"""
    log(f"保持 {rps:g} 次/秒 {minutes:g} 分钟（开售窗口里 bot 的监控就是这样一直发）", tag="rate")
    rows = []
    for m in range(int(round(minutes))):
        t = time.perf_counter()
        s = summarize(await stage(c, url, rps, 60), time.perf_counter() - t)
        rows.append(s)
        log(f"第 {m + 1} 分钟：{s['rps']:.1f} 次/秒 p50={s['p50']:.0f}ms p90={s['p90']:.0f}ms 状态={s['codes']}"
            f"{' 网络错误 ' + str(s['errors']) if s['errors'] else ''}", tag="rate")
        if s["limited"]:
            log(f"⚠ 第 {m + 1} 分钟被限制（{s['codes']}，Retry-After={s['retry_after']}）：开售窗口要短一些，"
                f"或者把 polling.max_rps 调低", tag="rate")
            break
        if base["p90"] and s["p90"] > max(600, base["p90"] * 3):
            log("⚠ 延迟明显变高，可能开始被降速", tag="rate")
    else:
        log(f"✔ {minutes:g} 分钟 {rps:g} 次/秒没有被限制", tag="rate")
    out = LOG_DIR / f"ratelimit-hold-{datetime.now():%Y%m%d-%H%M%S}.json"
    LOG_DIR.mkdir(exist_ok=True)
    out.write_text(json.dumps({"url": url, "rps": rps, "minutes": rows}, ensure_ascii=False, indent=1), encoding="utf-8")


BURST_CAP = 16


async def burst(c: httpx.AsyncClient, url: str, rps: float, base_rps: float, on_s: float, off_s: float,
                times: int, base: dict) -> dict:
    """第 19 轮：开售整点前后短时加密轮询（平时 base_rps，整点前后 on_s 秒提到 rps）会不会被限流。
    重复 times 次：加密 on_s 秒 → 平时频率 off_s 秒。被限制立即停。"""
    log(f"短时加密：平时 {base_rps:g} 次/秒，每次加密到 {rps:g} 次/秒 {on_s:g} 秒，中间恢复 {off_s:g} 秒，共 {times} 次"
        f"（理论上发现有货的平均等待从 {500 / base_rps:.0f}ms 降到 {500 / rps:.0f}ms）", tag="rate")
    rows = []
    for k in range(times):
        t = time.perf_counter()
        s_on = summarize(await stage(c, url, rps, on_s), time.perf_counter() - t)
        t = time.perf_counter()
        s_off = summarize(await stage(c, url, base_rps, off_s), time.perf_counter() - t) if not s_on["limited"] else None
        rows.append({"burst": s_on, "after": s_off})
        log(f"第 {k + 1} 次加密：{s_on['rps']:.1f} 次/秒 p50={s_on['p50']:.0f}ms p90={s_on['p90']:.0f}ms 状态={s_on['codes']}"
            + (f"；之后 {base_rps:g} 次/秒 p50={s_off['p50']:.0f}ms p90={s_off['p90']:.0f}ms 状态={s_off['codes']}" if s_off else ""),
            tag="rate")
        if s_on["limited"] or (s_off and s_off["limited"]):
            when = "加密时" if s_on["limited"] else "加密之后恢复平时频率时"
            codes = s_on["codes"] if s_on["limited"] else s_off["codes"]
            log(f"⚠ 第 {k + 1} 次{when}被限制（{codes}）：不要在开售时加密轮询", tag="rate")
            break
    else:
        on_p50 = statistics.median([r["burst"]["p50"] for r in rows])
        log(f"✔ {times} 次加密都没被限制；加密时 p50 {on_p50:.0f}ms（基线 {base['p50']:.0f}ms）"
            + ("——延迟没有变高，可以考虑在开售整点前后几秒加密" if on_p50 <= base["p50"] * 1.3 + 20
               else "——但延迟变高了，加密省下的等待会被抵消，不建议"), tag="rate")
    out = {"url": url, "rps": rps, "base_rps": base_rps, "on_s": on_s, "off_s": off_s, "rows": rows}
    LOG_DIR.mkdir(exist_ok=True)
    (LOG_DIR / f"ratelimit-burst-{datetime.now():%Y%m%d-%H%M%S}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--item", type=int, required=True, help="商品 ID（任意公开商品，建议用你要抢的店铺的商品）")
    ap.add_argument("--max-rps", type=float, default=10)
    ap.add_argument("--stage-seconds", type=float, default=20)
    ap.add_argument("--host", choices=["shop", "market"], default="shop",
                    help="shop = 店铺子域名（正式监控用的）；market = booth.pm")
    ap.add_argument("--hold", type=float, default=0, metavar="RPS",
                    help="不走阶梯：一直保持这个频率 --hold-minutes 分钟，每分钟报告一次（验证开售窗口里长时间高频会不会被限流）")
    ap.add_argument("--hold-minutes", type=float, default=15)
    ap.add_argument("--burst", type=float, default=0, metavar="RPS",
                    help=f"短时加密测试（第 19 轮）：平时 --burst-base 次/秒，每次加密到 RPS（最多 {BURST_CAP}）持续 --burst-on 秒，"
                         "重复 --burst-times 次（模拟开售整点前后几秒加密轮询）")
    ap.add_argument("--burst-base", type=float, default=8)
    ap.add_argument("--burst-on", type=float, default=10)
    ap.add_argument("--burst-off", type=float, default=50)
    ap.add_argument("--burst-times", type=int, default=5)
    ap.add_argument("--proxy", default="auto", help="auto = 跟随系统代理（默认）；none = 直连；或 http://127.0.0.1:7890")
    a = ap.parse_args()
    max_rps = min(HARD_CAP, a.max_rps)

    proxy = None if a.proxy == "none" else (system_proxy() if a.proxy == "auto" else a.proxy)
    log(f"代理：{proxy or '直连'}（和 bot 的 http_proxy: auto 相同：跟随系统代理）", tag="rate")
    async with httpx.AsyncClient(http2=True, timeout=10, proxy=proxy,
                                 headers={"User-Agent": UA, "Accept-Language": "ja"}) as c:
        r = await c.get(f"https://booth.pm/ja/items/{a.item}.json", headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise SystemExit(f"商品 {a.item} 读取失败：{r.status_code}（这里要填商品 ID，不是购买项 ID）")
        sub = r.json()["shop"]["subdomain"]
        url = (f"https://{sub}.booth.pm/items/{a.item}.json" if a.host == "shop"
               else f"https://booth.pm/ja/items/{a.item}.json")
        log(f"目标 {url}；阶梯 {[s for s in STAGES if s <= max_rps]} 次/秒，每级 {a.stage_seconds:.0f}s", tag="rate")
        log("⚠ 使用与抢购相同的 IP。请勿在开售前几分钟运行。Ctrl+C 可随时停止", tag="rate")

        await c.get(url, headers={"Accept": "application/json"})      # 先建好连接，基线不含握手
        base = summarize(await stage(c, url, 1, 10), 10)
        log(f"基线（1 次/秒，10s）：p50={base['p50']:.0f}ms p90={base['p90']:.0f}ms 状态={base['codes']} "
            f"CDN缓存={base['cache'] or '无'}", tag="rate")
        if base["errors"]:
            log(f"基线网络错误：{base['errors']}", tag="rate")
        if base["err_rate"] > 0.2:
            log(f"⚠ 1 次/秒 的基线就有 {base['err_rate']:.0%} 请求失败（状态 0 = 没收到响应）：这不是 BOOTH 限流，"
                "而是本机网络/代理节点不稳定。开售前请换稳定的线路（或关掉代理直连试试）；"
                "程序已加超时重试和连接重建，但网络本身丢包时任何方案都会变慢", tag="rate")
        if a.hold:
            await hold(c, url, min(HARD_CAP, a.hold), a.hold_minutes, base)
            return
        if a.burst:
            await burst(c, url, min(BURST_CAP, a.burst), min(HARD_CAP, a.burst_base), a.burst_on, a.burst_off,
                        a.burst_times, base)
            return
        report = {"url": url, "baseline": base, "stages": [], "time": datetime.now().isoformat()}
        best_clean = 1.0 if not base["limited"] else 0.0
        stop_reason = ""
        for rps in [s for s in STAGES if 1 < s <= max_rps]:
            t = time.perf_counter()
            rs = await stage(c, url, rps, a.stage_seconds)
            s = summarize(rs, time.perf_counter() - t)
            s["target_rps"] = rps
            report["stages"].append(s)
            log(f"{rps:>4} 次/秒：实际 {s['rps']:.1f}/s，p50={s['p50']:.0f}ms p90={s['p90']:.0f}ms max={s['max']:.0f}ms "
                f"状态={s['codes']} 错误率={s['err_rate']:.1%}{' CDN缓存=' + str(s['cache']) if s['cache'] else ''}"
                f"{' 网络错误=' + str(s['errors']) if s['errors'] else ''}",
                tag="rate")
            if s["limited"]:
                stop_reason = f"{rps} 次/秒 时被限制 {s['codes']} retry-after={s['retry_after']}"
                break
            if s["p90"] > max(600, base["p90"] * 3):
                stop_reason = f"{rps} 次/秒 时延迟明显升高（p90 {s['p90']:.0f}ms，基线 {base['p90']:.0f}ms）"
                break
            if s["err_rate"] > max(0.05, base["err_rate"] * 1.5):
                stop_reason = f"{rps} 次/秒 时错误率 {s['err_rate']:.1%}"
                break
            best_clean = rps
        if stop_reason:
            log(f"停止：{stop_reason}。之后 60 秒每 5 秒观察一次是否恢复…", tag="rate")
            rec = []
            for _ in range(12):
                await asyncio.sleep(5)
                out: list[dict] = []
                await one(c, url, out)
                rec.append(out[0]["status"])
            log(f"恢复观察：{rec}", tag="rate")
            report["recovery"] = rec
        report["best_clean_rps"] = best_clean
        report["stop_reason"] = stop_reason
        p = LOG_DIR / f"ratelimit-{datetime.now():%Y%m%d-%H%M%S}.json"
        p.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        sugg = max(0.5, best_clean / 2)
        log(f"结果：最高无异常阶梯 = {best_clean} 次/秒{'（未触发限制，已到测试上限）' if not stop_reason else ''}", tag="rate")
        log(f"建议：polling.max_rps: {sugg:g}（约一半，给开售时的加购/结算留余量）；"
            f"若同时监控 N 个商品，每个商品间隔 ≈ N / {sugg:g} 秒", tag="rate")
        if base["cache"].get("HIT"):
            log("⚠ 商品 JSON 有 CDN 缓存命中（cf-cache-status: HIT）：缓存期内轮询再快也看不到变化，"
                "发现延迟的下限由缓存时间决定", tag="rate")
        log(f"报告已保存 {p}", tag="rate")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("已停止")
