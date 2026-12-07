"""开售前监视（不需要登录、不需要 Chrome、不下单）：读取「显示售罄 / 未开售」商品的完整状态，记录上架那一刻
哪个接口、哪个字段先变成「可以下单」。

    python probe_watch.py 8532782                         # 低频监视，直到 Ctrl+C
    python probe_watch.py 8532782 --at "2026-12-08 21:00"  # 计划开售时刻前后自动加密（默认前 60s ~ 后 180s）
    python probe_watch.py 8532782 8285350 --interval 4 --fast 1

每个商品轮流请求这几个公开接口（同一时刻只发一个，总频率 = 每个商品每 interval 秒 N 个请求，N = 接口数）：
  shop    https://<店铺>.booth.pm/items/<ID>.json   （正式监控的第 1 条线路）
  main    https://booth.pm/ja/items/<ID>.json        （正式监控的第 2 条线路）
  bust    同 main，但带随机参数（绕开可能存在的缓存）——如果它总比 main 先变，说明 main 有缓存延迟
  html    商品网页（每 --html-every 轮一次，只看「カートに入れる」按钮 / 售罄字样 / 结构化数据里的库存状态）

判定「可以下单」用的是和主程序完全相同的规则（购买项 status == addable_to_cart）。
任何字段变化都会打印出变化的字段路径（旧值 → 新值），时间是 NTP 校准后的时间，精确到毫秒；
同时记录响应头里的 Date / cf-cache-status / Age，用来判断变化是不是被缓存拖慢了。

结果：logs/watch-<商品>-<时间>.jsonl（每次变化一行）+ 各接口第一次拿到的完整 JSON（公开数据，不含 Cookie）。
结束时（Ctrl+C 或 --duration 到时）打印：每个接口第一次显示「可以下单」的时间窗口（上一次不可下单的请求发出 ~
第一次可下单的响应收到），以及相对计划开售时刻的偏差。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

from booth.common import LOG_DIR, is_cf_challenge_html, log, pick_variations
from booth.http_engine import HttpEngine
from booth.timesync import Clock, describe, ntp_offset

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
# 和上架无关、经常跳动的计数类字段：变化不打印（仍保存在完整 JSON 里）
VOLATILE = {"wish_lists_count", "wish_list_url", "tracking_data", "recommend", "related_items", "embed_url"}
TRANSPORT = None   # 测试用：替换成模拟的 httpx transport
HTML_SOLD = ("在庫なし", "売り切れ", "SOLD OUT", "受付終了", "販売終了")


def wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S.%f")[:-3]


def flatten(x, prefix: str = "", out: dict | None = None) -> dict:
    """嵌套 JSON → {路径: 值}。购买项列表按 id 展开（顺序变化不算变化）。"""
    out = {} if out is None else out
    if isinstance(x, dict):
        for k, v in x.items():
            if k in VOLATILE:
                continue
            flatten(v, f"{prefix}.{k}" if prefix else k, out)
    elif isinstance(x, list):
        keyed = all(isinstance(e, dict) and "id" in e for e in x) and x
        for i, e in enumerate(x):
            flatten(e, f"{prefix}[{e['id'] if keyed else i}]", out)
        if not x:
            out[prefix] = []
    else:
        out[prefix] = x
    return out


def diff(old: dict, new: dict, limit: int = 25) -> list[str]:
    keys = sorted(set(old) | set(new))
    ch = [f"{k}: {old.get(k, '∅')!r} → {new.get(k, '∅')!r}" for k in keys if old.get(k, "∅") != new.get(k, "∅")]
    return ch[:limit] + ([f"…另有 {len(ch) - limit} 处"] if len(ch) > limit else [])


def json_state(d: dict) -> dict:
    """关键字段摘要（一眼看清是不是能买了）。"""
    vs = d.get("variations") or []
    return {"addable": [v["id"] for v in pick_variations(d, [])],
            "item": {k: d.get(k) for k in ("is_sold_out", "is_end_of_sale", "is_placeholder") if k in d},
            "vars": {v.get("id"): {k: v.get(k) for k in ("status", "is_empty_stock", "stock", "is_waiting_on_arrival",
                                                          "has_inventory") if k in v} for v in vs}}


def html_state(html: str) -> dict:
    av = sorted(set(re.findall(r'"availability"\s*:\s*"([^"]+)"', html)))
    return {"cart_button": "カートに入れる" in html, "sold_text": [w for w in HTML_SOLD if w in html],
            "availability": [a.rsplit("/", 1)[-1] for a in av]}


class Endpoint:
    def __init__(self, name: str, item: int):
        self.name, self.item = name, item
        self.last_flat: dict | None = None
        self.last_state = None
        self.addable = None             # 上一次是否可下单
        self.neg_sent = None            # 最近一次「不可下单」请求的发出时刻（NTP 时间）
        self.first_pos = None           # 第一次可下单：{"neg_sent", "sent", "recv"}
        self.n = self.err = 0
        self.disabled = ""


async def main() -> None:
    ap = argparse.ArgumentParser(description="开售前监视：哪个接口、哪个字段先变成可以下单")
    ap.add_argument("items", nargs="+", type=int, help="商品 ID（链接里 /items/ 后面的数字）")
    ap.add_argument("--interval", type=float, default=6.0, help="平时：每个接口每隔几秒看一次（默认 6，最少 2）")
    ap.add_argument("--fast", type=float, default=1.5, help="计划开售前后：每个接口每隔几秒看一次（默认 1.5，最少 0.6）")
    ap.add_argument("--at", default="", help="计划开售时刻，如 \"2026-12-08 21:00\" 或 \"21:00:00\"（今天）")
    ap.add_argument("--window", type=float, nargs=2, default=[60, 180], metavar=("提前秒", "之后秒"),
                    help="在计划开售前多少秒到之后多少秒用 --fast（默认 60 180）")
    ap.add_argument("--html-every", type=int, default=5, help="每几轮看一次商品网页（0 = 不看）")
    ap.add_argument("--duration", type=float, default=0, help="运行多少秒后自动结束（0 = 直到 Ctrl+C）")
    ap.add_argument("--no-bust", action="store_true", help="不请求带随机参数的 main 接口")
    a = ap.parse_args()
    a.interval, a.fast = max(2.0, a.interval), max(0.6, a.fast)

    off = await asyncio.to_thread(ntp_offset)
    clock = Clock(off["offset"] if off.get("ok") else 0.0)
    log(f"时间校准：{describe(off)}", tag="watch")
    sale = None
    if a.at:
        s = a.at.strip().replace("/", "-")
        try:
            sale = datetime.fromisoformat(s if "-" in s else f"{datetime.now():%Y-%m-%d} {s}").timestamp()
        except ValueError:
            ap.error("--at 格式：\"2026-12-08 21:00\" 或 \"21:00:00\"")
        log(f"计划开售：{datetime.fromtimestamp(sale):%Y-%m-%d %H:%M:%S}，前 {a.window[0]:g}s ~ 后 {a.window[1]:g}s 加密监视",
            tag="watch")

    eng = HttpEngine(UA, transport=TRANSPORT)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out_path = LOG_DIR / f"watch-{'-'.join(map(str, a.items))}-{stamp}.jsonl"
    out = out_path.open("a", encoding="utf-8")

    def record(ev: dict) -> None:
        out.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
        out.flush()

    subs: dict[int, str] = {}
    eps: dict[int, list[Endpoint]] = {}
    for it in a.items:
        r = await eng.item(it)
        d = r.get("data") or {}
        if r["status"] != 200 or not d:
            log(f"{it}: 读取失败 HTTP {r['status']} {r.get('error', '')}（填的是商品 ID 吗？）", tag="watch")
            continue
        subs[it] = (d.get("shop") or {}).get("subdomain") or ""
        names = ["shop", "main"] + ([] if a.no_bust else ["bust"])
        eps[it] = [Endpoint(n, it) for n in names] + ([Endpoint("html", it)] if a.html_every else [])
        st = json_state(d)
        log(f"{it}: 「{d.get('name', '')[:30]}」 店铺 {subs[it]}  现在{'可以下单' if st['addable'] else '不可下单'}  "
            f"{json.dumps(st, ensure_ascii=False)}", tag="watch")
        (LOG_DIR / f"watch-{it}-{stamp}-first-main.json").write_text(json.dumps(d, ensure_ascii=False, indent=1),
                                                                      encoding="utf-8")
    if not eps:
        return

    async def poll(ep: Endpoint) -> None:
        it, sub = ep.item, subs[ep.item]
        sent = clock.now()
        if ep.name == "html":
            r = await eng.request("GET", f"https://{sub}.booth.pm/items/{it}", auth=False,
                                  headers={"Accept": "text/html", "Cache-Control": "no-cache"})
        elif ep.name == "bust":
            r = await eng.request("GET", f"https://booth.pm/ja/items/{it}.json?_={int(time.time() * 1000)}"
                                         f"{random.randint(0, 999)}", auth=False,
                                  headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        else:
            r = await eng.item(it, sub if ep.name == "shop" else None)
        recv = clock.now()
        ep.n += 1
        resp = r.get("resp")
        srv_date = None
        try:
            srv_date = parsedate_to_datetime(r["date"]).timestamp() if r.get("date") else None
        except Exception:
            pass
        meta = {"http": r["status"], "ms": round(r["ms"]), "cache": r.get("cache"), "age": r.get("age"),
                "server_date": srv_date}
        if r["status"] != 200 or resp is None:
            ep.err += 1
            if ep.err <= 3 or ep.err % 20 == 0:
                log(f"{it} {ep.name:4}: HTTP {r['status']} {r.get('cf') or ''} {(r.get('error') or '')[:60]}"
                    f"（第 {ep.err} 次异常）", tag="watch")
            if r.get("retry_after"):
                log(f"{it} {ep.name}: 服务器要求等待 {r['retry_after']}s（Retry-After）→ 暂停这个接口", tag="watch")
                ep.disabled = "Retry-After"
            record({"t": sent, "recv": recv, "item": it, "ep": ep.name, "error": True, **meta})
            return
        if ep.name == "html":
            body = resp.text
            if is_cf_challenge_html(body):
                ep.disabled = "Cloudflare 验证"
                log(f"{it} html: 商品网页要求 Cloudflare 验证 → 不再请求网页（JSON 接口照常）", tag="watch")
                return
            state = html_state(body)
            flat = {f"html.{k}": v for k, v in state.items()}
            addable = state["cart_button"] and not state["sold_text"]
        else:
            data = r.get("data") or {}
            if ep.name == "bust" and not data:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
            flat = flatten(data)
            state = json_state(data)
            addable = bool(state["addable"])
        if ep.last_flat is not None and flat != ep.last_flat:
            ch = diff(ep.last_flat, flat)
            log(f"{it} {ep.name:4} 变化 @{wall(recv)}（发出 {wall(sent)}，{meta['ms']}ms，cache={meta['cache']} "
                f"age={meta['age']}）：", tag="watch")
            for c in ch:
                log(f"      {c}", tag="watch")
            record({"t": sent, "recv": recv, "item": it, "ep": ep.name, "changes": ch, "addable": addable,
                    "state": state, **meta})
        if addable and not ep.addable and ep.first_pos is None and ep.addable is not None:
            ep.first_pos = {"neg_sent": ep.neg_sent, "sent": sent, "recv": recv}
            rel = f"，距计划开售：发出 {(sent - sale) * 1000:+.0f}ms / 收到 {(recv - sale) * 1000:+.0f}ms" if sale else ""
            log(f"★ {it} {ep.name}: 变成可以下单！上一次不可下单的请求发出于 {wall(ep.neg_sent)}，"
                f"这次发出 {wall(sent)} 收到 {wall(recv)}{rel}", tag="watch")
            record({"event": "first_addable", "item": it, "ep": ep.name, **ep.first_pos, **meta})
        elif ep.addable and not addable:
            log(f"{it} {ep.name}: 又变成不可下单 @{wall(recv)}（售罄 / 下架？）", tag="watch")
        if not addable:
            ep.neg_sent = sent
        ep.addable, ep.last_flat, ep.last_state = addable, flat, state

    def interval_now() -> float:
        if sale is not None and -a.window[0] <= clock.now() - sale <= a.window[1]:
            return a.fast
        return a.interval

    t_end = time.monotonic() + a.duration if a.duration else None
    rnd = 0
    log(f"开始监视 {list(eps)}：平时每个接口 {a.interval:g}s 一次" + (f"，开售前后 {a.fast:g}s 一次" if sale else "") +
        f"；结果写入 {out_path}。按 Ctrl+C 结束", tag="watch")
    last_beat = time.monotonic()
    try:
        while t_end is None or time.monotonic() < t_end:
            rnd += 1
            for it, lst in eps.items():
                active = [e for e in lst if not e.disabled and (e.name != "html" or rnd % a.html_every == 1
                                                                or a.html_every == 1)]
                if rnd % 2 == 0:
                    active.reverse()      # 轮流调换先后，避免某个接口总是先被请求
                step = interval_now() / max(1, len(active)) / max(1, len(eps))
                for ep in active:
                    t = time.monotonic()
                    try:
                        await asyncio.wait_for(poll(ep), 12)
                    except Exception as e:
                        log(f"{it} {ep.name}: 请求异常 {e!r}"[:120], tag="watch")
                    await asyncio.sleep(max(0.05, step - (time.monotonic() - t)))
            if time.monotonic() - last_beat > 600:
                last_beat = time.monotonic()
                log("…仍在监视：" + "  ".join(f"{e.item}/{e.name} {e.n}次" + ("可下单" if e.addable else "")
                                          for lst in eps.values() for e in lst), tag="watch")
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        log("===== 汇总：每个接口第一次显示「可以下单」=====", tag="watch")
        for it, lst in eps.items():
            rows = []
            for e in lst:
                if e.first_pos:
                    fp = e.first_pos
                    rel = (f"  距计划开售 {(fp['recv'] - sale) * 1000:+.0f}ms" if sale else "")
                    rows.append((fp["recv"], f"{e.name:4} 收到 {wall(fp['recv'])}（发生在 {wall(fp['neg_sent'])} ~ "
                                             f"{wall(fp['recv'])} 之间，窗口 {(fp['recv'] - fp['neg_sent']) * 1000:.0f}ms）{rel}"))
                else:
                    rows.append((float("inf"), f"{e.name:4} 没有观察到变成可下单（请求 {e.n} 次，异常 {e.err} 次"
                                               f"{'，' + e.disabled if e.disabled else ''}）"))
            for _, line in sorted(rows):
                log(f"{it} {line}", tag="watch")
        out.close()
        await eng.close()
        log(f"记录已保存：{out_path}", tag="watch")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
