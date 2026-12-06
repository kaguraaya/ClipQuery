"""监控探测：不需要登录、不需要 Chrome，只读取公开的商品 JSON。

    python probe_monitor.py 8285350 8532782              # 测延迟、时钟偏差、当前状态
    python probe_monitor.py 8285350 --watch --interval 30  # 低频记录状态变化

建议在「即将开售」的商品上用 --watch 跑一次，记录开售前后 status 字段的变化，
这样主程序就能准确识别「可以加入购物车」的那一刻。
"""
from __future__ import annotations

import argparse
import statistics
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def summarize(d: dict) -> str:
    vs = d.get("variations") or []
    return (f"sold_out={d.get('is_sold_out')} end={d.get('is_end_of_sale')} "
            f"placeholder={d.get('is_placeholder')} | " +
            ", ".join(f"{v['id']}:{v.get('status')}{'(empty)' if v.get('is_empty_stock') else ''}" for v in vs))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items", nargs="+", type=int)
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--interval", type=float, default=30.0)
    a = ap.parse_args()
    try:
        _run(a)
    except KeyboardInterrupt:
        print("\n已结束")


def _run(a) -> None:
    a.interval = max(a.interval, 5.0)

    with httpx.Client(http2=False, headers={"User-Agent": UA, "Accept": "application/json"},
                      timeout=10, follow_redirects=True) as c:
        offsets, last = [], {}
        for it in a.items:
            lat = []
            for _ in range(3):
                t0 = time.time()
                r = c.get(f"https://booth.pm/ja/items/{it}.json")
                t1 = time.time()
                lat.append((t1 - t0) * 1000)
                if "date" in r.headers:
                    srv = parsedate_to_datetime(r.headers["date"]).timestamp()
                    offsets.append(srv - (t0 + t1) / 2)
                time.sleep(1)
            if r.status_code != 200:
                hint = "（找不到商品：请确认填的是链接里 /items/ 后面的商品 ID，而不是购买项 ID）" \
                    if r.status_code == 404 else ""
                print(f"{it}: HTTP {r.status_code} cf-mitigated={r.headers.get('cf-mitigated')}{hint}")
                continue
            d = r.json()
            last[it] = summarize(d)
            print(f"{it}: 延迟中位数 {statistics.median(lat):.0f}ms | 店铺 {d['shop']['subdomain']} | {last[it]}")
        if offsets:
            print(f"本机时钟比服务器 {'慢' if statistics.median(offsets) > 0 else '快'} "
                  f"约 {abs(statistics.median(offsets)):.1f}s（Date 头精度 1s，仅供参考）")

        if a.watch:
            print(f"开始监控：每 {a.interval:.0f}s 检查一次，只有状态变化时才打印；"
                  f"每 10 分钟打印一次心跳。按 Ctrl+C 结束。", flush=True)
        n, beat = 0, max(1, int(600 / a.interval))
        while a.watch:
            time.sleep(a.interval)
            n += 1
            if n % beat == 0:
                print(f"{datetime.now():%H:%M:%S} …仍在监控，已检查 {n} 次，状态无变化", flush=True)
            for it in a.items:
                try:
                    r = c.get(f"https://booth.pm/ja/items/{it}.json")
                    s = summarize(r.json()) if r.status_code == 200 else f"HTTP {r.status_code}"
                except Exception as e:
                    s = f"ERR {e!r}"
                if s != last.get(it):
                    print(f"{datetime.now():%H:%M:%S} {it}: {last.get(it)} → {s}", flush=True)
                    last[it] = s


if __name__ == "__main__":
    main()
