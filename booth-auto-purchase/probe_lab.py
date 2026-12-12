"""试验模式：一次跑完多项速度 / 稳定性试验，统一预热、随机顺序、分段重复，最后整理成一份报告。

    run.bat probe_lab --target-item <目标店铺里一件售罄的商品ID> --test-item <有货的便宜测试商品ID> --payment ucc
    run.bat probe_lab --target-item 123 --only L1 L3 L4            # 只跑其中几项（不需要测试商品的都是只读）
    run.bat probe_lab --target-item 123 --test-item 456 --only L7 --lock-reps 3   # 提交到 pixiv 支付页（不点确认）
    run.bat probe_lab --target-item 123 --test-item 456 --only L7 --lock-mode 3ds --lock-reps 2   # 真实走到 3D 验证页（要在 App 里取消）

试验项目（--only / --skip 选择，默认全部能跑的）：
  L1 监控接口延迟        目标店铺的售罄商品：店铺域名 JSON / booth.pm JSON / 带随机参数的 JSON / 店铺页内 fetch（只读）
  L2 新建连接的代价      结算 / 店铺 / pixiv 支付域名：复用连接 vs 每次新建连接（看保活、预热省多少）（只读）
  L3 浏览器往返基线      起跳页上：边缘缓存 / 穿透到服务器 / 目标店铺空购物车的确认页请求（只读，购物车非空时跳过这一项）
  L4 reCAPTCHA 令牌      新开起跳页的首个令牌、热令牌、闲置 15 秒后的令牌（只读）
  L5 加购 → 可以提交      测试商品：--drill-variants 里的做法（和 probe_drill 完全相同），每次结束移出购物车（不下单）；
                         spec-warm = 预算字段（不取确认页，加购一返回就可以提交），同时读一次确认页核对字段是否完全一致
  L6 准备阶段            新开目标店铺商品页、新开起跳页各要多久（决定开售前多早开始准备）（只读）
  L7 真实提交（可选）     测试商品，只在第 1 段跑，次数 = --lock-reps × 做法数：
                         --lock-mode page（默认）：提交订单 → pixiv 支付页按钮可点为止，不点确认（不触发 3D 验证、App 不会
                           收到请求），读页面上的金额核对，再点页面上的取消；比较 normal（现状）和 spec（预算字段）
                         --lock-mode 3ds：点确认进入 3D 验证（**每次都要在手机 App 里取消**；PayPal 取消后可能在同一笔订单上
                           再弹一次），比较点击方式 / 前台标签页
  L10 单段计时          测试商品：加购 / 读购物车 / 确认页 / 令牌 / coban 接口 / 移出，一段一段分开测（不重叠、不下单），
                         报告每段 P50 / P90 和按并行估算的关键路径（第 14 轮：看哪一段最值得优化）
  L8 连接空闲多久会断    结算 / 店铺 / pixiv 支付 / PayPal 四个域名：空闲 3~40 秒后第一个请求是否要新建连接（只读），
                         用来定保活间隔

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
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

import probe_drill as PD
from booth.checkout import (FAILED, LOCKED, NEED_COBAN, CheckoutResult, cart_verdict, fast_prepare, open_launchpad_page, pairs_diff,
                            recaptcha_token, run_checkout, spec_pairs, start_early_probes, step3_fields, warm_recaptcha,
                            early_hit_ok, set_premint)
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
            for k in range(2):        # 网络偶发卡住（实测出现过 30 秒打不开店铺页）：再试一次
                try:
                    await p.goto(url, wait_until="domcontentloaded", timeout=30000)
                    break
                except Exception as e:
                    if k:
                        raise
                    log(f"{self.id}：打开 {url[:60]} 失败（{repr(e)[:60]}）→ 再试一次", tag="lab")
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
        # httpx 默认空闲 5 秒就关掉连接（2026-12-08 第一次 L2 的 warm 一半其实是新连接，就是这个原因）
        return httpx.AsyncClient(timeout=10, headers={"User-Agent": self.lab.ua},
                                 limits=httpx.Limits(keepalive_expiry=120), **kw)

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
        self.first = round(w["first_token_ms"]) if isinstance(w.get("first_token_ms"), (int, float)) else None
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

    def pairs(self):
        """基线 = early-warm@30+90（现在的正式做法），其它每种做法都和它逐轮配对。"""
        vs = self.variants
        base = "early-warm@30+90" if "early-warm@30+90" in vs else vs[0]
        return [(base, v) for v in vs if v != base]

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
        self.template = self.xtemplate = None
        if any(v.startswith("spec") for v in self.variants):
            self.template = await capture_template(self.shop, self.lp, self.lab.cfg, t, self.csrf)
            if not self.template:
                log("L5：没取到确认页字段模板 → 这一段不跑 spec", tag="lab")
                self.variants = [v for v in self.variants if not v.startswith("spec")]
            else:
                (self.lab.out / "template-shape.json").write_text(
                    json.dumps(template_shape(self.template), ensure_ascii=False, indent=1), encoding="utf-8")
        if "spec-xitem" in self.variants:
            sp = self.lab.spec_item
            if not sp:
                self.variants.remove("spec-xitem")
            else:
                self.xtemplate = await capture_template(self.shop, self.lp, self.lab.cfg, sp, self.csrf)
                if not self.xtemplate:
                    log("L5：没取到另一件商品的字段模板 → 不跑 spec-xitem", tag="lab")
                    self.variants.remove("spec-xitem")

    async def trial(self, v):
        t = self.lab.test
        if self.cf >= 2:
            return {"ok": False, "skip": True, "err": "连续遇到 Cloudflare 验证，这一段不再加购"}
        try:
            if v.startswith("spec"):
                return await self.spec(v)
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
                "early_rank": r.get("early_rank"), "early_tries": r.get("early_tries"), "probes": r.get("probes"),
                "step3_tries": r.get("step3_tries"), "other_ready": r.get("other_ready"), "gain_max": r.get("gain_max"),
                "gain_max_tok": r.get("gain_max_tok"), "branches": r.get("branches"), "last_margin": r.get("last_margin"),
                "st3_seg": (r.get("st3") or {}).get("seg"), "last": r.get("last"), "err": r.get("err")}


    async def spec(self, v: str) -> dict:
        """预算字段提前提交（不下单）：令牌事先备好（正式流程里由起跳页滚动生成），加购一返回就用模板字段「可以提交」；
        同时照常提前取一次确认页（加购发出后 30ms），拿它核对模板字段是否和服务器这次给的完全一致。"""
        t, cfg = self.lab.test, self.lab.cfg
        await asyncio.gather(self.shop.evaluate(PD.PING), self.lp.evaluate(PD.PING))   # 和其它做法一样的保活
        await asyncio.sleep(0.5)
        tok = await recaptcha_token(self.lp)
        if not tok.get("ok"):
            return {"ok": False, "err": f"令牌失败 {tok.get('err')}"}
        t0 = time.perf_counter()
        add_task = asyncio.ensure_future(asyncio.wait_for(
            self.shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True}), 15))

        async def verify():
            await asyncio.wait({add_task}, timeout=0.03)      # 加购发出后 30ms，或加购一返回（先到者）
            p = await fast_prepare(self.lp, t["uuid"], cfg.payment_type, self.csrf, max_tries=1, token_mode="none")
            if not (p.get("ok") and p.get("pairs")):     # 太早（加购还没生效）：加购完成后再读一次
                await add_task
                p = await fast_prepare(self.lp, t["uuid"], cfg.payment_type, self.csrf, max_tries=2, token_mode="none")
            return p, time.perf_counter()
        ver = asyncio.ensure_future(verify())
        try:
            add = await add_task
        except Exception as e:
            ver.add_done_callback(lambda f: f.cancelled() or f.exception())
            return {"ok": False, "err": f"加购超时/失败 {e!r}"[:100]}
        t_add = time.perf_counter()
        if not (200 <= (add.get("status") or 0) < 400):
            ver.add_done_callback(lambda f: f.cancelled() or f.exception())
            return {"ok": False, "err": f"加购 {add.get('status')}"}
        if v == "spec-xitem":
            # 用同一家店另一件商品的确认页字段当模板：金额 = 模板金额 − 那件商品的价格 + 这件的价格（运费按同一家店相同算）
            sp = self.lab.spec_item
            tmpl = patch_amount(self.xtemplate, t["price"] - sp["price"])
        else:
            tmpl = self.template
        pairs = spec_pairs(tmpl, self.csrf, tok.get("token") or tok.get("t") or "")
        ready = (time.perf_counter() - t0) * 1000
        p, t_ver = await ver
        diff = pairs_diff(pairs, p.get("pairs"))
        return {"ms": ready, "ok": True, "result": "ready-spec", "add_done": round((t_add - t0) * 1000),
                "verify_at": round((t_ver - t0) * 1000), "spec_match": not diff, "spec_diff": diff[:8],
                "verify_amount": p.get("amount"), "spec_amount": next((int(x) for k, x in pairs
                                                                       if k == "amount_of_customer_payment"), None)}


def patch_amount(template: list, delta: int) -> list:
    out = []
    for k, v in template:
        if k == "amount_of_customer_payment":
            v = str(int(v) + delta)
        out.append([k, v])
    return out


SHAPE_SHOW = ("uuid", "order[payment_type]", "amount_of_customer_payment")


def template_shape(template: list) -> list:
    """确认页字段的结构：只记字段名（地址等个人信息不记值），少数非个人字段记值，供判断哪些字段随商品变化。"""
    return [[k, v if k in SHAPE_SHOW else f"<{len(v)} 字符>"] for k, v in template]


async def capture_template(shop, lp, cfg, t: dict, csrf) -> list | None:
    """加购一次、取确认页的订单字段当模板，再移出购物车（不下单）。"""
    try:
        r = await shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True})
        if not (200 <= (r.get("status") or 0) < 400):
            return None
        await asyncio.sleep(0.3)
        p = await fast_prepare(lp, t["uuid"], cfg.payment_type, csrf, max_tries=3, token_mode="none")
        return [[k, v] for k, v in p.get("pairs") or []] or None
    finally:
        try:
            await shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        except Exception:
            pass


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
    id, needs = "L7", "test"
    only_blocks = {1}
    timeout = 600.0
    gap = 2.0
    observer = None          # L9 用：在几个阶段读一次「别人眼里」的库存状态

    @property
    def page_mode(self) -> bool:
        return self.lab.args.lock_mode == "page"

    @property
    def coban(self) -> bool:
        return self.lab.cfg.payment_type == "pixivcoban"

    @property
    def title(self):
        if self.page_mode and self.coban:
            return "真实提交到 coban 付款页、等到「支払う」可点（测试商品，不点 = 不付款，付款单 15 分钟后自动失效）"
        if self.page_mode:
            return "真实提交到 pixiv 支付页（测试商品，不点确认 = 不触发 3D 验证、App 不会收到请求）"
        return "真实走到 3D 验证页：提交 → pixiv 确认 → 3D 验证页（测试商品，每次要在 App 里取消）"

    @property
    def unit(self):
        end = ("锁单（create 返回、跳 coban；之后付款不计时）" if self.coban else "pixiv 支付页按钮可点") \
            if self.page_mode else "3D 验证页"
        return f"ms（加购请求发出 → {end}，越小越好）"

    def default_variants(self):
        return list(self.lab.args.lock_variants)

    async def setup(self):
        self.max_rounds = self.lab.args.lock_reps
        t = self.lab.test
        self.shop = await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}")
        self.csrf = await self.shop.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
        await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        import bot as botmod
        self.bm = botmod
        self.pay = self.paypal = None
        try:                       # 和正式流程一样预热支付页资源 + PayPal 连接，并且一直保活（失败不影响试验）
            if self.coban:         # coban：和正式流程一样预开 coban 首页（缓存它的脚本、建好连接）
                self.pay = await self.open("https://coban.pixiv.net/")
                raise StopIteration
            self.pay = await self.open()
            await self.pay.goto("https://payment.pixiv.net/robots.txt", wait_until="domcontentloaded", timeout=15000)
            self.paypal = await self.open()
            await self.paypal.goto(botmod.PAYPAL_PREWARM_URL, wait_until="domcontentloaded", timeout=15000)
            await self.warm_tick()
        except StopIteration:
            pass
        except Exception as e:
            log(f"L7：预热支付页资源失败（不影响试验）{e!r}"[:120], tag="lab")
        self.template = None
        if any(v.startswith("spec") for v in self.variants):
            lp = await self.open(launchpad=True)
            await warm_recaptcha(lp)
            self.template = await capture_template(self.shop, lp, self.lab.cfg, t, self.csrf)
            if not self.template:
                log("L7：没取到确认页字段模板 → 不跑 spec", tag="lab")
                self.variants = [v for v in self.variants if not v.startswith("spec")]
        self.ka = asyncio.ensure_future(self.keepalive())

    async def warm_tick(self):
        jobs = []
        if self.coban:
            if self.pay and not self.pay.is_closed():
                jobs.append(self.pay.evaluate("() => fetch('/api/v1/users/me', {credentials: 'include', cache: 'no-store'})"
                                              ".then(r => r.status).catch(() => 0)"))
            await asyncio.gather(*jobs, return_exceptions=True)
            return
        if self.pay and not self.pay.is_closed():
            jobs.append(self.pay.evaluate(self.bm.JS_PAY_PREWARM, {"urls": self.bm.PAY_PREWARM_URLS,
                                                                    "frames": self.bm.PAY_PREWARM_FRAMES}))
        if self.paypal and not self.paypal.is_closed():
            jobs.append(self.paypal.evaluate(self.bm.JS_PAY_PREWARM, {"urls": self.bm.PAYPAL_PREWARM_URLS}))
        await asyncio.gather(*jobs, return_exceptions=True)

    async def keepalive(self):
        while True:
            await asyncio.sleep(self.lab.cfg.tab_keepalive_seconds)
            try:
                await asyncio.wait_for(asyncio.gather(self.warm_tick(), self.shop.evaluate(PD.PING),
                                                      return_exceptions=True), 9)
            except Exception:
                pass

    async def teardown(self):
        if getattr(self, "ka", None):
            self.ka.cancel()
        await super().teardown()

    async def warmup(self):
        await self.run(self.variants[0], live=False)      # 预热：走到「可以提交」为止，不下单

    async def trial(self, v):
        if self.page_mode and getattr(self.lab.args, "lock_yes", False):
            ans = ""                    # --lock-yes：page 模式不付款，不再逐笔询问（一键测试套件用）
        elif self.page_mode:
            ans = (await asyncio.to_thread(
                input, f"\n[L7] 即将真实提交一次订单（做法 {v}），停在{'coban 付款页不点「支払う」（不付款）' if self.coban else ' pixiv 支付页不点确认、App 不会收到请求'}。"
                       f"按回车开始，输入 s 跳过：")).strip().lower()
        else:
            ans = (await asyncio.to_thread(
                input, f"\n[L7] 即将真实下单一次（做法 {v}），会进入 3D 验证。按回车开始，输入 s 跳过：")).strip().lower()
        if ans == "s":
            return {"ok": False, "skip": True, "err": "你选择了跳过"}
        r = await self.run(v, live=True)
        if not self.page_mode:
            await asyncio.to_thread(input, "[L7] 请在手机 App 里取消 / 拒绝这次付款（PayPal 可能会再弹一次，"
                                           "同一笔订单，再取消一次即可），完成后按回车继续：")
        return r

    async def run(self, v: str, live: bool) -> dict:
        t, cfg = self.lab.test, self.lab.cfg
        lp = await self.open(launchpad=True)
        self.last_page = lp            # L9 归属实验要继续观察这个页面上的支付结果
        await warm_recaptcha(lp)
        if "front" in v:
            await lp.bring_to_front()
        old = (cfg.pay_click, cfg.auto_confirm_payment, cfg.auto_click_create, cfg.pay_no_click)
        cfg.pay_click = "mouse" if "mouse" in v or v.startswith("spec") else "pw"
        cfg.auto_confirm_payment = cfg.auto_click_create = True
        cfg.pay_no_click = self.page_mode
        # 做法名：基本做法 + 可选后缀。「-wrong」= 故意猜错金额（--spec-delta，默认 +100 円）；
        # 「specpipe@N」= 加购发出后 N ms 就提交（不等加购返回，第 19 轮）
        vb, _, vopt = v.partition("@")
        wrong = vb.endswith("-wrong")
        if wrong:
            vb = vb[:-len("-wrong")]
        pipe_ms = int(vopt or 0) if vb == "specpipe" else None
        spec = vb.startswith("spec")
        hedge = vb in ("spechedge", "spechedge2", "specpipe", "specfast2")
        hedge2 = vb in ("spechedge2", "specpipe", "specfast2")       # specfast2 = specfast + 第二页取确认页兜底（第 19 轮）
        tok = tok2 = None
        lp2 = None
        if hedge2:
            # 第 18 轮：第二个起跳页。确认页在这里取（不占提交页的主线程），猜错时也在这里马上提交，
            # 不用等第一页被退回、/cart 页加载完（第 18 轮实测这一段白白多了约 400ms）
            lp2 = await self.open(launchpad=True)
            await warm_recaptcha(lp2)
        if spec:
            tok = await recaptcha_token(lp)              # 正式流程里由起跳页事先滚动生成
            if not tok.get("ok"):
                return {"ok": False, "err": f"令牌失败 {tok.get('err')}"}
        if hedge:
            tok2 = await recaptcha_token(lp2 or lp)      # 猜错被退回时，普通路线提交用的第二个令牌（令牌只能用一次）
            if not tok2.get("ok"):
                return {"ok": False, "err": f"令牌失败 {tok2.get('err')}"}
        pm_age = None
        if vb == "premint":
            # 备用令牌：先生成令牌，等 --premint-age 秒（正式流程里令牌最多是 90 秒前生成的），再放进起跳页，
            # 走普通路线提交。到了 pixiv 支付页 = BOOTH 接受了这个提前生成的令牌（page 模式不点确认、不付款）。
            pt = await recaptcha_token(lp)
            if not pt.get("ok"):
                return {"ok": False, "err": f"令牌失败 {pt.get('err')}"}
            t_pm = time.perf_counter()
            await asyncio.sleep(self.lab.args.premint_age)
            await set_premint(lp, pt["token"])
            pm_age = time.perf_counter() - t_pm
        t_add0 = time.perf_counter()
        add_task = asyncio.ensure_future(self.shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True}))
        early = ver = None
        if spec and (not live or hedge):
            async def verify():
                await asyncio.wait({add_task}, timeout=0.03)   # 加购发出后 30ms，或加购一返回（先到者）
                vp = lp2 or lp
                p = await fast_prepare(vp, t["uuid"], cfg.payment_type, self.csrf, max_tries=1, token_mode="none")
                if not (p.get("ok") and p.get("pairs")):
                    await add_task
                    p = await fast_prepare(vp, t["uuid"], cfg.payment_type, self.csrf, max_tries=2, token_mode="none")
                return p, time.perf_counter()
            ver = asyncio.ensure_future(verify())
        sd = (getattr(self.lab.args, "spec_delta", 0) or (100 if wrong else 0)) if spec else 0
        pipe_t = None
        if pipe_ms is not None and live:
            # 流水线：不等加购返回，N ms 后就用模板提交。提交比加购先生效 → 服务器按空购物车核对金额 → 退回（不下单），
            # 再用第二页取到的确认页马上改提交
            async def piped():
                await asyncio.sleep(pipe_ms / 1000)
                return await self.run_spec(lp, live, tok.get("token") or "", delta=sd)
            pipe_t = asyncio.ensure_future(piped())
        elif cfg.early_confirm_ms and vb != "premint":
            early = start_early_probes(lp, t["uuid"], cfg.payment_type, self.csrf, cfg.early_confirm_ms, add_task,
                                       accept=lambda q: early_hit_ok(q, t["price"], cfg))
        try:
            r = await add_task
        except Exception as e:
            if pipe_t:
                await asyncio.wait({pipe_t}, timeout=15)      # 已经发出的流水线提交：等它结束（购物车是空的 → 会被退回）
            return {"ok": False, "err": f"加购失败 {e!r}"[:100]}
        t_add = time.perf_counter()
        if not (200 <= (r.get("status") or 0) < 400):
            if pipe_t:
                await asyncio.wait({pipe_t}, timeout=15)
            return {"ok": False, "err": f"加购 {r.get('status')}"}
        obs: dict = {}
        if live and self.observer:            # L9：加购之后、提交之前，看别人眼里还有没有货
            obs["加购后（未提交）"] = await self.observer()

        async def pre_create():
            ens = await self.shop.evaluate(JS_CART_ENSURE, {"expected": {str(t["vid"]): 1}})
            return cart_verdict(ens, {str(t["vid"]): 1})
        out: dict = {"add_done": round((t_add - t_add0) * 1000)}
        try:
            if spec and live:
                # 第 16 轮：BOOTH 会核对金额（第 7 轮实测：金额不对 → 退回购物车，不下单、不付款），所以不用再先取确认页核对：
                # 加购完成（spec：再核对一次购物车）就直接用模板提交 —— 这才是预算字段路线真正的速度。
                # specfast = 连购物车核对也跳过（数量 / 商品不对时金额也会对不上，被服务器退回；只有「同价的另一个购买项」防不住）。
                if vb not in ("specfast", "specpipe", "specfast2"):
                    cv = await pre_create()
                    out["cart_verify_at"] = round((time.perf_counter() - t_add0) * 1000)
                    if not (cv.startswith("ok") or cv.startswith("refresh")):
                        await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
                        return {**out, "ok": False, "err": f"购物车核对不通过（{cv}），没有提交"}
                if hedge2:
                    guess_amt = next((int(x) for k, x in self.template if k == "amount_of_customer_payment"), 0) + sd
                    spec_t = pipe_t or asyncio.ensure_future(self.run_spec(lp, live, tok.get("token") or "", delta=sd))
                    await asyncio.wait({spec_t, ver}, return_when=asyncio.FIRST_COMPLETED)
                    if ver.done() and not spec_t.done() and not ver.exception():
                        p, t_ver = ver.result()
                        out["verify_at"] = round((t_ver - t_add0) * 1000)
                        if p.get("ok") and p.get("pairs") and p.get("action") and p.get("amount") not in (None, guess_amt):
                            # 确认页先到、金额和猜的不一样 → 第一笔一定会被退回（服务器核对金额），不等它：马上在第二页提交
                            out["guess"], out["guess_delta"] = "错（确认页先到，马上改提交）", sd
                            res = await self.submit_pairs(lp2, p["action"], p["pairs"], tok2.get("token") or "")
                            out["recover_sent_at"] = round((res.t0 - t_add0) * 1000)
                            try:
                                r1 = await asyncio.wait_for(spec_t, 15)
                            except Exception:
                                r1 = None
                            out["bounce_at"] = round((time.perf_counter() - t_add0) * 1000)
                            if r1 is not None and r1.status != FAILED and \
                                    not urlparse(lp.url).path.rstrip("/").endswith("/cart"):
                                out["double"] = True     # 理论上不会发生（金额不对服务器必退回）；万一发生要马上知道
                                log(f"⚠⚠ spechedge2：第一笔（猜的金额）没有被退回（{r1.status} {lp.url[:60]}），"
                                    "可能下了两笔订单！请到 BOOTH 订单列表检查", tag="lab")
                            lp, lp2 = lp2, lp            # 后面的 coban 核对 / 清理都在提交成功的那一页上
                            hedge = False                # 已经处理完，下面不再按「退回」处理
                            res_done = res
                        else:
                            res_done = None
                    else:
                        res_done = None
                    res = res_done or await spec_t
                else:
                    res = await self.run_spec(lp, live, tok.get("token") or "", delta=sd)
                t_spec_end = time.perf_counter()
                u1 = urlparse(lp.url)
                bounced1 = u1.netloc.endswith("booth.pm") and u1.path.rstrip("/").endswith("/cart")
                if pipe_ms is not None and hedge and not bounced1 and res.status == FAILED and \
                        not u1.netloc.endswith("pixiv.net"):
                    bounced1 = True            # 流水线：服务器明确没成交（不在 coban、不是结果未知）→ 一样改提交
                if hedge:
                    out["guess"] = ("对" if not bounced1 else "错（被退回）") if pipe_ms is None else \
                        ("对（提交时加购已生效）" if not bounced1 else "被退回（提交比加购先到）")
                    out["guess_delta"] = sd
                    if bounced1:
                        # 猜错：确认页早就在并行取了 → 用它的字段 + 第二个令牌马上走普通提交
                        out["bounce_at"] = round((t_spec_end - t_add0) * 1000)
                        p, t_ver = await ver
                        if not (p.get("ok") and p.get("pairs")) and lp2 is None:
                            # 第 19 轮实测：spechedge 在提交页上取确认页，页面正被退回 → 「Execution context was destroyed」。
                            # 等 /cart 页加载完再取一次（spechedge2 / specfast2 在第二页取，不受影响）
                            try:
                                await lp.wait_for_load_state("domcontentloaded", timeout=5000)
                            except Exception:
                                pass
                            p = await fast_prepare(lp, t["uuid"], cfg.payment_type, self.csrf, max_tries=2,
                                                   token_mode="none")
                            t_ver = time.perf_counter()
                        out["verify_at"] = round((t_ver - t_add0) * 1000)
                        if not (p.get("ok") and p.get("pairs") and p.get("action")):
                            await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
                            return {**out, "ok": False, "err": f"猜错后确认页没取到 {p.get('err')}"}
                        res = await self.submit_pairs(lp2 or lp, p["action"], p["pairs"], tok2.get("token") or "")
                        out["recover_sent_at"] = round((res.t0 - t_add0) * 1000)
                        if lp2 is not None:
                            lp, lp2 = lp2, lp
                    elif ver is not None:
                        ver.cancel()
                elif ver is not None:
                    ver.cancel()
            elif spec:
                # 不真实提交时：核对模板字段和这次的确认页是否一致（含金额），只记录
                p, t_ver = await ver
                diff = pairs_diff(spec_pairs(self.template, self.csrf, ""), p.get("pairs"))
                spec_amt = next((int(x) for k, x in self.template if k == "amount_of_customer_payment"), None)
                out.update(spec_match=not diff, spec_diff=diff[:8], verify_at=round((t_ver - t_add0) * 1000),
                           verify_amount=p.get("amount"))
                if diff or (spec_amt is not None and p.get("amount") != spec_amt):
                    if live:
                        await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
                    return {**out, "ok": False, "err": f"模板和这次的确认页不一致 {diff[:5]}，没有提交"}
                res = await self.run_spec(lp, live, tok.get("token") or "")
            else:
                res = await run_checkout(lp, t["uuid"], cfg, tag="lab", route="direct_step3",
                                         expected_total=t["price"], pre_create=pre_create,
                                         stop_before_create=not live, token=self.csrf, early=early)
        finally:
            cfg.pay_click, cfg.auto_confirm_payment, cfg.auto_click_create, cfg.pay_no_click = old
            if not live:
                await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
        T = res.timings or {}
        coban_info = None
        if live and self.page_mode and res.status == NEED_COBAN:
            # coban：第 16 轮实测 —— create 返回（跳 coban）时订单已经生成、库存已经是 0（未付款也占住，15 分钟后自动取消）
            # → 比赛终点是 create_commit。之后只为核对金额等一下「支払う」（不点），不计入成绩
            from probe_amount import wait_ready
            from booth.checkout import coban_usage_info, coban_verdict
            if await wait_ready(lp, 20):
                T["pay_ready"] = round((time.perf_counter() - (res.t0 or t_add0)) * 1000)
            coban_info = await coban_usage_info(lp)
            cv, cmsg = coban_verdict(coban_info, res.amount)
            res.pay_info = {"amounts": [coban_info.get("amount")], "verdict": cv, "ctx": [coban_info.get("ctx") or ""]}
        off = ((res.t0 or t_add0) - t_add0) * 1000
        if pm_age is not None:          # 令牌年龄算到「提交发出」那一刻
            sent = T.get("create_sent")
            out.update(premint_age=round(pm_age + ((off + sent) / 1000 if sent is not None else 0), 1),
                       premint_used=bool(T.get("fast_tok_premint")))        # run_checkout 的计时起点相对「加购发出」

        def at(k):
            return None if T.get(k) is None else round(T[k] + off)
        seg = {}
        pts = [("加购发出", 0), ("提交发出", at("create_sent")),
               ("锁单（create 返回、跳 coban）" if coban_info is not None else "pixiv 页开始返回", at("create_commit")),
               ("按钮可点", at("pay_ready")), ("点击发出", at("pay_click")), ("3D 验证页", at("pay_locked"))]
        prev = None
        for name, x in pts:
            if x is None:
                continue
            if prev is not None:
                seg[f"→{name}"] = x - prev[1]
            prev = (name, x)
        coban_lock = self.coban and res.status == NEED_COBAN
        end = at("create_commit") if coban_lock else at("pay_ready") if self.page_mode else at("pay_locked")
        info = res.pay_info or {}
        u_now = urlparse(lp.url) if not lp.is_closed() else None
        if spec and live and u_now and u_now.netloc.endswith("booth.pm") and u_now.path.rstrip("/").endswith("/cart"):
            out["bounced"] = True          # 模板金额不对：被退回购物车（没有订单）；这次白费的时间
            out["bounce_cost"] = at("create_commit")
            try:
                await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
            except Exception:
                pass
        out.update(seg=seg, status=res.status, detail=res.detail[:160], early=T.get("early"),
                   amount=res.amount, pay_amounts=info.get("amounts"), pay_verdict=info.get("verdict"),
                   pay_ctx=(info.get("ctx") or [])[:4], pay_cancel=info.get("cancel"))
        ok = (res.status == LOCKED) if live and not self.page_mode else (end is not None) if live else True
        out.update(ms=end if live else None, ok=ok)
        # 提交前的并行步骤谁最后完成（购物车核对 / 确认页数据），最后一步比另一步晚多久
        cc, fp = at("cart_check_wait"), at("fast_prepare")
        if cc is not None and fp is not None:
            out["pre_last"] = "购物车核对" if cc > fp else "确认页数据"
            out["pre_margin"] = abs(cc - fp)
        out["create_call"] = at("create_call")
        # 第 19 轮：每段的绝对时刻（相对加购发出），报告里按做法汇总；发起延迟 = 程序叫浏览器提交 → 请求真正发出
        out["sent_at"], out["lock_at"] = at("create_sent"), at("create_commit")
        if out["sent_at"] is not None and out["create_call"] is not None:
            out["submit_lag"] = out["sent_at"] - out["create_call"]
        if live and self.observer:
            stage = "pixiv 支付页（已提交、未点确认）" if self.page_mode else "3D 验证页（已点确认、未在 App 里确认）"
            obs[stage] = await self.observer()
        log(f"L7 {v}: {res.status} {seg} 金额核对 {info.get('verdict')} {info.get('amounts')}"
            + (f" 核对字段 {'一致 ✔' if out.get('spec_match') else '不一致 ✘ ' + str(out.get('spec_diff'))}"
               if "spec_match" in out else "")
            + (f" 猜金额{out.get('guess')}" if out.get("guess") else ""), tag="lab")
        if live and self.page_mode and coban_info is not None:
            try:
                await lp.goto("https://coban.pixiv.net/", wait_until="domcontentloaded", timeout=20000)
            except Exception:
                pass
            out["cancel"] = "coban 付款单没有付款（标签页已带回 coban 首页），15 分钟后自动失效"
        elif live and self.page_mode and out.get("bounced"):
            out["cancel"] = "金额不对被退回购物车：没有订单（测试商品已移出购物车）"
        elif live and self.page_mode:
            out["cancel"] = await self.cancel_order(lp, info)
            if self.observer:
                obs["取消后"] = await self.observer(until_avail=True)
        if obs:
            out["obs"] = obs
        return out

    async def submit_pairs(self, lp, action: str, pairs: list, token: str) -> CheckoutResult:
        """用确认页取到的字段 + 令牌提交（spechedge 猜错之后的普通提交）。"""
        from booth.checkout import _submit_create_flag, make_marker
        T: dict = {}
        t0 = time.perf_counter()
        pp = [[k, x] for k, x in pairs if k != "g-recaptcha-response"] + [["g-recaptcha-response", token]]
        amount = next((int(x) for k, x in pp if k == "amount_of_customer_payment"), None)
        res = await _submit_create_flag(lp, self.lab.cfg, T, make_marker(T, t0), action, pp, amount, "hedge-create-timeout")
        res.t0 = t0
        return res

    async def run_spec(self, lp, live: bool, token: str, delta: int = 0) -> CheckoutResult:
        """用模板字段（换上新的 CSRF / 令牌）提交；只在 page 模式（不点确认）下真实提交。
        delta：故意把模板金额改这么多（测「猜错运费」：BOOTH 会退回购物车，不下单）。"""
        from booth.checkout import _submit_create_flag, make_marker
        cfg = self.lab.cfg
        T: dict = {}
        t0 = time.perf_counter()
        mark = make_marker(T, t0)
        pairs = spec_pairs(self.template, self.csrf, token)
        if delta:
            pairs = [[k, str(int(x) + delta) if k == "amount_of_customer_payment" else x] for k, x in pairs]
        amount = next((int(x) for k, x in pairs if k == "amount_of_customer_payment"), None)
        if not live:
            return CheckoutResult("READY_TO_CONFIRM", lp.url, "dry-run（预算字段）", T, amount, t0=t0)
        action = "https://checkout.booth.pm/checkout/create"
        res = await _submit_create_flag(lp, cfg, T, mark, action, pairs, amount, "spec-create-timeout")
        res.t0 = t0
        return res

    async def cancel_order(self, page, info: dict) -> str:
        """page 模式：试着点 pixiv 支付页上的「取消 / 返回」，让这笔没付款的订单作废并回到 BOOTH。"""
        from booth.checkout import PIXIV_CARD_CONFIRM
        if PIXIV_CARD_CONFIRM not in page.url:
            return "不在 pixiv 支付页"
        for c in info.get("cancel") or []:
            try:
                loc = page.get_by_text(c["text"], exact=True).first
                async with page.expect_navigation(wait_until="commit", timeout=15000):
                    await loc.click(timeout=5000)
                await asyncio.sleep(1.5)
                host = page.url.split("/")[2] if "://" in page.url else page.url
                log(f"L7：点了 pixiv 支付页上的「{c['text']}」→ {host}", tag="lab")
                return f"点了「{c['text']}」→ {host}"
            except Exception as e:
                log(f"L7：点「{c.get('text')}」失败 {repr(e)[:120]}", tag="lab")
        log("L7：pixiv 支付页上没找到能用的取消链接：这笔订单没有付款，请到 BOOTH 的订单列表确认它会自动作废"
            "（或手动取消）", tag="lab")
        return "没找到取消链接"


class L8Idle(Exp):
    id, title = "L8", "浏览器连接空闲多久会被断开（只读）"
    unit = "ms（空闲后第一个请求的总耗时；新建连接会多约 200ms）"
    max_rounds = 2
    gap = 0.5
    timeout = 120.0
    KA_JS = ("() => fetch('/robots.txt?ka=' + Date.now(), {cache: 'no-store', credentials: 'include'})"
             ".then(r => r.status).catch(() => 0)")

    def default_variants(self):
        # idle-G：空闲 G 秒（期间不发任何请求）
        # ka-G：空闲 G 秒，但期间按正式流程的间隔（polling.tab_keepalive_interval）保活 → 相当于开售时的「第一次」
        # collide-G：空闲 G 秒后，保活请求和要测的请求同时发出 → 保活刚好撞上开抢时会不会拖慢
        return [f"idle-{g:g}" for g in self.lab.args.idle_gaps] + list(self.lab.args.idle_extra)

    def pairs(self):
        vs = self.variants
        out = []
        for v in vs:
            kind, g = v.split("-", 1)
            if kind in ("ka", "collide") and f"idle-{g}" in vs:
                out.append((f"idle-{g}", v))
        return out

    async def setup(self):
        t = self.lab.target
        import bot as botmod
        self.tabs = {"结算 checkout.booth.pm": await self.open(launchpad=True),
                     f"店铺 {t['sub']}.booth.pm": await self.open(f"https://{t['sub']}.booth.pm/items/{t['item']}"),
                     "pixiv 支付 payment.pixiv.net": await self.open("https://payment.pixiv.net/robots.txt"),
                     "PayPal www.paypal.com": await self.open(botmod.PAYPAL_PREWARM_URL)}

    async def warmup(self):
        await self.ping_all()

    async def ping_all(self) -> dict:
        names = list(self.tabs)
        rs = await asyncio.gather(*[self.tabs[n].evaluate(JS_TIMED, {"u": "/robots.txt"}) for n in names],
                                  return_exceptions=True)
        return {n: (r if isinstance(r, dict) else {"ok": False, "err": repr(r)[:60]}) for n, r in zip(names, rs)}

    async def trial(self, v):
        kind, gs = v.split("-", 1)
        g = float(gs)
        await self.ping_all()                 # 先用一次（建立/唤醒连接）
        if kind == "ka":
            iv = self.lab.cfg.tab_keepalive_seconds
            end = time.perf_counter() + g
            while True:                       # 和正式流程一样定时保活，最后一次保活到测量之间的空闲 < 间隔
                left = end - time.perf_counter()
                if left <= 0:
                    break
                await asyncio.sleep(min(iv, left))
                if end - time.perf_counter() > 0.05:
                    await asyncio.gather(*[p.evaluate(self.KA_JS) for p in self.tabs.values()], return_exceptions=True)
        else:
            await asyncio.sleep(g)            # 空闲 g 秒（不计入）
        kas: dict = {}
        if kind == "collide":
            names = list(self.tabs)
            ka = [asyncio.ensure_future(self.tabs[n].evaluate(JS_TIMED, {"u": "/robots.txt?ka=1"})) for n in names]
            rs = await self.ping_all()
            kr = await asyncio.gather(*ka, return_exceptions=True)
            kas = {n: (x if isinstance(x, dict) else {}) for n, x in zip(names, kr)}
        else:
            rs = await self.ping_all()
        # collide：连接已经断了时，是先发的保活请求新建了连接，测量请求排在这条正在建立的连接上（自己显示「复用」，
        # 但等的是同一次握手）。所以「连接断了」= 两个请求里任意一个新建了连接；shared = 测量请求搭了保活请求的握手
        hosts = {n: {"new": bool(r.get("newConn") or kas.get(n, {}).get("newConn")),
                     "shared": bool(kas.get(n, {}).get("newConn") and not r.get("newConn")),
                     "ms": round(r["total"]) if r.get("total") is not None else None,
                     "ok": bool(r.get("ok"))} for n, r in rs.items()}
        xs = [h["ms"] for h in hosts.values() if h["ms"] is not None]
        return {"ms": statistics.median(xs) if xs else None, "ok": bool(xs), "hosts": hosts}


class L9LockPoint(L7Lock):
    """库存在哪一步被占住：用你自己店铺里只有 1 个库存的商品，加购后、提交后（停在 pixiv 支付页）、
    （3ds 模式）点确认进入 3D 验证页后、取消后，各用不带登录的请求（= 其他买家看到的）读商品状态。
    其他买家看到「没货」的那一步，就是库存被占住的那一步。"""
    id = "L9"
    timeout = 900.0

    @property
    def title(self):
        return "库存在哪一步被占住（自己店铺里只有 1 个库存的测试商品）"

    unit = "ms（加购请求发出 → 停下的那一步；这一项看各阶段的库存状态，不看耗时）"

    def default_variants(self):
        return ["lockpoint"]

    def pairs(self):
        return []

    async def setup(self):
        await super().setup()
        self.max_rounds = self.lab.args.lockpoint_reps
        self.observer = self.observe

    async def warmup(self):
        pass                  # 不预热：避免多一次加购 / 移出

    async def stock(self) -> tuple[bool, str]:
        t = self.lab.test
        r = await self.lab.base.item(t["item"])
        d = r.get("data") or {}
        v = next((x for x in d.get("variations") or [] if x.get("id") == t["vid"]), {})
        return bool(pick_variations(d, [t["vid"]])), str(v.get("status") or r.get("status"))

    async def observe(self, until_avail: bool = False, dur: float = 1.5) -> dict:
        """隔 0.5 秒读几次（until_avail：一直读到有货为止，最多 90 秒）。"""
        t0 = time.perf_counter()
        seen = []
        while True:
            try:
                ok, st = await self.stock()
            except Exception as e:
                ok, st = None, f"读取失败 {repr(e)[:40]}"
            seen.append([round((time.perf_counter() - t0) * 1000), st])
            el = time.perf_counter() - t0
            if (until_avail and ok) or el > (90 if until_avail else dur):
                break
            await asyncio.sleep(0.5)
        return {"seen": seen, "avail_last": ok, "restored_ms": seen[-1][0] if until_avail and ok else None}

    async def trial(self, v):
        for _ in range(60):          # 上一次的订单可能还占着库存：等它恢复
            ok, st = await self.stock()
            if ok:
                break
            await asyncio.sleep(1.5)
        else:
            return {"ok": False, "err": f"测试商品现在不可购买（{st}），确认它有 1 个库存"}
        mode = "停在 pixiv 支付页、不点确认（App 不会收到请求）" if self.page_mode else "点确认进入 3D 验证（要在 App 里取消）"
        ans = (await asyncio.to_thread(
            input, f"\n[L9] 即将对你自己店铺的测试商品真实提交一次订单，{mode}；每一步都会读一次商品状态。"
                   f"按回车开始，输入 s 跳过：")).strip().lower()
        if ans == "s":
            return {"ok": False, "skip": True, "err": "你选择了跳过"}
        r = await self.run("normal", live=True)
        if not self.page_mode and r.get("status") == LOCKED and self.lab.args.lock_race:
            r["race"] = await self.race()
            return r
        if not self.page_mode and r.get("status") == LOCKED:
            await asyncio.to_thread(input, "[L9] 请在手机 App 里取消 / 拒绝这次付款（PayPal 可能会再弹一次，再取消一次即可），"
                                           "完成后按回车：")
            r.setdefault("obs", {})["App 里取消后"] = await self.observe(until_avail=True)
        return r

    async def race(self) -> dict:
        """归属实验（--lock-race）：你已经进了 3D 页但还没付款，这时库存被「别人」拿走（用卖家后台把库存改成 0 模拟），
        然后你再在 App 里确认付款——看 BOOTH 怎么处理后付款的这一方（作废回购物车？还是照样成交 = 超卖？）。
        最多是一笔 100 円的预授权；结果页和回调参数会记下来。之后请看银行 App 这笔是「待入账」还是已撤销。"""
        out: dict = {}
        await asyncio.to_thread(input, "[L9 归属] 先别在 App 里操作。现在到卖家后台把这件商品的库存改成 0 并保存"
                                       "（模拟别人先付完款买走），完成后按回车：")
        out["after_seller_zero"] = await self.observe()
        await asyncio.to_thread(input, "[L9 归属] 现在在手机 App 里【确认】付款（模拟你后付款）。确认完按回车，"
                                       "程序观察支付页 120 秒：")
        page = getattr(self, "last_page", None)
        seq, result, t0 = [], None, time.perf_counter()
        while page is not None and time.perf_counter() - t0 < 120:
            try:
                u = urlparse(page.url)
            except Exception:
                break
            hp = f"{u.netloc}{u.path[:50]}"
            if not seq or seq[-1][1] != hp:
                seq.append([round((time.perf_counter() - t0) * 1000), hp])
            if u.netloc == "checkout.booth.pm" and u.path.startswith("/checkout/callback"):
                result = (parse_qs(u.query).get("payment_result") or [""])[-1][:40]
            if u.netloc.endswith("booth.pm") and not u.path.startswith("/checkout/callback") and len(seq) > 1:
                break           # 回到了 BOOTH 的页面（购物车 / 订单完成）：有结论了
            await asyncio.sleep(0.5)
        out.update(seq=seq, result=result, final=seq[-1][1] if seq else None)
        out["verdict"] = race_verdict(out.get("final"), result)
        log(f"L9 归属实验：{out['verdict']}；经过的页面 {seq}；回调 payment_result={result}", tag="lab")
        await asyncio.to_thread(input, "[L9 归属] 实验结束。请把卖家后台的库存改回 1，然后按回车：")
        return out


def race_verdict(final: str | None, result: str | None) -> str:
    """归属实验的结论（只看最后停在哪个页面）。"""
    f = final or ""
    if "/cart" in f:
        return (f"后付款的一方被作废、回到购物车（回调 {result or '-'}）→ 谁先付完款归谁；"
                "请到银行 App 看这笔是自动撤销还是「待入账」后再退")
    if any(x in f for x in ("orders", "complete", "thank")):
        return "⚠ 库存已经是 0，后付款的一方仍然成交了（可能超卖）→ 请联系 BOOTH 客服确认这种情况怎么处理"
    return f"没看到明确结果（最后停在 {f or '?'}），请看浏览器和 BOOTH 购买记录"


def obs_had_none(o: dict) -> bool:
    """这一阶段有没有哪一次读到「不可购买」（读取失败不算）。"""
    return any(b not in ("addable_to_cart",) and not str(b).startswith("读取失败") for _, b in o.get("seen") or [])


def restore_note(o: dict, ever_none: bool) -> str:
    """取消后的说明：只有之前某个阶段真的读到过「没货」，才叫「恢复有货」。
    一直都有货（库存从没被占住）时写成「取消操作后首次查询仍有货」——第 3 轮 L9 就是这样，之前写成「恢复」会误导。"""
    ms = o.get("restored_ms")
    if ms is None:
        return ""
    seen = o.get("seen") or []
    first_ok = bool(seen) and seen[0][1] == "addable_to_cart"
    if not ever_none:
        return f"（取消操作后首次查询仍有货，+{seen[0][0] if seen else ms}ms；之前各阶段也一直有货 → 库存从没被占住，不是「恢复」）"
    if first_ok:
        return f"（取消操作后首次查询已经有货，+{ms}ms）"
    return f"（之前没货，取消后 {ms}ms 恢复有货）"


class L10Stages(Exp):
    """第 14 轮：每一段单独计时（一段做完、停 0.2 秒再做下一段，互不重叠），看清每一段本身要多久。
    正式流程里「确认页 ∥ 令牌 ∥ 读购物车」是并行的，所以关键路径 ≈ 加购 + max(确认页, 令牌, 读购物车) + 提交；
    这里分开测，是为了知道哪一段最值得优化（控制变量：同一个标签页、同一件商品、每轮同样的顺序和间隔）。"""
    id, title, needs = "L10", "单段计时：加购 / 读购物车 / 确认页 / 令牌 / coban 接口 / 移出，各段分开测（测试商品，不下单）", "test"
    unit = "ms（加购 + 确认页，两段相加；各段明细见下面）"
    gap = 1.0
    timeout = 60.0

    def default_variants(self):
        return ["seq"]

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
        self.coban = None
        if self.lab.cfg.payment_type == "pixivcoban":
            try:
                self.coban = await self.open("https://coban.pixiv.net/")
            except Exception as e:
                log(f"L10：coban 页打不开，不测 coban 接口 {e!r}"[:100], tag="lab")

    async def warmup(self):
        await self.trial("seq")

    async def trial(self, v):
        t, cfg = self.lab.test, self.lab.cfg
        st: dict = {}

        async def timed(name, coro):
            t0 = time.perf_counter()
            try:
                return await coro
            finally:
                st[name] = round((time.perf_counter() - t0) * 1000)
                await asyncio.sleep(0.2)
        added = False
        try:
            r = await timed("加购", self.shop.evaluate(JS_CART_ADD, {"vid": t["vid"], "manual": True}))
            if not (200 <= (r.get("status") or 0) < 400):
                return {"ok": False, "err": f"加购 {r.get('status')}", "stages": st}
            added = True
            ens = await timed("读购物车", self.shop.evaluate(JS_CART_ENSURE, {"expected": {str(t["vid"]): 1}}))
            p = await timed("确认页", fast_prepare(self.lp, t["uuid"], cfg.payment_type, self.csrf, max_tries=1,
                                                   token_mode="none"))
            tok = await timed("令牌", recaptcha_token(self.lp))
            if self.coban and not self.coban.is_closed():
                await timed("coban接口", self.coban.evaluate(
                    "() => fetch('/api/v1/users/me', {credentials: 'include', cache: 'no-store'})"
                    ".then(r => r.status).catch(() => 0)"))
            await timed("移出购物车", self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]}))
            added = False
        finally:
            if added:
                try:
                    await self.shop.evaluate(JS_CART_REMOVE, {"vid": t["vid"]})
                except Exception:
                    pass
        ok = bool(p.get("ok") and p.get("amount") is not None and tok.get("ok") and cart_verdict(ens, {str(t["vid"]): 1}) == "ok")
        return {"ms": st.get("加购", 0) + st.get("确认页", 0), "ok": ok, "stages": st, "amount": p.get("amount"),
                "err": None if ok else f"确认页 {p.get('err')} / 令牌 {tok.get('err')} / 购物车 {cart_verdict(ens, {str(t['vid']): 1})}"}


def stage_lines(ts: list[dict]) -> list[str]:
    """L10：每一段的 P50 / P90 / 最大，以及按正式流程（并行）估算的关键路径。"""
    by: dict = {}
    for t in ts:
        if t.get("ok"):
            for k, x in (t.get("stages") or {}).items():
                by.setdefault(k, []).append(x)
    if not by:
        return ["  （没有成功的轮次）"]
    out = ["  各段单独耗时（ms）：  段          P50    P90    最大   次数"]
    for k, xs in by.items():
        out.append(f"    {k:10} {round(statistics.median(xs)):>6} {round(PD.pct(xs, 0.9)):>6} {max(xs):>6} {len(xs):>6}")
    m = {k: statistics.median(xs) for k, xs in by.items()}
    par = max(m.get("确认页", 0), m.get("令牌", 0), m.get("读购物车", 0))
    slow = max(("确认页", "令牌", "读购物车"), key=lambda k: m.get(k, 0))
    out.append(f"  关键路径估算（正式流程三段并行）：加购 {round(m.get('加购', 0))} + 并行段里最慢的「{slow}」{round(par)}"
               f" = {round(m.get('加购', 0) + par)} ms，之后是提交（服务器约 700ms）和 coban 付款页（约 1s）")
    return out


ALL_EXPS = [L1Monitor, L2Conn, L3Rtt, L4Token, L5Drill, L6Prep, L7Lock, L8Idle, L9LockPoint, L10Stages]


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
            self.test = self.spec_item = None
            if a.test_item:
                td = await self.item_json(a.test_item)
                picks = pick_variations(td, [a.test_variation] if a.test_variation else [])
                if not picks:
                    log(f"测试商品 {a.test_item} 现在不可购买 → 不跑 L5 / L7", tag="lab")
                else:
                    self.test = {"item": a.test_item, "sub": td["shop"]["subdomain"], "uuid": td["shop"]["uuid"],
                                 "vid": picks[0]["id"], "price": int(picks[0].get("price") or 0)}

            if self.test and a.spec_item:
                sd = await self.item_json(a.spec_item)
                sp = pick_variations(sd, [])
                if sd["shop"]["subdomain"] != self.test["sub"]:
                    log(f"--spec-item {a.spec_item} 和测试商品不在同一家店 → 不跑 spec-xitem", tag="lab")
                elif not sp:
                    log(f"--spec-item {a.spec_item} 现在不可购买 → 不跑 spec-xitem", tag="lab")
                else:
                    self.spec_item = {"item": a.spec_item, "sub": sd["shop"]["subdomain"], "uuid": sd["shop"]["uuid"],
                                      "vid": sp[0]["id"], "price": int(sp[0].get("price") or 0)}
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
                log(f"没有可以跑的项目：--only {' '.join(a.only) or '(全部)'}；可选 {[c.id for c in ALL_EXPS]}。"
                    "L5 / L7 / L9 / L10 需要 --test-item（有货的测试商品），L7 还要 --lock-reps ≥ 1", tag="lab")
                return
            base_order = exps[:]
            self.rnd.shuffle(base_order)
            est = self.estimate(exps)
            log(f"共 {len(exps)} 项 × {a.blocks} 段，每段每项 {a.reps} 轮；预计约 {est / 60:.0f} 分钟"
                f"（不含 L7 等你操作的时间）。结果目录：{self.out}", tag="lab")
            if any(e.id == "L7" for e in exps):
                n7 = a.lock_reps * len(exps[[e.id for e in exps].index('L7')].variants)
                if a.lock_mode == "page":
                    if cfg.payment_type == "pixivcoban":
                        log(f"⚠ L7 会真实提交 {n7} 笔订单，停在 coban 付款页不点「支払う」（不付款），"
                            f"付款单 15 分钟后自动失效。第一笔之后请到 BOOTH 订单列表看一下有没有留下「未付款」的订单", tag="lab")
                    else:
                        log(f"⚠ L7 会真实提交 {n7} 笔订单，停在 pixiv 支付页不点确认（App 不会收到请求），"
                            f"程序会试着点页面上的取消；没付款的订单不会扣款", tag="lab")
                else:
                    log(f"⚠ L7 会真实下单 {n7} 次并进入 3D 验证，每次都要你在手机 App 里取消", tag="lab")
            if not a.yes and (await asyncio.to_thread(input, "开始？(Y/n) ")).strip().lower() == "n":
                return

            for b in range(1, a.blocks + 1):
                k = (b - 1) % len(base_order)
                order = base_order[k:] + base_order[:k]          # 轮换：每个项目轮流排在前面
                order = [e for e in order if not e.only_blocks or b in e.only_blocks]
                if not order:
                    continue                                  # 这一段没有要跑的项目（比如只跑 L7）：不空等
                log(f"===== 第 {b}/{a.blocks} 段：顺序 {' → '.join(e.id for e in order)} =====", tag="lab")
                for pos, e in enumerate(order, 1):
                    await self.run_exp(e, b, pos)
                    await asyncio.sleep(a.cooldown)
                if b < a.blocks and any(not e.only_blocks or (b + 1) in e.only_blocks for e in exps):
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
        per = {"L1": 0.6, "L2": 0.8, "L3": 0.8, "L4": 8.0, "L5": 6.0, "L6": 4.0, "L7": 30.0, "L8": 20.0, "L9": 60.0, "L10": 5.0}
        tot = 0.0
        for e in exps:
            blocks = len(e.only_blocks) if e.only_blocks else self.args.blocks
            rounds = (self.args.lock_reps if e.id == "L7" else self.args.lockpoint_reps if e.id == "L9"
                      else min(self.args.reps, e.max_rounds or self.args.reps))
            if e.id == "L8":       # 每次 = 空闲时长 + 两轮请求
                tot += blocks * rounds * sum(float(v.split("-", 1)[1]) + 1.5 for v in e.variants) + blocks * 15
                continue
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
        L.append(f"  {'做法':16} {'成功':>7} {'P50':>6} {'P95':>6} {'P95-P50':>8} {'去掉网络异常 P50':>14}  各段 P50            离群")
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
            es[v] = {"n": len(vt), "ok": len(ok), "p50": p50, "p95": p95, "tail": p95 - p50, "block_p50": bm,
                     "clean_p50": round(statistics.median(clean)) if clean else None, "outliers": _mad_out(xs),
                     "unstable": unstable}
            L.append(f"  {v:16} {len(ok):>3}/{len(vt):<3} {p50:>6} {p95:>6} {p95 - p50:>8} {es[v]['clean_p50'] or '-':>14}  "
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
            L += early_lines(ts)
            L += spec_lines(ts)
        if e.id in ("L7", "L9"):
            pl = [t for t in ts if t.get("pre_last")]
            if pl:
                cnt: dict = {}
                for t in pl:
                    cnt[t["pre_last"]] = cnt.get(t["pre_last"], 0) + 1
                L.append(f"  提交前最后完成的并行步骤：{cnt}，比另一步晚 中位 "
                         f"{round(statistics.median(t['pre_margin'] for t in pl))}ms")
            for t in ts:
                ever_none = False
                for stage, o in (t.get("obs") or {}).items():
                    seen = " ".join(f"+{a}ms:{b}" for a, b in o.get("seen") or [])
                    L.append(f"  [库存] {t['variant']} 轮{t.get('round')} {stage}：{'有货' if o.get('avail_last') else '没货'}"
                             + restore_note(o, ever_none) + f"  {seen}")
                    ever_none = ever_none or obs_had_none(o)
                rc = t.get("race")
                if rc:
                    z = rc.get("after_seller_zero") or {}
                    L.append(f"  [归属] 轮{t.get('round')} 卖家改成 0 后：{'有货' if z.get('avail_last') else '没货'}；"
                             f"再在 App 里确认付款 → {rc.get('verdict')}")
                    L.append(f"         经过的页面 {rc.get('seq')}")
        if e.id == "L7":
            for t in ts:
                if t.get("premint_age") is not None:
                    acc = (t.get("ok") or t.get("status") == NEED_COBAN) and t.get("premint_used")
                    where = "coban 付款页 = 已锁单" if t.get("status") == NEED_COBAN else "pixiv 支付页"
                    L.append(f"  [备用令牌] 段{t.get('block')} 轮{t.get('round')}：令牌生成约 {t['premint_age']} 秒后提交 → "
                             + (f"BOOTH 接受（到了{where}）✔" if acc else
                                "没用上备用令牌（页面里没取到）" if not t.get("premint_used") else
                                f"没到 pixiv 支付页：{t.get('status')} {str(t.get('detail') or t.get('err') or '')[:80]}"))
            for t in ts:
                L.append(f"  {t['variant']} 段{t.get('block')} 轮{t.get('round')}：{t.get('status')} {t.get('seg')}"
                         + (f"  ⚠ 金额不对被退回购物车（没有订单），白费 {t.get('bounce_cost')}ms" if t.get("bounced") else "")
                         + (f"  猜金额{t.get('guess')}（故意偏 {t.get('guess_delta')} 円）" if t.get("guess") else "")
                         + (f"：加购后 {t.get('bounce_at')}ms 被退回，确认页 {t.get('verify_at')}ms 已到，"
                            f"{t.get('recover_sent_at')}ms 改走普通提交" if t.get("bounce_at") else ""))
                L.append(f"      提交金额 {t.get('amount')}，{'coban' if t.get('status') == NEED_COBAN else 'pixiv'} 页金额 "
                         f"{t.get('pay_amounts')} → {t.get('pay_verdict')}"
                         f"  {t.get('pay_ctx') or ''}"
                         + (f"；预算字段核对 {'一致' if t.get('spec_match') else '不一致 ' + str(t.get('spec_diff'))}"
                            f"（核对结果在加购发出后 {t.get('verify_at')}ms 到）" if t.get("spec_match") is not None else "")
                         + (f"；取消：{t.get('cancel')}" if t.get("cancel") else ""))
            L += lock_seg_lines(ts)
            L += spec_lines(ts)
        if e.id == "L8":
            L += idle_lines(ts)
        if e.id == "L10":
            L += stage_lines(ts)
        summ["exps"][e.id] = {"variants": es, "pairs": pairs_out}
    L += ["", "===== 速度合集（P50 / P95，ms）====="]
    for eid, v, p50, p95, ok, n in collection:
        L.append(f"  {eid} {v:18} {p50:>6} / {p95:<6} 成功 {ok}/{n}")
    summ["collection"] = [dict(zip(("exp", "variant", "p50", "p95", "ok", "n"), c)) for c in collection]
    return L, summ


def early_lines(ts: list[dict]) -> list[str]:
    """L5：每种做法的确认页请求数、超时/退回，提前确认的命中情况，两种核对顺序在同一轮数据上的比较，
    以及「事先就有有效确认页数据」最多能省多少（gain_max = 可以提交 − 除确认页外都好了）。"""
    out = []
    for v in dict.fromkeys(t["variant"] for t in ts):
        vt = [t for t in ts if t["variant"] == v]
        if v.startswith("spec"):
            continue
        reqs = [(t.get("early_tries") or 0) + ((t.get("step3_tries") or 1) if t.get("early") != "hit" else 0)
                for t in vt if t.get("ok")]
        to = sum(t.get("result") == "timeout" for t in vt)
        line = (f"  {v}：确认页请求 平均 {statistics.mean(reqs):.2f} 个/轮" if reqs else f"  {v}：")
        line += f"，超时 {to}，失败 {sum(not t.get('ok') for t in vt)}"
        ev = [t for t in vt if t.get("early")]
        if ev:
            hits = [t for t in ev if t["early"] == "hit"]
            ranks: dict = {}
            for t in hits:
                ranks[t.get("early_hit_at")] = ranks.get(t.get("early_hit_at"), 0) + 1
            line += f"；提前确认命中 {len(hits)}/{len(ev)}（按时刻 {ranks}），退回正常取 {len(ev) - len(hits)} 次"
        gm = [t["gain_max"] for t in vt if t.get("ok") and isinstance(t.get("gain_max"), (int, float))]
        if gm:
            line += f"；预算字段最多还能省 P50 {round(statistics.median(gm))} / P95 {round(PD.pct(gm, 0.95))}ms（令牌事先备好）"
        gt = [t["gain_max_tok"] for t in vt if t.get("ok") and isinstance(t.get("gain_max_tok"), (int, float))]
        if gt:
            line += f"、P50 {round(statistics.median(gt))} / P95 {round(PD.pct(gt, 0.95))}ms（按令牌实际生成完的时刻）"
        out.append(line)
        la = [t for t in vt if t.get("ok") and t.get("last")]
        if la:
            cnt: dict = {}
            for t in la:
                cnt[t["last"]] = cnt.get(t["last"], 0) + 1
            mg = [t["last_margin"] for t in la if isinstance(t.get("last_margin"), (int, float))]
            out.append(f"    最后完成的并行步骤：{cnt}" + (f"，比倒数第二步晚 中位 {round(statistics.median(mg))} / "
                                                     f"P95 {round(PD.pct(mg, 0.95))}ms" if mg else ""))
    # 同一轮的试探记录：按发出顺序等 vs 按返回先后核对，各自会在什么时刻拿到能用的结果
    diffs, inval_first, multi = [], 0, 0
    for t in ts:
        ps = [p for p in (t.get("probes") or []) if isinstance(p.get("done"), (int, float))]
        if len(ps) < 2:
            continue
        multi += 1
        valid = [p for p in ps if p.get("valid")]
        if ps[0].get("ok") and not ps[0].get("valid"):
            inval_first += 1
        if not valid:
            continue
        by_sent = next(p for p in ps if p.get("valid"))
        sent_t = max(p["done"] for p in ps[:ps.index(by_sent) + 1])
        done_t = min(p["done"] for p in valid)
        diffs.append(sent_t - done_t)
    if multi:
        d = [x for x in diffs if x > 0]
        out.append(f"  核对顺序（同一轮数据换算）：发了 ≥2 个提前请求的 {multi} 轮里，按返回先后核对比按发出顺序等"
                   f"更早拿到结果 {len(d)} 轮" + (f"（中位早 {round(statistics.median(d))}ms，最多 {max(d)}ms）" if d else "")
                   + f"；第一个返回「有金额但对不上」的 {inval_first} 轮（旧做法会整轮判为没命中）")
    return out


def lock_seg_lines(ts: list) -> list:
    """L7 各做法的分段（P50，相对加购发出）+ 「不等任何东西」的理论下限（第 19 轮）。"""
    out = ["", "  L7 分段（P50，ms，相对加购发出）：加购返回 / 提交发出 / 发起延迟（叫浏览器提交 → 请求真正发出）/ create 本身 / 锁单"]
    by: dict = {}
    for t in ts:
        if t.get("ok") and t.get("lock_at") is not None:
            by.setdefault(t["variant"], []).append(t)
    med = lambda xs: round(statistics.median(xs)) if xs else None      # noqa: E731
    adds, creates = [], []
    for v, xs in by.items():
        a = [x["add_done"] for x in xs if x.get("add_done") is not None]
        snt = [x["sent_at"] for x in xs if x.get("sent_at") is not None]
        lag = [x["submit_lag"] for x in xs if x.get("submit_lag") is not None]
        cr = [x["lock_at"] - x["sent_at"] for x in xs if x.get("sent_at") is not None]
        adds += a
        creates += cr
        out.append(f"    {v:20} {med(a)} / {med(snt)} / {med(lag)} / {med(cr)} / {med([x['lock_at'] for x in xs])}（{len(xs)} 次）")
    if adds and creates:
        lo = med(adds) + med(creates)
        out.append(f"  理论下限（加购返回就提交、没有任何额外等待）：加购 {med(adds)} + create {med(creates)} = {lo}ms；"
                   "再加上发现有货的时间（平均约 190ms）就是开售 → 锁单的下限")
    return out


def spec_lines(ts: list[dict]) -> list[str]:
    """预算字段提前提交：模板和服务器这次给的字段是否完全一致、核对结果多久到（每种做法分开）。"""
    out = []
    for v in dict.fromkeys(t["variant"] for t in ts if t.get("spec_match") is not None):
        sp = [t for t in ts if t["variant"] == v and t.get("spec_match") is not None]
        ok = sum(bool(t["spec_match"]) for t in sp)
        va = [t["verify_at"] for t in sp if isinstance(t.get("verify_at"), (int, float))]
        am = sum(t.get("verify_amount") == (t.get("spec_amount") or t.get("amount")) for t in sp)
        out.append(f"  预算字段 {v}：{len(sp)} 次里字段完全一致 {ok} 次、金额一致 {am} 次"
                   + (f"；核对用的确认页在加购发出后 P50 {round(statistics.median(va))} / P95 {round(PD.pct(va, 0.95))}ms 到"
                      if va else ""))
        bad = [t.get("spec_diff") for t in sp if not t["spec_match"]]
        if bad:
            out.append(f"    不一致的字段：{bad[:5]}")
    return out


def idle_lines(ts: list[dict]) -> list[str]:
    """L8：每个域名、每种情况，空闲后第一个请求新建连接的比例。"""
    hosts: dict = {}
    for t in ts:
        for h, r in (t.get("hosts") or {}).items():
            hosts.setdefault(h, {}).setdefault(t["variant"], []).append(r)
    if not hosts:
        return []
    kinds = {"idle": 0, "ka": 1, "collide": 2}
    cols = sorted({v for d in hosts.values() for v in d},
                  key=lambda v: (kinds.get(v.split("-")[0], 9), float(v.split("-", 1)[1])))
    name = {"idle": "空闲", "ka": "保活中空闲", "collide": "空闲后撞保活"}
    label = lambda v: f"{name.get(v.split('-')[0], v.split('-')[0])}{v.split('-', 1)[1]}s"   # noqa: E731
    out = ["  空闲后第一个请求：新建连接次数/总次数（耗时中位 ms）"]
    out.append("  " + "域名".ljust(30) + "".join(label(v).rjust(16) for v in cols))
    for h, d in hosts.items():
        cells = []
        for v in cols:
            rs = [r for r in d.get(v, []) if r.get("ok")]
            ms = [r["ms"] for r in rs if r.get("ms") is not None]
            cells.append((f"{sum(bool(r.get('new')) for r in rs)}/{len(rs)}" +
                          (f"({round(statistics.median(ms))})" if ms else "")).rjust(16))
        out.append("  " + h[:30].ljust(30) + "".join(cells))
    # 连接断开是随机发生的（同一时刻所有域名一起断 = 本机代理 / 网络重连），各组断开的次数不同会让中位数没法直接比。
    # 按「这一次连接还活着 / 已经断了」分开看耗时：
    out.append("  按连接是否还活着分开看（这一次所有域名的请求：耗时中位 ms，括号里是次数）：")
    for v in cols:
        vt = [t for t in ts if t["variant"] == v]
        alive, dead, shared = [], [], 0
        for t in vt:
            hs = [r for r in (t.get("hosts") or {}).values() if r.get("ok") and r.get("ms") is not None]
            if not hs:
                continue
            (dead if any(r.get("new") for r in hs) else alive).extend(r["ms"] for r in hs)
            shared += sum(bool(r.get("shared")) for r in hs)
        md = lambda xs: f"{round(statistics.median(xs))}({len(xs)})" if xs else "-"   # noqa: E731
        out.append(f"    {label(v):16} 活着 {md(alive):>10}   已断开 {md(dead):>10}"
                   + (f"   其中 {shared} 个测量请求搭了保活请求正在建立的连接（等同一次握手，不是两次）" if shared else ""))
    out.append("  → 保活间隔（polling.tab_keepalive_interval）要比「开始出现新建连接」的那个空闲时长短；"
               "「保活中空闲」全是 0 次新建 = 开售时的第一次和后面几次一样快；"
               "「空闲后撞保活」和同样空闲时长的「空闲」耗时差不多 = 保活撞上开抢不会拖慢")
    return out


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
                    default=["manual-warm", "early-warm@30+90", "early-warm@30+90/sent", "early-warm@30", "spec-warm"],
                    help="L5 做法：manual-warm / early-warm@30+90（现在的默认：按返回先后核对）/ early-warm@30+90/sent"
                         "（旧做法：按发出顺序等）/ early-warm@30（只提前一次）/ spec-warm（预算字段：加购一返回就可以提交，"
                         "同时读一次确认页核对字段，不下单）等")
    ap.add_argument("--spec-item", type=int, default=0,
                    help="L5 spec-xitem：同一家店里另一件有货的商品；用它的确认页字段（改金额）当测试商品的模板，"
                         "看「开售前用同店其它商品备好字段」行不行（给了就自动加上 spec-xitem）")
    ap.add_argument("--idle", type=float, default=25, help="L5 cold 做法的闲置秒数")
    ap.add_argument("--lock-reps", type=int, default=0, help="L7：每种做法几次（默认 0 = 不跑）")
    ap.add_argument("--lock-mode", choices=["page", "3ds"], default="page",
                    help="L7：page（默认）= 提交订单后停在 pixiv 支付页、不点确认（不触发 3D 验证，App 不会收到请求），"
                         "读页面金额并点页面上的取消；3ds = 点确认进入 3D 验证（每次要在 App 里取消）")
    ap.add_argument("--spec-delta", type=int, default=0,
                    help="L7 spec / spechedge / spechedge2：故意把模板金额改这么多円（测猜错运费；BOOTH 会退回购物车，不下单）")
    ap.add_argument("--lock-variants", nargs="+", default=None,
                    help="L7 做法。page 模式：normal（现状：提前取确认页 + 提交）/ spec（用模板字段，核对购物车后直接提交）"
                         " / specfast（连购物车核对也不等）/ spechedge（猜金额提交，同时取确认页，猜错被退回后改提交）"
                         " / spechedge2（同上，但确认页在第二个起跳页取，确认页一到发现金额不对就马上在第二页提交，不等退回）"
                         " / specfast2（不核对购物车、加购一返回就用猜的金额提交，同时在第二页取确认页，猜错马上改提交）"
                         " / 加「-wrong」= 故意猜错金额（spechedge-wrong / spechedge2-wrong / specfast2-wrong，默认 +100 円）"
                         " / specpipe@N（加购发出 N ms 后就提交，不等加购返回；被退回就马上改提交）"
                         " / premint（用 --premint-age 秒前生成的备用令牌提交，看 BOOTH 接不接受）；"
                         "3ds 模式：pw-click / mouse-click / front-pw / front-mouse")
    ap.add_argument("--premint-age", type=float, default=60.0,
                    help="L7 premint 做法：令牌生成后等几秒再提交（默认 60；正式流程里最多约 90）")
    ap.add_argument("--lock-race", action="store_true",
                    help="L9（配合 --lock-mode 3ds）：进 3D 后先在卖家后台把库存改成 0，再在 App 里确认付款，"
                         "看后付款的一方会不会被作废（回答「先进 3D、后付款，订单归谁」）")
    ap.add_argument("--lockpoint-reps", type=int, default=1,
                    help="L9：用自己店铺里 1 个库存的测试商品看库存在哪一步被占住，做几次（默认 1；--lock-mode 3ds 时会进 3D 验证）")
    ap.add_argument("--idle-gaps", nargs="+", type=float, default=[3, 8, 15, 25, 40],
                    help="L8：空闲几秒后再发请求（默认 3 8 15 25 40）")
    ap.add_argument("--idle-extra", nargs="*", default=["ka-40", "collide-3", "collide-40"],
                    help="L8 额外对照：ka-G = 空闲 G 秒但期间照常保活；collide-G = 空闲 G 秒后保活请求和测量请求同时发出"
                         "（默认 ka-40 collide-3 collide-40；不写 = 不跑）")
    ap.add_argument("--seed", type=int, default=None, help="随机顺序的种子（复现同样的顺序）")
    ap.add_argument("--yes", action="store_true", help="不询问，直接开始")
    ap.add_argument("--lock-yes", action="store_true",
                    help="L7 page 模式（不付款）不再每一笔都问「按回车开始」，一笔接一笔自动跑（3ds 模式仍然每笔都问）")
    a = ap.parse_args()
    a.only = [x.upper() for y in a.only for x in y.split(",") if x]
    a.skip = [x.upper() for y in a.skip for x in y.split(",") if x]
    a.drill_variants = [x for y in a.drill_variants for x in y.split(",") if x]
    if a.spec_item and "spec-xitem" not in a.drill_variants:
        a.drill_variants.append("spec-xitem")
    for v in a.drill_variants:
        if v.startswith("spec"):
            continue
        try:
            if PD.parse_variant(v)[0] not in PD.ALL:
                ap.error(f"不认识的 L5 做法 {v}")
        except ValueError as e:
            ap.error(str(e))
    for v in a.idle_extra:
        kind, _, g = v.partition("-")
        try:
            ok = kind in ("ka", "collide") and 0 < float(g) <= 300
        except ValueError:
            ok = False
        if not ok:
            ap.error(f"--idle-extra 写成 ka-秒数 或 collide-秒数，如 ka-40 collide-3：{v}")
    if a.lock_race and a.lock_mode != "3ds":
        ap.error("--lock-race 要配合 --lock-mode 3ds（要真的进 3D 页，再在 App 里确认付款）")
    if a.lock_variants is None:
        a.lock_variants = ["normal", "spec"] if a.lock_mode == "page" else ["pw-click", "mouse-click"]
    a.lock_variants = [x for y in a.lock_variants for x in y.split(",") if x]
    allowed = ("normal", "spec", "specfast", "spechedge", "spechedge2", "premint") if a.lock_mode == "page" else ("pw-click", "mouse-click", "front-pw", "front-mouse")

    def lock_ok(v: str) -> bool:
        if v in allowed:
            return True
        if a.lock_mode != "page":
            return False
        if v in ("spechedge-wrong", "spechedge2-wrong", "specfast2", "specfast2-wrong"):
            return True
        base, _, ms = v.partition("@")
        return base == "specpipe" and ms.isdigit() and int(ms) <= 400
    bad = [v for v in a.lock_variants if not lock_ok(v)]
    if bad:
        ap.error(f"L7 {a.lock_mode} 模式不认识的做法 {bad}（可选 {allowed}，以及 specfast2 / spechedge-wrong / spechedge2-wrong / specfast2-wrong / "
                 "specpipe@毫秒（0~400）；spec 只在 page 模式里跑，不会点确认）")
    cfg = load_config(a.config)
    if a.payment:
        cfg.payment_type = a.payment
    await Lab(a, cfg).run()


if __name__ == "__main__":
    asyncio.run(main())
