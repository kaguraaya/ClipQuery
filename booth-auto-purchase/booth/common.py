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
import re
import sys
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


_SECRET_Q = re.compile(r"((?:^|[?&#\s])(?:token|code|state|ticket|sid|session|auth|key|sig|signature)=)[^&#\s\"'<>]+",
                       re.I)


def redact(s: str) -> str:
    """日志 / 时间线 / 推送里的支付链接：token、code、state 等参数的值只留前 4 个字符（coban 的 clearance?token=…
    能直接打开这笔订单的支付页，不能原样写进要发出来的日志或推送服务）。"""
    return _SECRET_Q.sub(lambda m: m.group(1) + m.group(0)[len(m.group(1)):][:4] + "***", s) if s else s


_STATUS = {"line": "", "on": False}


def _status_clear() -> None:
    if _STATUS["on"] and _STATUS["line"]:
        sys.stdout.write("\r" + " " * _status_width(_STATUS["line"]) + "\r")


def _status_width(s: str) -> int:
    return sum(2 if ord(c) > 0x2e80 else 1 for c in s)     # 中文占两格


def set_status(line: str) -> None:
    """第 21 轮：等待期间只保留一行状态（每秒刷新，不刷屏）。只在交互式命令行里显示；日志文件里不写。
    关键窗口（正在购买）里不刷新：调用方负责。"""
    if not sys.stdout.isatty():
        return
    _status_clear()
    _STATUS["line"], _STATUS["on"] = line, bool(line)
    if line:
        sys.stdout.write(line)
        sys.stdout.flush()


def log(msg: str, *, tag: str = "") -> None:
    now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"{now} [{tag or 'main'}] {redact(str(msg))}"
    if _STATUS["on"]:
        _status_clear()
        print(line)
        sys.stdout.write(_STATUS["line"])
        sys.stdout.flush()
    else:
        print(line, flush=True)
    with open(LOG_DIR / f"run-{datetime.now():%Y%m%d}.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


# --------------------------------------------------------------------------- config

@dataclass
class ItemCfg:
    id: int
    variation_ids: list[int] = field(default_factory=list)  # 空 = 任意可购买规格
    label: str = ""
    shop: str = ""        # 可选：店铺子域名。商品还没公开（404）时，用它预先打开店铺页、建好连接
    variation_names: list[str] = field(default_factory=list)  # 第 25 轮：选的购买项名字（ID 对不上时按名字找回）
    shipping: int | None = None   # 第 21 轮：这件商品的运费（日元，用来猜提交金额）；None = 用 checkout.shipping_yen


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
    checkout_retries: int = 3      # 银行卡：点 pixiv 确认之前的失败可以安全重试的次数
    retry_seconds: float = 90.0    # 从发现有货算起，超过这个时间不再重试
    http_proxy: str = "auto"       # HTTP 引擎的代理：auto = 跟随系统代理（和 Chrome 一样）；none = 直连；或 http://host:port
    serverchan_sendkey: str = ""   # Server酱（³ 或 Turbo）的 SendKey，留空 = 不用
    push_pay_link: bool = True     # 第 27 轮：锁单后把 coban 付款页链接打印出来并推送（异地用手机付款）
    notify_events: list = field(default_factory=lambda: ["all"])   # 哪些事件推送到手机（见 config.example.yaml）
    cart_add_redirect: str = "manual"   # manual（默认，实测更快更稳）/ follow（跟随加购后的跳转，和手点一样）
    tab_keepalive: bool = True         # 定时在预开的店铺页 / 起跳页里发极小请求，保持浏览器到这些域名的连接是热的
    cart_via: str = "browser"      # 加购走哪里：browser（默认，实测 HTTP 加购总被 Cloudflare 拦截）/ auto（先探测）
    pay_prewarm: bool = True       # 银行卡：预先建立到 pixiv 支付页 / PayPal / reCAPTCHA 的连接、缓存脚本
    pay_click: str = "pw"          # pixiv 支付确认按钮怎么点：pw（默认，Playwright click）/ mouse（直接鼠标点击，实验）
    front_on_buy: bool = False     # 发现有货时把结算标签页切到前台（后台标签页的脚本可能被浏览器降速，实验）
    netlog: bool = True            # 记录浏览器和服务器的对话（预检和每次下单期间），写到 logs/netlog-*.jsonl
    early_confirm_ms: list = field(default_factory=lambda: [30.0, 90.0])   # 加购发出后第几毫秒各试一次取确认页（空 = 关闭）
    tab_keepalive_seconds: float = 5.0   # 浏览器标签页保活间隔：实测空闲 14~36 秒连接就可能被断开，重新握手 +200ms
    pay_prewarm_paypal: bool = True    # 另开一个 paypal.com 的标签页保持到 PayPal 的连接（浏览器按顶级站点分连接池）
    pay_amount_check: str = "warn"     # 点 pixiv 支付确认前核对页面上的金额：warn（不一致只提醒）/ stop（不一致不点）/ off
    http_step3: bool = True            # 单件抢购时确认页走 HTTP（现状）；false = 走浏览器起跳页 + 提前取确认页（第 4 轮对比）
    coban_auto_pay: bool = False       # 实验：coban 付款页金额 = 确认页金额、余额够时自动点一次「支払う」（默认你自己点）
    hedge_ms: int = 1500               # 确认页请求这么久没回来 → 再发一个一样的（谁先回来用谁）；加购则改为读购物车看是否已加入；0 = 关
    coban_stuck_seconds: float = 3.0   # coban 过渡页 / 付款页卡住（白屏、按钮没出来）这么久 → 刷新一次
    coban_ping_minutes: float = 5.0    # coban：等待开售期间每隔多久在预开的 coban 页读一次 users/me（保活 + 检查授权）；0 = 不查
    coban_auto_auth: bool = True       # coban 授权失效时程序替你点「ログイン」→ 选择 pixiv 账号（不输密码、不点付款）；false = 只提醒
    coban_refresh: bool = True         # 第 24 轮：进入高频窗口时，coban 授权超过 20 分钟就重新授权一次（coban 登录固定约 2 小时）
    login_check_minutes: float = 10.0  # 等待开售期间每隔多久检查一次 BOOTH 结算登录（pixiv 授权会过期）；0 = 只在预检时查
    token_premint: bool = False        # 实验：计划开售前 10 秒先生成好一个 reCAPTCHA 令牌（有效 2 分钟），发现有货时直接用
    pay_no_click: bool = False         # 试验用（probe_lab L7 page 模式）：停在 pixiv 支付页，不点确认（不会触发 3D 验证）
    # 第 21 轮：定型方案（docs/final-design.md）
    name: str = ""                     # 配置名（菜单里显示）
    spec: str = "auto"                 # 模板提交（specfast2）：auto = 有订单字段模板就用 / off = 总是先取确认页
    shipping_yen: int | None = None    # 猜提交金额用的运费；None = 不知道（同店模板能算出来就用算出来的，否则按 0 猜）
    template_item: int = 0             # 取订单字段模板用的商品（任意一件现在能加购的；加进购物车读一次字段就移出，不下单）
    cancel_watch_minutes: float = 20.0  # 目标都卖完后继续盯多久（等别人不付款被取消）；0 = 不盯
    after_sold_rps: float = 2.0        # 卖完后的轮询频率（取消高峰「售罄 + 14.5~17 分钟」回到 max_rps）
    max_adds_10min: int = 6            # 每件商品 10 分钟内最多自动加购几次（防止对着没货的商品反复加购）
    lock_only: bool = False            # 锁单测试：提交订单、停在 coban 付款页，不付款（15 分钟后自动取消）
    # 对照测试用（bench）：恢复旧行为
    legacy_dom_wait: bool = False      # 提交后总是等页面 DOMContentLoaded 再继续
    legacy_cookie_sync: bool = False   # 浏览器每加购一件都把 Cookie 同步回 HTTP 引擎


def parse_ms_list(v: Any) -> list[float]:
    """[30, 90] / "30,90" / "30 90" / 30 → [30.0, 90.0]；空、off、false、0 → []（关闭）。只保留 0~2000ms，去重排序。"""
    if v is None or v is False or (isinstance(v, str) and v.strip().lower() in ("", "off", "none", "false", "no")):
        return []
    items = v if isinstance(v, (list, tuple)) else str(v).replace(",", " ").split()
    out = set()
    for x in items:
        try:
            f = float(x)
        except (TypeError, ValueError):
            raise ValueError(f"early_confirm_ms 要写毫秒数字，如 [30, 90]，收到 {v!r}")
        if 0 < f <= 2000:
            out.add(f)
    return sorted(out)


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
            for x in items:
                if x.id == int(it["id"]):
                    x.shop = str(it.get("shop", "") or "").strip()
                    if not x.variation_names and vids and len(vids) == len(it.get("variation_names") or []):
                        names = [str(n) for n in it["variation_names"]]
                        x.variation_names = [names[vids.index(v)] for v in x.variation_ids if v in vids]
    w = raw.get("window", {}) or {}
    poll = raw.get("polling", {}) or {}
    co = raw.get("checkout", {}) or {}
    nt = dict(raw.get("notify", {}) or {})
    g = load_global_notify()
    if g and not any(nt.get(k) for k in ("serverchan_sendkey", "discord_webhook", "telegram_bot_token")):
        nt.update(g)          # 配置里没写推送 → 用菜单里「推送设置」保存的全局设置（第 21 轮）

    def opt_int(v):
        return None if v in (None, "", "auto") else int(v)
    for it_raw in raw.get("items", []) or []:
        if isinstance(it_raw, dict) and it_raw.get("shipping") not in (None, ""):
            for x in items:
                if x.id == int(it_raw["id"]):
                    x.shipping = int(it_raw["shipping"])
    return Config(
        cdp_url=raw.get("cdp_url", "http://127.0.0.1:9222"),
        items=items,
        window_start=_dt(w.get("start")),
        window_end=_dt(w.get("end")),
        lead_seconds=float(w.get("lead_seconds", 600)),
        poll_interval=max(0.05, float(poll.get("interval", 0.125))),
        idle_poll_interval=max(5.0, float(poll.get("idle_interval", 10))),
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
        checkout_retries=max(0, int(co.get("retries", 3))),
        retry_seconds=float(co.get("retry_seconds", 90)),
        http_proxy=str(raw.get("http_proxy", "auto") or "auto").strip(),
        serverchan_sendkey=str(nt.get("serverchan_sendkey", "") or "").strip(),
        notify_events=[str(x) for x in (nt.get("events") or ["all"])],
        push_pay_link=bool(nt.get("pay_link", True)),
        cart_via=str(co.get("cart_via", raw.get("cart_via", "browser")) or "browser").lower(),
        cart_add_redirect=str(co.get("cart_add_redirect", "manual") or "manual").lower(),
        tab_keepalive=bool(poll.get("tab_keepalive", True)),
        pay_prewarm=bool(co.get("pay_prewarm", True)),
        # 没写 / 写成 [] = 用默认值 [30, 90]（旧版示例里的 [] 表示「默认」）；要关闭请写 off
        early_confirm_ms=parse_ms_list(co.get("early_confirm_ms") if co.get("early_confirm_ms") not in (None, [], "")
                                       else [30, 90]),
        tab_keepalive_seconds=min(30.0, max(2.0, float(poll.get("tab_keepalive_interval", 5)))),
        pay_prewarm_paypal=bool(co.get("pay_prewarm_paypal", True)),
        pay_amount_check=str(co.get("pay_amount_check", "warn") or "warn").lower(),
        netlog=bool((raw.get("log") or {}).get("network", True)),
        pay_click=str(co.get("pay_click", "pw") or "pw").lower(),
        front_on_buy=bool(co.get("front_on_buy", False)),
        token_premint=bool(co.get("token_premint", True)),     # 第 21 轮：默认开（模板提交要用；被拒自动停用）
        coban_auto_pay=bool(co.get("coban_auto_pay", False)),
        hedge_ms=max(0, int(co.get("hedge_ms", 1500) or 0)),
        coban_stuck_seconds=max(1.0, float(co.get("coban_stuck_seconds", 3.0) or 3.0)),
        login_check_minutes=max(0.0, float(co.get("login_check_minutes", 10) or 0)),
        coban_ping_minutes=max(0.0, float(co.get("coban_ping_minutes", 5) or 0)),
        coban_auto_auth=bool(co.get("coban_auto_auth", True)),
        coban_refresh=bool(co.get("coban_refresh", True)),
        http_step3=bool(co.get("http_step3", True)),
        legacy_dom_wait=bool(co.get("legacy_dom_wait", False)),
        legacy_cookie_sync=bool(co.get("legacy_cookie_sync", False)),
        name=str(raw.get("name", "") or ""),
        spec=str(co.get("spec", "auto") or "auto").lower(),
        shipping_yen=opt_int(co.get("shipping_yen")),
        template_item=int(co.get("template_item") or 0),
        cancel_watch_minutes=max(0.0, float(poll.get("cancel_watch_minutes", 20) or 0)),
        after_sold_rps=min(8.0, max(0.5, float(poll.get("after_sold_rps", 2) or 2))),
        max_adds_10min=max(1, int(co.get("max_adds_per_10min", 6) or 6)),
        lock_only=bool(raw.get("lock_only", False)),
        discord_webhook=nt.get("discord_webhook", "") or "",
        telegram_bot_token=nt.get("telegram_bot_token", "") or "",
        telegram_chat_id=str(nt.get("telegram_chat_id", "") or ""),
        raw=raw,
    )


# --------------------------------------------------------------------------- notify

# 事件：started / detected（发现有货）/ locked（已进入 3D 验证，等待 App 确认，越快越好）/ paid（支付完成）/
#       result（其它下单结果）/ need_human（需要人工：验证、登录、结果不明确）/ error / info
_NOTIFY_TASKS: set = set()


GLOBAL_NOTIFY = SHARED_DIR / "notify.yaml"


def load_global_notify() -> dict:
    """菜单「推送设置」保存的全局推送设置（所有配置共用）。"""
    try:
        with open(GLOBAL_NOTIFY, encoding="utf-8") as f:
            return dict(yaml.safe_load(f) or {})
    except (OSError, yaml.YAMLError):
        return {}


def serverchan_url(key: str) -> str:
    """Server酱³ 的 SendKey 形如 sctp<数字>t...，接口是 https://<数字>.push.ft07.com/send/<key>.send；
    其它（Turbo 版）用 https://sctapi.ftqq.com/<key>.send。"""
    import re
    m = re.match(r"^sctp(\d+)t", key)
    return f"https://{m.group(1)}.push.ft07.com/send/{key}.send" if m else f"https://sctapi.ftqq.com/{key}.send"


def _want(cfg: Config, event: str) -> bool:
    ev = cfg.notify_events or ["all"]
    return "all" in ev or event in ev


# 第 18 轮：推送对抢购速度的影响
#   - 新建 httpx 客户端要加载证书库（实测首次约 50ms、之后约 9ms 的同步 CPU），以前「发现有货」的推送排在购买任务前面，
#     这段时间整个事件循环停住 → 加购晚发出。现在启动时建好一个客户端反复用（notify_warm），发的时候不再加载证书；
#   - 「发现有货 / 启动 / 一般信息」这类不急的推送，在购买关键窗口里（发现有货后 NOTIFY_HOLD_S 秒）先排队，窗口过了再发；
#     「已锁单 / 需要人工 / 支付完成」这些急的照常马上发（它们本来就在提交订单之后）。
NOTIFY_HOLD_S = 4.0
URGENT_EVENTS = ("locked", "need_human", "paid", "error")
_NOTIFY_HOLD_UNTIL = 0.0
_NOTIFY_CLIENTS: dict = {}


def notify_hold(seconds: float = NOTIFY_HOLD_S) -> None:
    """进入购买关键窗口：这段时间里不急的推送先排队（发现有货时调用）。"""
    global _NOTIFY_HOLD_UNTIL
    _NOTIFY_HOLD_UNTIL = max(_NOTIFY_HOLD_UNTIL, time.monotonic() + seconds)


def _notify_client(cfg: Config):
    import httpx
    px = resolve_proxy(cfg)
    c = _NOTIFY_CLIENTS.get(px)
    if c is None or c.is_closed:
        c = _NOTIFY_CLIENTS[px] = httpx.AsyncClient(timeout=8, proxy=px)
    return c


def notify_warm(cfg: Config | None) -> None:
    """启动时（开售前很久）先把推送用的客户端建好：证书库在这时候加载，不在抢购时。"""
    if cfg is not None and (cfg.discord_webhook or (cfg.telegram_bot_token and cfg.telegram_chat_id)
                            or cfg.serverchan_sendkey):
        try:
            _notify_client(cfg)
        except Exception:
            pass


async def _send(cfg: Config, msg: str, event: str, title: str) -> None:
    try:
        if event not in URGENT_EVENTS:
            while (wait := _NOTIFY_HOLD_UNTIL - time.monotonic()) > 0:
                await asyncio.sleep(wait)
        c = _notify_client(cfg)
        if True:
            jobs = []
            if cfg.discord_webhook:
                jobs.append(c.post(cfg.discord_webhook, json={"content": msg[:1900]}))
            if cfg.telegram_bot_token and cfg.telegram_chat_id:
                jobs.append(c.post(f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage",
                                   json={"chat_id": cfg.telegram_chat_id, "text": msg[:3900]}))
            if cfg.serverchan_sendkey:
                jobs.append(c.post(serverchan_url(cfg.serverchan_sendkey),
                                   json={"title": title[:32], "desp": msg, "tags": "BOOTH"}))
            for r in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(r, Exception):
                    log(f"通知发送失败（{event}）: {r!r}", tag="notify")
                elif r.status_code >= 400:
                    log(f"通知发送失败（{event}）: HTTP {r.status_code} {r.text[:100]}", tag="notify")
    except Exception as e:  # 通知失败不能影响下单
        log(f"通知发送失败: {e!r}", tag="notify")


async def notify(cfg: Config | None, msg: str, event: str = "info", title: str = "") -> None:
    """记录日志并在后台推送（不阻塞下单流程）。程序结束前调用 flush_notify() 等待发送完成。"""
    log(f"NOTIFY[{event}]: {msg}", tag="notify")
    if cfg is None or not _want(cfg, event):
        return
    if not (cfg.discord_webhook or (cfg.telegram_bot_token and cfg.telegram_chat_id) or cfg.serverchan_sendkey):
        return
    msg = redact(msg)
    t = asyncio.create_task(_send(cfg, msg, event, redact(title) or msg.split("\n")[0]))
    _NOTIFY_TASKS.add(t)
    t.add_done_callback(_NOTIFY_TASKS.discard)


async def flush_notify(timeout: float = 10.0) -> None:
    global _NOTIFY_HOLD_UNTIL
    _NOTIFY_HOLD_UNTIL = 0.0          # 程序要结束了：排队的推送马上发
    if _NOTIFY_TASKS:
        await asyncio.wait(list(_NOTIFY_TASKS), timeout=timeout)
    for c in list(_NOTIFY_CLIENTS.values()):
        try:
            await c.aclose()
        except Exception:
            pass
    _NOTIFY_CLIENTS.clear()


def system_proxy() -> str | None:
    """系统代理（Windows 读注册表里的「代理服务器」设置，macOS 读系统设置，其它读环境变量）。
    Chrome 默认走系统代理；HTTP 引擎也走同一个，出口 IP 才一致（Cloudflare 的放行凭证和 IP 绑定）。"""
    try:
        import urllib.request
        px = urllib.request.getproxies()
    except Exception:
        return None
    for k in ("https", "http", "all"):
        v = px.get(k)
        if v and v.split("://", 1)[0] in ("http", "https"):
            return v
    return None


def resolve_proxy(cfg: Config | None) -> str | None:
    v = (cfg.http_proxy if cfg else "auto") or "auto"
    if v.lower() in ("none", "direct", "off", "false"):
        return None
    if v.lower() == "auto":
        return system_proxy()
    return v


def _beep_blocking() -> None:
    try:
        if os.name == "nt":
            import winsound
            for _ in range(3):
                winsound.Beep(1500, 250)
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass


def done_sound() -> None:
    """一项测试 / 任务跑完的提示音（第 18 轮）：上升的三声，和需要你处理时的三声高音区分开。
    同步播放约 0.6 秒，只在任务结束、不再计时的时候调用。环境变量 BOOTH_NO_BEEP=1 关闭。"""
    if os.environ.get("BOOTH_NO_BEEP"):
        return
    try:
        if os.name == "nt":
            import winsound
            for f in (880, 1175, 1568):
                winsound.Beep(f, 180)
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass


def beep() -> None:
    """提示音在后台线程播放：winsound.Beep 是同步的，三声约 0.75 秒，放在事件循环里会让所有店铺的处理一起停住。"""
    import threading
    threading.Thread(target=_beep_blocking, daemon=True).start()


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


async def snapshot(page, name: str, timeout: float = 1.5) -> Path:
    """失败时保存当前页面 HTML，便于排查页面改版。
    只是排查用：页面还在跳转（例如提交后响应迟迟不来）时 page.content() 会一直等，
    最多等 timeout 秒，绝不拖慢后面的恢复/重试。"""
    p = LOG_DIR / f"{datetime.now():%H%M%S}-{name}.html"
    fut = asyncio.ensure_future(page.content())
    try:
        p.write_text(await asyncio.wait_for(asyncio.shield(fut), timeout), encoding="utf-8")
    except asyncio.TimeoutError:
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())   # 让它在后台结束，不打印未处理异常
        log(f"保存快照跳过（页面仍在跳转，{timeout:.1f}s 内取不到内容）")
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
# manual=true：不跟随加购后的 302 跳转（跳转后的购物车页面要服务器再渲染一次、多一个往返）。
# 加购在服务器处理 POST 时就完成了；购物车内容由之后的购物车核对确认。
JS_CART_ADD = """
async ({vid, manual, noRetry, hedgeMs}) => {
  const form = document.querySelector('form[action*="/cart"] input[name="authenticity_token"]');
  const meta = document.querySelector('meta[name="csrf-token"]');
  const token = (form && form.value) || (meta && meta.content);
  if (!token) return {status: -1, error: 'no csrf token on page'};
  const body = new URLSearchParams();
  body.set('_method', 'patch');
  body.set('cart_item[variation_id]', String(vid));
  body.set('authenticity_token', token);
  const t0 = performance.now();
  // 3 秒超时（正常 0.1~0.4s；抢购高峰时等太久不如先查购物车：已加入就不重发，没加入再发）；
  // 网络错误（如 Failed to fetch）重试一次 —— 重复加购会被之后的购物车检查修正为 1 件
  const once = async () => {
    const ac = new AbortController(); const tm = setTimeout(() => ac.abort(), 3000);
    try {
      return await fetch('/cart?added_to_cart=true&via=market', {
        method: 'POST', body, credentials: 'include', redirect: manual ? 'manual' : 'follow', signal: ac.signal});
    } finally { clearTimeout(tm); }
  };
  // 卡住（第 13 轮）：hedgeMs 毫秒还没回来 → 不重发加购（加购不是幂等的：卡住的那个之后照样会生效，
  // 实测会变成 2 件，金额核对的余量还拦不住），而是每 0.5 秒读一次购物车：已经在里面了（服务器处理了、
  // 只是响应慢）就直接继续，原来的请求留在后台。
  let peeked = false;
  const raced = () => !hedgeMs ? once() : new Promise((res, rej) => {
    let done = false;
    once().then(r => { if (!done) { done = true; res(r); } }, e => { if (!done) { done = true; rej(e); } });
    const peek = async () => {
      if (done) return;
      try {
        const c = await (await fetch('/cart.json', {credentials: 'include', cache: 'no-store'})).json();
        const has = (c.carts || (c.data || {}).carts || []).some(cc => (cc.cart_items || []).some(
          ci => ci.variation && Number(ci.variation.id) === Number(vid)));
        if (has && !done) {
          done = true; peeked = true;
          res({type: 'basic', status: 200, redirected: false, url: '', headers: {get: () => null}});
          return;
        }
      } catch (e) {}
      if (!done) setTimeout(peek, 500);
    };
    setTimeout(peek, hedgeMs);
  });
  let retried = false;
  for (;;) {
    try {
      const r = await raced();
      if (r.type === 'opaqueredirect')      // 不跟随跳转时：302 = 服务器已接受加购
        return {status: 302, ms: performance.now() - t0, retried, peeked, cf: null, url: r.url, manual: true};
      return {status: r.status, ms: performance.now() - t0, retried, peeked, redirected: r.redirected,
              cf: r.headers.get('cf-mitigated'), url: r.url};
    } catch (e) {
      if (retried || noRetry) return {status: 0, ms: performance.now() - t0, error: String(e), retried, peeked};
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
    if (!r.ok) throw new Error('读取购物车失败 status=' + r.status);   // 读不到 ≠ 购物车是空的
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
