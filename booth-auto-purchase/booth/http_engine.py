"""不经过浏览器页面的 HTTP 引擎（httpx + HTTP/2 长连接）。

用途：监控、加入购物车、购物车检查、取确认页数据、提交订单。
浏览器只负责：生成 reCAPTCHA 令牌（官方脚本）、Cloudflare 验证兜底、支付确认等人工步骤。

- 登录状态：从你的 Chrome 导出 Cookie（同一个 BOOTH 会话），并使用 Chrome 的 User-Agent。
- 不做 TLS 指纹伪装。如果 Cloudflare 不接受 HTTP 客户端的请求，会返回 403 / cf-mitigated，
  这时自动退回浏览器路线。
- 下单后把最新 Cookie 写回浏览器，再在浏览器里打开支付页，保证两边会话一致。
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from urllib.parse import urlencode, urljoin, urlparse

import httpx

CHECKOUT = "https://checkout.booth.pm"


# ---------------------------------------------------------------------------- cookies

def _server_ms(r) -> float | None:
    """BOOTH（Rails）自己算的处理时间（响应头 x-runtime，秒）。总耗时减去它 ≈ 网络往返：用来分清慢在服务器还是慢在节点。"""
    try:
        return round(float(r.headers.get("x-runtime", "")) * 1000)
    except (TypeError, ValueError):
        return None


@dataclass
class _Ck:
    name: str
    value: str
    domain: str          # 不带前导点
    host_only: bool
    path: str = "/"
    secure: bool = True
    http_only: bool = False
    same_site: str = "Lax"
    expires: float = -1


class CookieStore:
    """简单、可控的 Cookie 存储：区分 host-only 和域 Cookie，避免同名 Cookie 串到其它子域名。"""

    def __init__(self) -> None:
        self.items: dict[tuple[str, bool, str, str], _Ck] = {}

    def load_playwright(self, cookies: list[dict]) -> None:
        for c in cookies:
            d = c.get("domain", "")
            ck = _Ck(c["name"], c["value"], d.lstrip("."), host_only=not d.startswith("."),
                     path=c.get("path") or "/", secure=bool(c.get("secure", True)),
                     http_only=bool(c.get("httpOnly")), same_site=c.get("sameSite") or "Lax",
                     expires=float(c.get("expires", -1) or -1))
            self.items[(ck.domain, ck.host_only, ck.path, ck.name)] = ck

    def header_for(self, url: str) -> str:
        u = urlparse(url)
        host, path = u.hostname or "", u.path or "/"
        out: dict[str, str] = {}
        for ck in sorted(self.items.values(), key=lambda c: -len(c.path)):
            if ck.host_only:
                if host != ck.domain:
                    continue
            elif not (host == ck.domain or host.endswith("." + ck.domain)):
                continue
            if not path.startswith(ck.path):
                continue
            if ck.expires not in (-1, 0) and ck.expires < time.time():
                continue
            out.setdefault(ck.name, ck.value)
        return "; ".join(f"{k}={v}" for k, v in out.items())

    def absorb(self, url: str, resp: httpx.Response) -> None:
        host = urlparse(url).hostname or ""
        for raw in resp.headers.get_list("set-cookie"):
            sc = SimpleCookie()
            try:
                sc.load(raw)
            except Exception:
                continue
            for name, m in sc.items():
                dom = (m["domain"] or "").lstrip(".")
                host_only = not dom
                dom = dom or host
                path = m["path"] or "/"
                key = (dom, host_only, path, name)
                if m["max-age"] == "0" or (m["expires"] and "1970" in m["expires"]):
                    self.items.pop(key, None)
                    continue
                self.items[key] = _Ck(name, m.value, dom, host_only, path, secure=bool(m["secure"]),
                                      http_only=bool(m["httponly"]),
                                      same_site=(m["samesite"] or "Lax").capitalize())

    def to_playwright(self) -> list[dict]:
        out = []
        for ck in self.items.values():
            c = {"name": ck.name, "value": ck.value, "path": ck.path, "secure": ck.secure,
                 "httpOnly": ck.http_only, "sameSite": ck.same_site if ck.same_site in ("Lax", "Strict", "None")
                 else "Lax"}
            if ck.host_only:
                c["url"] = f"https://{ck.domain}{ck.path}"
                c.pop("path")
            else:
                c["domain"] = "." + ck.domain
            if ck.expires not in (-1, 0):
                c["expires"] = ck.expires
            out.append(c)
        return out


# ---------------------------------------------------------------------------- 确认页解析

class _ConfirmParser(HTMLParser):
    """解析确认页上的订单表单（form.recaptcha-form），得到浏览器提交时会带的全部字段。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_form = False
        self.form_attrs: dict = {}
        self.pairs: list[tuple[str, str]] = []
        self.submit: tuple[str, str] | None = None
        self.csrf_meta = ""

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name") == "csrf-token":
            self.csrf_meta = a.get("content", "")
        if tag == "form" and "recaptcha-form" in a.get("class", "").split():
            self.in_form = True
            self.form_attrs = a
            return
        if not self.in_form or tag not in ("input", "button", "select", "textarea"):
            return
        name, typ = a.get("name"), a.get("type", "text" if tag == "input" else "submit").lower()
        if not name or "disabled" in a:
            return
        if typ in ("submit", "image"):
            if self.submit is None:
                self.submit = (name, a.get("value", ""))
            return
        if typ in ("button", "reset"):
            return
        if typ in ("checkbox", "radio") and "checked" not in a:
            return
        self.pairs.append((name, a.get("value", "on" if typ in ("checkbox", "radio") else "")))

    def handle_endtag(self, tag):
        if tag == "form" and self.in_form:
            self.in_form = False


def parse_confirm(html: str, base_url: str) -> dict:
    p = _ConfirmParser()
    p.feed(html)
    if not p.form_attrs:
        return {"ok": False}
    pairs = list(p.pairs)
    if p.submit:
        pairs.append(p.submit)
    amount = next((v for k, v in pairs if k == "amount_of_customer_payment"), None)
    return {"ok": True, "pairs": pairs, "action": urljoin(base_url, p.form_attrs.get("action", "/checkout/create")),
            "amount": int(amount) if amount and amount.isdigit() else None,
            "site_key": p.form_attrs.get("data-site-key"), "rc_action": p.form_attrs.get("data-action"),
            "csrf": p.csrf_meta}


# ---------------------------------------------------------------------------- engine

def _meta(html: str, name: str) -> str | None:
    m = re.search(r'<meta[^>]+name=["\']%s["\'][^>]*>' % re.escape(name), html)
    if not m:
        return None
    c = re.search(r'content=["\']([^"\']*)["\']', m.group(0))
    return c.group(1) if c else None


def _cf(resp: httpx.Response | None) -> str | None:
    if resp is None:
        return None
    if resp.headers.get("cf-mitigated"):
        return resp.headers.get("cf-mitigated")
    if resp.status_code in (403, 503) and "challenge-platform" in resp.text[:20000]:
        return "challenge"
    if "__cfwaitingroom" in resp.headers.get("set-cookie", "") and resp.status_code in (200, 202) \
            and "waiting room" in resp.text[:5000].lower():
        return "waitingroom"
    return None


def parse_trace(txt: str) -> dict:
    return dict(line.split("=", 1) for line in (txt or "").splitlines() if "=" in line)


class HttpEngine:
    def __init__(self, user_agent: str, accept_language: str = "ja,en-US;q=0.9,en;q=0.8",
                 cookies: list[dict] | None = None, proxy: str | None = None, transport=None):
        self.ua = user_agent
        self.last_used: dict[str, float] = {}     # host → 最近一次请求（keepalive 用）
        self.store = CookieStore()
        if cookies:
            self.store.load_playwright(cookies)
        self.proxy = proxy
        self._transport = transport
        self._headers = {"User-Agent": user_agent, "Accept-Language": accept_language}
        self.client = self._new_client(keepalive=60)
        # 监控专用的两条独立连接，轮流使用：一条连接卡住（丢包/节点断流时 HTTP/2 的所有请求会一起卡住）
        # 时另一条照常工作，卡住的那条单独重建。
        self.mon = [self._new_client(keepalive=20), self._new_client(keepalive=20)]
        self.resets = 0

    def _new_client(self, keepalive: float) -> httpx.AsyncClient:
        # retries=1：只在「建立连接」失败时重试（请求还没发出去，POST 也安全）
        # keepalive_expiry 不设太长：代理/NAT 会悄悄断开空闲连接，复用这种连接的第一个请求会一直卡到超时
        tr = self._transport or httpx.AsyncHTTPTransport(
            http2=True, retries=1, proxy=self.proxy,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20, keepalive_expiry=keepalive))
        return httpx.AsyncClient(transport=tr, follow_redirects=False, timeout=httpx.Timeout(10.0, connect=5.0),
                                 headers=self._headers)

    async def reset(self, lane: int | None = None) -> None:
        """重建连接（旧连接可能已被中间网络/节点悄悄断开，复用只会继续超时）。lane=None 时全部重建。"""
        olds = []
        if lane is None:
            olds = [self.client, *self.mon]
            self.client = self._new_client(keepalive=60)
            self.mon = [self._new_client(keepalive=20), self._new_client(keepalive=20)]
        else:
            olds = [self.mon[lane]]
            self.mon[lane] = self._new_client(keepalive=20)
        self.resets += 1
        for old in olds:
            if self._transport is not None:     # 测试用的模拟 transport 是共用的，不能关
                continue
            try:
                await asyncio.wait_for(old.aclose(), 2)
            except Exception:
                pass

    @classmethod
    async def from_browser(cls, ctx, page, proxy: str | None = None, transport=None) -> "HttpEngine":
        ua = await page.evaluate("() => navigator.userAgent")
        lang = await page.evaluate("() => (navigator.languages || []).join(',')") or "ja,en-US;q=0.9"
        cookies = await ctx.cookies(["https://booth.pm", "https://checkout.booth.pm", "https://accounts.booth.pm",
                                     "https://www.pixiv.net", "https://accounts.pixiv.net"])
        all_booth = [c for c in await ctx.cookies() if c.get("domain", "").lstrip(".").endswith("booth.pm")]
        seen = {(c["name"], c["domain"], c.get("path")) for c in cookies}
        cookies += [c for c in all_booth if (c["name"], c["domain"], c.get("path")) not in seen]
        return cls(ua, lang, cookies, proxy, transport)

    async def refresh_cookies(self, ctx) -> None:
        cookies = [c for c in await ctx.cookies() if c.get("domain", "").lstrip(".").endswith("booth.pm")]
        self.store.load_playwright(cookies)

    async def push_cookies(self, ctx) -> None:
        """把 HTTP 引擎里最新的 BOOTH Cookie 写回浏览器。"""
        try:
            await ctx.add_cookies(self.store.to_playwright())
        except Exception:
            # 个别 Cookie 格式不被接受时逐个写入
            for c in self.store.to_playwright():
                try:
                    await ctx.add_cookies([c])
                except Exception:
                    pass

    async def close(self) -> None:
        for c in (self.client, *self.mon):
            try:
                await c.aclose()
            except Exception:
                pass

    async def request(self, method: str, url: str, *, headers: dict | None = None, auth: bool = True,
                      client: httpx.AsyncClient | None = None, **kw) -> dict:
        h = dict(headers or {})
        ck = self.store.header_for(url) if auth else ""
        if ck:
            h["Cookie"] = ck
        t0 = time.perf_counter()
        try:
            r = await (client or self.client).request(method, url, headers=h, **kw)
        except Exception as e:
            return {"status": 0, "ms": (time.perf_counter() - t0) * 1000, "error": repr(e), "resp": None}
        ms = (time.perf_counter() - t0) * 1000
        if auth:
            self.store.absorb(url, r)
        self.last_used[urlparse(url).hostname or ""] = time.monotonic()
        return {"status": r.status_code, "ms": ms, "resp": r, "cf": _cf(r),
                "location": r.headers.get("location"), "http": r.http_version,
                "cache": r.headers.get("cf-cache-status"), "age": r.headers.get("age"),
                "date": r.headers.get("date"), "retry_after": r.headers.get("retry-after"),
                "server_ms": _server_ms(r)}

    # ---------------- 监控
    async def item(self, item_id: int, sub: str | None = None, timeout: float | None = None,
                   lane: int | None = None) -> dict:
        url = f"https://{sub}.booth.pm/items/{item_id}.json" if sub else f"https://booth.pm/ja/items/{item_id}.json"
        kw = {"timeout": timeout} if timeout else {}
        # 公开接口：不带登录 Cookie（不需要，也避免和浏览器的会话互相影响）
        r = await self.request("GET", url, headers={"Accept": "application/json", "Cache-Control": "no-cache"},
                               auth=False, client=self.mon[lane % 2] if lane is not None else None, **kw)
        data = None
        if r["status"] == 200:
            try:
                data = r["resp"].json()
            except Exception:
                data = None
        r["data"] = data
        return r

    async def trace(self) -> dict:
        """Cloudflare 的 /cdn-cgi/trace：返回这个客户端的出口 IP、所在地、协议（用来和浏览器对比）。"""
        r = await self.request("GET", "https://booth.pm/cdn-cgi/trace", auth=False, timeout=8.0)
        txt = r["resp"].text if r.get("resp") is not None and r["status"] == 200 else ""
        return parse_trace(txt) | {"status": r["status"], "error": r.get("error", "")}

    async def ping(self, url: str) -> dict:
        return await self.request("HEAD", url, headers={"Cache-Control": "no-cache"}, timeout=5.0)

    async def page_meta(self, url: str) -> dict:
        """GET 一个 HTML 页面，读取 CSRF 令牌和登录状态（店铺页 / 结算页都有这两个 meta）。"""
        r = await self.request("GET", url, headers={"Accept": "text/html,application/xhtml+xml"})
        html = r["resp"].text if r.get("resp") is not None else ""
        r["csrf"] = _meta(html, "csrf-token")
        r["signed_in"] = (_meta(html, "js_const_user_signed_in") or "").lower() == "true"
        return r

    # ---------------- 购物车
    def _form_headers(self, origin: str, referer: str) -> dict:
        return {"Origin": origin, "Referer": referer, "Accept": "text/html,application/xhtml+xml",
                "Content-Type": "application/x-www-form-urlencoded"}

    async def cart_add(self, sub: str, vid: int, csrf: str, item_id: int | None = None) -> dict:
        origin = f"https://{sub}.booth.pm"
        ref = f"{origin}/items/{item_id}" if item_id else f"{origin}/"
        r = await self.request("POST", f"{origin}/cart?added_to_cart=true&via=market",
                               headers=self._form_headers(origin, ref),
                               data={"_method": "patch", "cart_item[variation_id]": str(vid),
                                     "authenticity_token": csrf})
        # 成功时服务器返回 200（购物车页）或 302 到购物车
        r["ok"] = r["status"] in (200, 302) and not r.get("cf") and \
            not (r.get("location") or "").startswith(("https://accounts", "https://checkout.booth.pm/customers"))
        return r

    async def write_probe(self, sub: str, csrf: str) -> dict:
        """测试 Cloudflare 是否放行 HTTP 引擎的写请求：把一个不存在的购买项数量设为 0（不改变购物车）。"""
        origin = f"https://{sub}.booth.pm"
        return await self.request("PUT", f"{origin}/cart.json",
                                  headers={"Origin": origin, "Referer": f"{origin}/cart", "X-CSRF-Token": csrf,
                                           "Accept": "application/json", "Content-Type": "application/json"},
                                  json={"cart_item": {"variation_id": 0, "quantity": 0, "is_gift": False}})

    async def cart_items(self, sub: str) -> tuple[list[dict], dict]:
        r = await self.request("GET", f"https://{sub}.booth.pm/cart.json",
                               headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        items = []
        if r["status"] == 200:
            try:
                for c in r["resp"].json().get("carts", []):
                    if c.get("shop") and c["shop"].get("subdomain") not in (None, sub):
                        continue
                    for ci in c.get("cart_items", []):
                        v = ci.get("variation") or {}
                        items.append({"vid": v.get("id"), "qty": ci.get("quantity"), "name": v.get("full_name", "")})
            except Exception:
                pass
        return items, r

    async def cart_set(self, sub: str, vid: int, qty: int, csrf: str) -> int:
        origin = f"https://{sub}.booth.pm"
        r = await self.request("PUT", f"{origin}/cart.json",
                               headers={"Origin": origin, "Referer": f"{origin}/cart", "X-CSRF-Token": csrf,
                                        "Accept": "application/json", "Content-Type": "application/json"},
                               json={"cart_item": {"variation_id": vid, "quantity": qty, "is_gift": False}})
        return r["status"]

    async def cart_ensure(self, sub: str, expected: dict[str, int], csrf: str) -> dict:
        t0 = time.perf_counter()
        before, r0 = await self.cart_items(sub)
        if r0["status"] != 200:      # 读不到购物车 ≠ 购物车是空的：抛出，让调用方重试
            raise RuntimeError(f"读取购物车失败 status={r0['status']} {r0.get('error', '')[:60]}")
        fixes = [it for it in before if expected.get(str(it["vid"]), 0) != it["qty"]]
        statuses = await asyncio.gather(*[self.cart_set(sub, it["vid"], expected.get(str(it["vid"]), 0), csrf)
                                          for it in fixes]) if fixes else []
        after = before
        if fixes:
            after, r1 = await self.cart_items(sub)
            if r1["status"] != 200:
                raise RuntimeError(f"读取购物车失败 status={r1['status']}")
        clean = len(after) == len(expected) and all(expected.get(str(it["vid"]), 0) == it["qty"] for it in after)
        return {"before": before, "after": after, "changed": bool(fixes), "statuses": list(statuses),
                "clean": clean, "ms": (time.perf_counter() - t0) * 1000}

    # ---------------- 结算
    async def step3(self, uuid: str, payment_type: str, csrf: str) -> dict:
        r = await self.request("POST", f"{CHECKOUT}/checkout/step3",
                               headers=self._form_headers(CHECKOUT, f"{CHECKOUT}/checkout/step1?uuid={uuid}"),
                               data={"authenticity_token": csrf, "uuid": uuid, "order[payment_type]": payment_type})
        r["confirm"] = {"ok": False}
        if r["status"] == 200 and r["resp"] is not None:
            r["confirm"] = parse_confirm(r["resp"].text, f"{CHECKOUT}/checkout/step3")
        return r

    async def create(self, action: str, pairs: list[tuple[str, str]]) -> dict:
        return await self.request("POST", action, headers=self._form_headers(CHECKOUT, f"{CHECKOUT}/checkout/step3"),
                                  content=urlencode(pairs).encode())
