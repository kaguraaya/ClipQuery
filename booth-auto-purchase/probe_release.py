"""自己店铺的「放货时刻」记录器（卖家那一边，只读）：连接到卖家账号用的那个 Chrome（另一个调试端口），
记下你在 BOOTH 卖家后台点「保存 / 公开 / 改库存」时浏览器发出的写请求，精确到毫秒（本机时钟）。

和 bot 的时间线（logs/timeline-*.json，里面的 epoch 也是本机时钟）放在一起，就能算出真实的
「放货 → 发现有货 → 加购 → 提交 → pixiv 支付页 → 3D 验证页」每一段用了多久：

    1. start_chrome_seller_windows.bat（或 start_chrome_seller_mac.sh）：用另一个用户目录、调试端口 9223 打开 Chrome，
       在里面登录「开店的那个 pixiv 账号」（BOOTH 一般不能买自己店铺的商品，买家 / 卖家要用两个账号）
    2. run.bat probe_release                  ← 保持运行
    3. run.bat bot                            ← 正常抢购（买家 Chrome，端口 9222），监控你店里的测试商品
    4. 在卖家 Chrome 里把测试商品的库存从 0 改成 1（或公开商品）并保存
    5. 买完 / 停下后：run.bat release_report   ← 合并两边的记录，打印每一段的耗时

只记录请求的方法、地址（不含参数值）、表单字段名（不记字段值，商品说明等内容不会写进日志）、发出 / 收到响应的时刻和状态码。
不发任何请求，不改任何东西。

    python probe_release.py                    # 默认连接 http://127.0.0.1:9223
    python probe_release.py --cdp http://127.0.0.1:9223 --all   # 连读请求（GET）也记（排查用）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import datetime
from urllib.parse import parse_qsl, urlparse

from booth.common import LOG_DIR, connect, log

WRITE = ("POST", "PUT", "PATCH", "DELETE")


def field_names(req) -> list[str]:
    """表单 / JSON 的字段名（不含值）。"""
    try:
        body = req.post_data or ""
    except Exception:
        return []
    if not body:
        return []
    ct = (req.headers.get("content-type") or "").lower()
    try:
        if "json" in ct:
            d = json.loads(body)
            if isinstance(d, dict):
                out = []
                for k, v in d.items():
                    out.append(k)
                    if isinstance(v, dict):
                        out += [f"{k}.{k2}" for k2 in v]
                return out[:60]
            return []
        if "multipart" in ct:
            import re
            return re.findall(r'name="([^"]+)"', body)[:60]
        return list(dict.fromkeys(k for k, _ in parse_qsl(body, keep_blank_values=True)))[:60]
    except Exception:
        return []


def wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]


async def main() -> None:
    ap = argparse.ArgumentParser(description="记录卖家后台的写请求时刻（放货时刻）")
    ap.add_argument("--cdp", default="http://127.0.0.1:9223", help="卖家 Chrome 的调试地址（默认 9223）")
    ap.add_argument("--all", action="store_true", help="GET 也记录（只记 booth.pm 下的）")
    a = ap.parse_args()
    pw, browser, ctx = await connect(a.cdp)
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"release-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    fh = path.open("a", encoding="utf-8")
    sent: dict = {}

    def keep(req) -> bool:
        host = urlparse(req.url).hostname or ""
        if not (host == "booth.pm" or host.endswith(".booth.pm") or host.endswith(".pixiv.net")):
            return False
        return req.method in WRITE or (a.all and req.resource_type in ("document", "xhr", "fetch"))

    def on_request(req) -> None:
        if keep(req):
            sent[id(req)] = time.time()      # 事件到达时刻（兜底；精确值用 request.timing）

    async def on_done(req, failed: bool = False) -> None:
        if not keep(req):
            return
        t_evt = sent.pop(id(req), None)
        resp = None if failed else await req.response()
        tm = req.timing or {}
        start = tm.get("startTime")              # 毫秒，epoch
        t_sent = start / 1000 if start and start > 0 else t_evt
        head = (t_sent + tm["responseStart"] / 1000) if t_sent and tm.get("responseStart", -1) >= 0 else None
        end = (t_sent + tm["responseEnd"] / 1000) if t_sent and tm.get("responseEnd", -1) >= 0 else time.time()
        u = urlparse(req.url)
        rec = {"kind": "write" if req.method in WRITE else "read", "method": req.method, "host": u.hostname,
               "path": u.path, "query_keys": [k for k, _ in parse_qsl(u.query, keep_blank_values=True)][:20],
               "fields": field_names(req), "sent": t_sent, "head": head, "end": end,
               "status": resp.status if resp else None, "failed": failed,
               "location": urlparse((resp.headers.get("location") or "")).path if resp else None}
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()
        hint = [f for f in rec["fields"] if any(x in f.lower() for x in ("stock", "quantity", "publish", "status", "sale"))]
        log(f"{req.method} {u.hostname}{u.path}  发出 {wall(t_sent) if t_sent else '?'}  "
            f"响应 {wall(head) if head else '?'}  HTTP {rec['status']}"
            + (f"  相关字段 {hint[:6]}" if hint else ""), tag="release")

    ctx.on("request", on_request)
    ctx.on("requestfinished", lambda r: asyncio.ensure_future(on_done(r)))
    ctx.on("requestfailed", lambda r: asyncio.ensure_future(on_done(r, True)))
    log(f"已连接卖家 Chrome（{a.cdp}）。在卖家后台修改库存 / 公开商品并保存，每个写请求都会记到 {path.name}。"
        f"Ctrl+C 结束。", tag="release")
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        fh.close()
        await pw.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
