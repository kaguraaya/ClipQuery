"""BOOTH 自动下单主程序（集成版）。

用法:
    python bot.py --config config.yaml            # 按配置运行（默认 dry_run: true）
    python bot.py --config config.yaml --live     # 真实下单（会点击「确认订单」）

流程:
    预检(登录/购物车/结算会话) → 预热(Cloudflare 放行 + 读取地址 + 打开结算标签页)
    → 等待开售窗口 → 轮询商品 JSON → 发现可购买
    → 加入购物车 → [并行] 购物车检查/清理  +  进入最终确认页 → 金额校验 → 确认订单 → 通知
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlparse

from booth.checkout import (ABORTED, open_launchpad_page, preload_recaptcha, CART_EMPTY, FAILED, NEED_3DS, NEED_COBAN, NEED_HUMAN,
                            NEED_LOGIN, READY, SUCCESS, capture_profile, run_checkout)
from booth.common import (JS_CART_ADD, JS_CART_ADD_FORM, JS_CART_ENSURE, JS_CART_REMOVE, LOG_DIR,
                          Config, ItemCfg, beep, connect, dump, fetch_json, fmt_ms,
                          is_cf_challenge_html, load_config, log, notify, pick_variations, snapshot)

MAX_ATTEMPTS_PER_ITEM = 3
PROFILE_FILE = LOG_DIR / "checkout_profile.json"   # 本地保存的地址字段（logs/ 不会被提交）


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
    launch: object = None            # 预先打开的 checkout 域名起跳页（direct_step3 用）
    launch_bad: bool = False         # 起跳页不可用（如被 Cloudflare 拦截）→ 该店铺直接走 skip_step2
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Bot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.items: dict[int, ItemState] = {i: ItemState(it) for i, it in enumerate(cfg.items)}
        self.shops: dict[str, Shop] = {}
        self.ctx = None
        self.monitor = None
        self.warm_checkout = None        # 停在 checkout.booth.pm 的预热标签页
        self.profile: dict | None = None
        self.ck_token: str | None = None  # 结算域名页面上的 CSRF 令牌（预热时读取）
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
            log(f"商品 {st.cfg.id} 「{st.name}」 店铺={st.shop_sub} 耗时={fmt_ms(r['ms'])}", tag="preflight")
            for v in d.get("variations") or []:
                want = "→ 目标" if (not st.cfg.variation_ids or v["id"] in st.cfg.variation_ids) else ""
                log(f"    购买项 {v['id']}  {v.get('name') or '-'}  {v.get('price')}円  {v.get('status')} {want}",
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
            others = [ci["variation"]["full_name"]
                      for c in (cart.get("data") or {}).get("carts", [])
                      if (c.get("shop") or {}).get("subdomain", shop.sub) == shop.sub
                      for ci in c.get("cart_items", []) if ci.get("variation")]
            if others:
                log(f"店铺 {shop.sub}: 购物车里已有 {others}。下单时会自动移除（不影响速度），"
                    f"如果想保留请现在手动处理", tag="preflight")

        if cfg.warmup_item:
            ok &= await self.warmup()
        elif PROFILE_FILE.exists():
            self.profile = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
            log("已从本地读取地址字段（未配置 warmup_item，无法预热结算标签页）", tag="preflight")

        if not cfg.warmup_item and self.shops:
            shop = next(iter(self.shops.values()))
            p = await self.ctx.new_page()
            await p.goto(f"https://checkout.booth.pm/checkout/step1?uuid={shop.uuid}",
                         wait_until="domcontentloaded")
            if "sign_in" in p.url or "accounts.pixiv.net" in p.url:
                log("结算会话已失效，请在这个 Chrome 里手动走一次结算登录", tag="preflight")
                ok = False
            await p.close()
        if cfg.route == "direct_step3":
            for shop in self.shops.values():
                await self.open_launchpad(shop)
            good = [s.sub for s in self.shops.values() if s.launch]
            log(f"direct_step3：起跳页就绪 {len(good)}/{len(self.shops)}，令牌来源="
                f"{'结算页(预热)' if self.ck_token else '店铺页'}（失败时自动退回 skip_step2）", tag="preflight")
        log(f"预检{'通过' if ok else '未通过'}；支付={cfg.payment_type} 路线={cfg.route} "
            f"dry_run={cfg.dry_run}", tag="preflight")
        return ok

    async def open_launchpad(self, shop: Shop) -> None:
        try:
            p = await self.ctx.new_page()
            if not await open_launchpad_page(p):
                log("起跳页显示的是 Cloudflare 验证页且未通过，本店铺将使用 skip_step2 路线", tag=shop.sub)
                shop.launch_bad = True
                await p.close()
                return
            shop.launch_bad = False
            if self.cfg.fast_create:
                rc = await preload_recaptcha(p)
                log(f"起跳页 reCAPTCHA 预加载 {'✔' if rc.get('ok') else '✘'} {fmt_ms(rc.get('ms'))}", tag=shop.sub)
            shop.launch = p
        except Exception as e:
            log(f"打开起跳页失败（不影响，会现场打开）: {e!r}", tag=shop.sub)

    async def token_for(self, shop: Shop) -> str | None:
        if self.ck_token:
            return self.ck_token
        try:
            return await shop.page.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        except Exception:
            return None

    async def warmup(self) -> bool:
        """开售前用一件有货商品走一遍：
        1) 加入购物车 —— 如有 Cloudflare 验证，现在就由你完成，开售时就不会再弹；
        2) 进入结算 step2，读取已保存地址，用于 direct_step3 路线；
        3) 移出购物车，结算标签页保持打开（checkout.booth.pm 的会话和 CSRF 已就绪）。"""
        tag = "warmup"
        r = await fetch_json(self.monitor, f"https://booth.pm/ja/items/{self.cfg.warmup_item}.json")
        d = r.get("data") or {}
        picks = pick_variations(d, [])
        if not picks:
            log(f"预热商品 {self.cfg.warmup_item} 当前不可购买，跳过预热", tag=tag)
            return True
        sub, uuid, vid = d["shop"]["subdomain"], d["shop"]["uuid"], picks[0]["id"]
        page = await self.ctx.new_page()
        await page.goto(f"https://{sub}.booth.pm/items/{self.cfg.warmup_item}", wait_until="domcontentloaded")
        shop = Shop(sub, uuid, page)
        if not await self.add_to_cart(shop, vid, tag):
            log("预热：加入购物车失败", tag=tag)
            return False
        self.warm_checkout = await self.ctx.new_page()
        prof = await capture_profile(self.warm_checkout, uuid, self.cfg.payment_type)
        if "sign_in" in self.warm_checkout.url or "accounts.pixiv.net" in self.warm_checkout.url:
            await self.warm_checkout.bring_to_front()
            await notify(self.cfg, "🔑 结算需要重新登录，请在 Chrome 中完成后重新启动")
            return False
        self.ck_token = await self.warm_checkout.evaluate(
            "() => document.querySelector('meta[name=csrf-token]')?.content")
        if prof:
            self.profile = prof
            try:
                PROFILE_FILE.write_text(json.dumps(prof, ensure_ascii=False), encoding="utf-8")
            except OSError as e:
                log(f"保存地址字段失败（不影响本次运行）: {e!r}", tag=tag)
            log(f"预热：已读取地址字段 {sorted(prof)}", tag=tag)
        else:
            log("预热：没有读到已保存地址（虚拟商品店铺或页面结构变化）", tag=tag)
        await page.evaluate(JS_CART_REMOVE, {"vid": vid})
        if sub not in self.shops:
            await page.close()
        log("预热完成：Cloudflare 放行有效，结算标签页已就绪", tag=tag)
        return True

    # ------------------------------------------------------------------ cart
    async def add_to_cart(self, shop: Shop, vid: int, tag: str, verify: bool = True) -> bool:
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
                    if "/cart" in page.url and not is_cf_challenge_html(await page.content()):
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.3)
            else:
                await snapshot(page, "cf-timeout")
                return False
            verify = True
        elif r.get("status") != 200:
            return False
        if not verify:
            return True
        cart = await fetch_json(page, "/cart.json")
        vids = {ci["variation"]["id"] for c in (cart.get("data") or {}).get("carts", [])
                for ci in c.get("cart_items", []) if ci.get("variation")}
        ok = vid in vids
        log(f"购物车校验 vid={vid}: {'✔' if ok else '✘ 不在购物车'}", tag=tag)
        return ok

    # ------------------------------------------------------------------ purchase
    async def purchase(self, shop: Shop, picks: list[tuple[ItemState, dict]]) -> None:
        tag = f"buy:{shop.sub}"
        async with shop.lock:
            added: list[tuple[ItemState, dict]] = []
            for st, v in picks:
                if st.done:
                    continue
                st.attempts += 1
                # 快速路径：只看 POST 是否成功，购物车内容交给下面的并行检查
                if await self.add_to_cart(shop, v["id"], tag, verify=False):
                    added.append((st, v))
            if not added:
                return
            expected = {str(v["id"]): 1 for _, v in added}
            expected_total = sum(int(v.get("price") or 0) for _, v in added) or None
            names = ", ".join(str(s.cfg.id) for s, _ in added)

            # 购物车检查与进入确认页并行进行
            ensure_task = asyncio.create_task(shop.page.evaluate(JS_CART_ENSURE, {"expected": expected}))

            async def pre_create() -> str:
                res = await ensure_task
                log(f"购物车检查 {fmt_ms(res.get('ms'))} 原有={[(i['vid'], i['qty']) for i in res['before']]} "
                    f"修正后={[(i['vid'], i['qty']) for i in res['after']]}", tag=tag)
                if not res["clean"]:
                    return f"abort: 购物车与预期不符 {res['after']}（预期 {expected}）"
                return "refresh" if res["changed"] else "ok"

            token = None
            if self.warm_checkout and not self.warm_checkout.is_closed():
                page, self.warm_checkout = self.warm_checkout, None   # 预热页只能用一次（自带令牌）
            elif shop.launch and not shop.launch.is_closed():
                page, shop.launch = shop.launch, None
                token = await self.token_for(shop)
            else:
                page = await self.ctx.new_page()
                token = await self.token_for(shop)
            try:
                route = "skip_step2" if (self.cfg.route == "direct_step3" and shop.launch_bad
                                         and urlparse(page.url).netloc != "checkout.booth.pm") else None
                res = await run_checkout(page, shop.uuid, self.cfg, tag=tag, profile=self.profile, route=route,
                                         expected_total=expected_total, pre_create=pre_create, token=token)
            except Exception as e:
                await snapshot(page, "checkout-exception")
                log(f"结算异常: {e!r}", tag=tag)
                await notify(self.cfg, f"✘ [{shop.sub}] 商品 {names} 结算异常，请人工检查: {e!r}")
                return
            log(f"结算结果 {res.status} 金额={res.amount} 耗时={res.timings} {res.detail}", tag=tag)
            if self.cfg.route == "direct_step3":   # 为下一次下单补一个起跳页（关键路径之后再做）
                t = asyncio.create_task(self.open_launchpad(shop))
                self.tasks.add(t)
                t.add_done_callback(self.tasks.discard)
            if res.status in (SUCCESS, READY, NEED_COBAN, NEED_3DS, NEED_HUMAN, ABORTED):
                for s, _ in added:
                    s.done = True
            if res.status not in (SUCCESS,):
                await page.bring_to_front()
                beep()
            msg = {
                SUCCESS: "✔ 下单完成",
                READY: "🧪 dry-run 已到最终确认页（未下单）",
                NEED_COBAN: "💰 订单已提交，请在 Chrome 中完成 coban 支付确认",
                NEED_3DS: "💳 订单已提交，请在 Chrome 中完成银行卡 3D 验证",
                NEED_HUMAN: "👀 需要人工查看",
                NEED_LOGIN: "🔑 结算需要重新登录",
                ABORTED: "⛔ 已中止（购物车或金额异常，未下单）",
                CART_EMPTY: "✘ 购物车为空（可能已被抢光）",
                FAILED: "✘ 结算失败",
            }.get(res.status, res.status)
            await notify(self.cfg, f"{msg} [{shop.sub}] 商品 {names} 金额 {res.amount}\n{res.detail}\n{res.url}")

    # ------------------------------------------------------------------ monitor
    async def poll_once(self) -> None:
        pending = [s for s in self.items.values() if not s.done and s.attempts < MAX_ATTEMPTS_PER_ITEM]
        ids = sorted({s.cfg.id for s in pending})   # 同一商品的多个购买项只请求一次
        sub_of = {s.cfg.id: s.shop_sub for s in pending}
        rs = await asyncio.gather(*[self.fetch_item(i, sub_of.get(i)) for i in ids])
        by_id = dict(zip(ids, rs))
        found: dict[str, list] = defaultdict(list)
        for st in pending:
            r = by_id[st.cfg.id]
            if r.get("status") != 200 or not r.get("data"):
                if r.get("status") in (403, 429) or r.get("cf"):
                    log(f"商品 {st.cfg.id} 轮询被限制 status={r.get('status')} cf={r.get('cf')}，请调大轮询间隔",
                        tag="poll")
                continue
            d = r["data"]
            summary = ",".join(f"{v['id']}:{v.get('status')}" for v in d.get("variations") or []
                               if not st.cfg.variation_ids or v["id"] in st.cfg.variation_ids)
            if summary != st.last_status:
                log(f"商品 {st.cfg.id}{(' ' + st.cfg.label) if st.cfg.label else ''} 状态变化: {st.last_status or '-'} → {summary}", tag="poll")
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

    async def fetch_item(self, item_id: int, sub: str | None) -> dict:
        """优先在店铺子域名的标签页里轮询（同源请求）：这样加入购物车要用的连接一直是热的。"""
        shop = self.shops.get(sub) if sub else None
        if shop and shop.page and not shop.page.is_closed():
            try:
                r = await fetch_json(shop.page, f"/items/{item_id}.json")
                if r.get("status") == 200 and r.get("data"):
                    return r
            except Exception:
                pass
        return await fetch_json(self.monitor, f"https://booth.pm/ja/items/{item_id}.json")

    async def keepalive(self) -> None:
        """开售窗口内定时给结算域名发一个极小的请求，保持 TCP/TLS/HTTP2 连接不被关闭，
        避免开售时重新建立连接（握手要多花 1~2 个往返）。商品轮询本身会让店铺域名的连接保持热。"""
        while not self.all_done():
            pages = [s.launch for s in self.shops.values() if s.launch and not s.launch.is_closed()]
            if self.warm_checkout and not self.warm_checkout.is_closed():
                pages.append(self.warm_checkout)
            for p in pages:
                try:
                    await p.evaluate("() => fetch('/robots.txt', {method: 'HEAD', cache: 'no-store', "
                                     "credentials: 'include'}).then(r => r.status).catch(() => 0)")
                except Exception:
                    pass
            await asyncio.sleep(self.cfg.keepalive_seconds)

    def all_done(self) -> bool:
        return all(s.done or s.attempts >= MAX_ATTEMPTS_PER_ITEM for s in self.items.values())

    async def run(self, assume_yes: bool = False) -> None:
        cfg = self.cfg
        pw, browser, self.ctx = await connect(cfg.cdp_url)
        try:
            if not await self.preflight():
                if assume_yes or input("预检未通过，仍然继续？(y/N) ").strip().lower() != "y":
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
            ka = asyncio.create_task(self.keepalive())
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
            ka.cancel()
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
