"""coban 授权自动完成（第 16 轮，按你 2026-12-11 的抓包和你的要求）。

coban 的登录几个小时就会失效。失效后打开 coban（包括下单后的付款页 /clearance）会先出现「ログイン」，
之后的流程（抓包实测，pixiv 本身是登录着的）：
  coban 点「ログイン」→ POST /api/v1/auth/url → oauth.secure.pixiv.net 授权 → accounts.pixiv.net/login?prompt=select_account
  （选择账号页）→ 点你的账号 / 「続ける」→ POST /account-selected → oauth 授权 → coban /auth/callback → 回到原来的页面
服务器部分合计约 1.5 秒；手动时你在两个页面上的反应时间又占了 2~3 秒。

这里做的事和你手点完全一样：在页面上找到按钮，用浏览器的真实鼠标点击（Playwright click），不构造任何请求、
不碰令牌。不会做的事：
  - 不输入密码：pixiv 本身也退出了（页面上出现密码框）就停下来提醒你自己登录；
  - 不点「別のアカウント」「新規登録」「キャンセル」这类按钮；
  - 不点任何和付款有关的按钮（支払う / チャージ / 購入）；
  - 在 coban 的 /auth/ 回调页上不点任何东西（正在完成登录）。
第 18 轮：pixiv 登录后偶尔会插一页「セキュリティ確認」（推荐设置パスキー / 2 段階認証，有「スキップ」）。
  这一页只点「スキップ / あとで / 今はしない」这类跳过按钮；设置 / 登録 / パスキーを試す 一律不点。
  找不到跳过按钮时 12 秒后交回给你（日志里写出页面上的按钮文字），不会乱点。
找不到要点的按钮时，把页面上能看到的按钮文字记进日志（下一轮据此调整），交回给原来的「提醒你登录」流程。
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

COBAN_HOME = "https://coban.pixiv.net/"
AUTH_HOSTS = ("coban.pixiv.net", "accounts.pixiv.net", "oauth.secure.pixiv.net", "www.pixiv.net")

# coban 登录 / 授权状态：只读 /api/v1/users/me（coban 页面每次打开自己都会发这个请求）。
# 页面不在 coban 域名上时调用方先把它带回 coban 首页（跨域 fetch 会失败，看起来就像「读不到」）。
JS_COBAN_ME = """
async () => {
  try {
    const r = await fetch('/api/v1/users/me', {credentials: 'include', cache: 'no-store'});
    return {s: r.status};
  } catch (e) { return {s: 0, err: String(e).slice(0, 60)}; }
}
"""

# 找这一页上该点的按钮，给它打上 data-bap-auth 标记（Python 侧用真实鼠标点它）。只读页面，不点。
JS_AUTH_STEP = r"""
() => {
  const host = location.host, path = location.pathname;
  document.querySelectorAll('[data-bap-auth]').forEach(e => e.removeAttribute('data-bap-auth'));
  const vis = el => {
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
      && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
  };
  const txt = el => ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim();
  const els = [...document.querySelectorAll('button, a, [role=button], input[type=submit]')].filter(vis);
  const texts = [...new Set(els.map(txt).filter(Boolean).map(t => t.slice(0, 24)))].slice(0, 15);
  const BAD = /別の|他の|切り替え|切替|新規|会員登録|アカウント作成|キャンセル|戻る|ヘルプ|お問い合わせ|ログアウト|支払|払う|チャージ|購入|入金|できない|お困り|忘れ|other|another|switch|sign ?up|register|create|cancel|back|help|log ?out|pay|charge|purchase|trouble|forgot|其他|切换|注册|取消|返回|帮助|退出|支付|充值|购买|忘记/i;
  const mark = (el, via) => { el.setAttribute('data-bap-auth', '1'); return {host, path, kind, pick: txt(el).slice(0, 24) || '(按钮)', via, texts}; };
  let kind = 'other', want = null;
  // 第 18 轮：pixiv 登录成功后偶尔插一页「セキュリティ確認」（确认账号安全设置、推荐パスキー / 2 段階認証），
  // 页面上有「スキップ」。只点跳过类按钮；「設定する」「パスキーを試す」「登録」之类一律不点。
  // 选择账号页（account-selected 表单）和密码页优先按原来的规则处理，不会被当成安全页。
  const pixivHost = /(^|\.)pixiv\.net$/.test(host) && host !== 'coban.pixiv.net' && host !== 'oauth.secure.pixiv.net';
  if (pixivHost && !document.querySelector('form[action*="account-selected"]')
      && ![...document.querySelectorAll('input[type=password]')].some(vis)) {
    const body = ((document.body && document.body.innerText) || '').slice(0, 4000) + ' ' + document.title + ' ' + path;
    const SEC = /セキュリティ|パスキー|2段階認証|二段階認証|2要素|二要素|メールアドレス.{0,8}確認|連絡先.{0,6}確認|security|passkey|two.?factor|2.?step|2fa|安全|通行密钥|双重验证|两步验证|二次验证/i;
    if (SEC.test(body)) {
      kind = 'security';
      const SKIP = /スキップ|あとで|後で|今はしない|今は設定しない|設定しない|閉じる|skip|later|not now|no thanks|dismiss|跳过|稍后|以后再说|暂不|不再提示/i;
      const NO = /設定する|設定へ|登録|試す|作成|追加|有効|変更|try|set ?up|enable|register|create|add|change|setting|设置|设定|登记|创建|添加|启用|开启|更改/i;
      const c = els.filter(el => SKIP.test(txt(el)) && !NO.test(txt(el)) && !BAD.test(txt(el)) && txt(el).length <= 30);
      const isB = el => el.tagName === 'BUTTON' || el.tagName === 'INPUT' || el.getAttribute('role') === 'button';
      c.sort((a, b) => (txt(a).length - txt(b).length) || (isB(b) - isB(a)));
      return c[0] ? mark(c[0], 'security-skip') : {host, path, kind, texts};
    }
  }
  if (host === 'coban.pixiv.net') {
    if (path.startsWith('/auth/') || path.startsWith('/usages/')) return {host, path, kind: 'wait', texts};
    kind = 'coban';
    want = /ログイン|続ける|本人確認|log ?in|sign ?in|continue|登录|登入|继续/i;
  } else if (host === 'accounts.pixiv.net') {
    if ([...document.querySelectorAll('input[type=password]')].some(vis)) return {host, path, kind: 'password', texts};
    kind = 'pixiv';
    // 选择账号页：抓包里是一个普通表单 POST /account-selected —— 优先点这个表单自己的按钮
    for (const f of document.querySelectorAll('form[action*="account-selected"]')) {
      const b = [...f.querySelectorAll('button, input[type=submit], [role=button]')].find(e => vis(e) && !BAD.test(txt(e)));
      if (b) return mark(b, 'form');
    }
    want = /続ける|このアカウント|ログイン|同意|許可|承認|次へ|本人確認|continue|log ?in|allow|authori[sz]e|next|继续|繼續|登录|登入|允许|同意/i;
  } else {
    return {host, path, kind, texts};
  }
  // 候选：按钮优先，其次文字最短的（「ログイン」优先于一长串说明文字里的链接）
  const c = els.filter(el => want.test(txt(el)) && !BAD.test(txt(el)) && txt(el).length <= 40);
  const isBtn = el => el.tagName === 'BUTTON' || el.tagName === 'INPUT' || el.getAttribute('role') === 'button';
  c.sort((a, b) => (isBtn(b) - isBtn(a)) || (txt(a).length - txt(b).length));
  const btn = c[0];
  return btn ? mark(btn, 'text') : {host, path, kind, texts};
}
"""


JS_COBAN_BALANCE = """
async () => {
  try {
    const r = await fetch('/api/v1/balance', {credentials: 'include', cache: 'no-store'});
    const j = await r.json();
    return {s: r.status, balance: (typeof j.balance === 'number') ? j.balance : (typeof j.total === 'number' ? j.total : null)};
  } catch (e) { return {s: 0, balance: null}; }
}
"""


async def coban_balance_now(page) -> int | None:
    """coban 余额（抓包里 /api/v1/balance 是 {balance, paid_coin, free_coin, …}）。页面要在 coban 域名上。"""
    try:
        return (await asyncio.wait_for(page.evaluate(JS_COBAN_BALANCE), 8)).get("balance")
    except Exception:
        return None


def _short(u: str) -> str:
    p = urlparse(u)
    return f"{p.netloc}{p.path[:24]}"


async def coban_me(page) -> int | None:
    try:
        return (await asyncio.wait_for(page.evaluate(JS_COBAN_ME), 8)).get("s")
    except Exception:
        return None


async def coban_auto_auth(page, timeout: float = 45.0, max_clicks: int = 6, open_home: bool = True) -> dict:
    """在 page 上把 coban 授权走完（页面停在 coban 登录页 / pixiv 选择账号页 / 付款页的 /clearance 都可以）。
    返回 {ok: True / False, why, ms, steps: [(ms, 说明)], texts}；ok=True 时 coban users/me 已经是 200。
    open_home=False：不主动打开 coban 首页（付款页上用：页面自己会从 /clearance 走下去，登录完回到付款单）。"""
    t0 = time.perf_counter()
    steps: list = []
    clicked: dict = {}
    n_click = 0
    last: dict = {}

    def step(s: str) -> None:
        steps.append((round((time.perf_counter() - t0) * 1000), s))

    def done(ok: bool, why: str) -> dict:
        return {"ok": ok, "why": why, "ms": round((time.perf_counter() - t0) * 1000), "steps": steps,
                "texts": last.get("texts"), "clicks": n_click}

    try:
        if open_home and urlparse(page.url).netloc not in AUTH_HOSTS:
            await page.goto(COBAN_HOME, wait_until="domcontentloaded", timeout=20000)
            step("打开 coban 首页")
    except Exception as e:
        return done(False, f"打不开 coban 首页 {e!r}"[:120])
    while time.perf_counter() - t0 < timeout:
        try:
            if page.is_closed():
                return done(False, "页面被关掉了")
            u = urlparse(page.url)
        except Exception:
            return done(False, "页面不可用")
        if u.netloc == "coban.pixiv.net" and not u.path.startswith("/auth/"):
            s = await coban_me(page)
            if s == 200:
                step(f"coban 已登录（{_short(page.url)}）")
                return done(True, "coban 授权完成" if n_click else "coban 本来就是登录的")
            if s not in (401, 403):        # 页面正在跳转 / 读不到：等一下再看
                await asyncio.sleep(0.25)
                continue
        try:
            r = await page.evaluate(JS_AUTH_STEP)
        except Exception:                    # 跳转中
            await asyncio.sleep(0.2)
            continue
        last = r or {}
        kind = last.get("kind")
        if kind == "password":
            step("pixiv 要求输入密码")
            return done(False, "pixiv 本身也退出了（页面要输入密码）：程序不替你输密码，请自己登录")
        if kind == "security" and not last.get("pick"):
            if not any("安全确认页" in x for _, x in steps):
                step(f"pixiv 安全确认页：没找到「スキップ」（按钮 {last.get('texts')}）")
            if time.perf_counter() - t0 > min(timeout, 12.0):
                return done(False, "pixiv 弹出了账号安全确认页，没找到「スキップ / あとで」：请在 Chrome 里手动点跳过"
                            "（不要点设置 / パスキー），点完程序会继续")
        pick = last.get("pick")
        if pick:
            key = (u.netloc, u.path, pick)
            if time.perf_counter() - clicked.get(key, -99.0) >= 4.0:
                if n_click >= max_clicks:
                    return done(False, f"已经点了 {n_click} 次还没完成授权（停在 {_short(page.url)}）")
                clicked[key] = time.perf_counter()
                n_click += 1
                try:
                    await page.locator('[data-bap-auth="1"]').first.click(timeout=4000)
                    step(f"点「{pick}」（{u.netloc}{u.path[:20]}，{last.get('via')}）")
                except Exception as e:
                    step(f"点「{pick}」失败 {type(e).__name__}")
        await asyncio.sleep(0.25)
    return done(False, f"{timeout:.0f} 秒内没完成授权（停在 {_short(page.url)}，页面按钮 {last.get('texts')}）")


def auth_summary(r: dict) -> str:
    """一行日志：结果 + 每一步的时间（毫秒）。"""
    st = " → ".join(f"{s}@{ms}" for ms, s in r.get("steps") or [])
    return f"{'✔' if r.get('ok') else '✘'} {r.get('why')}（{r.get('ms')}ms，点了 {r.get('clicks', 0)} 次）  {st}"[:600]
