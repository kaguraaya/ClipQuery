"""BOOTH 自动下单工具的公共模块：配置、日志、通知、浏览器连接、页面内请求。

设计原则：
- 所有对 BOOTH 的请求都在用户自己的 Chrome（通过 CDP 连接）里发出，
  使用浏览器自身的 Cookie / Cloudflare 放行凭证 / reCAPTCHA，不伪造任何安全令牌。
- 遇到 Cloudflare 验证或 3D Secure 时，交给人处理并发通知，不尝试绕过。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

_t0 = time.perf_counter()


def log(msg: str, *, tag: str = "") -> None:
    now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"{now} [{tag or 'main'}] {msg}"
    print(line, flush=True)
    with open(LOG_DIR / f"run-{datetime.now():%Y%m%d}.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


# --------------------------------------------------------------------------- config

@dataclass
class ItemCfg:
    id: int
    variation_ids: list[int] = field(default_factory=list)  # 空 = 任意可购买规格
    label: str = ""


@dataclass
class Config:
    cdp_url: str
    items: list[ItemCfg]
    window_start: datetime | None
    window_end: datetime | None
    lead_seconds: float
    poll_interval: float
    idle_poll_interval: float
    payment_type: str
    route: str                     # standard / skip_step2 / direct_step3
    warmup_item: int               # 0 = 不预热
    max_extra_yen: int             # 最终金额允许比商品价高出多少（运费等）
    dry_run: bool
    auto_click_create: bool
    fast_create: bool              # 快速下单路线（需先用 probe_checkout.py --create --fast 真实验证）
    keepalive_seconds: float       # 保持连接的间隔
    discord_webhook: str
    telegram_bot_token: str
    telegram_chat_id: str
    raw: dict
    engine: str = "http"           # http = 监控/购物车/结算用 HTTP 长连接（浏览器只生成令牌和显示支付页）；browser = 全部在页面里
    max_rps: float = 6.0           # 所有商品合计每秒最多请求几次（用 probe_ratelimit.py 测出的安全值）
    poll_timeout: float = 3.0      # 单次轮询超时（秒）
    max_inflight: int = 3          # 每个商品同时在途的轮询请求上限（不等上一次返回就发下一次）
    time_sync: bool = True         # 启动时用 NTP 校准时间
    auto_confirm_payment: bool = True   # 银行卡：自动点击 pixiv 支付确认页上的按钮（之后的 3D 验证仍由你在手机上确认）
    config_path: str = ""


def _dt(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v))


SHARED_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "booth-bot"


def resolve_config(path: str | os.PathLike) -> Path:
    """当前目录没有 config.yaml 时，使用共享位置的（setup_windows.bat 会放在那里，换新版本也不用重新配置）。"""
    p = Path(path)
    if p.exists() or p.name != "config.yaml":
        return p
    shared = SHARED_DIR / "config.yaml"
    return shared if shared.exists() else p


def load_config(path: str | os.PathLike) -> Config:
    path = resolve_config(path)
    if not path.exists():
        raise SystemExit(f"找不到配置文件 {path}：请复制 config.example.yaml 为 config.yaml 并修改（或运行 setup_windows.bat）")
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    items = []
    for it in raw.get("items", []):
        if isinstance(it, (int, str)):
            items.append(ItemCfg(id=int(it)))
        else:
            vids = [int(x) for x in it.get("variation_ids", []) or []]
            label = str(it.get("label", ""))
            if str(it.get("buy", "first")).lower() == "all":
                # 每个购买项单独作为一个目标，各买 1 件；同店铺同时有货的会合并成一次结算
                if not vids:
                    raise SystemExit(f"商品 {it['id']} 设置了 buy: all，但没有填 variation_ids"
                                     f"（用 python list_variations.py {it['id']} 查看）")
                items += [ItemCfg(id=int(it["id"]), variation_ids=[v], label=f"{label}#{v}") for v in vids]
            else:
                items.append(ItemCfg(id=int(it["id"]), variation_ids=vids, label=label))
    w = raw.get("window", {}) or {}
    poll = raw.get("polling", {}) or {}
    co = raw.get("checkout", {}) or {}
    nt = raw.get("notify", {}) or {}
    return Config(
        cdp_url=raw.get("cdp_url", "http://127.0.0.1:9222"),
        items=items,
        window_start=_dt(w.get("start")),
        window_end=_dt(w.get("end")),
        lead_seconds=float(w.get("lead_seconds", 120)),
        poll_interval=max(0.2, float(poll.get("interval", 0.5))),
        idle_poll_interval=max(10.0, float(poll.get("idle_interval", 60))),
        payment_type=co.get("payment_type", "pixivcoban"),
        route=co.get("route") or ("skip_step2" if co.get("skip_step2") else "direct_step3"),
        warmup_item=int(raw.get("warmup_item") or 0),
        max_extra_yen=int(co.get("max_extra_yen", 3000)),
        dry_run=bool(raw.get("dry_run", True)),
        auto_click_create=bool(co.get("auto_click_create", True)),
        fast_create=bool(co.get("fast_create", True)),
        keepalive_seconds=max(3.0, float(poll.get("keepalive", 10))),
        engine=str(raw.get("engine", "http")).lower(),
        max_rps=min(20.0, max(0.5, float(poll.get("max_rps", 6)))),
        poll_timeout=max(1.0, float(poll.get("timeout", 3))),
        max_inflight=max(1, int(poll.get("max_inflight", 3))),
        time_sync=bool(raw.get("time_sync", True)),
        auto_confirm_payment=bool(co.get("auto_confirm_payment", True)),
        config_path=str(path),
        discord_webhook=nt.get("discord_webhook", "") or "",
        telegram_bot_token=nt.get("telegram_bot_token", "") or "",
        telegram_chat_id=str(nt.get("telegram_chat_id", "") or ""),
        raw=raw,
    )


# --------------------------------------------------------------------------- notify

async def notify(cfg: Config | None, msg: str) -> None:
    log(f"NOTIFY: {msg}", tag="notify")
    if cfg is None:
        return
    try:
        import httpx
        async with httpx.AsyncClient(timeout=5) as c:
            if cfg.discord_webhook:
                await c.post(cfg.discord_webhook, json={"content": msg[:1900]})
            if cfg.telegram_bot_token and cfg.telegram_chat_id:
                await c.post(f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage",
                             json={"chat_id": cfg.telegram_chat_id, "text": msg[:3900]})
    except Exception as e:  # 通知失败不能影响下单
        log(f"通知发送失败: {e!r}", tag="notify")


def beep() -> None:
    try:
        if os.name == "nt":
            import winsound
            for _ in range(3):
                winsound.Beep(1500, 250)
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- browser

async def connect(cdp_url: str):
    """连接到用户自己启动的 Chrome（带 --remote-debugging-port）。"""
    import httpx
    from playwright.async_api import async_playwright
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False) as c:
            (await c.get(cdp_url.rstrip("/") + "/json/version")).raise_for_status()
    except Exception:
        raise SystemExit(
            f"\n✘ 连接不到 Chrome 调试端口 {cdp_url}\n"
            "  请先双击 start_chrome_windows.bat 启动 Chrome（必须用这个脚本启动，普通方式打开的 Chrome 没有调试端口），\n"
            "  启动后保持窗口打开，再运行本程序。\n"
            "  如果脚本启动后仍然连不上：先完全关闭所有 Chrome 窗口（包括托盘里的后台进程）再重新运行脚本。")
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(cdp_url)
        if not browser.contexts:
            raise RuntimeError("Chrome 里没有可用的浏览器上下文，请确认 Chrome 已用调试端口启动并打开过窗口")
    except BaseException:
        await pw.stop()
        raise
    return pw, browser, browser.contexts[0]


async def snapshot(page, name: str) -> Path:
    """失败时保存当前页面 HTML，便于排查页面改版。"""
    p = LOG_DIR / f"{datetime.now():%H%M%S}-{name}.html"
    try:
        p.write_text(await page.content(), encoding="utf-8")
    except Exception as e:
        log(f"保存快照失败: {e!r}")
    return p


JS_FETCH_JSON = """
async (url) => {
  const t0 = performance.now();
  try {
    const r = await fetch(url, {credentials: 'include', cache: 'no-store',
                                headers: {'Accept': 'application/json'}});
    const text = await r.text();
    let data = null; try { data = JSON.parse(text); } catch (e) {}
    return {status: r.status, ms: performance.now() - t0, data,
            cf: r.headers.get('cf-mitigated'), date: r.headers.get('date'),
            snippet: data ? null : text.slice(0, 300)};
  } catch (e) {
    return {status: 0, ms: performance.now() - t0, error: String(e)};
  }
}
"""

# 在店铺子域名的页面里（同源）发起加入购物车请求。
# 参数与浏览器点击「加入购物车」按钮时提交的表单完全一致。
JS_CART_ADD = """
async ({vid}) => {
  const form = document.querySelector('form[action*="/cart"] input[name="authenticity_token"]');
  const meta = document.querySelector('meta[name="csrf-token"]');
  const token = (form && form.value) || (meta && meta.content);
  if (!token) return {status: -1, error: 'no csrf token on page'};
  const body = new URLSearchParams();
  body.set('_method', 'patch');
  body.set('cart_item[variation_id]', String(vid));
  body.set('authenticity_token', token);
  const t0 = performance.now();
  // 5 秒超时；网络错误（如 Failed to fetch）重试一次 —— 重复加购会被之后的购物车检查修正为 1 件
  const once = async () => {
    const ac = new AbortController(); const tm = setTimeout(() => ac.abort(), 5000);
    try {
      return await fetch('/cart?added_to_cart=true&via=market', {
        method: 'POST', body, credentials: 'include', redirect: 'follow', signal: ac.signal});
    } finally { clearTimeout(tm); }
  };
  let retried = false;
  for (;;) {
    try {
      const r = await once();
      return {status: r.status, ms: performance.now() - t0, retried,
              cf: r.headers.get('cf-mitigated'), url: r.url};
    } catch (e) {
      if (retried) return {status: 0, ms: performance.now() - t0, error: String(e), retried};
      retried = true;
    }
  }
}
"""

# 以真实表单提交的方式加入购物车（会发生页面跳转）。
# 用于 fetch 被 Cloudflare 拦下时：浏览器会显示验证页，由人完成后自动继续。
JS_CART_ADD_FORM = """
({vid}) => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const f = document.createElement('form');
  f.method = 'post'; f.action = '/cart?added_to_cart=true&via=market';
  for (const [k, v] of [['_method','patch'], ['cart_item[variation_id]', String(vid)],
                        ['authenticity_token', meta ? meta.content : '']]) {
    const i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i);
  }
  document.body.appendChild(f); f.submit();
}
"""

# 检查并修正当前店铺的购物车：只保留 expected 中的规格和数量，其余并发移除。
# 购物车按店铺分组，这里只看当前店铺（子域名）那一组，其它店铺不影响本次结算。
JS_CART_ENSURE = """
async ({expected}) => {
  const sub = location.hostname.split('.')[0];
  const meta = document.querySelector('meta[name="csrf-token"]');
  const hdr = {'Content-Type': 'application/json', 'Accept': 'application/json',
               'X-CSRF-Token': meta ? meta.content : ''};
  const get = async () => {
    const r = await fetch('/cart.json', {credentials: 'include', cache: 'no-store',
                                         headers: {'Accept': 'application/json'}});
    const j = await r.json();
    return (j.carts || []).filter(c => !c.shop || c.shop.subdomain === sub)
      .flatMap(c => (c.cart_items || []).map(ci => ({
        vid: ci.variation ? ci.variation.id : null, qty: ci.quantity,
        name: ci.variation ? ci.variation.full_name : ''})));
  };
  const t0 = performance.now();
  const before = await get();
  const fixes = before.filter(it => (expected[String(it.vid)] || 0) !== it.qty).map(it =>
    fetch('/cart.json', {method: 'PUT', credentials: 'include', headers: hdr,
      body: JSON.stringify({cart_item: {variation_id: it.vid,
                            quantity: expected[String(it.vid)] || 0, is_gift: false}})})
      .then(r => r.status));
  let after = before, statuses = [];
  if (fixes.length) { statuses = await Promise.all(fixes); after = await get(); }
  const want = Object.keys(expected);
  const clean = after.length === want.length &&
                after.every(it => (expected[String(it.vid)] || 0) === it.qty);
  return {before, after, changed: fixes.length > 0, statuses, clean, ms: performance.now() - t0};
}
"""

JS_CART_REMOVE = """
async ({vid}) => {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const r = await fetch('/cart.json', {method: 'PUT', credentials: 'include',
    headers: {'Content-Type': 'application/json', 'Accept': 'application/json',
              'X-CSRF-Token': meta ? meta.content : ''},
    body: JSON.stringify({cart_item: {variation_id: vid, quantity: 0, is_gift: false}})});
  return r.status;
}
"""


async def fetch_json(page, url: str) -> dict:
    return await page.evaluate(JS_FETCH_JSON, url)


def pick_variations(item_json: dict, wanted: list[int]) -> list[dict]:
    """返回当前可加入购物车的规格（按配置的优先级排序）。"""
    vs = [v for v in (item_json.get("variations") or []) if v.get("status") == "addable_to_cart"]
    if wanted:
        order = {vid: i for i, vid in enumerate(wanted)}
        vs = sorted([v for v in vs if v["id"] in order], key=lambda v: order[v["id"]])
    return vs


def is_cf_challenge_html(html: str) -> bool:
    return "challenge-platform" in html and ("cf-turnstile" in html or "chl_page" in html or "Just a moment" in html)


def fmt_ms(x: Any) -> str:
    try:
        return f"{float(x):.0f}ms"
    except Exception:
        return str(x)


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


async def sleep_until(ts: float) -> None:
    while True:
        d = ts - time.time()
        if d <= 0:
            return
        await asyncio.sleep(min(d, 30))
