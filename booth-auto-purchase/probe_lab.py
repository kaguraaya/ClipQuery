"""试验模式：一次跑完多项速度 / 稳定性试验，统一预热、随机顺序、分段重复，最后整理成一份报告。

    run.bat probe_lab --target-item <目标店铺里一件售罄的商品ID> --test-item <有货的便宜测试商品ID> --payment ucc
    run.bat probe_lab --target-item 123 --only L1 L3 L4            # 只跑其中几项（不需要测试商品的都是只读）
    run.bat probe_lab --target-item 123 --test-item 456 --lock-reps 2   # 加上真实锁单试验（每次都要你在 App 里取消）

试验项目（--only / --skip 选择，默认全部能跑的）：
  L1 监控接口延迟        目标店铺的售罄商品：店铺域名 JSON / booth.pm JSON / 带随机参数的 JSON / 店铺页内 fetch（只读）
  L2 新建连接的代价      结算 / 店铺 / pixiv 支付域名：复用连接 vs 每次新建连接（看保活、预热省多少）（只读）
  L3 浏览器往返基线      起跳页上：边缘缓存 / 穿透到服务器 / 目标店铺空购物车的确认页请求（只读，购物车非空时跳过这一项）
  L4 reCAPTCHA 令牌      新开起跳页的首个令牌、热令牌、闲置 15 秒后的令牌（只读）
  L5 加购 → 可以提交      测试商品：--drill-variants 里的做法（和 probe_drill 完全相同），每次结束移出购物车（不下单）
  L6 准备阶段            新开目标店铺商品页、新开起跳页各要多久（决定开售前多早开始准备）（只读）
  L7 真实锁单（可选）     测试商品：提交订单 → pixiv 确认 → 3D 验证页。比较点击方式 / 前台标签页。
                         **每次都会生成一笔待付款订单，必须在手机 App 里取消**；只在第 1 段跑，次数 = --lock-reps × 做法数

公平性（控制变量）：
  - 每一段（block）里项目的顺序轮换，每个项目在每一段开始前：关掉旧标签页、重新打开自己要用的页面和连接，
    再做同样的预热（每种做法先跑一次，不计入），不会吃到前一个项目的预热；
  - 项目内部每一轮把各种做法随机交替；
  - 分 --blocks 段跑，段与段之间隔 --block-gap 秒：比较各段的中位数，差别大说明数据不稳定（网络突变等）；
  - 每次试验前测一次「网络基线」（到 booth.pm 的极小请求）：基线异常高的那几次单独标出来，报告里给出去掉它们后的结果；
  - 离群值（偏离中位数超过 3 倍 MAD）标出来但不删除；逐轮配对比较 + 符号检验，并看各段结论是否一致；
  - 报告「位置影响」：每个项目排在段内第一个跑时和排在后面时的耗时比，接近 1 说明预热足够、顺序没有影响。

输出：logs/lab-<时间>/ 下的 trials.jsonl（每次试验）、report.txt（报告）、summary.json、netlog-*.jsonl
（浏览器 ↔ 服务器对话记录，不含 Cookie/令牌）、target-item.json（目标商品的完整公开数据）。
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
from urllib.parse import urlencode

import httpx

import probe_drill as PD
from booth.checkout import (LOCKED, CheckoutResult, cart_verdict, open_launchpad_page, recaptcha_token, run_checkout,
                            step3_fields, warm_recaptcha)
from booth.common import (JS_CART_ADD, JS_CART_ENSURE, JS_CART_REMOVE, LOG_DIR, connect, fetch_json, load_config, log,
                          pick_variations, resolve_proxy)
from booth.http_engine import HttpEngine
from booth.netlog import NetLog

TRANSPORT = None   # 测试用：模拟的 httpx transport


def _engine(ua: str, proxy):
    return HttpEngine(ua, proxy=None if TRANSPORT else proxy, transport=TRANSPORT)


# 带计时的页面内请求：返回总耗时、TTFB（Resource Timing）、是否新建连接、协议、缓存状态、服务器处理时间
JS_TIMED = """
async ({u, method, body, manual}) => {
  try { performance.setResourceTimingBufferSize(5000); } catch (e) {}
  const url = new URL(u, location.href).href;
  const t = performance.now();
  try {
    const r = await fetch(url, {method: method || 'GET', body, cache: 'no-store', credentials: 'include',
                                redirect: manual ? 'manual' : 'follow',
                                headers: body ? {'Content-Type': 'application/x-www-form-urlencoded'} : {}});
    await r.text().catch(() => '');
    const total = performance.now() - t;
    const e = performance.getEntriesByName(url).filter(x => x.startTime >= t - 1).pop();
    const ttfb = e && e.responseStart && e.requestStart ? e.responseStart - e.requestStart : null;
    const op = r.type === 'opaqueredirect';
    return {ok: true, status: op ? 302 : r.status, total, ttfb, newConn: e ? e.connectEnd > e.connectStart : null,
            proto: e ? e.nextHopProtocol : null, cache: op ? null : r.headers.get('cf-cache-status'),
            rt: op ? null : r.headers.get('x-runtime')};
  } catch (err) { return {ok: false, err: String(err).slice(0, 80), total: performance.now() - t}; }
}
"""


def _xr(v) -> float | None:
    try:
        return round(float(v) * 1000, 1) if v else None
    except (TypeError, ValueError):
        return None


class Skip(Exception):
    """这个项目这一段跑不了（缺测试商品、购物车不空等）。"""


# ============================================================================ 试验项目
class Exp:
    id = ""
    title = ""
    needs = "target"          # target / test
    unit = "ms（越小越好）"
    gap = 0.3                 # 两次试验之间的间隔（秒）
    max_rounds = None         # 每段最多几轮
    only_blocks = None        # 只在这些段里跑
    timeout = 30.0

    def __init__(self, lab: "Lab"):
        self.lab = lab
        self.variants: list[str] = list(self.default_variants())
        self.pages: list = []

    def default_variants(self) -> list[str]:
        return []

    def pairs(self) -> list[tuple[str, str]]:
        vs = self.variants
        if len(vs) <= 4:
            return [(a, b) for i, a in enumerate(vs) for b in vs[i + 1:]]
        return [(vs[0], b) for b in vs[1:]]

    async def open(self, url: str | None = None, launchpad: bool = False):
        p = await self.lab.ctx.new_page()
        self.pages.append(p)
        if launchpad:
            if not await open_launchpad_page(p, timeout=20):
                raise Skip("起跳页打不开（Cloudflare 验证？请在 Chrome 里完成后重试）")
        elif url:
            await p.goto(url, wait_until="domcontentloaded", timeout=30000)
        return p

    async def setup(self) -> None:
        pass

    async def warmup(self) -> None:
        for v in self.variants:
            try:
                await asyncio.wait_for(self.trial(v), self.timeout)
            except Exception:
                pass
            await asyncio.sleep(self.gap)

    async def trial(self, v: str) -> dict:
        raise NotImplementedError

    async def teardown(self) -> None:
        for p in self.pages:
            try:
                await p.close()
            except Exception:
                pass
        self.pages = []


class L1Monitor(Exp):
    id, title = "L1", "监控接口延迟（目标店铺的售罄商品，只读）"

    def default_variants(self):
        return ["http-shop", "http-main", "http-bust", "page-shop"]

    async def setup(self):
        t = self.lab.target
        self.eng = _engine(self.lab.ua, self.lab.proxy)          # 全新连接
        self.page = await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}")

    async def trial(self, v):
        t = self.lab.target
        if v == "page-shop":
            r = await self.page.evaluate(JS_TIMED, {"u": f"/items/{t['item']}.json"})
            return {"ms": r.get("total"), "ok": r.get("status") == 200, "status": r.get("status"),
                    "cache": r.get("cache"), "server_ms": _xr(r.get("rt")), "newConn": r.get("newConn"),
                    "proto": r.get("proto")}
        if v == "http-bust":
            r = await self.eng.request("GET", f"https://booth.pm/ja/items/{t['item']}.json?_={time.time_ns()}",
                                       headers={"Accept": "application/json", "Cache-Control": "no-cache"},
                                       auth=False, client=self.eng.mon[0])
        else:
            r = await self.eng.item(t["item"], t["sub"] if v == "http-shop" else None, lane=0)
        resp = r.get("resp")
        return {"ms": r["ms"], "ok": r["status"] == 200, "status": r["status"], "cache": r.get("cache"),
                "server_ms": _xr(resp.headers.get("x-runtime")) if resp is not None else None, "http": r.get("http"),
                "err": (r.get("error") or "")[:80] or None}

    async def teardown(self):
        await self.eng.close()
        await super().teardown()


class L2Conn(Exp):
    id, title = "L2", "新建连接的代价（复用 vs 新建，只读）"

    def default_variants(self):
        return ["warm-checkout", "cold-checkout", "warm-shop", "cold-shop", "warm-pay", "cold-pay"]

    def pairs(self):
        return [("warm-checkout", "cold-checkout"), ("warm-shop", "cold-shop"), ("warm-pay", "cold-pay")]

    def url(self, v):
        host = {"checkout": "checkout.booth.pm", "shop": f"{self.lab.target['sub']}.booth.pm",
                "pay": "payment.pixiv.net"}[v.split("-", 1)[1]]
        return f"https://{host}/robots.txt"

    def client(self):
        kw = {"transport": TRANSPORT} if TRANSPORT else {"http2": True, "proxy": self.lab.proxy}
        return httpx.AsyncClient(timeout=10, headers={"User-Agent": self.lab.ua}, **kw)

    async def setup(self):
        self.warm = self.client()

    async def trial(self, v):
        c = self.warm if v.startswith("warm") else self.client()
        t0 = time.perf_counter()
        try:
            r = await c.get(self.url(v))
            return {"ms": (time.perf_counter() - t0) * 1000, "ok": r.status_code < 500, "status": r.status_code,
                    "http": r.http_version, "cache": r.headers.get("cf-cache-status")}
        except Exception as e:
            return {"ms": (time.perf_counter() - t0) * 1000, "ok": False, "err": repr(e)[:80]}
        finally:
            if c is not self.warm:
                await c.aclose()

    async def teardown(self):
        await self.warm.aclose()
        await super().teardown()


class L3Rtt(Exp):
    id, title = "L3", "浏览器往返基线（起跳页 / 店铺页，只读；取 TTFB）"

    def default_variants(self):
        return ["edge", "origin", "step3-empty", "shop-origin"]

    async def setup(self):
        t = self.lab.target
        self.shop = await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}")
        self.lp = await self.open(launchpad=True)
        self.csrf = await self.shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        cj = (await fetch_json(self.shop, "/cart.json")).get("data") or {}
        busy = [cc for cc in cj.get("carts", []) if (cc.get("shop") or {}).get("subdomain") == t["sub"]]
        if busy and "step3-empty" in self.variants:
            log("L3：目标店铺的购物车里有商品 → 不跑 step3-empty（不碰你的购物车）", tag="lab")
            self.variants.remove("step3-empty")

    async def trial(self, v):
        if v == "edge":
            r = await self.lp.evaluate(JS_TIMED, {"u": "/robots.txt"})
        elif v == "origin":
            r = await self.lp.evaluate(JS_TIMED, {"u": f"/robots.txt?lab={time.time_ns()}"})
        elif v == "shop-origin":
            r = await self.shop.evaluate(JS_TIMED, {"u": f"/robots.txt?lab={time.time_ns()}"})
        else:
            body = urlencode({**step3_fields(self.lab.target["uuid"], None, self.lab.cfg.payment_type),
                              "authenticity_token": self.csrf or ""})
            r = await self.lp.evaluate(JS_TIMED, {"u": "/checkout/step3", "method": "POST", "body": body,
                                                  "manual": True})
        ms = r.get("ttfb") if r.get("ttfb") is not None else r.get("total")
        return {"ms": ms, "total": r.get("total"), "ok": bool(r.get("ok")), "status": r.get("status"),
                "cache": r.get("cache"), "server_ms": _xr(r.get("rt")), "newConn": r.get("newConn"),
                "proto": r.get("proto"), "err": r.get("err")}


class L4Token(Exp):
    id, title = "L4", "reCAPTCHA 令牌（只读）"
    timeout = 40.0

    def default_variants(self):
        return ["warm", "idle-15s"]

    async def setup(self):
        self.lp = await self.open(launchpad=True)
        w = await warm_recaptcha(self.lp)
        self.first = w.get("first_token_ms")
        log(f"L4：新起跳页的首个令牌 {self.first}ms（记为「first-token」）", tag="lab")
        self.lab.record_extra(self, "first-token", {"ms": self.first, "ok": bool(w.get("ok"))})

    async def warmup(self):
        await self.trial("warm")

    async def trial(self, v):
        if v == "idle-15s":
            await asyncio.sleep(15)         # 不计入耗时
        r = await recaptcha_token(self.lp)
        return {"ms": r.get("ms"), "ok": bool(r.get("ok")), "err": r.get("err")}


class L5Drill(Exp):
    id, title, needs = "L5", "加购 → 可以提交（测试商品，不下单；和 probe_drill 相同）", "test"
    gap = 1.5
    timeout = 60.0

    def default_variants(self):
        return list(self.lab.args.drill_variants)

    async def setup(self):
        t = self.lab.test
        self.shop = await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}")
        self.csrf = await self.shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        self.lp = await self.open(launchpad=True)
        await warm_recaptcha(self.lp)
        await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        cj = (await fetch_json(self.shop, "/cart.json")).get("data") or {}
        others = [ci.get("variation", {}).get("id") for cc in cj.get("carts", [])
                  if (cc.get("shop") or {}).get("subdomain") == t["sub"] for ci in cc.get("cart_items", [])]
        if others:
            raise Skip(f"测试商品那家店的购物车里还有其它商品 {others}，请先清空")
        self.cf = 0

    async def trial(self, v):
        t = self.lab.test
        if self.cf >= 2:
            return {"ok": False, "skip": True, "err": "连续遇到 Cloudflare 验证，这一段不再加购"}
        try:
            r = await PD.one(self.shop, self.lp, self.lab.cfg, t["uuid"], t["vid"], t["price"], self.csrf, v,
                             self.lab.args.idle, [30.0, 90.0])
        finally:
            try:
                await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
            except Exception:
                pass
        if r.get("result") == "cf_challenge":
            self.cf += 1
        return {"ms": r.get("ready"), "ok": str(r.get("result", "")).startswith("ready"), "result": r.get("result"),
                "add_done": r.get("add_done"), "early": r.get("early"), "early_hit_at": r.get("early_hit_at"),
                "st3_seg": (r.get("st3") or {}).get("seg"), "last": r.get("last"), "err": r.get("err")}


class L6Prep(Exp):
    id, title = "L6", "准备阶段：新开页面要多久（只读）"
    gap = 1.0
    max_rounds = 3

    def default_variants(self):
        return ["open-shop", "open-launchpad"]

    async def warmup(self):
        pass        # 测的就是「新开」本身；每次都是新标签页

    async def trial(self, v):
        t = self.lab.target
        t0 = time.perf_counter()
        p = await self.lab.ctx.new_page()
        try:
            if v == "open-shop":
                await p.goto(f"https://{t['sub']}.booth.pm/items/{t['item']}", wait_until="domcontentloaded",
                             timeout=30000)
                ok = True
            else:
                ok = await open_launchpad_page(p, timeout=20)
            return {"ms": (time.perf_counter() - t0) * 1000, "ok": ok}
        finally:
            await p.close()


class L7Lock(Exp):
    id, title, needs = "L7", "真实锁单：提交 → pixiv 确认 → 3D 验证页（测试商品，每次要在 App 里取消）", "test"
    unit = "ms（提交请求发出 → 3D 验证页，越小越好）"
    only_blocks = {1}
    timeout = 600.0
    gap = 2.0

    def default_variants(self):
        return list(self.lab.args.lock_variants)

    async def setup(self):
        self.max_rounds = self.lab.args.lock_reps
        t = self.lab.test
        self.shop = await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}")
        self.csrf = await self.shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        import bot as botmod
        try:                       # 和正式流程一样预热支付页资源（失败不影响试验）
            self.pay = await self.open()
            await self.pay.goto("https://payment.pixiv.net/robots.txt", wait_until="domcontentloaded", timeout=15000)
            await self.pay.evaluate(botmod.JS_PAY_PREWARM, botmod.PAY_PREWARM_URLS)
        except Exception as e:
            log(f"L7：预热支付页资源失败（不影响试验）{e!r}"[:120], tag="lab")

    async def warmup(self):
        await self.run(self.variants[0], live=False)      # 预热：走到「可以提交」为止，不下单

    async def trial(self, v):
        ans = (await asyncio.to_thread(
            input, f"\n[L7] 即将真实下单一次（做法 {v}），会进入 3D 验证。按回车开始，输入 s 跳过：")).strip().lower()
        if ans == "s":
            return {"ok": False, "skip": True, "err": "你选择了跳过"}
        r = await self.run(v, live=True)
        await asyncio.to_thread(input, "[L7] 请在手机 App 里取消 / 拒绝这次付款，完成后按回车继续：")
        return r

    async def run(self, v: str, live: bool) -> dict:
        t, cfg = self.lab.test, self.lab.cfg
        lp = await self.open(launchpad=True)
        await warm_recaptcha(lp)
        if "front" in v:
            await lp.bring_to_front()
        r = await self.shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True})
        if not (200 <= (r.get("status") or 0) < 400):
            return {"ok": False, "err": f"加购 {r.get('status')}"}

        async def pre_create():
            ens = await self.shop.evaluate(JS_CART_ENSURE, {"expected": {str(t["vid"]): 1}})
            return cart_verdict(ens, {str(t["vid"]): 1})
        old = (cfg.pay_click, cfg.auto_confirm_payment, cfg.auto_click_create)
        cfg.pay_click = "mouse" if "mouse" in v else "pw"
        cfg.auto_confirm_payment = cfg.auto_click_create = True
        try:
            res: CheckoutResult = await run_checkout(lp, t["uuid"], cfg, tag="lab", route="direct_step3",
                                                     expected_total=t["price"], pre_create=pre_create,
                                                     stop_before_create=not live, token=self.csrf)
        finally:
            cfg.pay_click, cfg.auto_confirm_payment, cfg.auto_click_create = old
            if not live:
                await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        T = res.timings or {}
        seg = {}
        for a, b, name in (("create_sent", "create_commit", "提交→pixiv 页开始返回"),
                           ("create_commit", "pay_ready", "→确认按钮可点"), ("pay_ready", "pay_click", "→点击发出"),
                           ("pay_click", "pay_locked", "→3D 验证页")):
            if T.get(a) is not None and T.get(b) is not None:
                seg[name] = round(T[b] - T[a])
        ms = (T["pay_locked"] - T["create_sent"]) if live and T.get("pay_locked") and T.get("create_sent") else None
        log(f"L7 {v}: {res.status} {seg} {res.detail[:80]}", tag="lab")
        return {"ms": ms, "ok": res.status == LOCKED if live else True, "status": res.status,
                "seg": seg, "detail": res.detail[:120]}


ALL_EXPS = [L1Monitor, L2Conn, L3Rtt, L4Token, L5Drill, L6Prep, L7Lock]


# ============================================================================ 运行
class Lab:
    def __init__(self, args, cfg):
        self.args, self.cfg = args, cfg
        self.rnd = random.Random(args.seed)
        self.trials: list[dict] = []
        self.out = LOG_DIR / f"lab-{datetime.now():%Y%m%d-%H%M%S}"
        self.out.mkdir(parents=True, exist_ok=True)
        self.fh = (self.out / "trials.jsonl").open("a", encoding="utf-8")
        self.cur: dict = {}

    def write(self, rec: dict) -> None:
        self.trials.append(rec)
        self.fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.fh.flush()

    def record_extra(self, exp: Exp, variant: str, r: dict) -> None:
        self.write({**self.cur, "exp": exp.id, "variant": variant, "round": 0, "phase": "setup", "t": time.time(),
                    **r})

    async def baseline(self) -> float | None:
        r = await self.base.request("GET", f"https://booth.pm/robots.txt?lab={time.time_ns()}", auth=False)
        return round(r["ms"], 1) if r["status"] else None

    async def item_json(self, iid: int) -> dict:
        r = await self.base.item(iid)
        if r["status"] != 200 or not r.get("data"):
            raise SystemExit(f"读取商品 {iid} 失败：HTTP {r['status']}（填的是商品 ID 吗？）")
        return r["data"]

    async def run(self) -> None:
        a, cfg = self.args, self.cfg
        pw, browser, self.ctx = await connect(cfg.cdp_url)
        try:
            p0 = await self.ctx.new_page()
            await p0.goto("https://booth.pm/ja", wait_until="domcontentloaded")
            self.ua = await p0.evaluate("() => navigator.userAgent")
            await p0.close()
            self.proxy = resolve_proxy(cfg)
            self.base = _engine(self.ua, self.proxy)
            self.netlog = NetLog(self.ctx)
            await self.netlog.attach_all()

            d = await self.item_json(a.target_item)
            self.target = {"item": a.target_item, "sub": d["shop"]["subdomain"], "uuid": d["shop"]["uuid"]}
            (self.out / "target-item.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
            vs = d.get("variations") or []
            log(f"目标店铺 {self.target['sub']}，商品「{d.get('name', '')[:30]}」：" +
                "，".join(f"{v['id']}:{v.get('status')}" for v in vs) +
                f"（完整数据已保存 {self.out.name}/target-item.json）", tag="lab")
            self.test = None
            if a.test_item:
                td = await self.item_json(a.test_item)
                picks = pick_variations(td, [a.test_variation] if a.test_variation else [])
                if not picks:
                    log(f"测试商品 {a.test_item} 现在不可购买 → 不跑 L5 / L7", tag="lab")
                else:
                    self.test = {"item": a.test_item, "sub": td["shop"]["subdomain"], "uuid": td["shop"]["uuid"],
                                 "vid": picks[0]["id"], "price": int(picks[0].get("price") or 0)}

            exps = []
            for cls in ALL_EXPS:
                e = cls(self)
                if a.only and e.id not in a.only or e.id in a.skip:
                    continue
                if e.needs == "test" and not self.test:
                    log(f"{e.id} 需要 --test-item（有货的测试商品），跳过", tag="lab")
                    continue
                if e.id == "L7" and a.lock_reps <= 0:
                    continue
                exps.append(e)
            if not exps:
                log("没有可以跑的项目", tag="lab")
                return
            base_order = exps[:]
            self.rnd.shuffle(base_order)
            est = self.estimate(exps)
            log(f"共 {len(exps)} 项 × {a.blocks} 段，每段每项 {a.reps} 轮；预计约 {est / 60:.0f} 分钟"
                f"（不含 L7 等你操作的时间）。结果目录：{self.out}", tag="lab")
            if any(e.id == "L7" for e in exps):
                log(f"⚠ L7 会真实下单 {a.lock_reps * len(exps[[e.id for e in exps].index('L7')].variants)} 次，"
                    f"每次都要你在手机 App 里取消", tag="lab")
            if not a.yes and (await asyncio.to_thread(input, "开始？(Y/n) ")).strip().lower() == "n":
                return

            for b in range(1, a.blocks + 1):
                k = (b - 1) % len(base_order)
                order = base_order[k:] + base_order[:k]          # 轮换：每个项目轮流排在前面
                order = [e for e in order if not e.only_blocks or b in e.only_blocks]
                log(f"===== 第 {b}/{a.blocks} 段：顺序 {' → '.join(e.id for e in order)} =====", tag="lab")
                for pos, e in enumerate(order, 1):
                    await self.run_exp(e, b, pos)
                    await asyncio.sleep(a.cooldown)
                if b < a.blocks:
                    log(f"段间休息 {a.block_gap:g}s（让网络 / 服务器状态自然变化，检验结果是否稳定）", tag="lab")
                    await asyncio.sleep(a.block_gap)

            lines, summ = analyze(self.trials, exps)
            (self.out / "report.txt").write_text("\n".join(lines), encoding="utf-8")
            (self.out / "summary.json").write_text(json.dumps(summ, ensure_ascii=False, indent=1), encoding="utf-8")
            for ln in lines:
                log(ln, tag="report")
            log(f"报告：{self.out / 'report.txt'}", tag="lab")
        finally:
            self.fh.close()
            try:
                if getattr(self, "netlog", None) and self.netlog.entries:
                    self.netlog.dump(self.out / "netlog-all.jsonl")
            except Exception:
                pass
            if getattr(self, "base", None):
                await self.base.close()
            await pw.stop()

    def estimate(self, exps) -> float:
        per = {"L1": 0.6, "L2": 0.8, "L3": 0.8, "L4": 8.0, "L5": 6.0, "L6": 4.0, "L7": 30.0}
        tot = 0.0
        for e in exps:
            blocks = len(e.only_blocks) if e.only_blocks else self.args.blocks
            rounds = min(self.args.reps, e.max_rounds or self.args.reps) if e.id != "L7" else self.args.lock_reps
            tot += blocks * (rounds + 1) * len(e.variants) * per.get(e.id, 2) + blocks * 15
        return tot + (self.args.blocks - 1) * self.args.block_gap

    async def run_exp(self, e: Exp, block: int, pos: int) -> None:
        a = self.args
        self.cur = {"block": block, "pos": pos}
        log(f"--- {e.id} {e.title}（段 {block}，第 {pos} 个）：重新打开页面 → 预热 → 测量 ---", tag="lab")
        e.variants = list(e.default_variants())
        try:
            await asyncio.wait_for(e.setup(), 90)
            await e.warmup()
        except Skip as s:
            log(f"{e.id} 这一段跳过：{s}", tag="lab")
            await e.teardown()
            return
        except Exception as ex:
            log(f"{e.id} 准备失败：{ex!r}"[:160], tag="lab")
            await e.teardown()
            return
        rounds = e.max_rounds or a.reps
        rounds = min(a.reps, rounds) if e.id != "L7" else rounds
        nl_w0 = time.time()
        try:
            for r in range(1, rounds + 1):
                vs = list(e.variants)
                self.rnd.shuffle(vs)
                for v in vs:
                    base = await self.baseline()
                    label = f"{e.id}/{v}/b{block}r{r}"
                    self.netlog.start(label)
                    t_wall = time.time()
                    try:
                        res = await asyncio.wait_for(e.trial(v), e.timeout)
                    except Exception as ex:
                        res = {"ok": False, "err": repr(ex)[:120]}
                    finally:
                        self.netlog.stop(label)
                    rec = {"exp": e.id, "variant": v, "block": block, "pos": pos, "round": r, "phase": "measure",
                           "t": t_wall, "base_ms": base, **res}
                    if isinstance(rec.get("ms"), (int, float)):
                        rec["ms"] = round(rec["ms"], 1)
                    self.write(rec)
                    if not res.get("skip"):
                        log(f"{e.id} {v:16} 段{block} 轮{r}: {rec.get('ms')}ms {'✔' if res.get('ok') else '✘'}"
                            f"  基线 {base}ms" + (f"  {res.get('err')}" if res.get("err") else ""), tag="lab")
                    await asyncio.sleep(e.gap)
        finally:
            await e.teardown()
            ents = [x for x in self.netlog.between(nl_w0, time.time()) if str(x.get("label", "")).startswith(e.id)]
            if ents:
                nl = NetLog(None)
                nl.entries = ents
                nl.dump(self.out / f"netlog-{e.id}-b{block}.jsonl")


# ============================================================================ 分析
def _mad_out(xs: list[float]) -> int:
    if len(xs) < 5:
        return 0
    med = statistics.median(xs)
    mad = statistics.median(abs(x - med) for x in xs) * 1.4826
    return sum(abs(x - med) > 3 * mad for x in xs) if mad > 0 else 0


def analyze(trials: list[dict], exps: list[Exp]) -> tuple[list[str], dict]:
    meas = [t for t in trials if t.get("phase") == "measure" and not t.get("skip")]
    base = [t["base_ms"] for t in meas if t.get("base_ms")]
    bmed = statistics.median(base) if base else None
    for t in meas:
        t["net_anom"] = bool(bmed and t.get("base_ms") and t["base_ms"] > 2 * bmed + 50)
    L = [f"===== 试验报告 {datetime.now():%Y-%m-%d %H:%M} =====",
         f"网络基线（每次试验前到 booth.pm 的极小请求）：中位 {bmed and round(bmed)}ms，"
         f"异常高（>2×中位+50ms）的 {sum(t['net_anom'] for t in meas)} 次单独标出"]
    summ: dict = {"baseline_p50": bmed, "exps": {}}
    collection = []
    for e in exps:
        ts = [t for t in meas if t["exp"] == e.id]
        extra = [t for t in trials if t["exp"] == e.id and t.get("phase") == "setup"]
        if not ts and not extra:
            continue
        L += ["", f"【{e.id}】{e.title}  单位：{e.unit}"]
        L.append(f"  {'做法':16} {'成功':>7} {'P50':>6} {'P95':>6} {'去掉网络异常 P50':>14}  各段 P50            离群")
        es: dict = {}
        seen = [t["variant"] for t in extra] + [t["variant"] for t in ts]
        order = [v for v in e.default_variants() if v in seen] + [v for v in dict.fromkeys(seen)
                                                                  if v not in e.default_variants()]
        for v in order:
            vt = [t for t in ts + extra if t["variant"] == v]
            ok = [t for t in vt if t.get("ok") and isinstance(t.get("ms"), (int, float))]
            xs = [t["ms"] for t in ok]
            if not xs:
                L.append(f"  {v:16} {0:>3}/{len(vt):<3} 全部失败：{(vt[0].get('err') or '')[:60] if vt else ''}")
                continue
            clean = [t["ms"] for t in ok if not t.get("net_anom")]
            blocks = sorted({t.get("block") for t in ok})
            bm = [round(statistics.median([t["ms"] for t in ok if t.get("block") == b])) for b in blocks]
            p50, p95 = round(statistics.median(xs)), round(PD.pct(xs, 0.95))
            unstable = len(bm) >= 2 and p50 and (max(bm) - min(bm)) / p50 > 0.25 and max(bm) - min(bm) > 20
            es[v] = {"n": len(vt), "ok": len(ok), "p50": p50, "p95": p95, "block_p50": bm,
                     "clean_p50": round(statistics.median(clean)) if clean else None, "outliers": _mad_out(xs),
                     "unstable": unstable}
            L.append(f"  {v:16} {len(ok):>3}/{len(vt):<3} {p50:>6} {p95:>6} {es[v]['clean_p50'] or '-':>14}  "
                     f"{'/'.join(map(str, bm)):18} {es[v]['outliers']}"
                     + ("  ⚠ 各段差别 >25% 且 >20ms，不稳定" if unstable else ""))
            collection.append((e.id, v, p50, p95, len(ok), len(vt)))
        # 逐轮配对
        pairs_out = {}
        for va, vb in e.pairs():
            key = lambda t: (t.get("block"), t.get("round"))    # noqa: E731
            A = {key(t): t["ms"] for t in ts if t["variant"] == va and t.get("ok") and isinstance(t.get("ms"), (int, float))}
            B = {key(t): t["ms"] for t in ts if t["variant"] == vb and t.get("ok") and isinstance(t.get("ms"), (int, float))}
            ks = sorted(set(A) & set(B), key=str)
            if not ks:
                continue
            wa, wb = sum(A[k] < B[k] for k in ks), sum(B[k] < A[k] for k in ks)
            p = PD.sign_test_p(wa, wa + wb)
            med = round(statistics.median(B[k] - A[k] for k in ks))
            per_block = []
            for b in sorted({k[0] for k in ks}):
                kb = [k for k in ks if k[0] == b]
                x, y = sum(A[k] < B[k] for k in kb), sum(B[k] < A[k] for k in kb)
                per_block.append(va if x > y else vb if y > x else "平")
            winner = va if wa > wb else vb
            agree = sum(w == winner for w in per_block)
            verdict = (f"{winner} 更快（p={p:.2f}，各段 {agree}/{len(per_block)} 一致）" if p < 0.1
                       else f"差别不显著（p={p:.2f}）")
            pairs_out[f"{va} vs {vb}"] = {"rounds": len(ks), "wins": [wa, wb], "median_diff": med, "p": round(p, 3),
                                          "per_block": per_block}
            L.append(f"  逐轮对比 {va} vs {vb}：{len(ks)} 轮，各快 {wa}/{wb}，中位差 {med:+}ms（正数 = {va} 快），"
                     f"各段赢家 {per_block} → {verdict}")
        # 位置影响（预热是否足够）
        med_v = {v: statistics.median([t["ms"] for t in ts if t["variant"] == v and t.get("ok")
                                       and isinstance(t.get("ms"), (int, float))] or [math.nan]) for v in es}
        r1 = [t["ms"] / med_v[t["variant"]] for t in ts if t.get("pos") == 1 and t.get("ok")
              and isinstance(t.get("ms"), (int, float)) and med_v.get(t["variant"])]
        r2 = [t["ms"] / med_v[t["variant"]] for t in ts if (t.get("pos") or 1) > 1 and t.get("ok")
              and isinstance(t.get("ms"), (int, float)) and med_v.get(t["variant"])]
        if r1 and r2:
            a1, a2 = statistics.median(r1), statistics.median(r2)
            L.append(f"  位置影响：排在段内第一个时耗时是平时的 {a1:.2f} 倍，排在后面时 {a2:.2f} 倍"
                     + ("（差别 >10%：预热可能不够或受前面项目影响）" if abs(a1 - a2) > 0.1 else "（无明显影响）"))
        if e.id == "L5":
            segs: dict = {}
            for t in ts:
                for k, x in (t.get("st3_seg") or {}).items():
                    segs.setdefault(f"{t['variant']}|{k}", []).append(x)
            for v in es:
                parts = [f"{k.split('|')[1]} {round(statistics.median(x))}" for k, x in segs.items()
                         if k.startswith(v + "|")]
                if parts:
                    L.append(f"  {v} 确认页各段 P50：" + "  ".join(parts))
            for v in es:
                ad = [t["add_done"] for t in ts if t["variant"] == v and t.get("add_done") is not None]
                if ad:
                    L.append(f"  {v} 加购完成 P50 {round(statistics.median(ad))} / P95 {round(PD.pct(ad, 0.95))}，"
                             f">400ms {sum(x > 400 for x in ad)} 次")
        if e.id == "L7":
            for t in ts:
                L.append(f"  {t['variant']} 段{t.get('block')} 轮{t.get('round')}：{t.get('status')} {t.get('seg')}")
        summ["exps"][e.id] = {"variants": es, "pairs": pairs_out}
    L += ["", "===== 速度合集（P50 / P95，ms）====="]
    for eid, v, p50, p95, ok, n in collection:
        L.append(f"  {eid} {v:18} {p50:>6} / {p95:<6} 成功 {ok}/{n}")
    summ["collection"] = [dict(zip(("exp", "variant", "p50", "p95", "ok", "n"), c)) for c in collection]
    return L, summ


async def main() -> None:
    ap = argparse.ArgumentParser(description="试验模式：统一预热、轮换顺序、分段重复，整理成报告")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--target-item", type=int, required=True, help="目标店铺里的一件商品（售罄的也可以），只读")
    ap.add_argument("--test-item", type=int, default=0, help="有货的便宜测试商品（L5 / L7 用）")
    ap.add_argument("--test-variation", type=int, default=0)
    ap.add_argument("--payment", default="")
    ap.add_argument("--blocks", type=int, default=3, help="分几段（默认 3）")
    ap.add_argument("--reps", type=int, default=5, help="每段每项每种做法几轮（默认 5）")
    ap.add_argument("--block-gap", type=float, default=60, help="段间休息秒数（默认 60）")
    ap.add_argument("--cooldown", type=float, default=5, help="项目之间休息秒数（默认 5）")
    ap.add_argument("--only", nargs="+", default=[], help="只跑这些项目，如 L1 L3")
    ap.add_argument("--skip", nargs="+", default=[], help="不跑这些项目")
    ap.add_argument("--drill-variants", nargs="+",
                    default=["manual-warm", "early-warm@30+90", "early-warm@10+40+90", "early-warm@60+120"])
    ap.add_argument("--idle", type=float, default=25, help="L5 cold 做法的闲置秒数")
    ap.add_argument("--lock-reps", type=int, default=0, help="L7 真实锁单：每种做法几次（默认 0 = 不跑）")
    ap.add_argument("--lock-variants", nargs="+", default=["pw-click", "mouse-click", "front-pw"],
                    help="L7 做法：pw-click（现状）/ mouse-click / front-pw / front-mouse")
    ap.add_argument("--seed", type=int, default=None, help="随机顺序的种子（复现同样的顺序）")
    ap.add_argument("--yes", action="store_true", help="不询问，直接开始")
    a = ap.parse_args()
    a.only = [x.upper() for y in a.only for x in y.split(",") if x]
    a.skip = [x.upper() for y in a.skip for x in y.split(",") if x]
    a.drill_variants = [x for y in a.drill_variants for x in y.split(",") if x]
    for v in a.drill_variants:
        try:
            if PD.parse_variant(v)[0] not in PD.ALL:
                ap.error(f"不认识的 L5 做法 {v}")
        except ValueError as e:
            ap.error(str(e))
    a.lock_variants = [x for y in a.lock_variants for x in y.split(",") if x]
    bad = [v for v in a.lock_variants if v not in ("pw-click", "mouse-click", "front-pw", "front-mouse")]
    if bad:
        ap.error(f"不认识的 L7 做法 {bad}")
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    await Lab(a, cfg).run()


if __name__ == "__main__":
    asyncio.run(main())
