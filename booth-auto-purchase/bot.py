"""BOOTH 自动下单主程序（集成版）。

用法:
    python bot.py --config config.yaml            # 按配置运行（默认 dry_run: true）
    python bot.py --config config.yaml --live     # 真实下单（会点击「确认订单」）

流程:
    预检(登录/购物车/结算会话) → 等待开售窗口 → 轮询商品 JSON
    → 发现可购买 → 加入购物车(页面内请求，被 Cloudflare 拦下则交给人) → 结算 → 通知
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field

from booth.checkout import (CART_EMPTY, FAILED, NEED_3DS, NEED_COBAN, NEED_HUMAN,
                            NEED_LOGIN, READY, SUCCESS, run_checkout)
from booth.common import (JS_CART_ADD, JS_CART_ADD_FORM, Config, ItemCfg, beep, connect,
                          dump, fetch_json, fmt_ms, is_cf_challenge_html, load_config, log,
                          notify, pick_variations, snapshot)

MAX_ATTEMPTS_PER_ITEM = 3


@dataclass
class ItemState:
    cfg: ItemCfg
    name: str = ""
    shop_sub: str = ""
    shop_uuid: str = ""
    last_status: str = ""
    attempts: int = 0
    done: bool = False


@dataclass
class Shop:
    sub: str
    uuid: str
    page: object = None              # 店铺子域名上的标签页（加入购物车用，同源）
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Bot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.items: dict[int, ItemState] = {it.id: ItemState(it) for it in cfg.items}
        self.shops: dict[str, Shop] = {}
        self.ctx = None
        self.monitor = None
        self.tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ preflight
    async def preflight(self) -> bool:
        cfg = self.cfg
        self.monitor = await self.ctx.new_page()
        await self.monitor.goto("https://booth.pm/ja", wait_until="domcontentloaded")
        ok = True
        for st in self.items.values():
            r = await fetch_json(self.monitor, f"https://booth.pm/ja/items/{st.cfg.id}.json")
            if r.get("status") != 200 or not r.get("data"):
                log(f"商品 {st.cfg.id} 读取失败: {dump(r)[:200]}", tag="preflight")
                ok = False
                continue
            d = r["data"]
            st.name = (d.get("name") or "")[:40]
            st.shop_sub = d["shop"]["subdomain"]
            st.shop_uuid = d["shop"]["uuid"]
            vs = [(v["id"], v.get("status")) for v in d.get("variations") or []]
            log(f"商品 {st.cfg.id} 「{st.name}」 店铺={st.shop_sub} 规格={vs} 耗时={fmt_ms(r['ms'])}",
                tag="preflight")
            if st.cfg.variation_ids:
                missing = set(st.cfg.variation_ids) - {v for v, _ in vs}
                if missing:
                    log(f"  ⚠ 配置的规格 {missing} 不在该商品里", tag="preflight")
            self.shops.setdefault(st.shop_sub, Shop(st.shop_sub, st.shop_uuid))

        for shop in self.shops.values():
            first = next(s for s in self.items.values() if s.shop_sub == shop.sub)
            shop.page = await self.ctx.new_page()
            await shop.page.goto(f"https://{shop.sub}.booth.pm/items/{first.cfg.id}",
                                 wait_until="domcontentloaded")
            signed = await shop.page.evaluate(
                "() => document.querySelector('meta[name=js_const_user_signed_in]')?.content")
            if str(signed).lower() != "true":
                log(f"店铺 {shop.sub}: 未登录 BOOTH（js_const_user_signed_in={signed}）", tag="preflight")
                ok = False
            cart = await fetch_json(shop.page, "/cart.json")
            others = []
            for c in (cart.get("data") or {}).get("carts", []):
                for ci in c.get("cart_items", []):
                    others.append(ci["variation"]["full_name"] if ci.get("variation") else ci.get("id"))
            if others:
                log(f"店铺 {shop.sub}: ⚠ 购物车里已有 {others}，结算时会一起买下，请先清空", tag="preflight")
                ok = False

        # 结算会话：购物车为空时 step1 会跳回购物车；若跳到登录页说明需要重新登录
        if self.shops:
            shop = next(iter(self.shops.values()))
            p = await self.ctx.new_page()
            await p.goto(f"https://checkout.booth.pm/checkout/step1?uuid={shop.uuid}",
                         wait_until="domcontentloaded")
            if "sign_in" in p.url or "accounts.pixiv.net" in p.url:
                log("结算会话已失效，请在这个 Chrome 里手动走一次结算登录（登录 pixiv）", tag="preflight")
                ok = False
            else:
                log(f"结算会话正常（{p.url[:60]}）", tag="preflight")
            await p.close()
        log(f"预检{'通过' if ok else '未通过'}；支付方式={cfg.payment_type} skip_step2={cfg.skip_step2} "
            f"dry_run={cfg.dry_run}", tag="preflight")
        return ok

    # ------------------------------------------------------------------ cart
    async def add_to_cart(self, shop: Shop, vid: int, tag: str) -> bool:
        page = shop.page
        r = await page.evaluate(JS_CART_ADD, {"vid": vid})
        log(f"加入购物车 vid={vid} → {r.get('status')} cf={r.get('cf')} {fmt_ms(r.get('ms'))}", tag=tag)
        if r.get("status") == 403 or r.get("cf"):
            # Cloudflare 验证：用真实表单提交，让浏览器显示验证页，由人完成
            await page.bring_to_front()
            beep()
            await notify(self.cfg, f"⚠ [{shop.sub}] 加入购物车触发 Cloudflare 验证，请在 Chrome 中完成验证")
            try:
                async with page.expect_navigation(wait_until="domcontentloaded", timeout=15000):
                    await page.evaluate(JS_CART_ADD_FORM, {"vid": vid})
            except Exception:
                pass
            deadline = time.time() + 180
            while time.time() < deadline:
                try:
                    html = await page.content()
                    if "/cart" in page.url and not is_cf_challenge_html(html):
                        break
                except Exception:
                    pass  # 验证过程中页面在跳转
                await asyncio.sleep(0.5)
            else:
                await snapshot(page, "cf-timeout")
                return False
        elif r.get("status") != 200:
            return False
        # 以购物车内容为准进行校验
        cart = await fetch_json(page, "/cart.json")
        vids = {ci["variation"]["id"] for c in (cart.get("data") or {}).get("carts", [])
                for ci in c.get("cart_items", []) if ci.get("variation")}
        ok = vid in vids
        log(f"购物车校验 vid={vid}: {'✔ 已在购物车' if ok else '✘ 不在购物车'}", tag=tag)
        return ok

    # ------------------------------------------------------------------ purchase
    async def purchase(self, shop: Shop, picks: list[tuple[ItemState, dict]]) -> None:
        tag = f"buy:{shop.sub}"
        async with shop.lock:
            added: list[ItemState] = []
            for st, v in picks:
                if st.done:
                    continue
                st.attempts += 1
                if await self.add_to_cart(shop, v["id"], tag):
                    added.append(st)
            if not added:
                return
            names = ", ".join(f"{s.cfg.id}" for s in added)
            page = await self.ctx.new_page()
            try:
                res = await run_checkout(page, shop.uuid, self.cfg, tag=tag)
            except Exception as e:
                await snapshot(page, "checkout-exception")
                res = None
                log(f"结算异常: {e!r}", tag=tag)
            if res is None:
                await notify(self.cfg, f"✘ [{shop.sub}] 商品 {names} 结算异常，请人工检查")
                return
            log(f"结算结果 {res.status} 耗时={res.timings} {res.detail}", tag=tag)
            if res.status in (SUCCESS, READY, NEED_COBAN, NEED_3DS, NEED_HUMAN):
                for s in added:
                    s.done = True
            if res.status in (NEED_COBAN, NEED_3DS, NEED_HUMAN, NEED_LOGIN, READY):
                await page.bring_to_front()
                beep()
            msg = {
                SUCCESS: "✔ 下单完成",
                READY: "🧪 dry-run 已到最终确认页（未下单）",
                NEED_COBAN: "💰 订单已提交，请在 Chrome 中完成 coban 支付确认",
                NEED_3DS: "💳 订单已提交，请在 Chrome 中完成银行卡 3D 验证",
                NEED_HUMAN: "👀 需要人工查看",
                NEED_LOGIN: "🔑 结算需要重新登录",
                CART_EMPTY: "✘ 购物车为空（可能已被抢光）",
                FAILED: "✘ 结算失败",
            }.get(res.status, res.status)
            await notify(self.cfg, f"{msg} [{shop.sub}] 商品 {names}\n{res.detail}\n{res.url}")

    # ------------------------------------------------------------------ monitor
    async def poll_once(self) -> None:
        pending = [s for s in self.items.values() if not s.done and s.attempts < MAX_ATTEMPTS_PER_ITEM]
        rs = await asyncio.gather(*[
            fetch_json(self.monitor, f"https://booth.pm/ja/items/{s.cfg.id}.json") for s in pending])
        found: dict[str, list] = defaultdict(list)
        for st, r in zip(pending, rs):
            if r.get("status") != 200 or not r.get("data"):
                if r.get("status") in (403, 429) or r.get("cf"):
                    log(f"商品 {st.cfg.id} 轮询被限制 status={r.get('status')} cf={r.get('cf')}，请调大轮询间隔",
                        tag="poll")
                continue
            d = r["data"]
            summary = ",".join(f"{v['id']}:{v.get('status')}" for v in d.get("variations") or [])
            if summary != st.last_status:
                log(f"商品 {st.cfg.id} 状态变化: {st.last_status or '-'} → {summary}", tag="poll")
                st.last_status = summary
            picks = pick_variations(d, st.cfg.variation_ids)
            if picks:
                found[st.shop_sub].append((st, picks[0]))
        for sub, picks in found.items():
            shop = self.shops[sub]
            if shop.lock.locked():
                continue
            log(f"🚀 发现可购买: {[(s.cfg.id, v['id']) for s, v in picks]}", tag="poll")
            t = asyncio.create_task(self.purchase(shop, picks))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)

    def all_done(self) -> bool:
        return all(s.done or s.attempts >= MAX_ATTEMPTS_PER_ITEM for s in self.items.values())

    async def run(self) -> None:
        cfg = self.cfg
        pw, browser, self.ctx = await connect(cfg.cdp_url)
        try:
            if not await self.preflight():
                if input("预检未通过，仍然继续？(y/N) ").strip().lower() != "y":
                    return
            await notify(cfg, f"BOOTH bot 已启动，监控 {len(self.items)} 个商品，dry_run={cfg.dry_run}")
            if cfg.window_start:
                t_fast = cfg.window_start.timestamp() - cfg.lead_seconds
                if time.time() < t_fast:
                    log(f"等待到 {cfg.window_start:%Y-%m-%d %H:%M:%S} 前 {cfg.lead_seconds:.0f}s 开始高频轮询；"
                        f"在此之前每 {cfg.idle_poll_interval:.0f}s 检查一次", tag="main")
                    while time.time() < t_fast and not self.all_done():
                        await self.poll_once()
                        await asyncio.sleep(min(cfg.idle_poll_interval, max(0.0, t_fast - time.time())))
            n = 0
            while not self.all_done():
                in_window = cfg.window_end is None or time.time() <= cfg.window_end.timestamp()
                interval = cfg.poll_interval if in_window else cfg.idle_poll_interval
                t = time.perf_counter()
                await self.poll_once()
                n += 1
                if n % 50 == 0:
                    log(f"已轮询 {n} 轮", tag="poll")
                await asyncio.sleep(max(0.0, interval * random.uniform(0.85, 1.15) - (time.perf_counter() - t)))
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)
            log("所有商品已处理完毕", tag="main")
            await notify(cfg, "BOOTH bot：所有商品已处理完毕")
        finally:
            await pw.stop()  # 只断开连接，不会关闭你的 Chrome


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--live", action="store_true", help="真实下单（覆盖配置中的 dry_run）")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.live:
        cfg.dry_run = False
    if not cfg.items:
        sys.exit("config 里没有配置 items")
    if not cfg.dry_run:
        log("⚠ LIVE 模式：将会真实点击「确认订单」", tag="main")
    asyncio.run(Bot(cfg).run())


if __name__ == "__main__":
    main()
