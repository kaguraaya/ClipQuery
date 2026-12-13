"""BOOTH 自动下单主程序（监控 + 下单一体）。

用法:
    python bot.py --config config.yaml              # 按配置运行（默认 dry_run: true）
    python bot.py --config config.yaml --live       # 真实下单
    python bot.py --config config.yaml --drill 20   # 演练：前 20 秒把商品当作「未开售」，之后当作开售，
                                                    # 测量「开售 → 发现 → 加购 → 确认页 → 令牌」全链路耗时（不下单）

两种引擎（config.yaml 里的 engine）:
  http（默认）: 监控、加入购物车、购物车检查、取确认页、提交订单都走 HTTP/2 长连接（使用你 Chrome 的登录 Cookie
               和 User-Agent），不打开商品页/结算页，不受页面卡顿和白屏影响。
               浏览器只做三件事：用官方脚本生成 reCAPTCHA 令牌、显示支付页（coban / 3D 验证）、出问题时兜底。
               任一步被 Cloudflare 拦截或结果不明确，都会自动改用浏览器继续（下单前的步骤可以安全重试）。
  browser     : 和之前一样，全部在浏览器页面里完成。

「确认订单」只提交一次：提交后结果不明确（超时/5xx）时绝不重试，通知你人工确认。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from urllib.parse import parse_qs, urlparse

from booth.checkout import (ABORTED, CART_EMPTY, CHECKOUT, FAILED, LAUNCHPAD, LOCKED, NEED_3DS, NEED_COBAN, NEED_HUMAN,
                            NEED_LOGIN, PIXIV_CARD_CONFIRM, READY, RECAPTCHA_ACTION, RECAPTCHA_SITE_KEY,
                            RECAPTCHA_SRC, SUCCESS, CheckoutResult, _pre_lock, amount_stop, capture_profile, cart_verdict, classify,
                            click_coban_pay, coban_usage_info, coban_verdict,
                            _submit_create_flag, make_marker, confirm_pixiv_payment, fast_prepare, page_buttons, set_premint, is_locked_url, open_launchpad_page, post_nav, recaptcha_token, run_checkout, start_early_probes, early_hit_ok,
                            step3_fields, verdict_stop, warm_recaptcha)
from booth.coban_auth import JS_COBAN_ME, auth_summary, coban_auto_auth, coban_me
from booth.common import (JS_CART_ADD, JS_CART_ADD_FORM, JS_CART_ENSURE, JS_CART_REMOVE, LOG_DIR,
                          Config, ItemCfg, beep, connect, dump, fetch_json, fmt_ms,
                          flush_notify, is_cf_challenge_html, notify_hold, notify_warm, load_config, log, notify, parse_ms_list, pick_variations,
                          resolve_proxy, set_status, snapshot)
from booth.http_engine import HttpEngine, parse_trace
from booth.shipping import guess_from_item as ship_from_item
from booth.template import (KIND_NAME, KINDS, build_pairs, item_kind, kind_of, load_template, save_template,
                            strip_template, template_age_note, template_ok)
from booth.monitor import HttpMonitor, stall_summary
from booth.netlog import NetLog
from booth.timeline import Timeline, wall
from booth.timesync import Clock, date_offset, describe, ntp_offset

MAX_ATTEMPTS_PER_ITEM = 3
SOLD_HOLD_S = 5.0

# pixiv 支付确认页会加载的第三方资源（来自实测 HAR / 对话记录）。在 pixiv.net 顶级页面里 no-cors 请求：
# 建好 TCP/TLS 连接，可缓存的脚本进入缓存，点「确认」前的页面加载更快。
# 每项是 [网址, credentials]：浏览器给「带 Cookie」和「不带 Cookie」的请求用不同的连接
# （2026-12-08 实测：同一页面里 recaptcha.net 的脚本走了预热好的连接，紧接着的 clr 请求却新建了连接 +200ms），
# 所以 recaptcha.net 两种都预热。robots.txt 每次都真的发出去（no-store），用来保活；脚本按缓存规则走。
PAY_PREWARM_URLS = [
    ["https://payment.pixiv.net/robots.txt", "include"],
    ["https://www.recaptcha.net/recaptcha/enterprise.js", "include"],
    ["https://www.recaptcha.net/robots.txt", "include"],
    ["https://www.recaptcha.net/robots.txt", "omit"],
    ["https://c.paypal.com/da/r/fb.js", "include"],
    ["https://c.paypal.com/robots.txt", "include"],
    ["https://c6.paypal.com/robots.txt", "include"],
    ["https://hnd.stats.paypal.com/robots.txt", "include"],
]
# reCAPTCHA 生成令牌的请求在 recaptcha.net 的 iframe 里发（跨站 iframe 又是另一组连接）：
# 在预热页里放一个同样跨站的隐藏 iframe，定时刷新它，保持这组连接
PAY_PREWARM_FRAMES = ["https://www.recaptcha.net/robots.txt"]
# 起跳页（checkout.booth.pm）上生成令牌：reCAPTCHA 的 reload 请求在 www.google.com 的跨站 iframe 里发，用的是
# 「booth.pm 页面里的跨站 iframe」那一组连接，主页面里 fetch google.com 保活不到它。第 3 轮 4 次真实放货里有 3 次
# reload 新建了连接（握手 283 / 560 / 1498ms），令牌因此成了最后完成的一步。放一个同样跨站的隐藏 iframe 定时刷新它。
TOKEN_PREWARM_FRAMES = ["https://www.google.com/robots.txt"]
# PayPal 3D 验证页是 www.paypal.com 的顶级页面：只有 paypal.com 顶级页面里的请求能和它共用连接
PAYPAL_PREWARM_URL = "https://www.paypal.com/robots.txt"
PAYPAL_PREWARM_URLS = [
    ["https://www.paypal.com/robots.txt", "include"],
    ["https://www.paypalobjects.com/robots.txt", "include"],
]
JS_PAY_PREWARM = """
async (arg) => {
  const urls = Array.isArray(arg) ? arg : (arg.urls || []);
  const frames = Array.isArray(arg) ? [] : (arg.frames || []);
  const t0 = performance.now();
  for (const f of frames) {
    try {
      let el = [...document.querySelectorAll('iframe[data-bp-warm]')].find(x => x.dataset.bpWarm === f);
      if (!el) {
        el = document.createElement('iframe'); el.dataset.bpWarm = f;
        el.style.cssText = 'width:1px;height:1px;border:0;position:absolute;left:-9999px;top:-9999px';
        (document.body || document.documentElement).appendChild(el);
      }
      el.src = f + (f.includes('?') ? '&' : '?') + '_=' + Date.now();
    } catch (e) {}
  }
  const rs = await Promise.all(urls.map(x => {
    const [u, cred] = Array.isArray(x) ? x : [x, 'include'];
    const ac = new AbortController(); const tm = setTimeout(() => ac.abort(), 8000);
    return fetch(u, {mode: 'no-cors', credentials: cred || 'include', signal: ac.signal,
                     cache: u.endsWith('/robots.txt') ? 'no-store' : 'default'})
      .then(() => 1, () => 0).finally(() => clearTimeout(tm));
  }));
  return {ok: rs.reduce((a, b) => a + b, 0), n: urls.length, ms: Math.round(performance.now() - t0)};
}
"""
PROFILE_FILE = LOG_DIR / "checkout_profile.json"   # 本地保存的地址字段（logs/ 不会被提交）
HTTP_TRANSPORT = None                              # 测试时替换为模拟的 httpx transport

STATUS_MSG = {
    SUCCESS: "✔ 下单完成",
    READY: "🧪 dry-run 已到最终确认（未下单）",
    NEED_COBAN: "💰 已锁单（coban：订单已生成、库存已占住）：请在 15 分钟内在 Chrome 里点「支払う」，不付会自动取消",
    NEED_3DS: "💳 BOOTH 订单已提交、还没进入 3D 验证：请在 Chrome 里点 pixiv 支付确认",
    LOCKED: "💳 已进入 3D，等待确认：请立刻到手机发卡行 App 确认付款（付款完成前库存没被占住，谁先付完归谁）",
    NEED_HUMAN: "👀 需要人工查看",
    NEED_LOGIN: "🔑 需要重新登录",
    ABORTED: "⛔ 已中止（购物车或金额异常，未下单）",
    CART_EMPTY: "✘ 购物车为空（可能已被抢光）",
    FAILED: "✘ 结算失败",
}

# 保活请求 + 这次有没有新建连接（同源请求的 Resource Timing：connectEnd > connectStart = 重新握手了）
COBAN_HOME = "https://coban.pixiv.net/"
# coban 的登录状态和余额：和 coban 页面自己发的请求一样（同源、带 Cookie），只读
JS_COBAN_STATUS = """
async () => {
  const get = async (p) => {
    try {
      const r = await fetch(p, {credentials: 'include', cache: 'no-store'});
      let j = null; try { j = await r.json(); } catch (e) {}
      return {s: r.status, j};
    } catch (e) { return {s: 0, err: String(e).slice(0, 60)}; }
  };
  const me = await get('/api/v1/users/me');
  const bal = me.s === 200 ? await get('/api/v1/balance') : {s: 0, j: null};
  return {me: me.s, bal: bal.s, balance: bal.j};
}
"""

# coban 登录 / 授权保活（第 14 轮）：JS_COBAN_ME 只读 /api/v1/users/me；第 16 轮起放在 booth/coban_auth.py（自动授权共用）。
AUTH_LOG = LOG_DIR / "auth-checks.jsonl"     # 每次登录检查的结果（BOOTH / coban），用来估计授权能保持多久


def coban_auth_verdict(status) -> tuple[bool | None, str]:
    """users/me 的状态码 → 已登录 True / 已失效 False / 读不到 None。"""
    if status == 200:
        return True, "coban 已登录 ✔"
    if status in (401, 403):
        return False, f"coban 登录已失效（users/me {status}）"
    return None, f"读不到 coban 登录状态（users/me {status}）"


def auth_lifetimes(rows: list[dict], key: str) -> list[float]:
    """从 auth-checks.jsonl 里算「登录保持了多久」：每段连续 True 的第一次到最后一次（小时），
    只取后面紧跟一次 False 的段（真的过期了），用来估计授权的有效期。"""
    out, start, last = [], None, None
    for r in rows:
        v = r.get(key)
        if v is True:
            start = r["ts"] if start is None else start
            last = r["ts"]
        elif v is False:
            if start is not None and last is not None:
                out.append(round((last - start) / 3600, 2))
            start = last = None
    return out


def coban_balance(j) -> tuple[int | None, str]:
    """从 /api/v1/balance 的返回里找余额（还没见过它的格式：取键名像 total / balance 的数字，
    都没有就把所有数字加起来当作参考），同时返回结构（只有键名和数字）方便下一轮确认。"""
    found: list[tuple[str, int]] = []

    def walk(x, path=""):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(x, list):
            for i, v in enumerate(x[:10]):
                walk(v, f"{path}[{i}]")
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            last = path.lower().split(".")[-1]
            if last.endswith("id") or "user" in last:     # 第 22 轮：pixiv_user_id 之类不是金额，也不写进日志
                return
            found.append((path, int(x)))
    walk(j)
    shape = ", ".join(f"{k}={v}" for k, v in found[:12]) or str(j)[:80]
    for want in ("total", "balance"):
        for k, v in found:
            if k.lower().split(".")[-1] in (want, f"{want}_amount", f"{want}amount"):
                return v, shape
    for k, v in found:
        if "total" in k.lower() or "balance" in k.lower():
            return v, shape
    return (sum(v for _, v in found) if found else None), shape


JS_TAB_PING = """
() => {
  const url = location.origin + '/robots.txt?ka=' + Date.now();
  return fetch(url, {method: 'HEAD', cache: 'no-store', credentials: 'include'}).then(r => {
    const e = performance.getEntriesByName(url).pop();
    const nc = e ? (e.connectEnd - e.connectStart > 0 || e.secureConnectionStart > 0) : null;
    try { if (performance.getEntriesByType('resource').length > 1500) performance.clearResourceTimings(); } catch (x) {}
    return {s: r.status, nc};
  }).catch(() => ({s: 0, nc: null}));
}
"""

JS_KEEPALIVE_PAGE = """
(src) => Promise.all([
  fetch('/robots.txt', {method: 'HEAD', cache: 'no-store', credentials: 'include'}).then(r => r.status).catch(() => 0),
  fetch(src, {mode: 'no-cors', cache: 'no-store'}).then(() => 1).catch(() => 0)])
"""


def srv_note(r: dict) -> str:
    """「服务器 X ms / 网络 Y ms」：BOOTH 自己的处理时间（x-runtime）和剩下的网络往返。"""
    sm = r.get("server_ms")
    if sm is None or not r.get("ms"):
        return ""
    return f" 服务器{sm}ms/网络{max(0, round(r['ms'] - sm))}ms"



# BOOTH 登录状态（第 13 轮）：pixiv 授权隔一段时间就会过期，过期后结算页会跳到「Sign in by pixiv」，
# 开售时才发现就要多花十几秒（还要选账号）。在预开的店铺页里重新取一次当前页面，读 js_const_user_signed_in。
# 只是普通的 GET，不碰购物车和结算。
JS_SIGNED_IN = """
async () => {
  try {
    const r = await fetch(location.pathname, {credentials: 'include', cache: 'no-store'});
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const v = doc.querySelector('meta[name="js_const_user_signed_in"]');
    return {status: r.status, signed: v ? v.content === 'true' : null};
  } catch (e) { return {status: 0, signed: null, err: String(e).slice(0, 80)}; }
}
"""


# coban 白屏 / 卡住看门狗：页面停在某一步超过这么多秒就刷新一次（每一步最多一次）。
# 刷新只是重新 GET 这一页；付款只在点「支払う」时发生，订单也不会重新提交，所以刷新不会多扣钱、不会重复下单。
COBAN_STUCK_S = {"clearance": 8.0, "usages": 6.0}


def coban_stage(netloc: str, path: str) -> str | None:
    if netloc != "coban.pixiv.net":
        return None
    if path.startswith("/clearance"):
        return "clearance"
    if path.startswith("/usages/"):
        return "usages"
    return None


def coban_watchdog(stage: str | None, since: float | None, now: float, reloaded: set, write_sent: bool,
                   ready: bool, limit: float | None = None) -> bool:
    """要不要刷新这一页：只在 /clearance（过渡页）或 /usages（付款页、按钮还没可点）卡住太久时刷新，每一步只刷一次；
    已经点过「支払う」（发出过写请求）或按钮已可点之后绝不刷新。"""
    if stage is None or since is None or stage in reloaded or write_sent or ready:
        return False
    return now - since >= (limit or COBAN_STUCK_S.get(stage, 1e9))

@dataclass
class ItemState:
    cfg: ItemCfg
    name: str = ""
    shop_sub: str = ""
    shop_uuid: str = ""
    last_status: str = ""
    attempts: int = 0
    done: bool = False
    price: int = 0        # 目标购买项里最贵的价格（预检时读到；商品还没公开时是 0）
    # HTTP 监控用：按「请求发出时刻」排序的最新状态（并发请求可能乱序返回）
    latest_sent: float = 0.0
    latest_pick: dict | None = None
    pos: "Detection | None" = None
    neg_sent: float = 0.0
    neg_recv: float = 0.0
    # 购物车已确认售罄后，商品接口往往还要过一会儿才显示售罄（缓存）。这段时间里接口说「有货」不再触发下单，
    # 免得对着已经没货的商品反复加购（白白增加写请求和风控风险）。接口先变成无货、再变回有货（真有人取消）时立即解除。
    sold_hold: float = 0.0
    soldouts: int = 0
    # 第 21 轮：卖完后继续盯（等别人不付款被取消）
    seen_available: bool = False     # 见过「有货」
    sold_at: float = 0.0             # 从有货变成无货的时刻（本机校准时间，秒）；0 = 现在不是「卖完」状态
    add_times: list = field(default_factory=list)   # 最近的自动加购时刻（monotonic），10 分钟内最多 max_adds_10min 次
    capped_note: float = 0.0
    ship_hint: tuple | None = None   # 第 22 轮：从商品说明里认出的运费 (金额, 依据)
    kind: str = "physical"           # 第 24 轮：实体 / 数字（商品 JSON 的购买项；还没公开时按实体）


@dataclass
class Detection:
    item_id: int
    sent: float           # 有货响应对应的请求发出时刻（perf_counter）
    recv: float           # 收到有货响应的时刻
    neg_sent: float       # 上一次无货响应的请求发出时刻（0 = 没有）
    neg_recv: float
    http: str = ""


@dataclass
class Shop:
    sub: str
    uuid: str
    page: object = None              # 店铺子域名上的标签页（浏览器加购用，同源）
    launch: object = None            # 预先打开的 checkout 域名起跳页（direct_step3 用）
    launch_bad: bool = False         # 起跳页不可用（如被 Cloudflare 拦截）→ 该店铺直接走 skip_step2
    launch2: object = None           # 第 21 轮：第二个起跳页（模板提交时在这里取确认页兜底，猜错马上在这里改提交）
    ship_learned: int | None = None  # 猜错后从真实确认页学到的运费（同店下一次直接用）
    csrf: str | None = None          # HTTP 引擎：店铺页上的 CSRF 令牌（结算域名同样接受）
    busy: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Bot:
    LOGIN_WAIT_S = 600.0                  # 预检发现没登录时最多等你登录多久

    def __init__(self, cfg: Config, *, drill: float = 0.0):
        if cfg.lock_only:            # 锁单测试：一定提交订单、一定不付款
            cfg.dry_run, cfg.coban_auto_pay, cfg.auto_confirm_payment = False, False, False
        self.cfg = cfg
        self.items: dict[int, ItemState] = {i: ItemState(it) for i, it in enumerate(cfg.items)}
        self.shops: dict[str, Shop] = {}
        self.ctx = None
        self.monitor = None
        self.warm_checkout = None        # 停在 checkout.booth.pm 的预热标签页
        self.profile: dict | None = None
        self.ck_token: str | None = None  # 结算域名页面上的 CSRF 令牌（预热时读取）
        self.tasks: set[asyncio.Task] = set()
        # HTTP 引擎
        self.engine: HttpEngine | None = None
        self.hmon: HttpMonitor | None = None
        self.token_page = None
        self.caps = {"cart": True, "checkout": True, "token": True}
        self.clock = Clock(0.0)
        self.drill = drill
        self.drill_until = 0.0
        self.premint: dict | None = None       # 提前备好的 reCAPTCHA 令牌（实验 token_premint）
        self.premint_off = False
        self.last_tok_premint = False
        self.egress_mismatch: list[str] = []   # 预检时浏览器 / HTTP 出口 IP 不一致的说明（运行结束时汇总）
        self.reports: list[str] = []
        self.results: list[CheckoutResult] = []
        self.http_wrote = False          # HTTP 引擎做过写操作（之后要把 Cookie 写回浏览器）
        self.egress_same: bool | None = None
        self.watch_seconds = 330.0        # 进入 3D / coban 页后观察支付结果的时长（5 分钟时限 + 余量）
        self.coban_watch_seconds = 930.0  # coban：付款单 15 分钟有效（已锁单），观察到 15.5 分钟
        self.cookies_stale = False        # 浏览器做过写操作（加购/结算），HTTP 引擎的 Cookie 可能旧了
        self.cookie_syncs: list[float] = []   # 每次「浏览器 → HTTP」Cookie 同步的耗时（ms）
        self.pay_page = None              # 预热 pixiv 支付页资源用的标签页
        self.paypal_page = None           # 保持到 PayPal 连接用的标签页（www.paypal.com/robots.txt）
        self.coban_page = None            # coban：预先打开的 coban.pixiv.net 标签页（保活 + 下单后直接在这里打开支付页）
        self.coban_state: dict = {}       # coban：预检读到的登录状态 / 余额
        self.pay_watch: dict = {}         # 每次下单的支付观察任务（对话记录一直记到它结束）
        self.stopping = False
        self.login_tab = None             # 登录失效时打开的「BOOTH 登录」标签页
        self.login_alerting = False
        self.coban_login_tab = None       # coban 授权失效时打开给你登录的标签页
        self.coban_authing = False        # 正在自动授权（同一时间只跑一个）
        self.coban_auth_why = ""         # 上一次自动授权没成功的原因（提醒里带上，比如 pixiv 安全确认页）
        self.coban_alerting = False
        self.coban_checks: list = []
        self.login_checks: list = []      # 定时登录检查的记录（时间, 结果）             # Ctrl+C / 正常结束：支付观察马上收尾，让对话记录保存下来
        self.netlog: NetLog | None = None  # 浏览器 ↔ 服务器对话记录（log.network）
        self.netlog_pending: set = set()
        self.moments: list[dict] = []     # 每次下单的 5 个关键时间点
        self.last_add: dict = {}           # 最近一次浏览器加购的结果（用来打「加购请求发出」的点）
        self.sale_lags: list[dict] = []    # 发现有货的时刻相对计划开售时刻（ms）
        self.templates: dict = {}          # 第 21 轮：订单字段模板（模板提交 / specfast2）；第 24 轮按实体 / 数字分开
        self.coban_authed_at: float | None = None   # 第 24 轮：coban 最近一次真正走完授权（点过按钮）的时刻
        self.coban_refreshed = False
        self.coban_last_auth: dict | None = None
        self.template_ship: dict = {}      # 模板商品所在店铺 → 由模板确认页算出的运费
        self.spec_log: list[dict] = []     # 每次模板提交：猜的金额、猜对没有、各时刻
        self.preflight_checks: list[tuple[str, bool | None, str]] = []   # 预检清单（✔ / ✘ / ⚠）
        self.cancel_note = ""              # 卖完后继续盯的状态（状态栏显示）

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    def pending(self) -> list[ItemState]:
        return [s for s in self.items.values() if not s.done and s.attempts < MAX_ATTEMPTS_PER_ITEM]

    def all_done(self) -> bool:
        return not self.pending()

    @staticmethod
    def _check_vids(st: ItemState, d: dict) -> None:
        if not st.cfg.variation_ids:
            return
        vs = d.get("variations") or []
        have = {v["id"] for v in vs}
        names = getattr(st.cfg, "variation_names", None) or []
        if names and len(names) == len(st.cfg.variation_ids) and not (set(st.cfg.variation_ids) & have):
            # 第 25 轮：卖家重新建了购买项（ID 变了）→ 按填配置时选的名字找回（名字唯一才认）
            new = []
            for vid, nm in zip(st.cfg.variation_ids, names):
                hit = [v["id"] for v in vs if (v.get("name") or "") == nm]
                new.append(hit[0] if len(hit) == 1 else vid)
            if set(new) & have:
                log(f"  ⚠ 配置的购买项 ID {st.cfg.variation_ids} 不在商品 {st.cfg.id} 里，按名字 {names} 找到 {new} → 用它们",
                    tag="preflight")
                st.cfg.variation_ids = new
        missing = set(st.cfg.variation_ids) - have
        if missing and not (set(st.cfg.variation_ids) & have):
            st.done = True    # 否则会一直等一个不存在的购买项，程序看起来像卡住
            log(f"  ⚠ 配置的购买项 {sorted(missing)} 不在商品 {st.cfg.id} 里 → 跳过这个目标"
                f"（用 python list_variations.py {st.cfg.id} 查看正确的 ID）", tag="preflight")
        elif missing:
            log(f"  ⚠ 配置的购买项 {sorted(missing)} 不在商品 {st.cfg.id} 里（其余的照常监控）", tag="preflight")

    # ================================================================== HTTP 引擎：预检
    async def time_sync(self) -> bool:
        if not self.cfg.time_sync:
            return True
        t = time.perf_counter()
        off = await asyncio.to_thread(ntp_offset)
        if off.get("ok"):
            self.clock = Clock(off["offset"])
            log(f"时间同步：{describe(off)}（{(time.perf_counter() - t) * 1000:.0f}ms）", tag="time")
        return bool(off.get("ok"))

    async def time_sync_http(self) -> None:
        """NTP 不通时：用几次 HTTP 请求的 Date 头粗略校准（只纠正 1.5 秒以上的偏差）。"""
        samples = []
        for _ in range(3):
            t1 = time.time()
            r = await self.engine.ping(LAUNCHPAD)
            t2 = time.time()
            if r.get("date"):
                samples.append((t1, t2, r["date"]))
        off = date_offset(samples)
        if off.get("ok"):
            self.clock = Clock(off["offset"])
        log(f"时间同步：{describe(off)}", tag="time")

    async def open_token_page(self, tl: Timeline | None = None) -> bool:
        t = time.perf_counter()
        p = self.token_page if self.token_page and not self.token_page.is_closed() else await self.ctx.new_page()
        self.token_page = p
        if not await open_launchpad_page(p, timeout=20):
            self.caps["token"] = False
            log("结算域名起跳页打不开（Cloudflare 验证未通过？）：下单改用浏览器页面结算", tag="preflight")
            return False
        if tl:
            tl.mark("浏览器：打开结算域名起跳页", start=t)
        t = time.perf_counter()
        rc = await warm_recaptcha(p)
        self.caps["token"] = bool(rc.get("ok"))
        await self._eval_quiet(p, JS_PAY_PREWARM, {"urls": [], "frames": TOKEN_PREWARM_FRAMES})
        if tl:
            tl.mark("浏览器：加载 reCAPTCHA + 预热一次令牌", f"首个令牌 {fmt_ms(rc.get('first_token_ms'))}"
                    if rc.get("ok") else f"✘ {rc}", start=t)
        return self.caps["token"]

    async def preflight_http(self) -> bool:
        cfg = self.cfg
        tl = Timeline("preflight")
        ok = True
        ntp_ok = await self.time_sync()
        tl.mark("NTP 时间同步", "✔" if ntp_ok else "✘")
        self.check("时间校准", ntp_ok or None, f"偏差 {self.clock.offset * 1000:+.0f}ms" if ntp_ok else "NTP 失败，改用 HTTP 时间")
        await self.open_token_page(tl)
        t = time.perf_counter()
        proxy = resolve_proxy(cfg) if HTTP_TRANSPORT is None else None
        self.engine = await HttpEngine.from_browser(self.ctx, self.token_page, proxy=proxy, transport=HTTP_TRANSPORT)
        tl.mark("从浏览器导出 Cookie / UA", f"{len(self.engine.store.items)} 个 Cookie；"
                f"HTTP 代理={proxy or '直连'}", start=t)
        if HTTP_TRANSPORT is None:
            await self.check_egress(tl)

        # 商品信息（booth.pm，冷连接）
        ids = sorted({s.cfg.id for s in self.items.values()})
        t = time.perf_counter()
        rs = await asyncio.gather(*[self.engine.item(i) for i in ids])
        tl.mark(f"读取 {len(ids)} 个商品信息（booth.pm，含建连）", " ".join(fmt_ms(r["ms"]) for r in rs), start=t)
        data = dict(zip(ids, rs))
        for st in self.items.values():
            r = data[st.cfg.id]
            d = r.get("data")
            if not d and r.get("status") == 404:
                # 还没公开的商品：继续监控，公开后立即处理。写了 shop 就预先把店铺准备好
                st.shop_sub = st.cfg.shop
                log(f"商品 {st.cfg.id} 返回 404（还没公开？）→ 继续监控，公开后立即下单"
                    f"{'；店铺 ' + st.cfg.shop + ' 预先准备' if st.cfg.shop else '；建议在配置里写上 shop: 店铺子域名，可以预先建好连接、打开店铺页'}",
                    tag="preflight")
                if st.cfg.shop:
                    self.shops.setdefault(st.cfg.shop, Shop(st.cfg.shop, ""))
                continue
            if not d:
                log(f"商品 {st.cfg.id} 读取失败 status={r.get('status')} cf={r.get('cf')} {r.get('error', '')}",
                    tag="preflight")
                ok = False
                continue
            st.name = (d.get("name") or "")[:40]
            st.shop_sub, st.shop_uuid = d["shop"]["subdomain"], d["shop"]["uuid"]
            st.ship_hint = ship_from_item(d)
            st.kind = item_kind(d.get("variations"))
            log(f"商品 {st.cfg.id} 「{st.name}」 店铺={st.shop_sub}" + ("（数字商品）" if st.kind == "digital" else "")
                + (f"；运费猜 {st.ship_hint[0]} 円（{st.ship_hint[1]}）" if st.ship_hint else ""), tag="preflight")
            for v in d.get("variations") or []:
                want = "→ 目标" if (not st.cfg.variation_ids or v["id"] in st.cfg.variation_ids) else ""
                log(f"    购买项 {v['id']}  {v.get('name') or '-'}  {v.get('price')}円  {v.get('status')} {want}",
                    tag="preflight")
                if want:
                    st.price = max(st.price, int(v.get("price") or 0))
            self._check_vids(st, d)
            self.shops.setdefault(st.shop_sub, Shop(st.shop_sub, st.shop_uuid))

        # 店铺：登录状态 + CSRF + 购物车（同时把店铺域名的连接建好）
        async def shop_check(shop: Shop) -> bool:
            t = time.perf_counter()
            m = await self.engine.page_meta(self.shop_url(shop))
            tl.mark(f"店铺 {shop.sub}：读取页面（登录状态/CSRF，含建连）", f"{m['status']} {m.get('http')}", start=t)
            if m.get("cf"):
                log(f"店铺 {shop.sub}：HTTP 请求被 Cloudflare 拦截（{m['cf']}）→ 加入购物车改用浏览器", tag="preflight")
                self.caps["cart"] = False
                return True
            shop.csrf = m.get("csrf")
            if not m.get("signed_in"):
                log(f"店铺 {shop.sub}：HTTP 请求显示未登录（BOOTH 登录可能已失效，后面用浏览器再确认）→ 加入购物车改用浏览器",
                    tag="preflight")
                self.caps["cart"] = False
                return False
            if self.cfg.cart_via == "browser":
                self.caps["cart"] = False      # 默认：实测 HTTP 加购（POST /cart）总被 Cloudflare 要求验证
            if self.caps["cart"] and self.cfg.cart_via == "auto":
                w = await self.engine.write_probe(shop.sub, shop.csrf or "")
                tl.mark(f"店铺 {shop.sub}：HTTP 写请求测试", f"{w['status']} cf={w.get('cf')}", quiet=True)
                if w.get("cf") or w["status"] in (0, 403):
                    self.caps["cart"] = False
                    log(f"店铺 {shop.sub}：Cloudflare 不放行 HTTP 引擎的写请求（{w['status']} {w.get('cf')}）"
                        f"→ 加入购物车/购物车检查用浏览器（标签页预先打开，连接保持热）", tag="preflight")
            items, _ = await self.engine.cart_items(shop.sub)
            if items:
                log(f"店铺 {shop.sub}：购物车里已有 {[(i['vid'], i['name']) for i in items]}，下单时会自动移除",
                    tag="preflight")
            return True
        ok_pre = ok
        ok &= all(await asyncio.gather(*[shop_check(s) for s in self.shops.values()]))

        # 结算域名
        t = time.perf_counter()
        r = await self.engine.ping(LAUNCHPAD)
        tl.mark("结算域名 checkout.booth.pm（含建连）", f"{r['status']} {r.get('http')} cf={r.get('cf')}", start=t)
        if r.get("cf") or r["status"] in (0, 403, 503):
            self.caps["checkout"] = False
            log(f"结算域名的 HTTP 请求不被接受（status={r['status']} cf={r.get('cf')}）→ 结算改用浏览器页面",
                tag="preflight")

        if cfg.time_sync and not ntp_ok:
            await self.time_sync_http()
        if cfg.warmup_item:
            await self.warmup_http()
        # 店铺页总是预先打开：浏览器加购用它；HTTP 加购被拦截时退回浏览器也不用现开（实测现开要 1 秒以上）
        for shop in self.shops.values():
            t = time.perf_counter()
            await self.ensure_shop_page(shop)
            tl.mark(f"浏览器：预先打开店铺页 {shop.sub}", start=t)
        if cfg.pay_prewarm and cfg.payment_type == "ucc" and cfg.auto_confirm_payment:
            await self.open_pay_prewarm(tl)
        if cfg.payment_type == "pixivcoban":
            await self.open_coban_prewarm(tl, check=True)
        if not self.caps["token"]:
            for shop in self.shops.values():
                shop.launch_bad = True    # 起跳页本身打不开（如验证页），不再为每个店铺等一遍
        elif not self.caps["checkout"] or (not cfg.http_step3 and cfg.early_confirm_ms):
            # HTTP 结算不可用，或者选了 --route early（浏览器起跳页提前取确认页）：每个店铺预开一个起跳页
            for shop in self.shops.values():
                t = time.perf_counter()
                await self.open_launchpad(shop)
                tl.mark(f"浏览器：预先打开结算起跳页 {shop.sub}", "✔" if shop.launch else "✘（下单时现开）", start=t)
        # BOOTH 登录（第 13 轮：pixiv 授权过期，结算页跳到 Sign in by pixiv，开售时才发现）
        t = time.perf_counter()
        lok, ldet = await self.login_state()
        tl.mark("浏览器：BOOTH 登录检查", ldet, start=t)
        login0 = lok      # True / False / None（读不到）
        if lok is False:
            await self.login_alert("启动预检")
            if not await self.wait_login(self.LOGIN_WAIT_S):
                log("等了 10 分钟仍未登录 → 预检不通过", tag="preflight")
                ok = False
            else:      # 登录恢复：重新同步 Cookie，店铺检查（登录状态 / CSRF）重做一遍
                try:
                    await self.engine.refresh_cookies(self.ctx)
                    self.cookies_stale = False
                except Exception as e:
                    log(f"同步浏览器 Cookie 失败: {e!r}", tag="cookie")
                ok = ok_pre and all(await asyncio.gather(*[shop_check(s) for s in self.shops.values()]))
        if cfg.payment_type == "pixivcoban":
            me = self.coban_state.get("me")
            self.auth_record("预检", lok, True if me == 200 else False if me in (401, 403) else None)
            if me in (401, 403):
                good = await self.coban_try_auto("启动预检", tl)
                t = time.perf_counter()
                if not good:
                    await self.coban_auth_alert("启动预检")
                    good = await self.wait_coban_auth(self.COBAN_WAIT_S)
                    tl.mark("等你登录 coban", "✔ 已恢复" if good else "✘ 没等到（继续运行，付款时要先在页面上登录）", start=t)
                if not good:
                    log("⚠ coban 仍未登录：程序继续运行，但开售付款时会先跳到 pixiv 登录 / 本人確認，要你在页面上完成，"
                        "会多花十几秒到几十秒。等待期间每隔 coban_ping_minutes 还会再查、再提醒", tag="preflight")
                self.check("coban 登录", bool(good), "已自动授权" if good else "没登录：付款时要在页面上登录")
                if good and self.coban_state.get("balance") is None:
                    await self.open_coban_prewarm(tl, check=True)     # 第 22 轮：授权后余额还是「读不到」→ 重读一次
                    self.coban_state["me"] = 200
            elif me == 200:
                self.check("coban 登录", True, "")
            else:
                self.check("coban 登录", None, f"读不到（{me}）")
            bal, need = self.coban_state.get("balance"), self.coban_state.get("need") or 0
            self.check("coban 余额", None if bal is None else bal >= need,
                       f"{bal if bal is not None else '读不到'}（商品合计 {need} 円 + 运费）")
        if login0 is False:
            self.check("BOOTH 登录", ok, "启动时失效，已重新登录" if ok else "失效，10 分钟内没等到登录")
        else:
            self.check("BOOTH 登录", login0, "" if login0 else f"读不到（{ldet}）"[:60])
        if self.caps["token"]:
            for shop in self.shops.values():
                if not self._page_ok(shop.launch):
                    await self.open_launchpad(shop)
            await self.prepare_spec(tl)
        else:
            self.check("模板提交", False, "起跳页打不开（Cloudflare？）→ 普通路线")
        tl.print_table()
        log(f"引擎=http（自动混合）  监控=HTTP  加购={'HTTP' if self.caps['cart'] else '浏览器'}  "
            f"结算={'HTTP' if self.caps['checkout'] and self.caps['token'] else '浏览器'}  "
            f"令牌={'起跳页' if self.caps['token'] else '确认页'}；支付={cfg.payment_type} dry_run={cfg.dry_run}；"
            f"预检{'通过' if ok else '未通过'}", tag="preflight")
        return ok

    async def warmup_http(self) -> None:
        """用一件有货商品把 HTTP 链路完整演练一遍（不下单）：加购 → [购物车读取 ∥ 确认页 ∥ 令牌] → 移出。
        同时验证 Cloudflare 是否接受 HTTP 引擎的请求，并打印全链路耗时。"""
        tag = "warmup"
        r = await self.engine.item(self.cfg.warmup_item)
        d = r.get("data") or {}
        picks = pick_variations(d, [])
        if not picks:
            log(f"预热商品 {self.cfg.warmup_item} 当前不可购买，跳过预热", tag=tag)
            return
        sub, uuid, vid = d["shop"]["subdomain"], d["shop"]["uuid"], picks[0]["id"]
        m = await self.engine.page_meta(f"https://{sub}.booth.pm/items/{self.cfg.warmup_item}")
        csrf = m.get("csrf")
        if m.get("cf") or not csrf:
            log(f"预热：店铺页 HTTP 请求异常 status={m['status']} cf={m.get('cf')}", tag=tag)
            self.caps["cart"] = False
            return
        tl = Timeline("warmup")
        tok = self.spawn(self.get_token()) if self.caps["token"] else None
        t = time.perf_counter()
        ca = await self.engine.cart_add(sub, vid, csrf, self.cfg.warmup_item)
        tl.mark("加入购物车（HTTP）", f"{ca['status']} {ca.get('http')}", start=t)
        if ca.get("cf") or not ca.get("ok"):
            log(f"预热：HTTP 加购失败 status={ca['status']} cf={ca.get('cf')} → 加购改用浏览器", tag=tag)
            self.caps["cart"] = False
            return
        t = time.perf_counter()

        async def cart_read():
            items, _ = await self.engine.cart_items(sub)
            tl.mark("读取购物车（HTTP）", f"{len(items)} 件", start=t)
            return items

        async def s3():
            s = await self.engine.step3(uuid, self.cfg.payment_type, csrf)
            c = s["confirm"]
            tl.mark("确认页数据 step3（HTTP）", f"{s['status']} 金额={c.get('amount')} 字段={len(c.get('pairs') or [])}",
                    start=t)
            return s
        _, s = await asyncio.gather(cart_read(), s3())
        if tok:
            tr = await tok
            tl.mark("reCAPTCHA 令牌（浏览器，并行）", "✔" if tr.get("ok") else f"✘ {tr.get('err')}",
                    start=tr["t0"], at=tr["t1"])
        if s.get("cf"):
            self.caps["checkout"] = False
            log("预热：结算 HTTP 请求被 Cloudflare 拦截 → 结算改用浏览器页面", tag=tag)
        elif not s["confirm"].get("ok"):
            self.caps["checkout"] = False
            p = LOG_DIR / f"{time.strftime('%H%M%S')}-warmup-step3.html"
            p.write_text(s["resp"].text if s.get("resp") is not None else "", encoding="utf-8")
            log(f"预热：HTTP step3 没有拿到确认页（{s['status']} {s.get('location')}），快照 {p.name} → 结算改用浏览器",
                tag=tag)
        else:
            c = s["confirm"]
            if c.get("site_key") not in (None, RECAPTCHA_SITE_KEY) or c.get("rc_action") not in (None, RECAPTCHA_ACTION):
                log(f"⚠ 确认页的 reCAPTCHA 参数变了：{c.get('site_key')} {c.get('rc_action')} → 结算改用浏览器", tag=tag)
                self.caps["checkout"] = False
        t = time.perf_counter()
        st = await self.engine.cart_set(sub, vid, 0, csrf)
        tl.mark("移出购物车（HTTP）", str(st), start=t)
        tl.print_table()
        self.reports.append(tl.table())

    def shop_url(self, shop: Shop) -> str:
        """店铺子域名上的一个正常页面（同源请求用）：优先用已公开的目标商品页，否则用店铺首页。"""
        first = next((s for s in self.items.values() if s.shop_sub == shop.sub and s.shop_uuid), None)
        return f"https://{shop.sub}.booth.pm/items/{first.cfg.id}" if first else f"https://{shop.sub}.booth.pm/"

    async def login_state(self) -> tuple[bool | None, str]:
        """BOOTH 是否登录：True / False / None（读不到，比如网络断了）。每家店的预开店铺页各查一次。"""
        res = []
        for shop in self.shops.values():
            try:
                await self.ensure_shop_page(shop)
                r = await asyncio.wait_for(shop.page.evaluate(JS_SIGNED_IN), 10)
            except Exception as e:
                r = {"signed": None, "err": repr(e)[:60]}
            res.append((shop.sub, r))
        if any(r.get("signed") is False for _, r in res):
            return False, "未登录（" + ", ".join(sub for sub, r in res if r.get("signed") is False) + "）"
        if res and all(r.get("signed") for _, r in res):
            return True, "已登录 ✔"
        return None, "读不到登录状态 " + "; ".join(f"{sub}: {r.get('status')} {r.get('err') or ''}" for sub, r in res)

    async def login_alert(self, where: str) -> None:
        shop = next(iter(self.shops.values()), None)
        log(f"🔑🔑 BOOTH 登录已失效（{where}）：开售时结算页会跳到「Sign in by pixiv」。"
            "请在 Chrome 里刚打开的「BOOTH 登录」标签页点「Sign in by pixiv」，再选你的 pixiv 账号；"
            "登录完成后程序会自动检测到并继续，不用重启。", tag="login")
        await notify(self.cfg, f"🔑 BOOTH 登录已失效（{where}），请马上在 Chrome 里点 Sign in by pixiv 重新登录",
                     event="need_human", title="🔑 BOOTH 需要重新登录")
        beep()
        try:
            if self.login_tab is None or self.login_tab.is_closed():
                self.login_tab = await self.ctx.new_page()
            url = "https://accounts.booth.pm/settings" if shop is None else \
                f"https://checkout.booth.pm/checkout/step1?uuid={shop.uuid}"
            await self.login_tab.goto(url, wait_until="domcontentloaded", timeout=15000)
            await self.login_tab.bring_to_front()
        except Exception as e:
            log(f"打开登录页失败（请自己打开 booth.pm 登录）：{e!r}"[:160], tag="login")

    async def wait_login(self, max_s: float) -> bool:
        """等你重新登录：每 3 秒查一次，最多 max_s 秒。恢复后 Cookie 标记为过期（HTTP 引擎下次用前重新同步）。"""
        t_end = time.monotonic() + max_s
        while time.monotonic() < t_end and not self.stopping:
            await asyncio.sleep(3)
            ok, det = await self.login_state()
            if ok:
                self.cookies_stale = True
                log("✔ BOOTH 登录已恢复，继续", tag="login")
                await notify(self.cfg, "✔ BOOTH 登录已恢复", event="info", title="✔ BOOTH 已登录")
                try:
                    if self.login_tab and not self.login_tab.is_closed():
                        await self.login_tab.close()
                except Exception:
                    pass
                self.login_tab = None
                return True
        return False

    async def login_watch(self) -> None:
        """等待开售期间定时检查登录（login_check_minutes）；开售前后 2 分钟内不查（避免和抢购抢连接）。"""
        iv = self.cfg.login_check_minutes * 60
        if iv <= 0:
            return
        while not self.stopping:
            await asyncio.sleep(iv)
            if self.cfg.window_start and abs(self.cfg.window_start.timestamp() - self.clock.now()) < 120:
                continue
            ok, det = await self.login_state()
            self.login_checks.append((time.time(), ok))
            self.auth_record("定时", ok)
            if ok is False:
                await self.login_alert("等待开售期间的定时检查")
                while not await self.wait_login(600) and not self.stopping:
                    await self.login_alert("仍未登录")

    @property
    def template(self) -> list | None:
        """兼容旧代码 / 测试：有实体模板用实体的，没有就数字的。"""
        return self.templates.get("physical") or self.templates.get("digital")

    @template.setter
    def template(self, v: list | None) -> None:
        self.templates = {kind_of(v): v} if v else {}

    def template_for(self, st: ItemState) -> tuple[list | None, str]:
        """这件商品用哪个模板：同类优先；数字商品没有数字模板时试实体模板（多了地址字段，BOOTH 收不收要实测，
        不收 = 被退回 → 第二个起跳页兜底，普通速度）。实体商品不用数字模板（缺地址，肯定被退回）。"""
        t = self.templates.get(st.kind)
        if t:
            return t, st.kind
        if st.kind == "digital" and self.templates.get("physical"):
            return self.templates["physical"], "physical"
        return None, ""

    COBAN_WAIT_S = 600.0                  # 预检发现 coban 没登录时最多等你登录多久（等不到也继续运行）
    coban_remind_min = (5, 10, 13)     # coban 锁单后第几分钟还没付款就再提醒一次（付款单 15 分钟有效）

    def paying(self) -> bool:
        return any(not t.done() for t in self.pay_watch.values())

    def near_sale(self, s: float = 120) -> bool:
        return bool(self.cfg.window_start) and abs(self.cfg.window_start.timestamp() - self.clock.now()) < s

    def auth_record(self, where: str, booth: bool | None, coban: bool | None = None, clicks: int | None = None) -> None:
        """登录检查记录（logs/auth-checks.jsonl）：只有时间和真 / 假，没有 Cookie。用来算授权一般能保持多久。
        clicks：自动授权点了几次（>0 = 真的重新授权了，coban 的 2 小时从这一刻算起）。"""
        try:
            AUTH_LOG.parent.mkdir(parents=True, exist_ok=True)
            rec = {"ts": round(time.time()), "where": where, "booth": booth, "coban": coban}
            if clicks is not None:
                rec["clicks"] = clicks
            with AUTH_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    @staticmethod
    def last_coban_auth(path=None) -> float | None:
        """上一次真正走完 coban 授权的时刻（logs/auth-checks.jsonl；以前的运行也算）。没有记录 = None。"""
        try:
            lines = (path or AUTH_LOG).read_text(encoding="utf-8").splitlines()[-500:]
        except OSError:
            return None
        for ln in reversed(lines):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            w = str(r.get("where") or "")
            if r.get("coban") is True and ((w.startswith("自动授权") and r.get("clicks", 1) > 0) or w == "恢复"):
                return float(r.get("ts") or 0) or None
        return None

    COBAN_REFRESH_AGE = 20 * 60          # 第 24 轮：授权超过这么久，进入高频窗口前重新授权一次
    COBAN_SESSION_S = 2 * 3600           # A 轮实测：coban 登录从授权起固定约 2 小时（保活不延长）

    async def coban_refresh_auth(self) -> str:
        """第 24 轮：进入高频窗口前重新授权 coban（coban 登录固定约 2 小时，A 轮 2 小时后付款页要求重新登录，多花约 3 秒）。
        只清 coban.pixiv.net 自己的 Cookie（pixiv 本身的登录在 .pixiv.net，不动），再在预开的 coban 页里自动授权（真实点击）。
        授权没成功 → 把原来的 Cookie 放回去（原来的登录还能用到它自己过期）。返回一句结果（测试用）。"""
        cfg = self.cfg
        if cfg.payment_type != "pixivcoban" or not cfg.coban_auto_auth or not getattr(cfg, "coban_refresh", True) \
                or cfg.dry_run or self.ctx is None:
            return "skip"
        T = cfg.window_start.timestamp() if cfg.window_start else None
        if T is not None and T - self.clock.now() < 60:
            log("离开售不到 1 分钟：不刷新 coban 授权（不在开售那一刻跳页面）", tag="login")
            return "late"
        if self.coban_authed_at is None:
            self.coban_authed_at = self.last_coban_auth()
        age = time.time() - self.coban_authed_at if self.coban_authed_at else None
        if age is not None and age < self.COBAN_REFRESH_AGE:
            log(f"coban 授权是 {age / 60:.0f} 分钟前做的（约 2 小时有效，到 "
                f"{time.strftime('%H:%M', time.localtime(self.coban_authed_at + self.COBAN_SESSION_S))}）→ 不用刷新", tag="login")
            return "fresh"
        if self.coban_authing or self.paying() or any(s.busy for s in self.shops.values()):
            log("正在授权 / 下单 / 付款：这次不刷新 coban 授权", tag="login")
            return "busy"
        t = time.perf_counter()
        try:
            allc = await self.ctx.cookies(COBAN_HOME)
        except Exception as e:
            log(f"读不到 coban 的 Cookie（{e!r}）→ 不刷新"[:160], tag="login")
            return "error"
        own = [c for c in allc if str(c.get("domain") or "").lstrip(".") == "coban.pixiv.net"]

        def desc(c):
            e = c.get("expires") or -1
            return f"{c.get('name')}@{c.get('domain')}（{'会话' if e < 0 else f'{(e - time.time()) / 3600:.1f}h 后过期'}）"
        log("刷新 coban 授权（上次授权 " + (f"{age / 60:.0f} 分钟前" if age is not None else "时间不知道")
            + "；coban 登录固定约 2 小时，开售时过期付款页要先登录，A 轮因此多花约 3 秒）。coban 页的 Cookie（只列名字）："
            + ("coban.pixiv.net 自己的：" + ("、".join(desc(c) for c in own) or "没有")
               + f"；.pixiv.net 等共用的 {len(allc) - len(own)} 个（不动）"), tag="login")
        if not own:
            log("coban.pixiv.net 下没有它自己的 Cookie → 登录状态存在别处，没法单独刷新，保持原样", tag="login")
            return "no-cookie"
        await self.ctx.clear_cookies(domain=re.compile(r"^\.?coban\.pixiv\.net$"))
        try:
            await self.open_coban_prewarm()          # 重新打开 coban 首页（没有 Cookie = 未登录的首页，有「ログイン」）
        except Exception:
            pass
        ok = await self.coban_try_auto("开售前刷新")
        clicks = int((self.coban_last_auth or {}).get("clicks") or 0)
        ms = round((time.perf_counter() - t) * 1000)
        if ok and clicks > 0:
            log(f"✔ coban 授权已刷新（{ms}ms）：到 "
                f"{time.strftime('%H:%M', time.localtime(time.time() + self.COBAN_SESSION_S))} 之前付款页都不用再登录",
                tag="login")
            return "refreshed"
        try:
            await self.ctx.add_cookies([{k: c[k] for k in ("name", "value", "domain", "path", "expires", "httpOnly",
                                                             "secure", "sameSite") if k in c} for c in own])
            await self.open_coban_prewarm()
        except Exception as e:
            log(f"放回原来的 coban Cookie 失败：{e!r}"[:160], tag="login")
        if ok:
            log("清掉 coban.pixiv.net 的 Cookie 后 coban 仍是登录的 → 登录状态不在这些 Cookie 里，没法这样刷新；"
                "已放回原样（开售时如果过期，付款页会自动授权，约多 3 秒）", tag="login")
            return "no-effect"
        cok, _ = await self.coban_auth_state()
        log(f"⚠ 重新授权没成功 → 已把原来的 coban Cookie 放回，现在 coban {'仍是登录的' if cok else '没登录'}", tag="login")
        if cok is False:
            await self.coban_auth_alert("开售前刷新没成功")
            self.spawn(self.wait_coban_auth(600))
        return "failed"

    async def coban_auth_state(self) -> tuple[bool | None, str]:
        """coban 是否登录：在预开的 coban 标签页里读 /api/v1/users/me（不在 coban 域名上就先回 coban 首页）。"""
        try:
            p = self.coban_page
            if p is None or p.is_closed() or urlparse(p.url).netloc != "coban.pixiv.net":
                await self.open_coban_prewarm()
                p = self.coban_page
            if p is None or p.is_closed():
                return None, "coban 标签页打不开"
            r = await asyncio.wait_for(p.evaluate(JS_COBAN_ME), 10)
        except Exception as e:
            return None, f"读不到 coban 登录状态 {e!r}"[:100]
        ok, det = coban_auth_verdict(r.get("s"))
        self.coban_checks.append((time.time(), ok))
        return ok, det

    async def coban_try_auto(self, where: str, tl: Timeline | None = None) -> bool:
        """coban 授权失效 → 在预开的 coban 标签页里自动走一遍授权（点「ログイン」→ 选择 pixiv 账号；第 16 轮）。
        成功返回 True（之后预开页停在已登录的 coban 首页）；关掉了 / 失败 / 正在付款时返回 False，交给提醒流程。"""
        if not self.cfg.coban_auto_auth or self.coban_authing or self.paying():
            return False
        self.coban_authing = True
        t = time.perf_counter()
        try:
            p = self.coban_page
            if p is None or p.is_closed():
                p = self.coban_page = await self.ctx.new_page()
            if urlparse(p.url).netloc != "coban.pixiv.net":
                await p.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
            r = await coban_auto_auth(p, timeout=45)
        except Exception as e:
            r = {"ok": False, "why": f"自动授权出错 {e!r}"[:120], "ms": round((time.perf_counter() - t) * 1000), "steps": []}
        finally:
            self.coban_authing = False
        self.coban_last_auth = r
        if r.get("ok") and int(r.get("clicks") or 0) > 0:
            self.coban_authed_at = time.time()
        log(f"coban 自动授权（{where}）：{auth_summary(r)}", tag="login")
        self.coban_auth_why = "" if r.get("ok") else str(r.get("why") or "")
        if not r.get("ok") and r.get("texts"):
            log(f"   停下时页面上的按钮：{r.get('texts')}", tag="login")
        if tl:
            tl.mark("coban 自动授权", f"{'✔' if r.get('ok') else '✘'} {r.get('why')}", start=t)
        self.auth_record(f"自动授权（{where}）", None, True if r.get("ok") else None, int(r.get("clicks") or 0))
        if r.get("ok"):
            self.coban_state["me"] = 200
            self.coban_checks.append((time.time(), True))
            try:
                if urlparse(self.coban_page.url).path not in ("", "/"):
                    await self.open_coban_prewarm()      # 回到 coban 首页（付款单页面要停在首页等）
            except Exception:
                pass
        return bool(r.get("ok"))

    async def coban_reauth(self, where: str, wait_s: float = 600) -> bool:
        """失效后的处理：先自动授权；不行再提醒你并等你登录（每 3 秒查一次）。"""
        if await self.coban_try_auto(where):
            return True
        await self.coban_auth_alert(where)
        return await self.wait_coban_auth(wait_s)

    async def coban_auth_alert(self, where: str) -> None:
        """coban 授权失效：提醒 + 打开 coban 首页给你登录。程序不替你点登录 / 本人確認（只打开页面）。"""
        self.coban_alerting = True
        log(f"🔑🔑 coban 登录 / 授权已失效（{where}）：开售付款时会先跳到 pixiv 的登录 /「本人確認」页再回来，"
            "第 4 轮因此多花了 38 秒。" + ("（自动授权没成功，原因见上一行）" if self.cfg.coban_auto_auth else "") +
            "现在请在 Chrome 里刚打开的 coban 标签页点「ログイン」（如果出现「本人確認 / 続ける」"
            "就点它），回到 coban 首页、看到余额就好了。程序每 3 秒查一次，恢复后自动继续，不用重启。", tag="login")
        sec = "安全确认页" in (self.coban_auth_why or "")
        if sec:
            log("🔑 这次停在 pixiv 的账号安全确认页（推荐パスキー / 2 段階認証）：在 Chrome 里点「スキップ」/「あとで」就行，"
                "不要点设置；点完会自动回到 coban", tag="login")
        await notify(self.cfg, (f"🔑 pixiv 弹出账号安全确认页（{where}）：请在 Chrome 里点「スキップ」" if sec else
                                f"🔑 coban 授权已失效（{where}），请马上在 Chrome 里登录 coban"),
                     event="need_human", title="🔑 coban 需要重新登录")
        beep()
        try:
            if self.coban_login_tab is None or self.coban_login_tab.is_closed():
                self.coban_login_tab = await self.ctx.new_page()
            await self.coban_login_tab.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
            await self.coban_login_tab.bring_to_front()
        except Exception as e:
            log(f"打开 coban 页失败（请自己打开 coban.pixiv.net 登录）：{e!r}"[:160], tag="login")

    async def wait_coban_auth(self, max_s: float) -> bool:
        """等你登录 coban：每 3 秒查一次（查的是预开的 coban 标签页，不碰你正在操作的那个）。恢复后关掉登录标签页、
        把预开的 coban 页重新打开一次（让它带上新的登录状态）。"""
        t_end = time.monotonic() + max_s
        while time.monotonic() < t_end and not self.stopping:
            await asyncio.sleep(3)
            ok, det = await self.coban_auth_state()
            if ok:
                self.coban_alerting = False
                self.coban_state["me"] = 200
                self.coban_authed_at = time.time()
                self.auth_record("恢复", None, True)
                log("✔ coban 登录已恢复，继续", tag="login")
                await notify(self.cfg, "✔ coban 登录已恢复", event="info", title="✔ coban 已登录")
                try:
                    if self.coban_login_tab and not self.coban_login_tab.is_closed():
                        await self.coban_login_tab.close()
                except Exception:
                    pass
                self.coban_login_tab = None
                await self.open_coban_prewarm()
                return True
        return False

    async def coban_watch(self) -> None:
        """coban 授权保活 + 检查（第 14 轮）：每 coban_ping_minutes 在预开的 coban 页里读一次 users/me——
        和你自己开着 coban 页一样，让它的登录尽量不因为长时间不用而过期；失效时提醒并等你登录。
        开售前后 2 分钟、正在付款时不查（不和抢购抢连接，不打扰付款页）。"""
        iv = self.cfg.coban_ping_minutes * 60
        if iv <= 0 or self.cfg.payment_type != "pixivcoban":
            return
        while not self.stopping:
            await asyncio.sleep(iv)
            if self.near_sale() or self.paying():
                continue
            ok, det = await self.coban_auth_state()
            self.auth_record("保活", None, ok)
            if ok is False:
                if await self.coban_try_auto("等待开售期间的定时检查"):
                    continue
                await self.coban_auth_alert("等待开售期间的定时检查")
                while not await self.wait_coban_auth(600) and not self.stopping:
                    await self.coban_auth_alert("仍未登录")

    async def final_auth_check(self, lead: float = 240) -> None:
        """开售前约 4 分钟最后检查一次 BOOTH 和 coban 的登录（定时检查的间隔可能刚好错过过期的那一刻）。
        还剩 2 分钟以上，够你重新点一次授权。"""
        if not self.cfg.window_start or self.drill:
            return
        wait = self.cfg.window_start.timestamp() - lead - self.clock.now()
        if wait < -(lead - 130):          # 离开售已经不到 130 秒：不查了（预检刚查过）
            return
        await asyncio.sleep(max(0.0, wait))
        if self.stopping:
            return
        ok, det = await self.login_state()
        cok = None
        if self.cfg.payment_type == "pixivcoban" and not self.paying():
            cok, cdet = await self.coban_auth_state()
            det += "；" + cdet
        self.auth_record("开售前", ok, cok)
        log(f"开售前最后一次登录检查：BOOTH {det}", tag="login")
        if ok is False and not self.login_alerting:
            self.spawn(self._relogin_bg("开售前检查"))
        if cok is False and not self.coban_alerting:
            if await self.coban_try_auto("开售前检查"):
                return
            await self.coban_auth_alert("开售前检查")
            self.spawn(self.wait_coban_auth(600))

    async def _relogin_bg(self, where: str) -> None:
        self.login_alerting = True
        try:
            await self.login_alert(where)
            await self.wait_login(600)
        finally:
            self.login_alerting = False

    async def ensure_shop_page(self, shop: Shop) -> None:
        """店铺标签页（浏览器加购用）。网络错误 / 错误页时重试。"""
        if shop.page and not shop.page.is_closed():
            return
        await self.sync_cookies_to_browser()
        shop.page = await self.ctx.new_page()
        for i in range(3):
            try:
                resp = await shop.page.goto(self.shop_url(shop), wait_until="domcontentloaded", timeout=15000)
                if resp is None or resp.status < 500:
                    return
            except Exception as e:
                if i == 2:
                    log(f"打开店铺页失败 {shop.sub}: {e!r}", tag="shop")
            await asyncio.sleep(0.5 * (i + 1))

    async def sync_cookies_to_browser(self) -> None:
        """只有 HTTP 引擎做过写操作时才把它的 Cookie 写回浏览器；否则浏览器的会话才是最新的，不能覆盖。"""
        if self.http_wrote and self.engine:
            await self.engine.push_cookies(self.ctx)

    async def http_cookies_fresh(self, tl: Timeline | None = None) -> None:
        """浏览器加购/结算后，HTTP 引擎要做需要登录状态的操作前，才把浏览器 Cookie 同步过来一次
        （ctx.cookies() 实测要几百毫秒到 2 秒，不放在每次加购之后的关键路径上）。"""
        if not (self.cookies_stale and self.engine and self.ctx):
            return
        t = time.perf_counter()
        try:
            await self.engine.refresh_cookies(self.ctx)
        except Exception as e:
            log(f"同步浏览器 Cookie 失败: {e!r}", tag="cookie")
        self.cookies_stale = False
        self.cookie_syncs.append(round((time.perf_counter() - t) * 1000))
        if tl:
            tl.mark("同步浏览器 Cookie → HTTP 引擎", f"第 {len(self.cookie_syncs)} 次", start=t, quiet=True)

    async def refresh_tabs(self) -> None:
        """进入开售窗口（开售前 lead_seconds 秒）时把预开的店铺页正常刷新一次、起跳页重新打开：
        和人在开售前刷新页面一样。浏览器在正常的页面加载里会自动完成 Cloudflare 的后台检查并更新放行凭证；
        如果出现需要人操作的验证，现在就提醒你，而不是等到开售那一刻。
        离开售不到 REFRESH_MIN_LEAD 秒时不刷新（重新打开的页面要重新建立连接、加载 reCAPTCHA，会和开售撞在一起）。"""
        if self.cfg.window_start and self.cfg.window_start.timestamp() - self.clock.now() < self.REFRESH_MIN_LEAD:
            log(f"离开售不到 {self.REFRESH_MIN_LEAD:.0f} 秒，不再刷新预开的页面（程序启动得晚；预检刚打开的页面本来就是新的）",
                tag="main")
            return
        age = time.monotonic() - self.preflight_done if self.preflight_done else None
        if age is not None and age < self.REFRESH_FRESH_S:
            # 第 25 轮：C 轮开售前 23 秒才启动，进窗口就刷新，正好撞上第一次轮询就有货 → 加购时页面在刷新，
            # 第一次加购失败（Execution context was destroyed），重试多花约 0.6 秒。预检刚开的页面不用刷新。
            log(f"页面是 {age:.0f} 秒前预检时刚打开的，不用再刷新", tag="main")
            return
        for shop in list(self.shops.values()):
            if shop.busy:
                continue
            try:
                if shop.page and not shop.page.is_closed():
                    await shop.page.reload(wait_until="domcontentloaded", timeout=20000)
                    if is_cf_challenge_html(await shop.page.content()):
                        await shop.page.bring_to_front()
                        beep()
                        await notify(self.cfg, f"⚠ [{shop.sub}] 店铺页出现 Cloudflare 验证，请在 Chrome 中完成（开售前）",
                                     event="need_human")
                if self.cfg.route == "direct_step3" and not shop.busy:
                    old, shop.launch = shop.launch, None
                    await self.open_launchpad(shop)
                    if old is not None and old is not shop.launch:
                        try:
                            await old.close()
                        except Exception:
                            pass
                if shop.launch2 is not None and not shop.busy:
                    await self.open_launchpad(shop, "launch2")     # 旧的那个在里面关掉
            except Exception as e:
                log(f"开售前刷新标签页失败（不影响）: {e!r}", tag=shop.sub)
        log("开售前已刷新店铺页和起跳页", tag="main")

    @staticmethod
    async def _tab_ping(page) -> bool | None:
        """标签页内发一个极小请求保活；返回这次是否新建了连接（None = 不知道）。"""
        try:
            r = await asyncio.wait_for(page.evaluate(JS_TAB_PING), 5)
            return r.get("nc") if isinstance(r, dict) else None
        except Exception:
            return None

    async def open_pay_prewarm(self, tl: Timeline | None = None) -> None:
        """预热 pixiv 支付确认页要用的资源和连接：在一个 pixiv.net 的标签页里（浏览器按顶级站点分区缓存和连接池，
        必须是 pixiv.net 顶级页面才能被支付页复用）请求支付页会加载的脚本；另开一个 paypal.com 的标签页
        保持到 PayPal 3D 验证页的连接。只是普通的 GET，不涉及任何验证。"""
        t = time.perf_counter()
        try:
            p = self.pay_page if self.pay_page and not self.pay_page.is_closed() else await self.ctx.new_page()
            self.pay_page = p
            for u in ("https://payment.pixiv.net/robots.txt", "https://www.pixiv.net/robots.txt"):
                try:
                    await p.goto(u, wait_until="domcontentloaded", timeout=15000)
                    if urlparse(p.url).netloc.endswith("pixiv.net"):
                        break
                except Exception:
                    continue
            r = await p.evaluate(JS_PAY_PREWARM, {"urls": PAY_PREWARM_URLS, "frames": PAY_PREWARM_FRAMES})
            if tl:
                tl.mark("浏览器：预热 pixiv 支付页资源", str(r)[:80], start=t)
        except Exception as e:
            log(f"预热支付页资源失败（不影响下单）: {e!r}", tag="preflight")
        if not self.cfg.pay_prewarm_paypal:
            return
        t = time.perf_counter()
        try:
            q = self.paypal_page if self.paypal_page and not self.paypal_page.is_closed() else await self.ctx.new_page()
            self.paypal_page = q
            await q.goto(PAYPAL_PREWARM_URL, wait_until="domcontentloaded", timeout=15000)
            r = await q.evaluate(JS_PAY_PREWARM, {"urls": PAYPAL_PREWARM_URLS})
            if tl:
                tl.mark("浏览器：预热 PayPal 连接", str(r)[:80], start=t)
        except Exception as e:
            log(f"预热 PayPal 连接失败（不影响下单）: {e!r}", tag="preflight")

    async def open_coban_prewarm(self, tl: Timeline | None = None, check: bool = False) -> None:
        """coban：预先打开 coban.pixiv.net 的首页（缓存好它的脚本 / 字体、建好连接，之后保活），
        预检时顺便看登录状态和余额。下单后 coban 支付页直接在这个标签页里打开（省掉新开标签页）。
        第 4 轮第 1 次：coban 没登录，跳 pixiv 授权再回来多花了 38 秒——这一步必须在开售前做完。"""
        t = time.perf_counter()
        try:
            p = self.coban_page if self.coban_page and not self.coban_page.is_closed() else await self.ctx.new_page()
            self.coban_page = p
            await p.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
            if not check:
                return
            r = await asyncio.wait_for(p.evaluate(JS_COBAN_STATUS), 10)
            bal, shape = coban_balance(r.get("balance"))
            need = sum(st.price for st in self.items.values())
            self.coban_state = {"me": r.get("me"), "balance": bal, "need": need}
            note = f"登录 {'✔' if r.get('me') == 200 else '✘ status=' + str(r.get('me'))}；余额 {bal if bal is not None else '读不到'}" \
                   f"（{shape}）；要买的商品合计 {need} 円 + 运费"
            if tl:
                tl.mark("浏览器：预开 coban 页 + 登录 / 余额检查", note, start=t)
            if r.get("me") != 200:
                pass        # 预检里接着提醒并等你登录（preflight_http → coban_auth_alert / wait_coban_auth）
            elif bal is not None and need and bal < need:
                log(f"⚠⚠ coban 余额 {bal} 不够付商品合计 {need} 円（还没算运费）：请先充值", tag="preflight")
                await notify(self.cfg, f"⚠ coban 余额 {bal} 不够（商品合计 {need} 円）", event="need_human",
                             title="⚠ coban 余额不够")
        except Exception as e:
            log(f"预开 coban 页失败（不影响下单，支付页会现开）: {e!r}", tag="preflight")

    async def open_coban_pay(self, url: str, tl: Timeline):
        """coban 支付页：直接在预开的 coban 标签页里打开（不用新开标签页、不用先同步 Cookie——coban 用自己的登录）。
        用掉之后后台再预开一个，给同一次运行里的下一件商品。"""
        p, self.coban_page = self.coban_page, None
        if p is None or p.is_closed():
            return await self.open_in_browser(url, tl, "支付页")
        t = time.perf_counter()
        # 第 16 轮：create 返回时 coban 订单已经锁住，付款页打开不在比赛里 → 不等它，马上回去处理下一件
        nav = asyncio.ensure_future(p.goto(url, wait_until="commit", timeout=30000))

        async def opened() -> None:
            try:
                await nav
                tl.mark("浏览器打开支付页（预开的 coban 页，后台）", p.url[:70], start=t, quiet=True)
            except Exception as e:
                tl.mark("预开的 coban 页打开失败 → 新开", repr(e)[:80], start=t)
                try:
                    q = await self.ctx.new_page()
                    await q.goto(url, wait_until="commit", timeout=30000)
                    log(f"coban 付款页改在新标签页打开：{q.url[:70]}（请在那里付款）", tag=tl.name)
                except Exception as e2:
                    log(f"coban 付款页打不开，请手动打开：{url}（{e2!r}）"[:200], tag=tl.name)
                return
            try:
                await p.bring_to_front()
            except Exception:
                pass
        self.spawn(opened())
        if not self.all_done():
            self.spawn(self.open_coban_prewarm())
        return p

    async def pay_warm_tick(self) -> None:
        """保活：支付预热页（pixiv）和 PayPal 页各发一轮极小请求。"""
        self.last_pay_tick = time.monotonic()
        jobs = []
        if self.pay_page and not self.pay_page.is_closed():
            jobs.append(self.pay_page.evaluate(JS_PAY_PREWARM, {"urls": PAY_PREWARM_URLS, "frames": PAY_PREWARM_FRAMES}))
        if self.paypal_page and not self.paypal_page.is_closed():
            jobs.append(self.paypal_page.evaluate(JS_PAY_PREWARM, {"urls": PAYPAL_PREWARM_URLS}))
        for j in jobs:
            try:
                await asyncio.wait_for(j, 9)
            except Exception:
                pass

    async def check_egress(self, tl: Timeline) -> None:
        """对比浏览器和 HTTP 引擎的出口 IP（Cloudflare /cdn-cgi/trace）。
        不一致 = 两边走的网络不同（比如 Chrome 走系统代理、Python 直连）：Cloudflare 的放行凭证和 IP 绑定，
        HTTP 写请求会被要求验证；而且直连线路可能本身就不稳定。"""
        t = time.perf_counter()
        js = "() => fetch('/cdn-cgi/trace', {cache: 'no-store'}).then(r => r.text()).catch(e => 'ERR ' + e)"
        try:
            br_txt, ht = await asyncio.gather(self.token_page.evaluate(js), self.engine.trace())
        except Exception as e:
            tl.mark("出口 IP 对比", f"失败 {e!r}"[:80], start=t)
            return
        br = parse_trace(br_txt)
        if br.get("ip"):
            self.egress_ip = br["ip"]

        rel = egress_relation(br.get("ip"), ht.get("ip"), br.get("loc"), ht.get("loc"))
        same = rel == "same"
        word = {"same": "一致 ✔", "same_net": "同网段、不同 IP ⚠（代理出口有多个 IP）", "different": "不一致 ⚠"}[rel]
        note = (f"浏览器 {mask_ip(br.get('ip'))}({br.get('loc', '?')}) / HTTP {mask_ip(ht.get('ip'))}({ht.get('loc', '?')})"
                f" {word}")
        tl.mark("出口 IP 对比（Cloudflare trace）", note, start=t)
        self.egress_same = same
        if rel == "same_net":
            self.egress_mismatch.append(note)
            log("⚠ 浏览器和 HTTP 引擎走的是同一个代理出口网段，但这次拿到的是不同 IP（#后面的标记不同）："
                "代理软件按连接轮换出口 IP（负载均衡 / 多 IP 节点）。第 3 轮的两次这种情况下 HTTP 确认页照常 200、"
                "没被 Cloudflare 拦；想彻底一致：V2RayN 里只选一个节点，关掉负载均衡 / 自动切换", tag="preflight")
        elif not same:
            self.egress_mismatch.append(note)
            log("⚠ 浏览器和 HTTP 引擎的出口 IP 不一致：两边走的网络不同（常见：Chrome 走代理/加速器，Python 直连）。"
                "影响：① HTTP 写请求（加购）会被 Cloudflare 要求验证；② 直连线路可能不稳定、经常超时。"
                "解决：config.yaml 里 http_proxy 填你代理软件的 HTTP 代理地址（如 http://127.0.0.1:7890），"
                "或把代理软件切到 TUN/全局模式", tag="preflight")

    PREMINT_LEAD = 10.0        # 计划开售前几秒开始准备备用令牌
    PREMINT_MAX_AGE = 100.0    # 备用令牌超过这个秒数就不用（reCAPTCHA 令牌 2 分钟过期，留余量）
    PREMINT_EVERY = 90.0       # 没用掉的话每隔多久换一个新的（< PREMINT_MAX_AGE，保证随时有一个能用）
    PREMINT_SPAN = 1800.0      # 没写 window.end 时，计划开售后最多准备 30 分钟

    def take_premint(self) -> dict | None:
        """取走备用令牌（只能用一次）。太旧、没有、或者本次运行已经停用时返回 None。取走后通知滚动任务马上补一个。"""
        pm, self.premint = getattr(self, "premint", None), None
        if not pm or getattr(self, "premint_off", False):
            return None
        used = getattr(self, "premint_used", None)
        if used:
            used()
        age = time.perf_counter() - pm["t1"]
        if age > self.PREMINT_MAX_AGE:
            return None
        return {**pm, "premint": True, "age_s": round(age, 1)}

    def premint_used(self, clear_page: bool = True) -> None:
        """备用令牌被用掉了（或者可能被用掉了）：本地作废、清掉起跳页里那份、叫醒滚动任务补一个新的。
        浏览器结算路线用的是起跳页里的那份，用没用到 Python 这边不一定知道——只要那个起跳页结算过一次就当作用掉，
        宁可浪费一个，也不重复提交同一个令牌。"""
        self.premint = None
        pg = getattr(self, "premint_page", None)
        self.premint_page = None
        if clear_page and pg is not None and not pg.is_closed():
            self.spawn(set_premint(pg, None))
        ev = getattr(self, "premint_wake", None)
        if ev is not None:
            ev.set()

    def premint_window(self) -> tuple[float, float] | None:
        cfg = self.cfg
        if not cfg.token_premint or self.drill:
            return None
        if not cfg.window_start:          # 没写开售时间（补货监控）：一直滚动（模板提交要用）
            now = self.clock.now()
            return now, now + 30 * 86400
        # 第 21 轮：跟高频监控一起开始（卖家可能提前几分钟上架；以前是开售前 10 秒）
        a = cfg.window_start.timestamp() - max(self.PREMINT_LEAD, cfg.lead_seconds)
        b = cfg.window_end.timestamp() if cfg.window_end else cfg.window_start.timestamp() + self.PREMINT_SPAN
        return a, b + (cfg.cancel_watch_minutes + 20) * 60     # 卖完后继续盯期间也要有（取消放回时一样快）

    async def publish_premint(self, token: str) -> None:
        """只有一个店铺时，把备用令牌也放进它的起跳页：浏览器结算路线（--route early）取确认页时直接用。"""
        shops = list(self.shops.values())
        if len(shops) != 1:
            return
        pg = shops[0].launch
        if pg is not None and not pg.is_closed() and await set_premint(pg, token):
            self.premint_page = pg

    async def premint_loop(self) -> None:
        """实验（checkout.token_premint）：从计划开售前 PREMINT_LEAD 秒到 window.end（没写就是开售后 30 分钟），
        一直保持手里有一个「生成不到 PREMINT_EVERY 秒」的 reCAPTCHA 令牌（官方脚本、同样的 site key / action，
        2 分钟内有效、只能用一次）。用掉了立刻补，没用掉每 90 秒换一个。卖家说 20:00、实际 20:05 上架也照样有。
        令牌在单独的起跳页里生成，不碰加购 / 结算用的页面和连接。30 分钟大约生成 20 次。
        提交被拒（仍是确认页 / 403 / 422）且用的是备用令牌 → 本次运行停用。"""
        w = self.premint_window()
        if not w or not self.caps["token"]:
            return
        a, b = w
        if self.clock.now() > b:
            return
        await asyncio.sleep(max(0.0, a - self.clock.now()))
        self.premint_wake = asyncio.Event()
        n = fails = 0
        while not self.all_done() and self.clock.now() < b and not self.premint_off:
            r = await self.get_token(fresh=True)
            if r.get("ok") and not self.premint_off:
                self.premint = r
                n += 1
                await self.publish_premint(r["token"])
                if n == 1:
                    log(f"备用令牌：已备好（生成 {fmt_ms(r.get('ms'))}）。到 {time.strftime('%H:%M:%S', time.localtime(b))} 为止"
                        f"每 {self.PREMINT_EVERY:.0f} 秒换新、用掉立刻补", tag="token")
            else:
                fails += 1
                log(f"备用令牌生成失败（{r.get('err')}），发现有货时照常现场生成", tag="token")
                if fails >= 3:
                    break
            try:
                await asyncio.wait_for(self.premint_wake.wait(), self.PREMINT_EVERY)
            except asyncio.TimeoutError:
                pass
            self.premint_wake.clear()
        self.premint = None
        if getattr(self, "premint_page", None) is not None:
            await set_premint(self.premint_page, None)
        log(f"备用令牌：结束（共生成 {n} 个）", tag="token")

    async def get_token(self, fresh: bool = False) -> dict:
        if not fresh:
            pm = self.take_premint()
            if pm:
                t = time.perf_counter()
                return {**pm, "t0": t, "t1": t}
        t0 = time.perf_counter()
        if not self.token_page or self.token_page.is_closed():
            await self.open_token_page()
        r = await recaptcha_token(self.token_page) if self.caps["token"] else {"ok": False, "err": "起跳页不可用"}
        r["t0"], r["t1"] = t0, time.perf_counter()
        return r

    # ================================================================== HTTP 引擎：监控
    def on_result(self, iid: int, r: dict, sent: float, recv: float) -> None:
        d = r.get("data")
        if not d:
            return
        touched = set()
        for st in self.pending():
            if st.cfg.id != iid or sent < st.latest_sent:
                continue          # 比已处理的响应更早发出的请求（乱序返回），忽略
            st.latest_sent = sent
            if not st.shop_uuid and d.get("shop"):
                self.adopt_published(st, d)
            summary = ",".join(f"{v['id']}:{v.get('status')}" for v in d.get("variations") or []
                               if not st.cfg.variation_ids or v["id"] in st.cfg.variation_ids)
            if summary != st.last_status:
                log(f"商品 {st.cfg.id}{(' ' + st.cfg.label) if st.cfg.label else ''} 状态变化: "
                    f"{st.last_status or '-'} → {summary}（请求发出 {wall_of(sent)}，耗时 {(recv - sent) * 1000:.0f}ms）",
                    tag="poll")
                st.last_status = summary
            picks = pick_variations(d, st.cfg.variation_ids)
            if self.drill_until and sent < self.drill_until:
                picks = []        # 演练：解锁前一律当作未开售
            if picks and recv < st.sold_hold:
                st.latest_pick, st.pos = None, None      # 接口还没更新的「有货」，等它先变成无货
                continue
            if picks:
                st.seen_available = True
                if st.sold_at:
                    log(f"商品 {st.cfg.id} 又有货了（卖完 {(self.clock.now() - st.sold_at) / 60:.1f} 分钟后，可能是有人没付款被取消）",
                        tag="poll")
                    st.sold_at = 0.0
                st.latest_pick = picks[0]
                if st.pos is None:
                    st.pos = Detection(iid, sent, recv, st.neg_sent, st.neg_recv, r.get("http", ""))
                touched.add(st.shop_sub)
            else:
                st.latest_pick, st.pos = None, None
                st.neg_sent, st.neg_recv = sent, recv
                st.sold_hold = 0.0
                if st.seen_available and not st.sold_at:
                    st.sold_at = self.clock.now()
                    if self.cfg.cancel_watch_minutes:
                        log(f"商品 {st.cfg.id} 卖完了 → 继续盯 {self.cfg.cancel_watch_minutes:g} 分钟（别人锁单不付款，"
                            f"15 分钟后会放回；约 {time.strftime('%H:%M', time.localtime(time.time() + 870))}~"
                            f"{time.strftime('%H:%M', time.localtime(time.time() + 1020))} 是高峰，那段时间回到最高频率）",
                            tag="poll")
        for sub in touched:
            self.kick(self.shops[sub])

    def adopt_published(self, st: ItemState, d: dict) -> None:
        """预检时还没公开（404）的商品第一次读到数据：补上店铺信息。"""
        sub, uuid = d["shop"]["subdomain"], d["shop"]["uuid"]
        st.shop_sub, st.shop_uuid, st.name = sub, uuid, (d.get("name") or "")[:40]
        st.ship_hint = st.ship_hint or ship_from_item(d)
        st.kind = item_kind(d.get("variations"))
        new = sub not in self.shops
        shop = self.shops.setdefault(sub, Shop(sub, uuid))
        shop.uuid = shop.uuid or uuid
        if new and self.ctx is not None:
            self.spawn(self.prepare_late_shop(shop))
        if self.hmon:
            self.hmon.targets[st.cfg.id] = sub
        self._check_vids(st, d)
        log(f"商品 {st.cfg.id} 已公开：「{st.name}」 店铺={sub} 状态="
            f"{[(v['id'], v.get('status')) for v in d.get('variations') or []]}", tag="poll")

    async def prepare_late_shop(self, shop: Shop) -> None:
        """预检时还不知道的店铺（商品 404、配置里没写 shop）：第一次读到时补开店铺页和两个起跳页。
        这一次多半来不及（商品可能已经能买了），但取消放回 / 下一件能用上。配置里写上 shop 就不会这样。"""
        log(f"店铺 {shop.sub} 预检时不知道（配置里没写 shop）→ 现在补开页面；下次请在配置里写上店铺", tag="poll")
        try:
            await self.ensure_shop_page(shop)
            if not shop.csrf:
                shop.csrf = await self.token_for(shop)
            if self.caps["token"]:
                if not self._page_ok(shop.launch):
                    await self.open_launchpad(shop)
                if self.templates and not self._page_ok(shop.launch2):
                    await self.open_launchpad(shop, "launch2")
        except Exception as e:
            log(f"补开页面失败（不影响，会现场打开）: {e!r}", tag=shop.sub)

    def kick(self, shop: Shop) -> None:
        if shop.busy:
            return
        picks = [(st, st.latest_pick) for st in self.pending() if st.shop_sub == shop.sub and st.latest_pick]
        if not picks:
            return
        dets = [st.pos for st, _ in picks if st.pos]
        if not dets:
            return
        shop.busy = True
        if self.hmon:     # 正在购买的商品暂停轮询，把请求额度让给其它商品
            self.hmon.pause({st.cfg.id for st, _ in picks})
        det = min(dets, key=lambda d: d.recv)
        log(f"🚀 发现可购买: {[(s.cfg.id, v['id']) for s, v in picks]}", tag="poll")
        notify_hold()                   # 购买关键窗口：「发现有货」这类不急的推送等窗口过了再发（第 18 轮）
        if not self.drill:
            self.spawn(notify(self.cfg, f"🚀 发现可购买 [{shop.sub}] {[(s.cfg.id, v['id']) for s, v in picks]}，正在下单",
                              event="detected", title="🚀 发现有货，正在下单"))
        self.spawn(self._purchase_entry(shop, picks, det))
        self.warm_on_detect()

    def warm_on_detect(self) -> None:
        """发现有货、购买任务已经排上之后调用：顺手唤醒支付段的连接（pixiv / reCAPTCHA / PayPal）。它们要到约 1 秒后
        （提交订单之后）才用到，即使连接断了，重新握手（约 200ms）也和加购、确认页、提交同时进行，不占用购买请求的时间；
        BOOTH 的连接不在这里碰（加购马上就要用）。最近一次保活还不到 PAY_WARM_ON_DETECT 秒时连接肯定还活着，不发。"""
        if time.monotonic() - getattr(self, "last_pay_tick", 0.0) > self.PAY_WARM_ON_DETECT:
            self.spawn(self.pay_warm_tick())

    async def _purchase_entry(self, shop: Shop, picks, det: Detection) -> None:
        try:
            await self.purchase_http(shop, picks, det)
        except Exception as e:
            log(f"下单流程异常: {e!r}", tag=f"buy:{shop.sub}")
            await notify(self.cfg, f"✘ [{shop.sub}] 下单流程异常，请人工检查: {e!r}")
        finally:
            for st, _ in picks:
                st.pos, st.latest_pick = None, None   # 失败重试要等新的「有货」响应
            if self.hmon:
                self.hmon.resume({st.cfg.id for st, _ in picks})
            shop.busy = False
            if not self.all_done():
                self.kick(shop)   # 同店铺在这期间又有别的商品上架

    # 计划开售时刻附近的保活安排：开售前 KA_PRE_FIRE 秒补一次（保证开售那一刻所有连接空闲不超过这么久），
    # [开售 − KA_QUIET_BEFORE, 开售 + KA_QUIET_AFTER] 之间不发保活（这段时间是真正的购买请求在用连接）。
    KA_PRE_FIRE, KA_QUIET_BEFORE, KA_QUIET_AFTER = 2.0, 0.5, 8.0
    PAY_WARM_ON_DETECT = 3.0
    EGRESS_EVERY = 60.0
    REFRESH_MIN_LEAD = 20.0
    REFRESH_FRESH_S = 180.0         # 第 25 轮：预检结束不到这么久，进入窗口时不刷新页面
    preflight_done: float = 0.0

    def ka_delay(self, interval: float) -> float:
        """下一次保活前要等多久。平时 = interval；设置了计划开售时刻（window.start）时按上面的安排避开开售瞬间。
        没有计划时刻（补货监控）时靠 interval 本身：连接空闲最多 interval 秒，远小于实测会被断开的 14~36 秒。"""
        if not self.cfg.window_start or self.drill:
            return interval
        sale, now = self.cfg.window_start.timestamp(), self.clock.now()
        pre, q0, q1 = sale - self.KA_PRE_FIRE, sale - self.KA_QUIET_BEFORE, sale + self.KA_QUIET_AFTER
        nxt = now + interval
        if now < pre - 0.05 and nxt > pre:
            return pre - now                       # 落在「开售前 2 秒」这一刻
        if q0 <= now < q1 or q0 <= nxt < q1:
            return max(0.05, q1 - now)             # 安静期：跳到开售后再继续
        return interval

    async def keepalive_http(self) -> None:
        """定时给结算域名、空闲的店铺域名发 HEAD，保持 TCP/TLS/HTTP2 连接一直是热的；
        起跳页同时保持到结算域名和 google（reCAPTCHA）的连接。"""
        ka = self.cfg.keepalive_seconds
        while not self.all_done():
            await asyncio.sleep(self.ka_delay(ka))
            now = time.monotonic()
            urls = [LAUNCHPAD] + [f"https://{s.sub}.booth.pm/robots.txt" for s in self.shops.values()
                                  if now - self.engine.last_used.get(f"{s.sub}.booth.pm", 0) > ka]
            rs = await asyncio.gather(*[self.engine.ping(u) for u in urls])
            for u, r in zip(urls, rs):
                if r.get("cf") and u == LAUNCHPAD and self.caps["checkout"]:
                    self.caps["checkout"] = False
                    log("⚠ 结算域名开始拦截 HTTP 请求 → 结算改用浏览器页面", tag="keepalive")

    async def keepalive_tabs(self) -> None:
        """浏览器自己的连接（加购、结算、pixiv 支付页、PayPal 3D 页走的都是浏览器，不是 HTTP 引擎的连接）：
        每 tab_keepalive_seconds 秒在预开的标签页里各发一个极小请求。实测浏览器的连接空闲 14~36 秒就可能被断开，
        之后第一个请求要重新握手（+200ms），所以间隔比 HTTP 引擎的短。"""
        last_egress = time.monotonic()
        while not self.all_done():
            await asyncio.sleep(self.ka_delay(self.cfg.tab_keepalive_seconds))
            jobs = []
            if self.token_page and not self.token_page.is_closed():
                jobs.append(self._eval_quiet(self.token_page, JS_KEEPALIVE_PAGE, RECAPTCHA_SRC))
                jobs.append(self._eval_quiet(self.token_page, JS_PAY_PREWARM, {"urls": [], "frames": TOKEN_PREWARM_FRAMES}))
            jobs.append(self.pay_warm_tick())
            pings = []
            if self.cfg.tab_keepalive:     # 正在购买的店铺不用保活：它的页面正在发真正的请求
                pings = [self._tab_ping(p) for s in self.shops.values() if not s.busy for p in (s.page, s.launch, s.launch2)
                         if p is not None and not p.is_closed()]
            if self.pay_page and not self.pay_page.is_closed():
                pings.append(self._tab_ping(self.pay_page))
            if self.coban_page and not self.coban_page.is_closed():
                pings.append(self._tab_ping(self.coban_page))
            rs = await asyncio.gather(*jobs, *pings)
            ncs = [x for x in rs[len(jobs):] if x is not None]
            reset = self.note_reconnects(ncs)
            if reset or time.monotonic() - last_egress > self.EGRESS_EVERY:
                last_egress = time.monotonic()
                await self.watch_egress()

    def note_reconnects(self, ncs: list[bool]) -> bool:
        """保活时 ≥2 个标签页（不同域名）同时重新建立连接 = 本机代理 / 网络把所有连接一起断了（第 2 轮 L8：
        所有域名总是同一时刻断开）。保活间隔内连接本来不会因为空闲被断；还出现说明线路不稳，开售那一刻可能多 200~300ms。"""
        n = sum(ncs)
        if n < 2 or n * 2 < len(ncs):
            return False
        self.conn_resets = getattr(self, "conn_resets", 0) + 1
        now = time.monotonic()
        if now - getattr(self, "_reset_logged", 0.0) > 60:
            self._reset_logged = now
            log(f"⚠ 保活时 {n}/{len(ncs)} 个标签页的连接同时重新建立（本次运行第 {self.conn_resets} 次）："
                f"本机代理 / 网络在断开连接。开售前请把代理固定在一个节点（关掉自动测速切换、"
                f"「切换节点时断开连接」），避免开售那一刻重新握手、或者出口 IP 变化触发 Cloudflare 验证", tag="keepalive")
        return True

    async def watch_egress(self) -> None:
        """运行中定时看浏览器的出口 IP 有没有变（Cloudflare 的放行凭证和 IP 绑定，变了可能要重新验证）。"""
        if not (self.token_page and not self.token_page.is_closed()):
            return
        js = "() => fetch('/cdn-cgi/trace', {cache: 'no-store'}).then(r => r.text()).catch(e => '')"
        try:
            ip = parse_trace(await asyncio.wait_for(self.token_page.evaluate(js), 8)).get("ip")
        except Exception:
            return
        if not ip:
            return
        first = getattr(self, "egress_ip", None)
        if first is None:
            self.egress_ip = ip
        elif ip != first and ip != getattr(self, "_egress_warned", None):
            self._egress_warned = ip
            self.egress_changes = getattr(self, "egress_changes", 0) + 1
            msg = ("⚠ 浏览器的出口 IP 变了（代理换了节点？）。Cloudflare 的放行凭证和 IP 绑定，加购 / 结算可能被要求重新验证："
                   "开售前请固定代理节点；如果店铺页出现验证，请在 Chrome 里完成")
            log(msg, tag="keepalive")
            await notify(self.cfg, msg, event="need_human")

    @staticmethod
    async def _eval_quiet(page, js, arg=None) -> None:
        try:
            await asyncio.wait_for(page.evaluate(js, arg), 9)
        except Exception:
            pass

    # ================================================================== HTTP 引擎：下单
    def save_netlog(self, name: str, entries: list[dict]) -> None:
        """把一段对话记录写到 logs/netlog-<name>-<时间>.jsonl，并在日志里打印按域名的汇总。"""
        if not self.netlog or not entries:
            return
        try:
            path = LOG_DIR / f"netlog-{name.replace(':', '_')}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
            nl = NetLog(None)
            nl.entries, nl.marks = list(entries), [m for m in self.netlog.marks]
            nl.dump(path)
            log(f"浏览器 ↔ 服务器对话记录（{len(entries)} 个请求）：{path.name}", tag="net")
            for line in nl.summary():
                log("  " + line, tag="net")
        except Exception as e:
            log(f"保存对话记录失败（不影响下单）：{e!r}", tag="net")

    async def _netlog_after(self, tag: str, w0: float) -> None:
        """下单结束后再记录几秒（pixiv / PayPal 页面的后续请求），然后保存这一段。
        进入了 coban / 3D 支付页时一直记到支付观察结束（付款完成 / 明确取消 / 超时 / Ctrl+C），
        这样「支払う 可点 → 点击 → coban 返回 → BOOTH 订单结果」都在同一份记录里。"""
        await asyncio.sleep(8)
        w = self.pay_watch.get(tag)
        if w is not None and not w.done():
            await asyncio.wait({w}, timeout=max(self.watch_seconds, self.coban_watch_seconds) + 5)
        if self.netlog:
            self.netlog.stop(tag)
            self.save_netlog(tag, self.netlog.between(w0 - 1, time.time()))

    async def purchase_http(self, shop: Shop, picks: list[tuple[ItemState, dict]], det: Detection) -> None:
        w0 = time.time() - (time.perf_counter() - det.recv)
        if self.netlog:
            self.netlog.start(f"buy:{shop.sub}")
        try:
            await self._purchase_http(shop, picks, det)
        finally:
            if self.netlog:
                self.netlog_pending.add(self.spawn(self._netlog_after(f"buy:{shop.sub}", w0)))

    async def _purchase_http(self, shop: Shop, picks: list[tuple[ItemState, dict]], det: Detection) -> None:
        cfg, tag = self.cfg, f"buy:{shop.sub}"
        if self.login_alerting:
            # 登录失效、正在等你重新登录：先不加购（否则每次发现有货都会加购一次、到结算页再失败）
            log("BOOTH 登录失效中：等你登录后再下单（登录恢复后马上继续）", tag=tag)
            t_w = time.monotonic()
            while self.login_alerting and not self.stopping and time.monotonic() - t_w < 600:
                await asyncio.sleep(0.3)
        tl = Timeline(tag, t0_perf=det.recv)
        if self.drill_until:
            tl.mark("（演练）模拟开售时刻", at=self.drill_until, quiet=True)
        if det.neg_sent:
            tl.mark("上一次「无货」轮询：发出", at=det.neg_sent, quiet=True)
            tl.mark("上一次「无货」轮询：收到", at=det.neg_recv, start=det.neg_sent, quiet=True)
        tl.mark("「有货」轮询：发出", at=det.sent, quiet=True)
        tl.mark("发现有货（起点）", f"轮询 {det.http or '?'}", start=det.sent, at=det.recv)
        if det.neg_sent:
            log(f"检测窗口：上架发生在 {wall_of(det.neg_sent)} ~ {wall_of(det.recv)} 之间，"
                f"最坏检测延迟 ≤ {(det.recv - det.neg_sent) * 1000:.0f}ms", tag=tag)
        if self.drill_until:
            log(f"（演练）模拟开售 → 发现有货：{(det.recv - self.drill_until) * 1000:.0f}ms", tag=tag)
        if cfg.window_start and not self.drill:
            # 和计划开售时刻对比（NTP 校准后的时间）：如果开售之后的轮询仍显示无货，说明商品接口/开售切换本身有延迟，
            # 这段时间靠提高轮询频率也追不回来——用来判断要不要做「到点直接加购」
            sale = cfg.window_start.timestamp()
            now_perf, now_wall = time.perf_counter(), self.clock.now()

            def rel_sale(perf: float) -> float:
                return (now_wall - (now_perf - perf) - sale) * 1000
            parts = []
            if det.neg_sent:
                parts.append(f"上一次「无货」轮询发出 {rel_sale(det.neg_sent):+.0f}ms")
            parts.append(f"「有货」轮询发出 {rel_sale(det.sent):+.0f}ms，收到 {rel_sale(det.recv):+.0f}ms")
            msg = "距计划开售时刻：" + "，".join(parts)
            log(msg, tag=tag)
            tl.mark("对照计划开售时刻", msg[8:], at=det.recv, quiet=True)
            self.sale_lags.append({"item": [s.cfg.id for s, _ in picks],
                                   "neg_sent": round(rel_sale(det.neg_sent)) if det.neg_sent else None,
                                   "pos_sent": round(rel_sale(det.sent)), "pos_recv": round(rel_sale(det.recv))})

        async with shop.lock:
            n_todo = len([1 for st, _ in picks if not st.done])
            http_checkout = self.caps["checkout"] and self.caps["token"] and (
                cfg.http_step3 or n_todo != 1 or not cfg.early_confirm_ms)
            todo = [(st, v) for st, v in picks if not st.done]
            todo = self.within_add_cap(todo, tl)
            spec = self.spec_usable(shop, todo)
            tl.mark("结算路线", ("模板提交（第 21 轮）：加购一返回就用模板 + 猜的金额提交，第二个起跳页取确认页兜底；"
                             f"令牌{'用滚动备好的' if self.premint is not None and not self.premint_off else '现场生成'}"
                             if spec else route_note(http_checkout, n_todo, cfg,
                                                     self.premint is not None and not self.premint_off))
                    + f"；商品 {sorted({st.cfg.id for st, _ in picks})}", at=det.recv, quiet=True)
            # 令牌与加购/确认页并行（模板提交：用滚动备好的令牌，没有就现在生成）
            tok_task = self.spawn(self.get_token()) if (http_checkout or spec) else None

            added: list[tuple[ItemState, dict]] = []
            early = None
            for st, v in todo:
                st.attempts += 1
                st.add_times.append(time.monotonic())
                add_t = self.spawn(self.cart_add(shop, v["id"], st.cfg.id, tl))
                if len(todo) == 1 and not http_checkout and not spec:
                    early = self.start_early_confirm(shop, add_t, tl, int(v.get("price") or 0) or None)
                if await add_t:
                    added.append((st, v))
            if not added:
                if early is not None:
                    early.add_done_callback(lambda f: f.cancelled() or f.exception())
                tl.print_table()
                return
            t_cart = time.perf_counter()
            expected = {str(v["id"]): 1 for _, v in added}
            expected_total = sum(int(v.get("price") or 0) for _, v in added) or None
            names = ", ".join(str(s.cfg.id) for s, _ in added)
            res = None
            if spec and len(added) == 1:
                res = await self.checkout_spec(shop, added[0], tok_task, expected, expected_total, tl)
                if res is None and http_checkout:
                    tok_task = self.spawn(self.get_token())
            if res is None:
                ensure_task = self.spawn(self.cart_ensure(shop, expected, tl))
                res = await self.checkout_once(shop, http_checkout, ensure_task, tok_task, expected, expected_total, tl,
                                               early=early)
            # 银行卡在点 pixiv 支付确认之前商品一直在购物车里：网络错误 / 错误页 / 提交被拒绝 / 结果不明确
            # 都可以安全地重走结算。重试前重新检查购物车（商品不在了 = 被买走 → 中止）。
            tries = 1
            ambiguous = False        # 之前有一次提交结果不明确（服务器可能已经受理）
            while (res.retryable and not cfg.dry_run and tries <= cfg.checkout_retries
                   and time.perf_counter() - det.recv < cfg.retry_seconds):
                if res.status == NEED_HUMAN and (res.submitted or "结果不明确" in res.detail):
                    ambiguous = True
                    rec = await self.recover_submitted(res, tl)      # 原页面后来到了支付页 → 不再重复提交
                    if rec is not None:
                        res = rec
                        break
                    # 请求已发出、结果未知。只在「商品仍明确显示有货」时才重新提交：
                    # - 有货：库存没被占（我们那笔没成立，或者平台付款时才扣库存）→ 重新提交最坏多一笔未付款订单，只会付一次；
                    # - 售罄 / 读不到：可能正是我们那笔占着库存，重新提交买不到、还会耽误去付那一笔 → 保留「结果未知」交给你
                    state, why = await self.stock_state(added, tl)
                    if state != "available":
                        res = CheckoutResult(
                            NEED_HUMAN, res.url,
                            f"提交结果未知，且商品{'已售罄（' + why + '）' if state == 'sold' else '库存读不到（' + why + '）'}"
                            f" → 没有自动重新提交（如果是我们那笔订单占着库存，重新提交也买不到）。"
                            f"请马上到 BOOTH 购买记录查看有没有这笔待付款订单，有就直接付款",
                            res.timings, res.amount, page=res.page, submitted=True)
                        break
                    log("提交结果未知，但商品仍显示有货 → 重新结算（最坏多出一笔未付款订单，只会付款一次）", tag=tag)
                sold = await self.sold_out(added, tl)                # 明确售罄 → 立即收尾，不再重试
                if sold:
                    res = CheckoutResult(FAILED, res.url, f"已售罄（{sold}），结束本次尝试；继续监控（有人取消时还能再抢）",
                                         res.timings, res.amount)
                    break
                tries += 1
                log(f"结算未完成（{res.status}：{res.detail[:100]}）→ 第 {tries} 次结算（还没进入 3D 验证，可以安全重试）", tag=tag)
                tl.mark(f"重试结算 #{tries}", res.detail[:60])
                ensure_task = self.spawn(self.cart_ensure(shop, expected, tl))
                tok_task = self.spawn(self.get_token()) if http_checkout and self.caps["checkout"] else None
                res = await self.checkout_once(shop, http_checkout and self.caps["checkout"], ensure_task, tok_task,
                                               expected, expected_total, tl)
            if ambiguous and res.status in (FAILED, ABORTED, CART_EMPTY):
                # 之前那次提交可能已被受理（库存可能在那时就分配给了我们），这次又失败：不能当作「没买到」
                res = CheckoutResult(NEED_HUMAN, res.url, f"之前有一次提交结果不明确，这次 {res.status}：{res.detail[:80]}。"
                                     f"请到 BOOTH 购买记录确认是否已有这笔订单", res.timings, res.amount)

        log(f"结算结果 {res.status} 金额={res.amount} {res.detail}", tag=tag)
        self.results.append(res)
        self.record_moments(tag, det.recv, t_cart, res)
        if self.drill and res.status == READY and not self.caps["cart"]:
            for _, v in added:   # 演练：浏览器加购的，用浏览器移出
                try:
                    await shop.page.evaluate(JS_CART_REMOVE, {"vid": v["id"]})
                except Exception:
                    pass
        if res.status in (SUCCESS, READY, NEED_COBAN, NEED_3DS, NEED_HUMAN, ABORTED, LOCKED):
            for s, _ in added:
                s.done = True
        elif (res.status == CART_EMPTY or "soldout" in res.detail or "售罄" in res.detail) and not res.submitted:
            # 加购成功后又确认没货了（被别人买走）：不算一次失败尝试，继续监控等有人取消；
            # 但商品接口显示售罄之前（最多 SOLD_HOLD_S 秒）不再触发
            for s, _ in added:
                s.soldouts += 1
                if s.soldouts <= 20:
                    s.attempts -= 1
                s.sold_hold = time.perf_counter() + SOLD_HOLD_S
            log(f"确认已被抢走/售罄 → 继续监控；商品接口显示售罄之前（最多 {SOLD_HOLD_S:.0f}s）不再重复加购", tag=tag)
        if res.status == NEED_LOGIN and not res.submitted:
            # 下单时才发现登录失效：不算失败次数（登录后下一次发现有货照常下单），马上提醒并打开登录页
            for s, _ in added:
                s.attempts -= 1
            if not self.login_alerting:
                self.login_alerting = True

                async def relogin():
                    try:
                        await self.login_alert("下单时")
                        await self.wait_login(600)
                    finally:
                        self.login_alerting = False
                self.spawn(relogin())
        if res.status == NEED_COBAN and res.t0 and (res.timings or {}).get("create_commit") is not None:
            # 第 16 轮实测（自己的店铺）：coban 的订单在 create 返回（跳 coban）时就生成了、库存变成 0（未付款也占住，
            # 15 分钟不付自动取消）→ 比赛终点在这里，之后的付款不在比赛里
            tl.mark("已锁单（coban：create 返回，订单已生成、库存已占住）", "15 分钟内付款即可",
                    at=res.t0 + res.timings["create_commit"] / 1000, quiet=True)
        if res.status in (LOCKED, NEED_COBAN) and res.page is not None:
            self.pay_watch[tag] = self.spawn(self.watch_payment(res.page, tag, names, tl=tl, coban=res.status == NEED_COBAN,
                                                                amount=res.amount))
        if self.drill and res.status == READY and self.caps["cart"]:
            t = time.perf_counter()
            sts = await asyncio.gather(*[self.engine.cart_set(shop.sub, v["id"], 0, shop.csrf) for _, v in added])
            tl.mark("（演练）移出购物车", str(sts), start=t)
        tl.print_table()
        self.reports.append(tl.table())
        tl.save()
        if res.status != SUCCESS and not self.drill:
            beep()
        extra = ""
        if res.status == NEED_COBAN:
            extra = f"\n付款期限约 {time.strftime('%H:%M:%S', time.localtime(time.time() + 15 * 60))}（coban 付款单 15 分钟有效）"
            if cfg.lock_only:
                extra = "\n锁单测试：不付款，这笔订单 15 分钟后自动取消"
            bal = (self.coban_state or {}).get("balance")
            if isinstance(bal, int) and isinstance(res.amount, int) and bal < res.amount:
                extra += (f"\n⚠ coban 余额 {bal} 不够付 {res.amount}（还差 {res.amount - bal}）：付款页上先点「チャージする」"
                          "充值，再回来点「支払う」")
        if res.status == LOCKED:
            extra = f"\n付款期限约 {time.strftime('%H:%M:%S', time.localtime(time.time() + 300))}（进入 3D 后约 5 分钟；越早确认越好，付款完成才占住库存）"
        await notify(cfg, f"{STATUS_MSG.get(res.status, res.status)} [{shop.sub}] 商品 {names} 金额 {res.amount}{extra}\n"
                          f"{res.detail}\n{res.url}", event=self.event_of(res.status),
                     title=f"{STATUS_MSG.get(res.status, res.status)[:20]} {names}")

    def record_moments(self, tag: str, t_det: float, t_cart: float, res: CheckoutResult) -> None:
        """5 个关键时间点（相对「收到有货响应」，单调时钟，毫秒）：
        ① 有货响应 ② 加购完成 ③ 提交请求实际发出 ④ 提交的响应到达（commit / HTTP 响应） ⑤ 支付按钮可点 / 进入 3D 验证页。"""
        T = res.timings or {}

        def rel(k):
            v = T.get(k)
            return round((res.t0 + v / 1000 - t_det) * 1000) if (res.t0 and isinstance(v, (int, float))) else None
        m = {"tag": tag, "status": res.status, "cart_done": round((t_cart - t_det) * 1000),
             "create_call": rel("create_call"), "create_sent": rel("create_sent"),
             "create_commit": rel("create_commit"), "pay_ready": rel("pay_ready"), "locked": rel("pay_locked"),
             "cookie_syncs": list(self.cookie_syncs), "end": round((time.perf_counter() - t_det) * 1000)}
        self.moments.append(m)
        log("关键时间点（ms，从收到有货响应算起）：加购完成 {cart_done} → 提交发出 {create_sent} → "
            "提交响应 {create_commit} → 支付按钮可点 {pay_ready} → 进入 3D {locked}".format(**m), tag=tag)

    async def stock_state(self, added, tl: Timeline) -> tuple[str, str]:
        """用公开的商品接口（HTTP，约 150ms，不带登录）看一眼要买的购买项：
        ("sold", 描述) 全部不可购买 / ("available", "") 至少一个还能买 / ("unknown", 原因) 读不到。"""
        if not self.engine:
            return "unknown", "没有 HTTP 引擎"
        t = time.perf_counter()
        try:
            rs = await asyncio.gather(*[self.engine.item(st.cfg.id, st.shop_sub or None, timeout=2) for st, _ in added])
        except Exception as e:
            return "unknown", repr(e)[:60]
        gone = []
        for (st, v), r in zip(added, rs):
            d = r.get("data")
            if not d:
                return "unknown", f"商品接口 status={r.get('status')}"
            vv = next((x for x in d.get("variations") or [] if x.get("id") == v["id"]), None)
            if vv is None or vv.get("status") == "addable_to_cart":
                return "available", ""
            gone.append(f"{v['id']}:{vv.get('status')}")
        tl.mark("重试前检查库存", "售罄 " + ", ".join(gone), start=t)
        return "sold", ", ".join(gone)

    async def sold_out(self, added, tl: Timeline) -> str:
        """重试前检查：要买的购买项都不可购买了 = 售罄（返回描述）；读不到时不能断定售罄，返回空串照常重试。"""
        state, why = await self.stock_state(added, tl)
        return why if state == "sold" else ""

    async def recover_submitted(self, res: CheckoutResult, tl: Timeline) -> CheckoutResult | None:
        """提交后没等到跳转 / 结果不明确：先看原来那个标签页最后到了哪里（最多等 8 秒）。
        到了 pixiv 支付确认页 = 服务器受理了 → 就在这个页面上继续（点确认），不重新提交。"""
        page = res.page
        if page is None:
            return None
        t = time.perf_counter()
        # 超时（没收到响应）时页面可能还在加载，等它最多 8 秒；已经收到错误页的不用等
        n = 80 if "未检测到跳转" in res.detail else 1
        try:
            u0 = page.url        # 还停在提交前的页面 = 浏览器仍在等服务器响应
            for _ in range(n):
                if page.is_closed():
                    return None
                u = page.url
                if u != u0 or PIXIV_CARD_CONFIRM in u or "coban.pixiv.net" in u or is_locked_url(u):
                    break        # 原页面有了结果（支付页 / 确认页 / 网络错误页…），不用再等
                await asyncio.sleep(0.1)
            u = page.url
        except Exception:
            return None
        if "coban.pixiv.net" in u:
            tl.mark("找回之前的提交", "原页面到了 coban 支付页", start=t)
            return CheckoutResult(NEED_COBAN, u, "之前的提交其实已被受理（原页面后来到了 coban 支付页）", res.timings,
                                  res.amount, page=page)
        if is_locked_url(u):
            return CheckoutResult(LOCKED, u, "之前的提交其实已被受理并已进入 3D 验证页", res.timings, res.amount, page=page)
        if PIXIV_CARD_CONFIRM in u:
            tl.mark("找回之前的提交", "原页面到了 pixiv 支付确认页 → 在这个页面上继续，不重新提交", start=t)
            if not self.cfg.auto_confirm_payment:
                return CheckoutResult(NEED_3DS, u, "之前的提交已被受理，请在 Chrome 里点 pixiv 支付确认", res.timings,
                                      res.amount, page=page)
            state, msg = await confirm_pixiv_payment(page)
            st = LOCKED if state == "locked" else NEED_HUMAN
            return CheckoutResult(st, page.url, f"之前的提交其实已被受理：{msg}", res.timings, res.amount, page=page)
        tl.mark("找回之前的提交", f"原页面没有到支付页（{urlparse(u).netloc}{urlparse(u).path[:30]}）→ 重新结算", start=t)
        return None

    @staticmethod
    def event_of(status: str) -> str:
        return {LOCKED: "locked", SUCCESS: "paid", NEED_HUMAN: "need_human", NEED_LOGIN: "need_human",
                NEED_3DS: "need_human", NEED_COBAN: "need_human"}.get(status, "result")

    def start_early_confirm(self, shop: Shop, add_t: asyncio.Task, tl: Timeline, expected_total=None):
        """提前取确认页（checkout.early_confirm_ms，默认 [30, 90]）：加购请求发出后按设定的毫秒数，在起跳页上各试一次
        取确认页（只试一次、不跟随跳转、第一次开始生成令牌，之后的共用）。加购完成后不再发新的。
        和 probe_drill.py 的 early-warm 是同一套逻辑。返回任务：结果是第一个取到订单字段的那次（附 early_at /
        early_tries），都没取到返回 {"early_tries": n}；条件不满足时返回 None（不启用）。"""
        cfg = self.cfg
        page = shop.launch
        if not (cfg.early_confirm_ms and cfg.fast_create and cfg.route == "direct_step3" and not shop.launch_bad
                and page is not None and not page.is_closed() and urlparse(page.url).netloc == "checkout.booth.pm"):
            return None
        # 按返回先后核对，第一份「金额和这次要买的商品相符」的立刻采用（和 _fast_path 里的判断相同）
        task = start_early_probes(page, shop.uuid, cfg.payment_type, shop.csrf, cfg.early_confirm_ms, add_t,
                                  accept=lambda r: early_hit_ok(r, expected_total, cfg))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.page = page                       # 只在同一个起跳页上结算时才用（令牌和页面状态都在这个页面里）
        return task

    def learn_from_order(self, shop: Shop, pairs: list, amount, item_total) -> None:
        """第 22 轮：普通路线成交后，把这次确认页的字段存成模板（不含令牌 / 金额 / uuid）、记住这家店的运费。
        下次（包括取消放回后再抢）直接走「加购一返回就提交」。不发请求；写文件放到线程里，不占下单的时间。"""
        try:
            if amount is not None and item_total:
                shop.ship_learned = int(amount) - int(item_total)
            if self.cfg.spec == "off":
                return
            fresh = strip_template(pairs)
            if not template_ok(fresh):
                log("这次的确认页字段不完整，没有存成订单模板", tag="spec")
                return
            k = kind_of(fresh)
            had = k in self.templates
            self.templates.setdefault(k, fresh)
            fut = asyncio.get_running_loop().run_in_executor(
                None, lambda: save_template(pairs, self.cfg.payment_type, source="上一次成交的确认页"))

            def _saved(f) -> None:
                ok = not f.cancelled() and f.exception() is None and f.result()
                log((f"已保存订单模板：{KIND_NAME[k]}，{len(fresh)} 个字段（来自这次成交的确认页，"
                     f"{'更新了本机原有的同类模板' if had else '本机第一次有这类模板'}）→ 之后同类商品加购一返回就直接提交"
                     if ok else "⚠ 订单模板没保存成功（写文件失败），下次还是普通路线"), tag="spec")
            fut.add_done_callback(_saved)
        except Exception as e:
            log(f"保存订单模板失败（不影响这次）：{e!r}", tag="spec")

    async def checkout_once(self, shop: Shop, http_checkout: bool, ensure_task, tok_task, expected, expected_total,
                            tl: Timeline, early=None) -> CheckoutResult:
        try:
            if http_checkout:
                if early is not None:
                    early.add_done_callback(lambda f: f.cancelled() or f.exception())
                return await self.checkout_http(shop, ensure_task, tok_task, expected, expected_total, tl)
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl, "配置/预检决定",
                                               early=early)
        except Exception as e:
            log(f"结算异常: {e!r}", tag=tl.name)
            return CheckoutResult(FAILED, "", f"结算异常 {e!r}"[:200], retryable=_pre_lock(self.cfg))

    def stability_lines(self) -> list[str]:
        """线路稳定性汇总（运行结束 / Ctrl+C 时都打印），三类分开记：出口 IP、轮询超时、保活时连接同时重建。"""
        out = []
        if self.egress_mismatch:
            out.append(f"出口 IP：预检时浏览器 / HTTP 不一致 {len(self.egress_mismatch)} 次：{self.egress_mismatch[-1]}")
        if getattr(self, "egress_changes", 0):
            out.append(f"出口 IP：运行中浏览器出口变化 {self.egress_changes} 次")
        errs = getattr(self.hmon, "net_errs", None) if self.hmon else None
        if errs:
            ss = stall_summary(errs)
            out.append(f"轮询网络错误 {ss['errors']} 次（{ss['kinds']}），聚成 {ss['stalls']} 次卡顿，其中两条连接同时出错 "
                       f"{ss['both_lanes']} 次（= 本机代理 / 线路整体卡住），最长 {ss['longest_s']}s；"
                       f"时刻 {[time.strftime('%H:%M:%S', time.localtime(x)) for x in ss['times'][:6]]}")
        if getattr(self, "conn_resets", 0):
            out.append(f"保活时所有标签页连接同时重建 {self.conn_resets} 次")
        return out

    def log_stability(self) -> None:
        lines = self.stability_lines()
        if not lines:
            return
        log("线路稳定性（都应该是 0；不是 0 请固定代理节点、关掉自动切换）：", tag="main")
        for x in lines:
            log("  " + x, tag="main")

    async def watch_payment(self, page, tag: str, names: str, tl: Timeline | None = None,
                            coban: bool = False, amount: int | None = None) -> None:
        """进入 3D 后观察支付页（最多约 5.5 分钟）：你在 App 里确认后页面会跳回 pixiv/BOOTH。
        2026-12-08 实测：在 3D 页上取消（或验证失败）后，PayPal 会在同一笔订单上再发起一次 3D 验证
        （App 再收到一条、倒计时重新开始）——不是重复下单：6 次进入 3D 在 BOOTH 只有 6 次提交、6 次回调。
        最终失败时 PayPal → pixiv → BOOTH 回调（checkout/callback?payment_result=…）→ 购物车页
        （页面显示 Sorry, something went wrong），这笔订单作废。"""
        t_start = time.time()
        t_end = t_start + (self.coban_watch_seconds if coban else self.watch_seconds)
        st = {"n3ds": 0 if coban else 1, "result": None, "navs": 0}   # 银行卡：调用时已经在第 1 次 3D 验证页上
        remind = list(self.coban_remind_min) if coban and not self.cfg.lock_only else []   # coban：没付就按时再提醒
        if self.cfg.lock_only:
            t_end = t_start + 40          # 锁单测试：看到付款页（记下「支払う」可点的时刻）就结束，不等付款

        def mark(label: str, note: str = "") -> None:
            """支付结果补记进这次下单的时间线（同一个文件），release_report 用它算「放货 → 付款完成」。"""
            if tl is None:
                return
            tl.mark(label, note, quiet=True)
            tl.save()

        def on_nav(fr) -> None:
            try:
                if fr != page.main_frame:
                    return
                u = urlparse(fr.url)
                st["navs"] += 1
                if st["navs"] <= 12:      # 只记域名 + 路径（不记参数），看清 coban / 3D 之后经过了哪些页面
                    mark(f"支付页跳转 {u.netloc}{re.sub(r'[0-9a-f-]{16,}', '#', u.path)[:40]}")
                if u.netloc.endswith("paypal.com") and "/heliosnext/threeDS" in u.path:
                    st["n3ds"] += 1
                    if st["n3ds"] >= 2:
                        log(f"PayPal 在同一笔订单上发起了第 {st['n3ds']} 次 3D 验证：App 会再收到一条确认请求、"
                            f"倒计时重新开始（不是重复下单）。商品 {names}", tag=tag)
                elif u.netloc == "checkout.booth.pm" and u.path.startswith("/checkout/callback"):
                    q = parse_qs(u.query)
                    st["result"] = (q.get("payment_result") or [""])[-1][:40]
            except Exception:
                pass
        try:
            page.on("framenavigated", on_nav)
        except Exception:
            pass
        done = asyncio.Event()
        if coban:
            self.spawn(self.coban_track(page, tag, names, amount, mark, done, t_end))
        try:
            while time.time() < t_end and not self.stopping:
                await asyncio.sleep(0.25 if coban else 1.0)
                if remind and time.time() - t_start >= remind[0] * 60:
                    mins = remind.pop(0)
                    log(f"⏰ coban 已锁单 {mins:g} 分钟还没付款：还剩约 {15 - mins:g} 分钟，请在 Chrome 的 coban 页点「支払う」"
                        f"（商品 {names}）", tag=tag)
                    await notify(self.cfg, f"⏰ 还剩约 {15 - mins:g} 分钟：coban 还没付款，过期订单会自动取消（商品 {names}）",
                                 event="need_human", title=f"⏰ coban 未付款 {names}")
                    beep()
                try:
                    if page.is_closed():
                        return
                    u = urlparse(page.url)
                except Exception:
                    return
                done_host = u.netloc.endswith("booth.pm") or (u.netloc.endswith("pixiv.net") and not coban)
                if done_host:
                    if any(x in u.path for x in ("complete", "thank", "orders", "success")):
                        mark("支付完成（BOOTH 订单确认）", f"{u.netloc}{u.path[:40]}")
                        await notify(self.cfg, f"✔ 支付完成 商品 {names}\n{page.url}", event="paid",
                                     title=f"✔ 支付完成 {names}")
                        return
                    if u.path.rstrip("/").endswith("/cart"):
                        why = f"（回调结果 payment_result={st['result']}）" if st["result"] else ""
                        mark("支付未完成（回到购物车）", why)
                        what = "coban 付款没有完成或被取消" if coban else "3D 验证没有通过或被取消"
                        await notify(self.cfg, f"✘ {what}{why}：BOOTH 已作废这笔订单、回到购物车。"
                                               f"商品 {names}" + ("" if coban else f"（3D 验证共 {st['n3ds']} 次）"),
                                     event="need_human",
                                     title=f"✘ 支付未完成 {names}")
                        return
            if self.stopping:
                mark("支付观察结束（程序停止）")
            else:
                mark("支付观察结束（超时）")
                log(f"进入{'coban 支付页后 15' if coban else ' 3D 后 5'} 分钟内没有检测到支付完成，请查看浏览器/订单列表（商品 {names}）",
                    tag=tag)
        finally:
            done.set()
            try:
                page.remove_listener("framenavigated", on_nav)
            except Exception:
                pass

    async def coban_track(self, page, tag: str, names: str, expected: int | None, mark, done: asyncio.Event,
                          t_end: float) -> None:
        """coban 支付页分段记录（第 4 轮：结构采得太早——采到的是 /clearance 过渡页上两个没文字的按钮，
        真正的付款页 /usages/… 晚 248ms 才出来）：
        /clearance → （没登录：accounts.pixiv.net 登录 / 授权 → coban /auth/callback）→ /usages/<id>「利用内容の確認」
        → 读「お支払い額」「残高」→「支払う」可点（单独打点）→ 你（或 coban_auto_pay）点一次 → coban 的付款请求和返回
        → 页面跳转（BOOTH 订单结果由 watch_payment 记）。这样程序耗时、人反应时间、支付处理时间能分开算。"""
        seen: set = set()
        idpat = re.compile(r"[0-9a-f-]{16,}", re.I)

        def once(k: str, label: str, note: str = "") -> bool:
            if k in seen:
                return False
            seen.add(k)
            mark(label, note)
            return True

        def on_req(req) -> None:
            try:
                u = urlparse(req.url)
                if u.netloc == "coban.pixiv.net" and req.method in ("POST", "PUT", "PATCH") and "/api/" in u.path:
                    path = idpat.sub("#", u.path)
                    if "usage" in seen:
                        seen.add("paywrite")     # 付款页打开之后的写请求 = 可能已经点了「支払う」：此后看门狗不再刷新
                    who = "程序" if "auto" in seen else "你"
                    lab = f"coban：付款请求发出（{who}点了「支払う」）" if "ready" in seen else "coban：写请求发出"
                    once(f"req {req.method} {path}", lab, f"{req.method} {path}")
            except Exception:
                pass

        def on_resp(resp) -> None:
            try:
                req = resp.request
                u = urlparse(req.url)
                if u.netloc == "coban.pixiv.net" and req.method in ("POST", "PUT", "PATCH") and "/api/" in u.path:
                    path = idpat.sub("#", u.path)
                    once(f"resp {req.method} {path}", "coban：付款请求返回" if "ready" in seen else "coban：写请求返回",
                         f"{resp.status} {req.method} {path}")
            except Exception:
                pass
        for ev, fn in (("request", on_req), ("response", on_resp)):
            try:
                page.on(ev, fn)
            except Exception:
                pass
        usage_path = None
        stage, since, reloaded = None, None, set()
        auth_task: asyncio.Task | None = None

        async def auto_auth() -> None:
            """付款页跳登录（第 16 轮）：在这个页面上自动点「ログイン」→ 选择账号，授权完成后页面自己回到付款单。"""
            r = await coban_auto_auth(page, timeout=45, open_home=False)
            mark("coban：自动授权完成" if r.get("ok") else "coban：自动授权没成功", f"{r.get('ms')}ms {r.get('why')}")
            log(f"coban 付款页自动授权：{auth_summary(r)}", tag=tag)
            self.auth_record("自动授权（付款页）", None, True if r.get("ok") else None, int(r.get("clicks") or 0))
            if r.get("ok") and int(r.get("clicks") or 0) > 0:
                self.coban_authed_at = time.time()
            if not r.get("ok"):
                log(f"⚠ 自动授权没成功（页面按钮 {r.get('texts')}）：请马上在打开的页面里自己登录 / 授权", tag=tag)
                sec = "安全确认页" in str(r.get("why") or "")
                await notify(self.cfg, (f"⚠ pixiv 弹出账号安全确认页：请马上在 Chrome 里点「スキップ」（商品 {names}）" if sec
                                        else f"⚠ coban 自动授权没成功，请马上在 Chrome 里完成（商品 {names}）"),
                             event="need_human", title="⚠ coban 要求登录")
                beep()

        async def login_needed(where: str) -> None:
            nonlocal auth_task
            if not once("login", "coban：需要登录（跳到 pixiv 登录 / 授权）", where):
                return
            if self.cfg.coban_auto_auth:
                log("⚠ coban 要求登录：程序自动授权（点「ログイン」→ 选择你的 pixiv 账号），完成后回到付款单", tag=tag)
                auth_task = asyncio.create_task(auto_auth())
            else:
                log("⚠ coban 要求登录：请马上在打开的页面里登录 / 授权（下次开售前先在 Chrome 里登录 coban）", tag=tag)
                await notify(self.cfg, f"⚠ coban 要求登录，请马上在 Chrome 里完成（商品 {names}）",
                             event="need_human", title="⚠ coban 要求登录")
        try:
            while time.time() < t_end and not done.is_set() and not self.stopping:
                try:
                    if page.is_closed():
                        return
                    u = urlparse(page.url)
                except Exception:
                    return
                st = coban_stage(u.netloc, u.path)
                if st != stage:
                    stage, since = st, time.monotonic()
                if stage == "clearance" and "mecheck" not in seen and time.monotonic() - since > 0.4:
                    seen.add("mecheck")      # 过渡页停住：看是不是没登录（真实页面没登录时停在 /clearance 显示「ログイン」）
                    if await coban_me(page) in (401, 403):
                        await login_needed("coban /clearance 显示登录")
                        continue
                if coban_watchdog(stage, since, time.monotonic(), reloaded,
                                  "paywrite" in seen or (auth_task is not None and not auth_task.done())
                                  or (stage == "clearance" and "login" in seen), "ready" in seen or "short" in seen,
                                  self.cfg.coban_stuck_seconds):
                    reloaded.add(stage)
                    waited = time.monotonic() - since
                    mark("coban：页面卡住，刷新一次", f"{stage} 停了 {waited:.1f}s")
                    log(f"coban 页面在 {stage} 停了 {waited:.1f}s（白屏 / 按钮没出来），刷新一次（不会重复下单或扣款）", tag=tag)
                    try:
                        await page.reload(wait_until="commit", timeout=8000)
                    except Exception as e:
                        log(f"coban 刷新失败：{e!r}"[:120], tag=tag)
                    since = time.monotonic()
                    continue
                if u.netloc.endswith("accounts.pixiv.net") and "login" in u.path:
                    await login_needed("pixiv 登录页")
                elif u.netloc == "coban.pixiv.net" and u.path.startswith("/usages/") and "short" in seen \
                        and "ready" not in seen:
                    # 第 26 轮：余额不够 → 等你充值。回到付款页、余额够了（出现「支払う」）就提醒你点（程序不点）
                    usage_path = u.path
                    info = await coban_usage_info(page)
                    v, msg = coban_verdict(info, expected)
                    if v in ("ready", "unknown"):
                        once("ready", "coban：充值后「支払う」可点", msg)
                        log(f"✔ coban 余额已经够了（{msg}）：请在 Chrome 里点「支払う」（充值之后程序不替你点）", tag=tag)
                        await notify(self.cfg, f"✔ coban 余额已够，请马上点「支払う」（商品 {names}）", event="need_human",
                                     title="✔ coban 可以付款了")
                        beep()
                elif u.netloc == "coban.pixiv.net" and u.path.startswith("/usages/") and "ready" not in seen:
                    usage_path = u.path
                    if once("usage", "coban 付款页打开（/usages，利用内容の確認）"):
                        await self.announce_pay_link(f"https://coban.pixiv.net{u.path}", names, tag)
                    info = await coban_usage_info(page)
                    v, msg = coban_verdict(info, expected)
                    if v == "short":
                        if "struct" not in seen:
                            seen.add("struct")
                            log("coban 付款页结构：" + json.dumps({k: info.get(k) for k in (
                                "path", "title", "amount", "balance", "short", "charge", "remain", "ctx")},
                                ensure_ascii=False)[:900], tag=tag)
                        once("short", "coban：余额不够（订单已锁住，等你充值）", msg)
                        rem = info.get("remain")
                        log(f"⚠⚠ {msg}：订单已经锁住（库存占住了），请马上在 Chrome 的 coban 页点「チャージする」充值，"
                            f"充值完回到这一页点「支払う」{'（页面显示剩余 ' + rem + '）' if rem else '（15 分钟内）'}。"
                            "程序不会点充值，也不会替你付款", tag=tag)
                        await notify(self.cfg, f"{msg}：订单已锁住，请马上在 coban 页点「チャージする」充值后付款"
                                     f"{'（剩余 ' + rem + '）' if rem else ''}（商品 {names}）",
                                     event="need_human", title="⚠ coban 余额不够：快充值")
                        beep()
                        try:
                            await page.bring_to_front()
                        except Exception:
                            pass
                        await asyncio.sleep(1.0)
                        continue
                    if info.get("btn") and "struct" not in seen:
                        seen.add("struct")
                        els = (await page_buttons(page)).get("els")
                        log("coban 付款页结构：" + json.dumps({k: info.get(k) for k in ("path", "title", "amount", "balance",
                                                                                     "btn", "ctx")} | {"els": els},
                                                              ensure_ascii=False)[:900], tag=tag)
                    if v != "wait":
                        once("ready", "coban「支払う」可点", msg)
                        if v == "mismatch":
                            log(f"{msg}：不会自动点，请自己判断（商品 {names}）", tag=tag)
                            await notify(self.cfg, f"{msg}（商品 {names}）", event="need_human", title="⚠ coban 付款页")
                        elif self.cfg.lock_only:
                            seen.add("auto")
                            mark("锁单测试：不付款")
                            log(f"锁单测试：coban 付款页就绪（{msg}），不付款（15 分钟后自动取消）", tag=tag)
                        elif self.cfg.coban_auto_pay and v == "ready":
                            seen.add("auto")
                            r = await click_coban_pay(page)
                            mark("coban：程序点了「支払う」（只点一次）", r)
                            log(f"coban：已自动点「支払う」（{msg}）→ {r}", tag=tag)
                        else:
                            log(f"coban 付款页就绪（{msg}）：请点「支払う」", tag=tag)
                elif "ready" in seen and usage_path and u.path != usage_path and "left" not in seen:
                    once("left", "coban 付款页之后的页面", f"{u.netloc}{idpat.sub('#', u.path)[:40]}")
                await asyncio.sleep(0.5 if "ready" in seen else 1.0 if "short" in seen else 0.1)
        finally:
            if auth_task and not auth_task.done():
                auth_task.cancel()
            for ev, fn in (("request", on_req), ("response", on_resp)):
                try:
                    page.remove_listener(ev, fn)
                except Exception:
                    pass

    async def cart_add(self, shop: Shop, vid: int, item_id: int, tl: Timeline) -> bool:
        if not self.caps["cart"]:
            await self.ensure_shop_page(shop)
            t = time.perf_counter()
            self.last_add = {}
            ok = await self.add_to_cart(shop, vid, tl.name, verify=False)
            la = self.last_add
            if la.get("t_sent"):
                tl.mark(f"加购请求发出 vid={vid}", "（浏览器网络事件）", at=la["t_sent"], quiet=True)
            elif la.get("ms") is not None and la.get("t_done"):
                tl.mark(f"加购请求发出 vid={vid}", "（按页面内耗时推算）", at=la["t_done"] - la["ms"] / 1000, quiet=True)
            tries = la.get("tries") or []
            tl.mark(f"加入购物车（浏览器）vid={vid}", ("✔" if ok else "✘") +
                    (" 收到302未跟随" if la.get("manual") else "") + (" 跟随了跳转" if la.get("redirected") else "") +
                    (f" 尝试{len(tries)}次{tries}" if len(tries) > 1 else "") +
                    (" 超时后查购物车确认已加入" if la.get("recovered") else ""), start=t)
            self.cookies_stale = True
            if self.cfg.legacy_cookie_sync:     # 旧行为（对照测试用）：每件加购后都同步一次
                await self.http_cookies_fresh(tl)
            return ok
        for attempt in range(2):
            t = time.perf_counter()
            r = await self.engine.cart_add(shop.sub, vid, shop.csrf or "", item_id)
            tl.mark(f"加入购物车（HTTP）vid={vid}", f"{r['status']} {r.get('http', '')} {(r.get('location') or '')[:50]}"
                    f"{' cf=' + str(r['cf']) if r.get('cf') else ''}{' ' + r['error'][:60] if r.get('error') else ''}",
                    start=t)
            if r.get("ok"):
                self.http_wrote = True
                return True
            if r.get("cf"):
                log("加入购物车被 Cloudflare 拦截 → 改用浏览器（如有验证请在 Chrome 中完成）", tag=tl.name)
                self.caps["cart"] = False
                return await self.cart_add(shop, vid, item_id, tl)
            if (r.get("location") or "").startswith("https://accounts"):
                log("加入购物车被重定向到登录页：登录已失效", tag=tl.name)
                return False
            if r["status"] == 422:     # CSRF 失效：重新读取一次
                m = await self.engine.page_meta(f"https://{shop.sub}.booth.pm/items/{item_id}")
                shop.csrf = m.get("csrf") or shop.csrf
                continue
            if r["status"] == 0:       # 网络错误：重发一次（重复加购会被购物车检查修正为 1 件）
                continue
            return False
        return False

    async def cart_ensure(self, shop: Shop, expected: dict, tl: Timeline) -> dict:
        t = time.perf_counter()
        res, err = None, ""
        for i in range(3):          # 网络错误时重试（只是读购物车 / 改数量，可以重复）
            try:
                if (not self.caps["cart"] or self.engine is None) and shop.page:
                    res = await asyncio.wait_for(shop.page.evaluate(JS_CART_ENSURE, {"expected": expected}), 12)
                else:
                    res = await self.engine.cart_ensure(shop.sub, expected, shop.csrf or "")
                break
            except Exception as e:
                err = repr(e)[:100]
                if i < 2:                    # 最后一次失败后不再空等
                    await asyncio.sleep(0.3 * (i + 1))
        if res is None:
            tl.mark("购物车检查/清理", f"✘ 3 次都读不到（{err}）→ 无法核对，不提交订单", start=t)
            return {"error": err, "before": [], "after": [], "clean": False, "changed": False, "verified": False}
        tl.mark("购物车检查/清理", f"原有={[(i['vid'], i['qty']) for i in res['before']]} "
                f"修正后={[(i['vid'], i['qty']) for i in res['after']]}", start=t)
        res["t_end"] = time.perf_counter()
        return res

    @staticmethod
    def _ensure_verdict(res: dict, expected: dict) -> str:
        return cart_verdict(res, expected)

    async def checkout_http(self, shop: Shop, ensure_task, tok_task, expected, expected_total,
                            tl: Timeline) -> CheckoutResult:
        cfg, tag = self.cfg, tl.name
        await self.http_cookies_fresh(tl)      # HTTP 结算要用到最新的登录/购物车 Cookie

        async def step3(label: str) -> tuple[dict, CheckoutResult | None, str | None]:
            t = time.perf_counter()
            s = await self.engine.step3(shop.uuid, cfg.payment_type, shop.csrf or "")
            c = s["confirm"]
            tl.mark(label, f"{s['status']} {s.get('http', '')} 金额={c.get('amount')} 字段={len(c.get('pairs') or [])}"
                    f"{srv_note(s)}{' cf=' + str(s['cf']) if s.get('cf') else ''}", start=t)
            if s.get("cf"):
                self.caps["checkout"] = False
                return s, None, "确认页请求被 Cloudflare 拦截"
            if s["status"] in (301, 302, 303):
                k = classify(s.get("location") or "")
                if k == CART_EMPTY:
                    return s, CheckoutResult(CART_EMPTY, s["location"], "确认页跳回购物车（可能已售罄）"), None
                if k == NEED_LOGIN:
                    return s, CheckoutResult(NEED_LOGIN, s["location"], "结算需要重新登录"), None
                return s, None, f"确认页被重定向到 {s.get('location')}"
            if not c.get("ok"):
                p = LOG_DIR / f"{time.strftime('%H%M%S')}-http-step3.html"
                try:
                    p.write_text(s["resp"].text if s.get("resp") is not None else "", encoding="utf-8")
                except OSError:
                    pass
                return s, None, f"确认页没有订单表单（{s['status']}），快照 {p.name}"
            if c.get("site_key") not in (None, RECAPTCHA_SITE_KEY) or c.get("rc_action") not in (None, RECAPTCHA_ACTION):
                return s, None, f"reCAPTCHA 参数变化 {c.get('site_key')} {c.get('rc_action')}"
            return s, None, None

        s, res, why = await step3("确认页数据 step3（HTTP）")
        self.http_wrote = True
        if res:
            return res
        if why:
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl, why)
        ens = await ensure_task
        verdict = self._ensure_verdict(ens, expected)
        stop_r = verdict_stop(verdict, "", {})
        if stop_r:
            return stop_r
        if verdict == "refresh":
            s, res, why = await step3("确认页数据（购物车修正后刷新）")
            if res:
                return res
            if why:
                return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl, why)
        conf = s["confirm"]
        amount = conf.get("amount")
        stop_r = amount_stop(amount, expected_total, cfg, "", {})
        tl.mark("金额校验", f"{amount} 円（商品合计 {expected_total}）{' ✘ ' + stop_r.detail if stop_r else ' ✔'}",
                quiet=bool(stop_r))
        if stop_r:
            return stop_r

        tok = await tok_task
        tl.mark("reCAPTCHA 令牌（浏览器，并行）", ("✔" if tok.get("ok") else f"✘ {tok.get('err')}") +
                (f" 提前备好的（{tok.get('age_s')}s 前生成）" if tok.get("premint") else ""),
                start=tok["t0"], at=tok["t1"])
        self.last_tok_premint = bool(tok.get("premint"))
        if cfg.dry_run or not cfg.auto_click_create:
            if not self.drill:
                self.spawn(self.show_confirm_page(shop))
            st = READY if cfg.dry_run else NEED_HUMAN
            return CheckoutResult(st, f"{CHECKOUT}/checkout/step3",
                                  f"{'dry-run' if cfg.dry_run else '等待人工确认'}：确认页数据（{len(conf['pairs'])} 个字段）"
                                  f"和令牌已就绪，未提交{'；浏览器中打开了确认页' if not self.drill else ''}", amount=amount)
        if not tok.get("ok"):
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl,
                                               f"令牌生成失败 {tok.get('err')}")

        pairs = [(k, v) for k, v in conf["pairs"] if k != "g-recaptcha-response"] + \
                [("g-recaptcha-response", tok["token"])]
        log(f"提交订单（HTTP，金额 {amount} 円；只提交一次）", tag=tag)
        t = t_cr = time.perf_counter()
        cr = await self.engine.create(conf["action"], pairs)
        loc = cr.get("location") or ""
        # 关键时间点（第 4 轮：HTTP 提交收到 302，汇总里「提交发出 / 提交响应」却是 None）：相对 t_cr 的毫秒数
        ht = {"create_call": 0.0, "create_sent": 0.0, "create_commit": round((time.perf_counter() - t_cr) * 1000, 1)}
        tl.mark("提交订单 create（HTTP）", f"{cr['status']} → {loc[:70]}{srv_note(cr)}{' cf=' + str(cr['cf']) if cr.get('cf') else ''}"
                f"{' ' + cr['error'][:60] if cr.get('error') else ''}", start=t)

        # ---- 解读结果（只有确定「没有成交」时才允许改用浏览器再试）
        if cr.get("cf"):
            self.caps["checkout"] = False
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl,
                                               "提交被 Cloudflare 拦截（请求未到达 BOOTH，未成交）")
        if cr["status"] in (301, 302, 303) and loc:
            k = classify(loc)
            host, path = urlparse(loc).netloc, urlparse(loc).path
            if k in (NEED_COBAN, NEED_3DS):
                self.learn_from_order(shop, conf["pairs"], amount, expected_total)
                p = await (self.open_coban_pay(loc, tl) if k == NEED_COBAN else self.open_in_browser(loc, tl, "支付页"))
                msg = "订单已提交（HTTP），请在浏览器中完成支付确认"
                if p and k == NEED_3DS and PIXIV_CARD_CONFIRM in p.url and cfg.auto_confirm_payment:
                    t = time.perf_counter()
                    pay_names = {"pay_ready": "pixiv 支付确认按钮可点", "pay_click": "pixiv 支付确认：点击已发出",
                                 "pay_locked": "进入 3D 验证页（等待 App 确认，库存还没占住）"}
                    def pmark(k):
                        tl.mark(pay_names.get(k, k), quiet=True)
                        ht[k] = round((time.perf_counter() - t_cr) * 1000, 1)
                    state, m = await confirm_pixiv_payment(
                        p, mark=pmark,
                        click_mode=cfg.pay_click, expected_amount=amount, amount_check=cfg.pay_amount_check)
                    tl.mark("点击 pixiv 支付确认", m, start=t)
                    if state == "locked":
                        return CheckoutResult(LOCKED, p.url, f"已进入 3D，等待确认：{m}。请立刻到手机发卡行 App 确认付款（约 5 分钟时限；付款完成前库存没被占住）",
                                              amount=amount, page=p, timings=ht, t0=t_cr, submitted=True)
                    msg = f"BOOTH 订单已提交，但还没进入 3D 验证：{m}"
                return CheckoutResult(k, loc, msg, amount=amount, page=p, timings=ht, t0=t_cr, submitted=True)
            if host == "checkout.booth.pm" and path.startswith("/checkout/step"):
                return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl,
                                                   "提交后被退回结算步骤（服务器拒绝，未成交）")
            if k == CART_EMPTY:
                await self.open_in_browser(loc, tl, "购物车")
                return CheckoutResult(FAILED, loc, "提交后回到购物车（可能已售罄或支付失败），请检查", amount=amount)
            await self.open_in_browser(loc, tl, "结果页")
            ok = any(x in path for x in ("complete", "thank", "orders"))
            return CheckoutResult(SUCCESS if ok else NEED_HUMAN, loc, "提交后跳转到此页面，请确认", amount=amount)
        if self.last_tok_premint and (cr["status"] in (403, 422) or (
                cr["status"] == 200 and cr.get("resp") is not None and parse_ok(cr["resp"].text))):
            self.premint_off = True
            log("⚠ 提交被拒，这次用的是提前备好的令牌 → 本次运行不再用备用令牌（重试会现场生成）。"
                "请把这条日志发给开发者：说明 BOOTH 不接受提前几十秒生成的令牌", tag=tag)
        if cr["status"] == 200 and cr.get("resp") is not None and parse_ok(cr["resp"].text):
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl,
                                               "提交后仍是确认页（校验未通过，未成交）")
        if cr["status"] in (403, 422):
            return await self.checkout_browser(shop, ensure_task, expected, expected_total, tl,
                                               f"提交被拒绝 {cr['status']}（令牌/CSRF 校验失败，未成交）")
        # 超时 / 5xx / 其它：结果不明确。银行卡还没进入 3D 验证 → 可以重走结算；其它支付方式不重试
        if _pre_lock(cfg):
            return CheckoutResult(NEED_HUMAN, loc, f"提交后结果不明确（status={cr['status']} {cr.get('error', '')[:60]}）",
                                  amount=amount, retryable=True)
        await self.open_in_browser("https://accounts.booth.pm/orders", tl, "订单列表")
        return CheckoutResult(NEED_HUMAN, loc, f"提交后结果不明确（status={cr['status']} {cr.get('error', '')}），"
                                               f"请在订单列表确认是否成交（不会自动重试）", amount=amount)

    # ================================================================== 第 21 轮：模板提交（specfast2）
    def within_add_cap(self, todo: list, tl: Timeline) -> list:
        """每件商品 10 分钟内最多自动加购 max_adds_10min 次：对着没货 / 反复被抢走的商品不停加购，
        写请求太多容易被风控。超过就跳过这次（只提醒），过一会儿额度恢复了照常。"""
        cap, out, now = self.cfg.max_adds_10min, [], time.monotonic()
        for st, v in todo:
            st.add_times = [t for t in st.add_times if now - t < 600]
            if len(st.add_times) >= cap:
                st.sold_hold = time.perf_counter() + 30
                if now - st.capped_note > 60:
                    st.capped_note = now
                    log(f"⚠ 商品 {st.cfg.id} 10 分钟内已经自动加购 {len(st.add_times)} 次（上限 {cap}）→ 这次不加购，"
                        f"额度恢复后照常（checkout.max_adds_per_10min）", tag=tl.name)
                    self.spawn(notify(self.cfg, f"⚠ 商品 {st.cfg.id} 10 分钟内加购了 {len(st.add_times)} 次，暂停自动加购"
                                                f"（防止被风控），额度恢复后继续", event="need_human"))
                continue
            out.append((st, v))
        return out

    @staticmethod
    def _page_ok(p) -> bool:
        try:
            return p is not None and not p.is_closed() and urlparse(p.url).netloc == "checkout.booth.pm"
        except Exception:
            return False

    def spec_usable(self, shop: Shop, todo: list) -> bool:
        cfg = self.cfg
        return bool(cfg.spec != "off" and len(todo) == 1 and self.template_for(todo[0][0])[0]
                    and not cfg.dry_run and cfg.auto_click_create and shop.uuid and self.caps["token"] and cfg.fast_create
                    and self._page_ok(shop.launch) and self._page_ok(shop.launch2))

    def ship_guess(self, st: ItemState, shop: Shop) -> tuple[int, str]:
        cfg = self.cfg
        if st.kind == "digital":
            return 0, "数字商品没有运费"
        if shop.ship_learned is not None:
            return shop.ship_learned, "这家店上一次的真实确认页"
        if st.cfg.shipping is not None:
            return st.cfg.shipping, "配置（这件商品）"
        if cfg.shipping_yen is not None:
            return cfg.shipping_yen, "配置"
        if st.ship_hint:
            return st.ship_hint[0], st.ship_hint[1]
        if shop.sub in self.template_ship:
            return self.template_ship[shop.sub], "同店模板商品的确认页"
        return 0, "不知道，按 0 猜"

    @staticmethod
    def _spec_bounced(res: CheckoutResult, page) -> bool:
        """模板提交「明确没有成交」：被服务器退回（回到购物车 / 结算步骤 / 仍是确认页），或请求根本没发出。"""
        if res.status != FAILED:
            return False
        if getattr(res, "not_sent", False) or "未成交" in res.detail or "回到购物车" in res.detail:
            return True
        try:
            u = urlparse(page.url)
            return u.netloc.endswith("booth.pm") and u.path.rstrip("/").endswith("/cart")
        except Exception:
            return False

    async def checkout_spec(self, shop: Shop, pick: tuple, tok_task, expected: dict, expected_total,
                            tl: Timeline) -> CheckoutResult | None:
        """定型做法（第 20 轮 specfast2：加购发出 → 锁单 1131ms vs 普通 1853ms，5 胜 0 负）：
        加购一返回就用「模板字段 + 猜的金额（商品价 + 运费）+ 令牌」在起跳页 1 提交；同时在起跳页 2 取真实确认页。
          - 猜对：create 返回 = 锁单；
          - 确认页先到、金额不对：第一笔一定会被退回（BOOTH 核对金额）→ 不等退回，马上在起跳页 2 用真实字段提交；
          - 第一笔被退回：同上（用起跳页 2 的确认页 + 第二个令牌）。
        改提交之前一定先等购物车核对（多出来的东西已移除；不在了 = 被抢走 → 停）。
        返回 None = 没有提交（令牌没拿到）→ 调用方走普通路线。"""
        cfg, tag = self.cfg, tl.name
        st, v = pick
        lp, lp2 = shop.launch, shop.launch2
        tok = await tok_task
        tl.mark("reCAPTCHA 令牌", ("✔" if tok.get("ok") else f"✘ {tok.get('err')}") +
                (f" 提前备好的（{tok.get('age_s')}s 前生成）" if tok.get("premint") else "（现场生成）"),
                start=tok.get("t0"), at=tok.get("t1"), quiet=True)
        self.last_tok_premint = bool(tok.get("premint"))
        if not tok.get("ok"):
            log(f"模板提交：令牌没拿到（{tok.get('err')}）→ 走普通路线", tag=tag)
            return None
        shop.launch = shop.launch2 = None
        if lp is getattr(self, "premint_page", None) or lp2 is getattr(self, "premint_page", None):
            self.premint_used(clear_page=False)
        price = int(v.get("price") or 0)
        ship, ship_src = self.ship_guess(st, shop)
        guess = price + ship
        tmpl, tk = self.template_for(st)
        rec: dict = {"item": st.cfg.id, "guess": guess, "price": price, "ship": ship, "ship_src": ship_src,
                     "premint": bool(tok.get("premint")), "tmpl": tk, "item_kind": st.kind}
        self.spec_log.append(rec)
        pairs = build_pairs(tmpl, shop.uuid, shop.csrf, tok["token"], guess)
        T: dict = {}
        t0 = time.perf_counter()
        log(f"模板提交：金额 {guess} 円（商品 {price} + 运费 {ship}，运费来源：{ship_src}）；用{KIND_NAME.get(tk, tk)}模板"
            + ("——这件是数字商品、本机只有实体模板：看 BOOTH 收不收带地址的表单（收 = 锁单；不收 = 退回 → 兜底）"
               if tk != st.kind else ""), tag=tag)
        spec_t = self.spawn(_submit_create_flag(lp, cfg, T, make_marker(T, t0), f"{CHECKOUT}/checkout/create", pairs,
                                                guess, "spec-create-timeout"))
        await asyncio.sleep(0)                          # 让提交先发出去，再做下面这些不急的
        ensure_task = self.spawn(self.cart_ensure(shop, expected, tl))

        async def verify():
            p = await fast_prepare(lp2, shop.uuid, cfg.payment_type, shop.csrf, max_tries=2, token_mode="none")
            return p, time.perf_counter()
        ver_t = self.spawn(verify())

        async def token2():
            await asyncio.sleep(0.05)                   # 不和提交抢浏览器主线程
            return await recaptcha_token(lp2)
        tok2_t = self.spawn(token2())
        try:
            await asyncio.wait({spec_t, ver_t}, return_when=asyncio.FIRST_COMPLETED)
            early_fix = False
            if ver_t.done() and not spec_t.done() and not ver_t.exception():
                p, _ = ver_t.result()
                early_fix = bool(p.get("ok") and p.get("pairs") and p.get("action")
                                 and p.get("amount") not in (None, guess))
            if not early_fix:
                res = await spec_t
                res.t0 = t0
                if not self._spec_bounced(res, lp):
                    rec.update(result="猜对" if res.status in (NEED_COBAN, LOCKED, SUCCESS, NEED_3DS) else res.status,
                               lock_ms=(T.get("create_commit")))
                    tl.mark("模板提交", f"金额 {guess} → {res.status}", start=t0, quiet=True)
                    res.page = lp
                    self._spec_cleanup(ver_t, tok2_t)
                    return res
                rec["result"] = "猜错（被退回）"
                tl.mark("模板提交被退回（未成交）", f"金额 {guess}：{res.detail[:50]}", start=t0)
            else:
                rec["result"] = "猜错（确认页先到）"
                tl.mark("确认页先到、金额和猜的不一样", f"猜 {guess}，实际 {ver_t.result()[0].get('amount')}"
                        "（第一笔一定会被退回）→ 马上改提交", quiet=True)
            # ---- 改提交：真实确认页 + 第二个令牌，在起跳页 2
            p, t_ver = await ver_t
            verdict = self._ensure_verdict(await ensure_task, expected)
            stop_r = verdict_stop(verdict, "", {})
            if stop_r:
                await self._spec_wait_first(spec_t, lp, tag, early_fix)
                return stop_r
            if verdict == "refresh" or not (p.get("ok") and p.get("pairs") and p.get("action")):
                p = await fast_prepare(lp2, shop.uuid, cfg.payment_type, shop.csrf, max_tries=2, token_mode="none")
            if not (p.get("ok") and p.get("pairs") and p.get("action")):
                await self._spec_wait_first(spec_t, lp, tag, early_fix)
                return CheckoutResult(FAILED, lp2.url, f"模板提交被退回后确认页没取到（{p.get('err')}），未成交",
                                      retryable=True, not_sent=True)
            amount = p.get("amount")
            stop_r = amount_stop(amount, expected_total, cfg, "", {})
            if stop_r:
                await self._spec_wait_first(spec_t, lp, tag, early_fix)
                return stop_r
            if isinstance(amount, int) and amount >= price:
                shop.ship_learned = amount - price       # 同店下一次（比如取消放回）直接猜对
            t2 = await tok2_t
            if not t2.get("ok"):
                t2 = await recaptcha_token(lp2)
            pp = [[k, x] for k, x in p["pairs"] if k != "g-recaptcha-response"] + \
                [["g-recaptcha-response", t2.get("token") or ""]]
            T2: dict = {}
            t1 = time.perf_counter()
            log(f"改提交（真实确认页，金额 {amount} 円）", tag=tag)
            res2 = await _submit_create_flag(lp2, cfg, T2, make_marker(T2, t1), p["action"], pp, amount,
                                             "hedge-create-timeout")
            res2.t0, res2.page = t1, lp2
            rec.update(real=amount, recover_ms=round((t1 - t0) * 1000), lock_ms=T2.get("create_commit"))
            tl.mark("改提交（真实确认页）", f"金额 {amount} → {res2.status}", start=t1)
            if res2.status in (NEED_COBAN, NEED_3DS):
                self.learn_from_order(shop, p["pairs"], amount, price)   # 第 24 轮：兜底成交 → 存这一类的模板（实体 / 数字）
            await self._spec_wait_first(spec_t, lp, tag, early_fix)
            return res2
        finally:
            self.spawn(self.reopen_launchpads(shop))

    async def announce_pay_link(self, link: str, names, tag: str) -> None:
        """第 27 轮：锁单后把 coban 付款页链接显眼地打出来并推送 —— 人不在电脑前也能用手机打开付款。
        推的是 /usages/<id>（要登录同一个 pixiv 账号才能看到 / 付款），不推 clearance?token=…（那个凭链接就能打开支付页）。"""
        bar = "=" * 60
        mode = ("锁单测试：不用付，15 分钟后自动取消" if self.cfg.lock_only else
                "程序会核对金额后自动点「支払う」，一般不用你点" if self.cfg.coban_auto_pay else
                "15 分钟内打开点「支払う」")
        log(f"\n{bar}\n💳 coban 付款页链接（{mode}）：\n   {link}\n"
            f"   手机 / 别的电脑：登录同一个 pixiv 账号后打开就能付（第一次在那台设备上会先走一遍 coban 登录）\n{bar}", tag=tag)
        if self.cfg.push_pay_link:
            await notify(self.cfg, f"💳 coban 付款页（商品 {names}，{mode}）：\n{link}\n"
                         "手机上登录同一个 pixiv 账号后打开即可付款", event="need_human", title="💳 coban 付款链接")

    async def reopen_launchpads(self, shop: Shop, delay: float = 5.0) -> None:
        """模板提交用掉了两个起跳页（一个跳到 coban、一个可能也跳走了）：等 coban 付款页先加载完，再补开两个，
        给同一次运行里的下一次（比如取消放回）用。"""
        await asyncio.sleep(delay)
        if not self._page_ok(shop.launch):
            await self.open_launchpad(shop)
        if not self._page_ok(shop.launch2):
            await self.open_launchpad(shop, "launch2")

    def _spec_cleanup(self, *tasks) -> None:
        for t in tasks:
            t.add_done_callback(lambda f: f.cancelled() or f.exception())

    async def _spec_wait_first(self, spec_t, lp, tag: str, early_fix: bool) -> None:
        """确认页先到就改提交时，第一笔（金额不对）还在路上：等它结束，确认它被退回了。
        金额不对 BOOTH 一定退回（第 7 / 19 / 20 轮多次验证）；万一没退回 = 可能有两笔订单，马上提醒。"""
        if not early_fix:
            return
        try:
            r1 = await asyncio.wait_for(asyncio.shield(spec_t), 15)
        except Exception:
            return
        if not self._spec_bounced(r1, lp) and r1.status not in (FAILED, ABORTED, CART_EMPTY):
            log(f"⚠⚠ 第一笔（猜的金额）没有被退回（{r1.status} {lp.url[:60]}），可能有两笔订单！请到 BOOTH 订单列表检查",
                tag=tag)
            await notify(self.cfg, "⚠⚠ 可能下了两笔订单（猜错金额的那笔没有被退回），请到 BOOTH 订单列表检查",
                         event="need_human", title="⚠ 请检查订单列表")

    async def capture_template(self, item_id: int, tl: Timeline) -> tuple[list | None, str]:
        """用一件现在能加购的商品取订单字段：在它的店铺页加购 → 在起跳页读一次确认页字段 → 移出购物车（不下单）。"""
        cfg = self.cfg
        r = await self.engine.item(item_id)
        d = r.get("data") or {}
        picks = pick_variations(d, [])
        if not picks:
            return None, f"模板商品 {item_id} 现在不能加购（{r.get('status')}）"
        sub, uuid, vid, price = d["shop"]["subdomain"], d["shop"]["uuid"], picks[0]["id"], int(picks[0].get("price") or 0)
        t = time.perf_counter()
        page = await self.ctx.new_page()
        added = False
        try:
            await page.goto(f"https://{sub}.booth.pm/items/{item_id}", wait_until="domcontentloaded", timeout=20000)
            if is_cf_challenge_html(await page.content()):
                return None, "模板商品的店铺页出现 Cloudflare 验证"
            csrf = await page.evaluate("() => document.querySelector('meta[name=csrf-token]')?.content")
            cart = await fetch_json(page, "/cart.json")
            if re.search(rf"\b{vid}\b", json.dumps(cart)):
                return None, "模板商品已经在你的购物车里（不动你的购物车，换一件或先移出）"
            a = await page.evaluate(JS_CART_ADD, {"vid": vid, "manual": True})
            if not 200 <= (a.get("status") or 0) < 400:
                return None, f"模板商品加购失败 {a.get('status')}"
            added = True
            await asyncio.sleep(0.3)
            pp = await fast_prepare(self.token_page, uuid, cfg.payment_type, csrf, max_tries=3, token_mode="none")
            pairs = pp.get("pairs")
            if not pairs:
                return None, f"模板商品的确认页没取到（{pp.get('err')}）"
            save_template(pairs, cfg.payment_type, source=f"商品 {item_id}")
            amount = pp.get("amount")
            if isinstance(amount, int) and amount >= price:
                self.template_ship[sub] = amount - price
            tl.mark("取订单字段模板", f"商品 {item_id}：{len(pairs)} 个字段，确认页金额 {amount}（商品 {price}）", start=t)
            k = kind_of(pairs)
            tmpl, _ = load_template(cfg.payment_type, kind=k)
            if tmpl:
                self.templates[k] = tmpl
            log(f"已保存订单模板：{KIND_NAME[k]}，{len(pairs)} 个字段（来自模板商品 {item_id}）", tag="preflight")
            return tmpl, f"刚取的（商品 {item_id}，{KIND_NAME[k]}）"
        except Exception as e:
            return None, f"取模板出错 {e!r}"[:120]
        finally:
            if added:
                try:
                    await page.evaluate(JS_CART_REMOVE, {"vid": vid})
                except Exception:
                    log(f"⚠ 模板商品 {item_id} 没能移出购物车，请手动移出", tag="preflight")
            try:
                await page.close()
            except Exception:
                pass

    async def prepare_spec(self, tl: Timeline) -> None:
        """预检：准备模板提交（订单字段模板 + 每个店铺两个起跳页 + CSRF）。准备不好就用普通路线（慢约 0.7 秒），不影响下单。"""
        cfg = self.cfg
        if cfg.spec == "off":
            self.check("模板提交", None, "已关闭（checkout.spec: off）→ 普通路线")
            return
        src_l, why = [], ""
        for k in KINDS:
            t, info = load_template(cfg.payment_type, kind=k)
            if t and not info.get("fallback"):
                self.templates[k] = t
                src_l.append(f"{KIND_NAME[k]}（{template_age_note(info)}，来自{info.get('source') or '?'}）")
            elif info.get("why"):
                why = info["why"]
        if cfg.template_item:
            tmpl, s1 = await self.capture_template(cfg.template_item, tl)
            if tmpl:
                src_l = [s1]
            else:
                log(f"取模板没成功：{s1} → 用已保存的模板", tag="preflight")
        tmpl = any(self.template_for(st)[0] for st in self.items.values()) if self.items else bool(self.templates)
        src = ("本机模板：" + "；".join(src_l)) if src_l else (why or "没有已保存的模板")
        for st in self.items.values():
            if st.kind == "digital" and not self.templates.get("digital") and self.templates.get("physical"):
                src += f"；商品 {st.cfg.id} 是数字商品、本机只有实体模板 → 用实体模板试（看 BOOTH 收不收带地址的表单）"
            if st.kind == "physical" and not self.templates.get("physical") and self.templates.get("digital"):
                src += f"；商品 {st.cfg.id} 是实体商品、本机只有数字模板（没有地址）→ 这件走普通路线"
        for shop in self.shops.values():
            if not shop.csrf and shop.page is not None:
                shop.csrf = await self.token_for(shop)
            if not self._page_ok(shop.launch2) and self.caps["token"]:
                await self.open_launchpad(shop, "launch2")
        if not tmpl:
            self.check("模板提交", False, f"{src} → 这次走普通路线（慢约 0.7 秒）。"
                                        "在配置里填 template_item（任意一件现在能加购的商品）就能用；"
                                        "这次普通路线锁单后也会自动保存，下次自动用")
            return
        parts = []
        for st in self.items.values():
            shop = self.shops.get(st.shop_sub)
            if shop is None:
                parts.append(f"{st.cfg.id}：店铺未知（公开后再定）")
                continue
            ship, how = self.ship_guess(st, shop)
            parts.append(f"{st.cfg.id}：{st.price or '?'} + 运费 {ship}（{how}）")
        pages = all(self._page_ok(s.launch) and self._page_ok(s.launch2) for s in self.shops.values())
        self.check("模板提交", pages, f"{src}；猜的金额 " + "；".join(parts) +
                   ("" if pages else "；⚠ 起跳页没准备好，下单时现开"))

    def check(self, name: str, ok: bool | None, note: str = "") -> None:
        self.preflight_checks.append((name, ok, note))

    async def checkout_browser(self, shop: Shop, ensure_task, expected, expected_total, tl: Timeline,
                               reason: str, early=None) -> CheckoutResult:
        """浏览器结算：用预先打开、已预热 reCAPTCHA 的起跳页。fast_create 时不加载确认页：
        页面内「取确认页数据 ∥ 生成令牌」→ 一次表单提交；否则跳转到确认页再点击确认。"""
        log(f"浏览器结算：{reason}", tag=tl.name)
        t = time.perf_counter()
        await self.sync_cookies_to_browser()
        page = None
        if shop.launch and not shop.launch.is_closed():
            page, shop.launch = shop.launch, None
            if page is getattr(self, "premint_page", None):
                self.premint_used(clear_page=False)     # 这个起跳页这次结算会用掉里面的备用令牌
            src = "预开起跳页"
        elif shop.launch_bad:
            page = await self.ctx.new_page()
            src = "起跳页不可用 → skip_step2"
        else:
            page = await self.ctx.new_page()
            src = "现开起跳页"
            if await open_launchpad_page(page, timeout=5) and self.cfg.fast_create:
                await warm_recaptcha(page)
        tl.mark(f"取得结算页面（{src}）", start=t, quiet=True)
        if self.cfg.front_on_buy:
            self.spawn(page.bring_to_front())     # 不等它：前台标签页的脚本不会被浏览器降速
        if early is not None and getattr(early, "page", None) is not page:
            early.add_done_callback(lambda f: f.cancelled() or f.exception())   # 提前取的确认页不在这个页面上：不用
            early = None

        async def pre_create() -> str:
            return self._ensure_verdict(await ensure_task, expected)
        route = None if urlparse(page.url).netloc == "checkout.booth.pm" else "skip_step2"
        t1 = time.perf_counter()
        try:
            res = await run_checkout(page, shop.uuid, self.cfg, tag=tl.name, route=route, pre_create=pre_create,
                                     expected_total=expected_total, token=shop.csrf, early=early)
        except Exception as e:
            await snapshot(page, "checkout-exception")
            res = CheckoutResult(FAILED, page.url, f"浏览器结算异常: {e!r}"[:200], retryable=_pre_lock(self.cfg))
        res.page = page
        names = {"fast_prepare": "确认页数据 ∥ 令牌（页面内并行）", "cart_check_wait": "等待购物车检查结论",
                 "create": None, "create_call": "调用提交订单", "create_sent": "提交请求实际发出（网络事件）",
                 "create_commit": "收到提交的响应（commit，不代表已付款）", "create_dom": "新页面 DOM 加载完（旧行为）",
                 "pay_ready": "pixiv 支付确认按钮可点", "pay_click": "pixiv 支付确认：点击已发出", "pay_locked": "进入 3D 验证页（等待 App 确认，库存还没占住）",
                 "token": "生成令牌", "direct_step3": "跳转到确认页", "launchpad": "打开起跳页",
                 "pay_confirm_ms": None, "fast_step3_ms": None, "fast_token_ms": None, "fast_total_ms": None,
                 "fast_js0_perf": None}
        tm = res.timings or {}
        for k, ms in tm.items():
            label = names.get(k.rstrip("'"), k)
            if label and k.endswith("'") and k.startswith("fast_prepare"):
                label = "确认页数据 ∥ 令牌（购物车修正后刷新）"
            if label and isinstance(ms, (int, float)):
                note = ""
                if k == "fast_prepare":
                    note = f"确认页 {tm.get('fast_step3_ms')}ms ∥ 令牌 {tm.get('fast_token_ms')}ms" + \
                        ("（用的是提前取到的：确认页请求在加购完成之前就发出了）" if str(tm.get("early", "")).startswith("命中")
                         else "") + ("；令牌用的是提前备好的" if tm.get("fast_tok_premint") else "")
                tl.mark(f"浏览器：{label}", note, at=t1 + ms / 1000, quiet=True)
        # 确认页请求拆开：调用 → 实际发出 → 响应头 → 正文读完 → 解析完成（看慢在网络/服务器还是本地）
        try:
            if tm.get("early"):
                tl.mark("提前取确认页（加购发出后就试）", tm["early"], at=t1, quiet=True)
            st3, tot = tm.get("fast_st3") or {}, tm.get("fast_total_ms")
            js0 = tm.get("fast_js0_perf")          # 页面内计时的起点（本机时钟）；提前取的确认页早于 t1
            if js0 is None and tot is not None and tm.get("fast_prepare") is not None:
                js0 = t1 + (tm["fast_prepare"] - tot) / 1000
            if st3 and js0 is not None:
                conn = f"{st3.get('proto') or '?'}{'，新建连接' if st3.get('newConn') else '，复用连接'}"
                for k, label in (("call", "确认页请求：调用 fetch"), ("sent", "确认页请求：实际发出"),
                                 ("head", "确认页请求：收到响应头"), ("netEnd", "确认页请求：网络收完正文"),
                                 ("body", "确认页请求：页面读完正文"),
                                 ("parse", "确认页请求：解析完成"), ("ready", "确认页数据 + 令牌都就绪")):
                    if st3.get(k) is not None:
                        note = conn if k == "sent" else (f"{st3.get('bytes', 0) // 1024}KB" if k == "body" else "")
                        tl.mark(label, note, at=js0 + st3[k] / 1000, quiet=True)
        except Exception:
            pass
        # 并行的三项（购物车核对 / 确认页数据 / 令牌）各自何时完成、最后完成的是谁、比倒数第二晚多少
        try:
            ens = ensure_task.result() if ensure_task.done() else {}
            ends = {"购物车核对": ens.get("t_end")}
            p0 = tm.get("fast_js0_perf") or t1
            if tm.get("fast_step3_ms") is not None:
                ends["确认页数据"] = p0 + tm["fast_step3_ms"] / 1000
            if tm.get("fast_token_ms") is not None:
                ends["令牌"] = p0 + tm["fast_token_ms"] / 1000
            ends = {k: v for k, v in ends.items() if v}
            if len(ends) >= 2:
                order = sorted(ends.items(), key=lambda kv: kv[1])
                (last, t_last), (_, t_2nd) = order[-1], order[-2]
                tl.mark("并行三项完成", " / ".join(f"{k} +{tl.rel(v):.0f}ms" for k, v in order) +
                        f" → 最后完成：{last}，比倒数第二晚 {(t_last - t_2nd) * 1000:.0f}ms", at=t_last, quiet=True)
        except Exception:
            pass
        if tm.get("pay_confirm_ms"):
            tl.mark("点击 pixiv 支付确认" + (" → 已到 3D 页" if res.status == LOCKED else "（没确认到 3D 页）"),
                    start=time.perf_counter() - tm["pay_confirm_ms"] / 1000, quiet=True)
        tl.mark("浏览器结算完成", res.status, start=t)
        if self.cfg.route == "direct_step3" and not shop.launch_bad:   # 为下一次下单补一个起跳页（关键路径之后）
            self.spawn(self.open_launchpad(shop))
        if res.status not in (SUCCESS,):
            try:
                await page.bring_to_front()
            except Exception:
                pass
        self.cookies_stale = True     # 下次 HTTP 引擎需要登录状态时再同步（不在关键路径上）
        return res

    async def open_in_browser(self, url: str, tl: Timeline, what: str):
        t = time.perf_counter()
        try:
            await self.sync_cookies_to_browser()
            p = await self.ctx.new_page()
            await p.goto(url, wait_until="domcontentloaded", timeout=30000)
            await p.bring_to_front()
            tl.mark(f"浏览器打开{what}", p.url[:70], start=t)
            return p
        except Exception as e:
            tl.mark(f"浏览器打开{what}失败", repr(e)[:80], start=t)
            log(f"请手动打开: {url}", tag=tl.name)
            return None

    async def show_confirm_page(self, shop: Shop) -> None:
        """dry-run / 人工确认：在浏览器里显示同一个确认页（关键路径之外）。"""
        try:
            await self.sync_cookies_to_browser()
            p = await self.ctx.new_page()
            if await open_launchpad_page(p, timeout=10):
                await post_nav(p, f"{CHECKOUT}/checkout/step3", step3_fields(shop.uuid, None, self.cfg.payment_type),
                               token=shop.csrf)
                await p.bring_to_front()
        except Exception as e:
            log(f"在浏览器中显示确认页失败（不影响结果）: {e!r}", tag=f"buy:{shop.sub}")

    async def run_http(self) -> None:
        cfg = self.cfg
        targets = {s.cfg.id: s.shop_sub or None for s in self.pending()}
        self.hmon = HttpMonitor(self.engine, interval=cfg.poll_interval, idle_interval=cfg.idle_poll_interval,
                                max_rps=cfg.max_rps, timeout=cfg.poll_timeout, max_inflight=cfg.max_inflight,
                                on_result=self.on_result)
        n = len(targets)
        eff = max(cfg.poll_interval, n / cfg.max_rps)
        log(f"监控：{n} 个商品，每个每 {eff:.2f}s 一次（合计 ≈{n / eff:.1f} 次/秒，上限 {cfg.max_rps}），"
            f"在途上限 {cfg.max_inflight}，超时 {cfg.poll_timeout}s；预计平均发现延迟 ≈ {eff / 2 * 1000:.0f}ms + 一次请求",
            tag="main")
        if not self.drill:
            log("开售当天的安排（本机时间，已用 NTP 校准）：", tag="plan")
            for line in schedule_lines(cfg, self.clock.now(), n, (self.KA_PRE_FIRE, self.KA_QUIET_BEFORE,
                                                                  self.KA_QUIET_AFTER), self.REFRESH_MIN_LEAD,
                                       max(self.PREMINT_LEAD, cfg.lead_seconds), self.PREMINT_SPAN):
                log("  " + line, tag="plan")
        if self.drill:
            self.drill_until = time.perf_counter() + self.drill
            log(f"（演练）{self.drill:g}s 后模拟开售：{wall_of(self.drill_until)}", tag="main")
        self.hmon.fast = bool(self.drill) or not cfg.window_start
        self.hmon.start(targets)
        ka = asyncio.create_task(self.keepalive_http())
        ka_tabs = asyncio.create_task(self.keepalive_tabs())
        self.spawn(self.premint_loop())
        login_w = asyncio.create_task(self.login_watch())
        coban_w = asyncio.create_task(self.coban_watch())
        final_w = asyncio.create_task(self.final_auth_check())
        announced = False
        last_status = 0.0
        try:
            while not self.all_done():
                cw = self.cancel_watch_state(self.clock.now())
                if cw == "ended":
                    self.end_cancel_watch()
                    break
                if cfg.window_start and not self.drill:
                    now = self.clock.now()
                    t_fast = cfg.window_start.timestamp() - cfg.lead_seconds
                    in_win = (now >= t_fast and (cfg.window_end is None or now <= cfg.window_end.timestamp())) \
                        or cw is not None                   # 卖完后继续盯：窗口结束了也继续
                    if not self.coban_refreshed and now >= t_fast - 45 and cfg.window_start.timestamp() - now >= 60:
                        self.coban_refreshed = True        # 第 24 轮：高频开始前 45 秒刷新 coban 授权（低频期间做）
                        self.spawn(self.coban_refresh_auth())
                    if in_win != self.hmon.fast:
                        self.hmon.fast = in_win
                        log("进入开售窗口：高频监控" if in_win else "开售窗口外：低频监控", tag="main")
                        if in_win:
                            self.spawn(self.refresh_tabs())
                    if not announced and not in_win and now < t_fast:
                        announced = True
                        log(f"等待到 {cfg.window_start:%Y-%m-%d %H:%M:%S} 前 {cfg.lead_seconds:.0f}s 开始高频监控"
                            f"（已用 NTP 校准，偏差 {self.clock.offset * 1000:+.0f}ms）；在此之前每 "
                            f"{cfg.idle_poll_interval:.0f}s 检查一次，连接持续保活", tag="main")
                for iid in list(self.hmon.targets):
                    if not any(s.cfg.id == iid for s in self.pending()):
                        self.hmon.drop(iid)
                if time.monotonic() - last_status >= 1.0:
                    last_status = time.monotonic()
                    if not any(s.busy for s in self.shops.values()):     # 正在买的时候不刷新（不占时间）
                        set_status(self.status_line())
                await asyncio.sleep(0.2)
        finally:
            set_status("")
            ka.cancel()
            ka_tabs.cancel()
            login_w.cancel()
            coban_w.cancel()
            final_w.cancel()
            await self.hmon.stop()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    def cancel_watch_state(self, now: float) -> str | None:
        """第 21 轮：所有还没买到的目标都卖完了（见过有货、现在没货）→ 继续盯 cancel_watch_minutes 分钟。
        平时 after_sold_rps 次/秒；每件「卖完 + 14.5 ~ 17 分钟」（coban 未付款 15 分钟自动取消的高峰）回到 max_rps。
        返回 None（不在盯取消）/ "peak" / "low" / "ended"（盯完了）。"""
        cfg = self.cfg
        pend = self.pending()
        if not cfg.cancel_watch_minutes or not pend or not all(s.sold_at for s in pend):
            if self.hmon and self.hmon.rps_override:
                self.hmon.rps_override = None
            self.cancel_note = ""
            return None
        last = max(s.sold_at for s in pend)
        until = last + cfg.cancel_watch_minutes * 60
        if now >= until:
            return "ended"
        peak = any(s.sold_at + 870 <= now <= s.sold_at + 1020 for s in pend)
        rps = None if peak else cfg.after_sold_rps
        if self.hmon and self.hmon.rps_override != rps:
            self.hmon.rps_override = rps
            log(f"卖完后继续盯：{'取消高峰，回到 ' + format(cfg.max_rps, 'g') if peak else '降到 ' + format(rps, 'g')} 次/秒"
                f"（盯到 {time.strftime('%H:%M:%S', time.localtime(until))}）", tag="main")
        self.cancel_note = f"卖完后盯{'·高峰' if peak else ''} 剩 {(until - now) / 60:.0f} 分"
        return "peak" if peak else "low"

    def end_cancel_watch(self) -> None:
        names = [s.cfg.id for s in self.pending()]
        for s in self.pending():
            s.done = True
        msg = f"卖完后又盯了 {self.cfg.cancel_watch_minutes:g} 分钟，没有放回 → 结束（商品 {names}）"
        log(msg, tag="main")
        self.spawn(notify(self.cfg, msg, event="result", title="结束：没有放回"))

    def status_line(self) -> str:
        """等待期间的一行状态（第 21 轮）。"""
        cfg, hm = self.cfg, self.hmon
        now = self.clock.now()
        parts = [time.strftime("[%H:%M:%S]")]
        if hm:
            lat = hm.stats["lat"][-1] if hm.stats["lat"] else None
            n = len([i for i in hm.targets if i not in hm.paused]) or 1
            rate = min(cfg.max_rps if not hm.rps_override else hm.rps_override, n / max(hm.base_interval, 1e-3)) \
                if hm.fast else n / hm.idle_interval
            parts.append(f"{'高频' if hm.fast else '低频'} {rate:.1f}/s" + (f" 最近{lat:.0f}ms" if lat else ""))
            if hm.stats["limited"]:
                parts.append(f"限流{hm.stats['limited']}")
        pm = self.premint
        if pm:
            parts.append(f"令牌{time.perf_counter() - pm['t1']:.0f}s")
        parts.append("登录✘" if self.login_alerting else "登录✔")
        if cfg.payment_type == "pixivcoban":
            parts.append("coban✘" if self.coban_alerting else "coban✔")
        if cfg.window_start:
            d = cfg.window_start.timestamp() - now
            if cfg.window_end and now > cfg.window_end.timestamp() and not self.cancel_note:
                parts.append(f"⚠窗口已结束（每 {cfg.idle_poll_interval:g}s 查一次）")
            elif d > 0:
                df = d - cfg.lead_seconds
                parts.append(f"距开售 {int(d // 60):02d}:{int(d % 60):02d}"
                             + (f"（{int(df // 60):02d}:{int(df % 60):02d} 后高频；现在每 {cfg.idle_poll_interval:g}s 一次）"
                                if df > 0 else ""))
            else:
                parts.append(f"开售后 {int(-d // 60)} 分")
        if self.cancel_note:
            parts.append(self.cancel_note)
        sts = []
        for s in self.items.values():
            if s.done:
                sts.append("完成")
            elif s.sold_at:
                sts.append("卖完")
            elif s.latest_pick:
                sts.append("有货")
            elif not s.shop_uuid:
                sts.append("未公开")
            else:
                sts.append("没货")
        parts.append("商品：" + "/".join(sts))
        if cfg.lock_only:
            parts.append("锁单测试")
        return " ".join(parts)

    def print_checklist(self) -> None:
        """预检清单（第 21 轮）：一眼看出哪里不对。"""
        log("====== 预检清单 ======", tag="preflight")
        for name, ok, note in self.preflight_checks:
            mark = "✔" if ok else ("✘" if ok is False else "⚠")
            log(f"  {mark} {name:<8} {note}", tag="preflight")
        mode = "锁单测试（提交订单、不付款）" if self.cfg.lock_only else (
            "演练（不提交订单）" if self.cfg.dry_run else
            f"正式（会真实下单；{'自动点「支払う」' if self.cfg.coban_auto_pay else '你自己点「支払う」'}）")
        log(f"  模式：{mode}", tag="preflight")

    # ================================================================== 浏览器引擎（原流程）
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
            log(f"商品 {st.cfg.id} 「{st.name}」 店铺={st.shop_sub} 耗时={fmt_ms(r['ms'])}", tag="preflight")
            for v in d.get("variations") or []:
                want = "→ 目标" if (not st.cfg.variation_ids or v["id"] in st.cfg.variation_ids) else ""
                log(f"    购买项 {v['id']}  {v.get('name') or '-'}  {v.get('price')}円  {v.get('status')} {want}",
                    tag="preflight")
            self._check_vids(st, d)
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
        log(f"预检{'通过' if ok else '未通过'}；引擎=browser 支付={cfg.payment_type} 路线={cfg.route} "
            f"dry_run={cfg.dry_run}", tag="preflight")
        return ok

    async def open_launchpad(self, shop: Shop, slot: str = "launch") -> None:
        try:
            p = await self.ctx.new_page()
            if not await open_launchpad_page(p):
                log("起跳页显示的是 Cloudflare 验证页且未通过，本店铺将使用 skip_step2 路线", tag=shop.sub)
                if slot == "launch":
                    shop.launch_bad = True
                await p.close()
                return
            if slot == "launch":
                shop.launch_bad = False
            if self.cfg.fast_create:
                rc = await warm_recaptcha(p)
                log(f"起跳页 reCAPTCHA {'✔' if rc.get('ok') else '✘'} 加载 {fmt_ms(rc.get('ms'))}，"
                    f"预热令牌 {fmt_ms(rc.get('first_token_ms'))}", tag=shop.sub)
            old = getattr(shop, slot)
            setattr(shop, slot, p)
            if old is not None and old is not p and not shop.busy:
                try:
                    if urlparse(old.url).netloc == "checkout.booth.pm":
                        await old.close()            # 用过的起跳页（已经跳到 coban 的不关：那是付款页）
                except Exception:
                    pass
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

    async def add_to_cart(self, shop: Shop, vid: int, tag: str, verify: bool = True) -> bool:
        """浏览器加购（预开的店铺页里 fetch）。只有一层重试、共用一个截止时间（10 秒）：
        网络错误/超时时先读一次购物车——已经加进去了就直接成功（避免重复加购后还要修正数量、刷新确认页）；
        没加进去再补发。5xx/429 短退避后补发；CSRF 过期刷新店铺页；其它 4xx 不重试；403 验证走正常验证流程。"""
        r: dict = {}
        deadline = time.perf_counter() + 10
        manual = self.cfg.cart_add_redirect == "manual"
        tries = []
        for i in range(4):
            page = shop.page
            sent: dict = {}

            def on_req(req, sent=sent) -> None:
                if "t" not in sent and req.method == "POST" and "/cart?" in req.url:
                    sent["t"] = time.perf_counter()
            try:
                page.on("request", on_req)
            except Exception:
                pass
            try:
                r = await page.evaluate(JS_CART_ADD, {"vid": vid, "manual": manual, "noRetry": True,
                                                      "hedgeMs": self.cfg.hedge_ms})
            except Exception as e:
                r = {"status": 0, "error": f"页面异常 {e!r}"[:120]}
                if page.is_closed() or "closed" in repr(e).lower() or "crash" in repr(e).lower():
                    shop.page = None
                    await self.ensure_shop_page(shop)
            finally:
                try:
                    page.remove_listener("request", on_req)
                except Exception:
                    pass
            r["t_done"] = time.perf_counter()
            if "t" in sent:
                r["t_sent"] = sent["t"]
            self.last_add = r
            st = r.get("status") or 0
            tries.append(st)
            log(f"加入购物车 vid={vid} → {st}{' 跟随了跳转' if r.get('redirected') else ''}"
                f"{f'（{self.cfg.hedge_ms}ms 没回来，读购物车发现已经加进去了 → 不等响应直接继续）' if r.get('peeked') else ''}"
                f" cf={r.get('cf')} "
                f"{fmt_ms(r.get('ms'))}{' ' + r['error'] if r.get('error') else ''}", tag=tag)
            if r.get("cf") or st == 403 or 200 <= st < 400:
                break
            if st == 0 and shop.page is not None:
                # 写请求超时/断线：服务器可能已经处理了。先读购物车，加进去了就不再补发
                try:
                    c = await asyncio.wait_for(fetch_json(shop.page, "/cart.json"), 4)
                    vids = {ci["variation"]["id"] for cc in (c.get("data") or {}).get("carts", [])
                            for ci in cc.get("cart_items", []) if ci.get("variation")}
                    if vid in vids:
                        log(f"加购请求没收到响应，但购物车里已经有 vid={vid} → 视为成功，不重复加购", tag=tag)
                        r["status"], r["recovered"] = 200, True
                        break
                except Exception:
                    pass
            if st == 422:            # CSRF 过期：刷新店铺页拿新的令牌
                try:
                    await shop.page.reload(wait_until="domcontentloaded", timeout=10000)
                except Exception:
                    pass
            elif st not in (0, 429) and st < 500:
                break                # 其它 4xx：不是网络问题，重试没用
            if i == 3 or time.perf_counter() + 0.25 * (i + 1) > deadline:
                break                # 不会再试了：不空等
            await asyncio.sleep(0.25 * (i + 1) if st != 0 else 0.05)
        r["tries"] = tries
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
        elif not (200 <= (r.get("status") or 0) < 400):     # 302 = 不跟随跳转时的成功
            return False
        if not verify:
            return True
        cart = await fetch_json(page, "/cart.json")
        vids = {ci["variation"]["id"] for c in (cart.get("data") or {}).get("carts", [])
                for ci in c.get("cart_items", []) if ci.get("variation")}
        ok = vid in vids
        log(f"购物车校验 vid={vid}: {'✔' if ok else '✘ 不在购物车'}", tag=tag)
        return ok

    async def purchase(self, shop: Shop, picks: list[tuple[ItemState, dict]], t_detect: float) -> None:
        tag = f"buy:{shop.sub}"
        tl = Timeline(tag, t0_perf=t_detect)
        tl.mark("发现有货（起点）", at=t_detect, quiet=True)
        async with shop.lock:
            added: list[tuple[ItemState, dict]] = []
            for st, v in picks:
                if st.done:
                    continue
                st.attempts += 1
                t = time.perf_counter()
                # 快速路径：只看 POST 是否成功，购物车内容交给下面的并行检查
                if await self.add_to_cart(shop, v["id"], tag, verify=False):
                    added.append((st, v))
                tl.mark(f"加入购物车（浏览器）vid={v['id']}", start=t, quiet=True)
            if not added:
                return
            expected = {str(v["id"]): 1 for _, v in added}
            expected_total = sum(int(v.get("price") or 0) for _, v in added) or None
            names = ", ".join(str(s.cfg.id) for s, _ in added)

            # 购物车检查与进入确认页并行进行
            ensure_task = asyncio.create_task(self.cart_ensure(shop, expected, tl))

            async def pre_create() -> str:
                return self._ensure_verdict(await ensure_task, expected)

            token = None
            if self.warm_checkout and not self.warm_checkout.is_closed():
                page, self.warm_checkout = self.warm_checkout, None   # 预热页只能用一次（自带令牌）
            elif shop.launch and not shop.launch.is_closed():
                page, shop.launch = shop.launch, None
                token = await self.token_for(shop)
            else:
                page = await self.ctx.new_page()
                token = await self.token_for(shop)
            t = time.perf_counter()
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
            for k, ms in (res.timings or {}).items():
                if isinstance(ms, (int, float)) and not k.endswith(("_ms", "_perf")):
                    tl.mark(f"结算：{k}", at=t + ms / 1000, quiet=True)
            tl.mark("结算结束", res.status, start=t, quiet=True)
            log(f"结算结果 {res.status} 金额={res.amount} 耗时={res.timings} {res.detail}", tag=tag)
            self.results.append(res)
            tl.print_table()
            self.reports.append(tl.table())
            if self.cfg.route == "direct_step3":   # 为下一次下单补一个起跳页（关键路径之后再做）
                self.spawn(self.open_launchpad(shop))
            if res.status in (SUCCESS, READY, NEED_COBAN, NEED_3DS, NEED_HUMAN, ABORTED, LOCKED):
                for s, _ in added:
                    s.done = True
            elif (res.status == CART_EMPTY or "soldout" in res.detail or "售罄" in res.detail) and not res.submitted:
                for s, _ in added:
                    s.sold_hold = time.perf_counter() + SOLD_HOLD_S
            if res.status not in (SUCCESS,):
                await page.bring_to_front()
                beep()
            await notify(self.cfg, f"{STATUS_MSG.get(res.status, res.status)} [{shop.sub}] 商品 {names} "
                                   f"金额 {res.amount}\n{res.detail}\n{res.url}")

    async def poll_once(self) -> None:
        """按店铺分组：不同店铺互不等待（谁的结果先回来先处理）；同一店铺的商品等齐后一起处理，
        合并成一次加购+结算（不会拆单，也不会重复下单）。"""
        pending = self.pending()
        ids = sorted({s.cfg.id for s in pending})   # 同一商品的多个购买项只请求一次
        sub_of = {s.cfg.id: s.shop_sub for s in pending}
        groups: dict[str | None, list[int]] = defaultdict(list)
        for i in ids:
            groups[sub_of.get(i)].append(i)

        async def one_shop(sub, sids):
            rs = await asyncio.gather(*[self.fetch_item(i, sub) for i in sids])
            self.handle_poll([st for st in pending if st.cfg.id in sids], dict(zip(sids, rs)), time.perf_counter())
        await asyncio.gather(*[one_shop(sub, sids) for sub, sids in groups.items()])

    def handle_poll(self, pending: list[ItemState], by_id: dict, t_detect: float) -> None:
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
                log(f"商品 {st.cfg.id}{(' ' + st.cfg.label) if st.cfg.label else ''} 状态变化: "
                    f"{st.last_status or '-'} → {summary}", tag="poll")
                st.last_status = summary
            picks = pick_variations(d, st.cfg.variation_ids)
            if self.drill_until and time.perf_counter() < self.drill_until:
                picks = []
            if not picks:
                st.sold_hold = 0.0
            elif time.perf_counter() < st.sold_hold:
                picks = []
            if picks:
                found[st.shop_sub].append((st, picks[0]))
        for sub, picks in found.items():
            shop = self.shops[sub]
            if shop.lock.locked():
                continue
            log(f"🚀 发现可购买: {[(s.cfg.id, v['id']) for s, v in picks]}", tag="poll")
            self.spawn(self.purchase(shop, picks, t_detect))
            self.warm_on_detect()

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
        """定时给结算域名发一个极小的请求，保持 TCP/TLS/HTTP2 连接不被关闭。"""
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

    async def run_browser(self) -> None:
        cfg = self.cfg
        if self.drill:
            self.drill_until = time.perf_counter() + self.drill
        if cfg.window_start and not self.drill:
            t_fast = cfg.window_start.timestamp() - cfg.lead_seconds
            if self.clock.now() < t_fast:
                log(f"等待到 {cfg.window_start:%Y-%m-%d %H:%M:%S} 前 {cfg.lead_seconds:.0f}s 开始高频轮询；"
                    f"在此之前每 {cfg.idle_poll_interval:.0f}s 检查一次", tag="main")
                while self.clock.now() < t_fast and not self.all_done():
                    await self.poll_once()
                    await asyncio.sleep(min(cfg.idle_poll_interval, max(0.0, t_fast - self.clock.now())))
        ka = asyncio.create_task(self.keepalive())
        n = 0
        while not self.all_done():
            in_window = cfg.window_end is None or self.clock.now() <= cfg.window_end.timestamp()
            interval = max(0.5, cfg.poll_interval) if in_window else cfg.idle_poll_interval
            t = time.perf_counter()
            await self.poll_once()
            n += 1
            if n % 50 == 0:
                log(f"已轮询 {n} 轮", tag="poll")
            await asyncio.sleep(max(0.0, interval * random.uniform(0.85, 1.15) - (time.perf_counter() - t)))
        ka.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)

    # ================================================================== 入口
    async def run(self, assume_yes: bool = False) -> None:
        cfg = self.cfg
        t_start = time.perf_counter()
        log(f"启动：引擎={cfg.engine} dry_run={cfg.dry_run}{' 演练=' + str(self.drill) + 's' if self.drill else ''}"
            f"{' 提前取确认页@' + '/'.join(f'{d:g}' for d in cfg.early_confirm_ms) + 'ms（只在浏览器结算路线生效）' if cfg.early_confirm_ms else ''}"
            f"{' 备用令牌（实验）' if cfg.token_premint else ''}",
            tag="main")
        if cfg.window_end and not self.drill and time.time() > cfg.window_end.timestamp():
            # 第 22 轮：时区填错 → 窗口已经过去 → 一直按 idle_interval 低频查，上架 60 秒后才发现
            log(f"⚠⚠ 开售窗口已经结束（开售 = 日本时间 {cfg.window_start.astimezone(timezone(timedelta(hours=9))):%m-%d %H:%M}，"
                f"本机 {cfg.window_start.astimezone():%m-%d %H:%M}；窗口到本机 {cfg.window_end.astimezone():%H:%M}）："
                f"只会每 {cfg.idle_poll_interval:g}s 查一次。时间填错了的话 Ctrl+C 停下，在菜单里改开售时间", tag="main")
            beep()
        pw, browser, self.ctx = await connect(cfg.cdp_url)
        log(f"已连接 Chrome（{(time.perf_counter() - t_start) * 1000:.0f}ms）", tag="main")
        if cfg.netlog:
            self.netlog = NetLog(self.ctx)
            await self.netlog.attach_all()
            self.netlog.start("预检")
        try:
            if cfg.engine == "http":
                ok = await self.preflight_http()
            else:
                await self.time_sync()
                ok = await self.preflight()
            log(f"预检总耗时 {(time.perf_counter() - t_start) * 1000:.0f}ms", tag="main")
            self.preflight_done = time.monotonic()
            self.check("Chrome", True, "已连接")
            self.check("推送", bool(cfg.serverchan_sendkey or cfg.discord_webhook or cfg.telegram_bot_token) or None,
                       "已设置" if (cfg.serverchan_sendkey or cfg.discord_webhook or cfg.telegram_bot_token)
                       else "没有设置（菜单里「推送设置」）")
            self.print_checklist()
            if self.netlog:
                self.netlog.stop("预检")
                self.save_netlog("preflight", self.netlog.entries)
            if not ok:
                if assume_yes or input("预检未通过，仍然继续？(y/N) ").strip().lower() != "y":
                    return
            notify_warm(cfg)            # 推送客户端现在建好（证书库现在加载，不在抢购时）
            await notify(cfg, f"BOOTH bot 已启动，监控 {len(self.items)} 个商品，引擎={cfg.engine} dry_run={cfg.dry_run}",
                         event="started")
            if cfg.engine == "http":
                await self.run_http()
            else:
                await self.run_browser()
            if self.reports:
                log("本次运行的链路耗时汇总：", tag="main")
                for rep in self.reports:
                    for line in rep.splitlines():
                        log(line, tag="report")
            log("所有商品已处理完毕", tag="main")
            await notify(cfg, "BOOTH bot：所有商品已处理完毕")
        finally:
            self.stopping = True          # 支付观察马上收尾（对话记录接着保存，不会因为 Ctrl+C 丢掉）
            self.log_stability()
            pend = [t for t in self.netlog_pending if not t.done()]
            if pend:                      # 等最后一段对话记录写完（最多 10 秒）
                await asyncio.wait(pend, timeout=10)
            await flush_notify()
            if self.engine:
                await self.engine.close()
            await pw.stop()  # 只断开连接，不会关闭你的 Chrome


def schedule_lines(cfg: Config, now: float, n_items: int, ka_quiet=(2.0, 0.5, 8.0), refresh_lead: float = 20.0,
                   premint_lead: float = 10.0, premint_span: float = 1800.0) -> list[str]:
    """开售当天的时间安排（启动时打印）：什么时候做什么、哪些动作会避开开售那一刻。卖家说 20:00、实际 20:05 上架这种情况，
    窗口里每一刻都可能是「那一刻」，所以窗口里只做极小的保活，重的动作（刷新页面）都放在窗口开始之前。"""
    if not cfg.window_start:
        return ["没有设置 window.start（补货监控）：一直高频监控，保活每 "
                f"{cfg.tab_keepalive_seconds:g}s；不会在某个时刻集中做准备动作"]
    T = cfg.window_start.timestamp()
    fmt = lambda x: time.strftime("%H:%M:%S", time.localtime(x))          # noqa: E731
    fmtp = lambda x: fmt(x) + ("（已过，程序启动时已经在这一步之后）" if x < now - 1 else "")   # noqa: E731
    eff = max(cfg.poll_interval, n_items / cfg.max_rps)
    end = cfg.window_end.timestamp() if cfg.window_end else None
    pre, q0, q1 = ka_quiet
    L = [f"现在 {fmt(now)}：预检完成，页面 / 连接已准备好；保活每 {cfg.tab_keepalive_seconds:g}s 一个极小请求（不占监控和购买的连接）"]
    if end and now > end:
        jst0 = cfg.window_start.astimezone(timezone(timedelta(hours=9))).strftime("%m-%d %H:%M")
        return L + [f"⚠⚠ 开售窗口已经结束（{fmt(T - cfg.lead_seconds)} ~ {fmt(end)}，开售 = 日本时间 {jst0}）："
                    f"现在只会每 {cfg.idle_poll_interval:g}s 低频查一次！开售时间是不是填错了（菜单里按日本时间填）？"]
    if now < T - cfg.lead_seconds:
        L.append(f"{fmt(now)} ~ {fmt(T - cfg.lead_seconds)}：低频监控，每 {cfg.idle_poll_interval:g}s 看一次"
                 f"（卖家在这段时间提前上架，最多晚 {cfg.idle_poll_interval:g}s 发现）")
    if getattr(cfg, "payment_type", "") == "pixivcoban" and getattr(cfg, "coban_auto_auth", False) \
            and getattr(cfg, "coban_refresh", False) and cfg.lead_seconds >= 15:
        c_at = max(now, T - cfg.lead_seconds - 45)
        L.append(f"{fmt(c_at)}：" + ("离开售不到 1 分钟，不刷新 coban 授权（付款页万一要登录会自动授权，约多 3 秒）"
                                     if T - c_at < 60 else
                                     "coban 授权超过 20 分钟就重新授权一次（coban 登录固定约 2 小时；"
                                     "只清 coban 自己的 Cookie、真实点击，pixiv 登录不动）→ 开售后 2 小时内付款页不用再登录"))
    L.append(f"{fmtp(T - cfg.lead_seconds)}：进入高频监控（{n_items} 个商品各每 {eff:.2f}s 一次，平均发现延迟约 "
             f"{eff / 2 * 1000:.0f}ms + 一次请求），同时刷新店铺页 / 起跳页（开售前 {refresh_lead:g}s 内不再刷新）")
    if cfg.token_premint:
        L.append(f"{fmtp(T - premint_lead)}：开始准备备用令牌，之后每 90s 换新、用掉立刻补（单独的起跳页里生成）")
    L.append(f"{fmt(T - pre)}：最后一次保活；{fmt(T - q0)} ~ {fmt(T + q1)} 保活暂停（避开计划开售那一刻）")
    jst = cfg.window_start.astimezone(timezone(timedelta(hours=9))).strftime("%H:%M")
    L.append(f"{fmt(T)}：计划开售（日本时间 {jst}）")
    tail = fmt(end) if end else (fmt(T + premint_span) + "（没写 window.end，备用令牌到这里为止；监控一直高频）"
                                 if cfg.token_premint else "一直")
    L.append(f"{fmt(T + q1)} ~ {tail}：继续高频监控 + 每 {cfg.tab_keepalive_seconds:g}s 保活"
             + ("（+ 备用令牌每 90s）" if cfg.token_premint else "")
             + "；实际上架晚几分钟也一样快：保活请求极小，和购买请求走 HTTP/2 同一条连接，不排队")
    if end:
        L.append(f"{fmt(end)}：窗口结束 → 回到低频监控")
    cw = getattr(cfg, "cancel_watch_minutes", 0)
    if cw:
        L.append(f"目标卖完（被别人锁单）后：继续盯 {cw:g} 分钟，平时 {getattr(cfg, 'after_sold_rps', 2.0):g} 次/秒，"
                 f"「卖完 + 14.5~17 分钟」（coban 未付款自动取消的高峰）回到 {cfg.max_rps:g} 次/秒；窗口结束了也照样盯完")
    warn = []
    if cfg.lead_seconds < 300:
        warn.append(f"lead_seconds={cfg.lead_seconds:g}：卖家可能提前几分钟上架，建议 300~600（窗口前每 "
                    f"{cfg.idle_poll_interval:g}s 才看一次）")
    if not end:
        warn.append("没写 window.end：高频监控会一直持续到买完")
    elif end - T < 900:
        warn.append(f"window.end 只比 start 晚 {(end - T) / 60:.0f} 分钟：卖家可能晚很多，建议至少 30 分钟")
    return L + ["⚠ " + w for w in warn]


def route_note(http_checkout: bool, n_items: int, cfg: Config, premint: bool) -> str:
    """这次下单实际走的结算路线（第 3 轮：报告里写着「提前取确认页@30/90」，实际 4 次放货走的都是 HTTP 结算，
    提前取确认页根本没参与——报告要写清楚实际路线）。"""
    if http_checkout:
        r = "HTTP 结算：确认页 step3 走 HTTP，令牌在起跳页生成，两者并行（提前取确认页不参与）"
    elif n_items == 1 and cfg.early_confirm_ms:
        r = "浏览器结算：提前取确认页 @" + "/".join(f"{d:g}" for d in cfg.early_confirm_ms) + "ms"
    else:
        r = "浏览器结算：加购完成后取确认页"
    return r + ("；令牌用提前备好的" if premint else "") + f"；支付={cfg.payment_type}"


def mask_ip(ip: str | None) -> str:
    """日志里的 IP 只留前两段，再加一个短标记（完整 IP 的哈希前 2 位）：发出来的日志看不到完整 IP，
    但两个 IP 是不是同一个一眼能看出来（第 3 轮两边都显示 a.b.x.x 却报「不一致」，看不出差在哪）。"""
    if not ip:
        return "?"
    sep = ":" if ":" in ip else "."
    parts = ip.split(sep)
    keep = 3 if sep == ":" else 2
    return sep.join(parts[:keep] + ["x"] * max(0, min(2, len(parts) - keep))) + \
        "#" + hashlib.sha1(ip.encode()).hexdigest()[:2]


def egress_relation(a: str | None, b: str | None, loc_a=None, loc_b=None) -> str:
    """same = 同一个 IP；same_net = 同一网段（IPv4 前两段 / IPv6 前三组相同且地区相同，多半是代理出口的多个 IP）；different。"""
    if not a or not b:
        return "different"
    if a == b:
        return "same"
    sep = ":" if ":" in a else "."
    if (":" in b) != (sep == ":"):
        return "different"
    keep = 3 if sep == ":" else 2
    if a.split(sep)[:keep] == b.split(sep)[:keep] and (loc_a or "?") == (loc_b or "?"):
        return "same_net"
    return "different"


def wall_of(perf: float) -> str:
    return wall(time.time() - (time.perf_counter() - perf))


def parse_ok(html: str) -> bool:
    from booth.http_engine import parse_confirm
    return bool(parse_confirm(html, CHECKOUT).get("ok"))


def quiet_exit_noise() -> None:
    """Ctrl+C 之后解释器回收对象时，Windows 的 asyncio（Proactor）常打印 Exception ignored ... Event loop is closed /
    I/O operation on closed pipe。只吞掉这两种，其它照常打印。"""
    old = sys.unraisablehook

    def hook(u):
        msg = f"{type(u.exc_value).__name__}: {u.exc_value}"
        if "Event loop is closed" in msg or "closed pipe" in msg:
            return
        old(u)
    sys.unraisablehook = hook


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--live", action="store_true", help="真实下单（覆盖配置中的 dry_run）")
    ap.add_argument("--lock-only", action="store_true",
                    help="锁单测试：真实提交订单、停在 coban 付款页，不付款（15 分钟后自动取消）")
    ap.add_argument("--engine", choices=["http", "browser"], help="覆盖配置中的 engine")
    ap.add_argument("--early-confirm", metavar="毫秒", nargs="+",
                    help="覆盖 checkout.early_confirm_ms：加购发出后第几毫秒各试一次取确认页，如 30 90；off = 关闭")
    ap.add_argument("--route", choices=["http", "early"],
                    help="覆盖 checkout.http_step3：http = 确认页走 HTTP（默认）；early = 浏览器起跳页 + 提前取确认页（单件时）")
    ap.add_argument("--drill", type=float, default=0.0, metavar="秒",
                    help="演练：前 N 秒当作未开售，之后当作开售，测全链路耗时（强制 dry-run，商品需当前有货）")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.engine:
        cfg.engine = a.engine
    if a.route:
        cfg.http_step3 = a.route == "http"
    if a.early_confirm:
        try:
            cfg.early_confirm_ms = parse_ms_list(" ".join(a.early_confirm))
        except ValueError as e:
            ap.error(str(e))
    if a.live and not a.drill:
        cfg.dry_run = False
    if a.lock_only and not a.drill:
        cfg.lock_only, cfg.dry_run = True, False
    if a.drill:
        cfg.dry_run = True
    if not cfg.items:
        sys.exit("config 里没有配置 items")
    if cfg.lock_only:
        log("锁单测试：会真实提交订单、停在 coban 付款页，不付款（15 分钟后自动取消）", tag="main")
    elif not cfg.dry_run:
        log("⚠ LIVE 模式：将会真实提交订单", tag="main")
    try:
        asyncio.run(Bot(cfg, drill=a.drill).run())
    except KeyboardInterrupt:
        quiet_exit_noise()
        log("已手动停止（Ctrl+C）。上面「线路稳定性」是这次运行的汇总；退出时如果再出现 Event loop is closed / "
            "closed pipe 之类的提示，是 Windows 上 asyncio 关闭浏览器连接管道的已知噪音，不影响结果", tag="main")


if __name__ == "__main__":
    main()
