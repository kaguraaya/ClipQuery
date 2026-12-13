"""一体化菜单（第 21 轮）：双击 booth.bat 打开。

    1. 立即抢购      选一个已保存的配置（新的在前）→ 选运行方式（正式 / 锁单测试 / 演练）→ 自动打开 Chrome → 开始
    2. 新增配置      一问一答：商品、开售时间、运费……每一项都有默认值，直接回车 = 用默认
    3. 修改配置      在已有配置上改（默认值 = 原来的值），可以另存为新名字
    4. 设置          推送（Server酱³ 的 SendKey、推哪些事件、测试）/ 开售时间按日本时间还是本机时间输入（所有配置共用）
    5. 工具          节点测速 / 测运费 / 删除配置 / 打开日志文件夹

配置保存在 %LOCALAPPDATA%\\booth-bot\\profiles\\（换新版本程序也不会丢），推送设置在 %LOCALAPPDATA%\\booth-bot\\notify.yaml。
只问会变的东西；轮询间隔、保活、令牌这些固定参数用程序默认值，不问。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import yaml

from booth.common import GLOBAL_NOTIFY, LOG_DIR, ROOT, SHARED_DIR, load_config, load_global_notify, serverchan_url
from booth.shipping import guess_from_item as ship_from_item
from booth.template import templates_summary

JST = timezone(timedelta(hours=9))
PROFILES = SHARED_DIR / "profiles"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MODES = {"live": "正式抢购（真实下单）", "lock": "锁单测试（提交订单、停在付款页不付款，15 分钟后自动取消）",
         "dry": "演练（走到确认页，不提交订单）"}
SHIP_HINTS: dict = {}     # 商品 ID → 从说明里猜的运费（只用来提示；程序启动时会自己再猜一次）
IMPORTANT_EVENTS = ["detected", "locked", "need_human", "paid", "error", "result"]


# ------------------------------------------------------------------ 输入
def ask(prompt: str, default="", *, show_default: bool = True) -> str:
    d = f"（回车 = {default}）" if show_default and default not in ("", None) else ""
    v = input(f"{prompt}{d}：").strip()
    return v if v else str(default if default is not None else "")


def ask_int(prompt: str, default: int | float | None, lo: float | None = None, hi: float | None = None,
            allow_empty: bool = False) -> int | None:
    while True:
        v = ask(prompt, "" if default is None else default)
        if v == "" and allow_empty:
            return None
        try:
            x = float(v)
        except ValueError:
            print("  请输入数字")
            continue
        if (lo is not None and x < lo) or (hi is not None and x > hi):
            print(f"  范围 {lo:g} ~ {hi:g}")
            continue
        return int(x) if x == int(x) else x


def ask_yn(prompt: str, default: bool) -> bool:
    v = ask(prompt + "（Y/N）", "Y" if default else "N").lower()
    return v.startswith("y") if v else default


def choose(prompt: str, options: list[str], default: int = 1) -> int:
    for i, o in enumerate(options, 1):
        print(f"  {i}. {o}")
    while True:
        v = ask(prompt, default)
        if v.isdigit() and 1 <= int(v) <= len(options):
            return int(v)
        print(f"  请输入 1~{len(options)}")


# ------------------------------------------------------------------ 商品 / 时间
def item_id(s: str) -> int | None:
    m = re.search(r"/items/(\d+)", s) or re.fullmatch(r"\s*(\d+)\s*", s)
    return int(m.group(1)) if m else None


def shop_of(s: str) -> str:
    m = re.search(r"https?://([a-z0-9-]+)\.booth\.pm/", s)
    return m.group(1) if m and m.group(1) not in ("www", "accounts", "checkout") else ""


def fetch_item(iid: int) -> dict | None:
    try:
        with httpx.Client(headers={"User-Agent": UA, "Accept": "application/json"}, timeout=10) as c:
            r = c.get(f"https://booth.pm/ja/items/{iid}.json")
            return r.json() if r.status_code == 200 else None
    except Exception:
        return None


MENU_SETTINGS = SHARED_DIR / "menu.yaml"


def menu_settings() -> dict:
    try:
        return yaml.safe_load(MENU_SETTINGS.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def save_menu_settings(d: dict) -> None:
    MENU_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    MENU_SETTINGS.write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")


def local_tz():
    return datetime.now().astimezone().tzinfo


def input_zone() -> tuple:
    """开售时间按哪个时区输入（第 22 轮）：默认日本时间（画师公告用的），菜单 4 可以改成本机时间。"""
    if menu_settings().get("time_zone") == "local":
        return local_tz(), "本机时间"
    return JST, "日本时间"


def parse_sale_time(s: str, now: datetime | None = None, tz=JST) -> datetime | None:
    """2026-12-20 20:00 / 12-20 20:00 / 20:00（今天）。按 tz 理解（默认日本时间）。"""
    now = (now or datetime.now(tz)).astimezone(tz)
    s = s.strip().replace("/", "-").replace("　", " ").replace("：", ":")
    if re.match(r"^\d{1,2}-\d{1,2}\s", s):
        s = f"{now.year}-{s}"                     # 12-20 20:00 → 今年
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            t = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0).replace(tzinfo=None)
        elif fmt.startswith("%m"):
            t = t.replace(year=now.year)
        return t.replace(tzinfo=tz)
    return None


def both(t: datetime) -> str:
    j, lo = t.astimezone(JST), t.astimezone()
    if j.utcoffset() == lo.utcoffset():
        return f"日本时间 {j:%Y-%m-%d %H:%M}（和本机时间相同）"
    return f"日本时间 {j:%Y-%m-%d %H:%M} ｜ 本机时间 {lo:%Y-%m-%d %H:%M}"


def ask_sale_time(old_start, span: int, now: datetime | None = None) -> datetime:
    """问开售时间。第 22 轮：填了本机时间被当成日本时间 → 窗口已经过去 → 只低频查，上架 60 秒后才发现。
    现在：提示里同时显示两边的「现在」；整个窗口已经过去时不接受，给出「按另一个时区理解 / 明天 / 重新输入」。"""
    tz, zname = input_zone()
    other, oname = (local_tz(), "本机时间") if tz is JST else (JST, "日本时间")
    same = datetime.now(JST).utcoffset() == datetime.now(other).utcoffset()
    n0 = now or datetime.now(JST)
    print(f"\n【开售时间】按{zname}填。现在：日本 {n0.astimezone(JST):%m-%d %H:%M}"
          + ("" if same else f" ｜ 本机 {n0.astimezone():%m-%d %H:%M}")
          + ("" if same else f"（菜单 4 可以改成按{oname}填）"))
    print("  例：2026-12-20 20:00 / 12-20 20:00 / 17:35（= 今天）")
    old_s = ""
    if old_start:
        try:
            old_s = datetime.fromisoformat(str(old_start)).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            old_s = ""
    while True:
        t = parse_sale_time(ask("  开售时间", old_s), now, tz)
        if not t:
            print("  格式不对")
            continue
        cur = now or datetime.now(JST)
        if t + timedelta(minutes=span) < cur:
            ago = (cur - t).total_seconds() / 60
            print(f"  ⚠ {zname} {t:%m-%d %H:%M} 已经过去 {ago:.0f} 分钟，开售窗口（{span} 分钟）已经结束 → 程序只会低频查")
            opts = []
            if not same:
                alt = t.replace(tzinfo=other)
                if alt + timedelta(minutes=span) >= cur:
                    opts.append((alt, f"我填的是{oname} → {both(alt)}"))
            opts.append((t + timedelta(days=1), f"明天这个时间 → {both(t + timedelta(days=1))}"))
            opts.append((None, "重新输入"))
            c = choose("  你是指", [o[1] for o in opts], 1)
            if opts[c - 1][0] is None:
                continue
            t = opts[c - 1][0]
        elif t < cur - timedelta(minutes=1):
            print(f"  （已经开售 {(cur - t).total_seconds() / 60:.0f} 分钟：启动后直接高频）")
        print(f"  = {both(t)}")
        return t


def ask_items(old: list[dict]) -> list[dict]:
    print("\n【商品】粘贴链接或商品 ID（一行一个；直接回车结束）")
    if old:
        print("  原来的：" + "，".join(f"{it['id']} {it.get('label', '')}" for it in old) + "（第一行直接回车 = 不改）")
    out: list[dict] = []
    while True:
        s = input(f"  商品 {len(out) + 1}：").strip()
        if not s:
            if out:
                return out
            if old:
                return old
            print("  至少要填一个商品")
            continue
        iid = item_id(s)
        if not iid:
            print("  认不出商品 ID，请粘贴完整链接或纯数字 ID")
            continue
        d = fetch_item(iid)
        if not d:
            prev = next((it for it in old if it["id"] == iid), {})
            sub = shop_of(s) or ask("  商品现在打不开（还没公开？）。店铺子域名（xxx.booth.pm 的 xxx，"
                                    "填上能提前打开店铺页、快很多）", prev.get("shop", ""))
            ent = {"id": iid, "label": prev.get("label") or str(iid), "shop": sub}
            vids = ask("  知道购买项 ID 就填（逗号分隔；回车 = 任意一个有货的）", "", show_default=False)
            if vids:
                ent["variation_ids"] = [int(x) for x in re.findall(r"\d+", vids)]
            out.append(ent)
            print(f"  ✔ 已记下 {iid}（公开后自动识别）")
            continue
        vs = d.get("variations") or []
        print(f"  「{d.get('name', '')}」 店铺 {d['shop']['subdomain']}")
        for i, v in enumerate(vs, 1):
            kind = "数字" if v.get("type") == "digital" else ""
            print(f"    {i}. {v.get('name') or '-'}  {v.get('price')}円  状态 {v.get('status')}"
                  + (f"  （{kind}）" if kind else ""))
        ent = {"id": iid, "label": (d.get("name") or str(iid))[:16], "shop": d["shop"]["subdomain"]}
        hint = ship_from_item(d)
        SHIP_HINTS[iid] = hint
        print(f"  运费：{'猜 ' + str(hint[0]) + ' 円（' + hint[1] + '）' if hint else '说明里没写（商品页本身不显示运费）'}")
        if len(vs) > 1:
            prev = next((it for it in old if it["id"] == iid), {})
            ent.update(pick_variations_menu(vs, prev.get("variation_ids") or []))
        out.append(ent)


def pick_variations_menu(vs: list[dict], prev_ids: list[int]) -> dict:
    """第 25 轮：一个商品有多个购买项时必须自己选（只有一个时不问，和以前一样）。
    可以写几个当备选（按顺序优先，只会买一个）；0 = 任意一个有货的。选好的 ID 和名字都存下（ID 变了按名字找回）。
    对速度没有影响：监控本来就读整个商品的数据，只是从里面挑你选的那个；反而价格确定了，模板提交的金额能猜对。"""
    keep = [i for i, v in enumerate(vs, 1) if v["id"] in prev_ids]
    hint = ("回车 = 不改（" + ",".join(map(str, keep)) + "）；") if keep else ""
    while True:
        sel = input(f"  这个商品有 {len(vs)} 个购买项，要哪一个？（{hint}填序号；写几个当备选，按顺序优先、只买一个，"
                    "例如 2,1；0 = 任意一个有货的）：").strip()
        if not sel and keep:
            idx = keep
        else:
            idx = [int(x) for x in re.findall(r"\d+", sel)]
        if idx == [0]:
            print("  ✔ 任意一个有货的（同时有好几个有货时买排在最前面的那个）")
            return {}
        idx = list(dict.fromkeys(i for i in idx if 1 <= i <= len(vs)))
        if not idx:
            print(f"  请填 1~{len(vs)} 的序号（或 0 = 任意一个）")
            continue
        picked = [vs[i - 1] for i in idx]
        print("  ✔ 选了：" + " → ".join(f"{i}. {v.get('name') or '-'} {v.get('price')}円" for i, v in zip(idx, picked))
              + ("（前面的优先；同时有货只买第一个）" if len(picked) > 1 else ""))
        return {"variation_ids": [v["id"] for v in picked], "variation_names": [v.get("name") or "" for v in picked]}


# ------------------------------------------------------------------ 配置文件
def profile_files() -> list[Path]:
    PROFILES.mkdir(parents=True, exist_ok=True)

    def key(p: Path) -> float:
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            return float(d.get("_saved_at") or p.stat().st_mtime)
        except Exception:
            return p.stat().st_mtime
    return sorted(PROFILES.glob("*.yaml"), key=key, reverse=True)      # 新的在前（防止快速选择时选错）


def read_profile(p: Path) -> dict:
    return yaml.safe_load(p.read_text(encoding="utf-8")) or {}


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_")[:40] or "config"


def base_config() -> dict:
    """新配置的底子：config.example.yaml 的默认值（固定参数都在这里），连接设置沿用你原来的 config.yaml。"""
    base = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8")) or {}
    for p in (SHARED_DIR / "config.yaml", ROOT / "config.yaml"):
        if p.exists():
            try:
                old = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                for k in ("cdp_url", "http_proxy"):
                    if old.get(k):
                        base[k] = old[k]
            except Exception:
                pass
            break
    base.pop("notify", None)          # 推送用全局设置（菜单 4）
    base.pop("launcher", None)
    return base


def describe(d: dict) -> str:
    w = d.get("window") or {}
    st = w.get("start")
    try:
        st = datetime.fromisoformat(str(st)).astimezone(JST).strftime("%m-%d %H:%M") if st else "没写"
    except ValueError:
        pass
    co = d.get("checkout") or {}
    items = "，".join(f"{it.get('id')}" + (f" {it.get('label')}" if it.get("label") else "")
                     for it in d.get("items") or [])
    pay = "coban" if co.get("payment_type", "pixivcoban") == "pixivcoban" else "银行卡"
    auto = "自动付款" if co.get("coban_auto_pay") else "手动付款"
    return f"{items} ｜ 开售 {st}（日本时间）｜ {pay}·{auto} ｜ 默认：{MODES.get(d.get('mode', 'live'), '?')[:4]}"


def migrate(d: dict) -> bool:
    """旧配置里从示例抄来的旧默认值改成新的（第 22 轮：窗口外 60 秒 → 10 秒）。返回是否改了。"""
    poll = d.get("polling") or {}
    changed = False
    if poll.get("idle_interval") == 60:
        poll["idle_interval"] = 10
        changed = True
    if poll.get("interval") in (0.25, 0.5):          # 第 23 轮：只买 1 件时 0.25 会把 8 次/秒卡成 4 次/秒
        poll["interval"] = round(1 / float(poll.get("max_rps") or 8), 4)
        changed = True
    if changed:
        d["polling"] = poll
    return changed


def edit_profile(old: dict | None) -> dict | None:
    """新增 / 修改：一问一答。old = 已有配置（默认值用它的）。"""
    d = base_config() if old is None else dict(old)
    migrate(d)
    w, co, poll = dict(d.get("window") or {}), dict(d.get("checkout") or {}), dict(d.get("polling") or {})
    old_items = (old or {}).get("items") or []
    items = ask_items(old_items)

    old_span = 40
    if w.get("start") and w.get("end"):
        try:
            old_span = round((datetime.fromisoformat(str(w["end"])) - datetime.fromisoformat(str(w["start"])))
                             .total_seconds() / 60)
        except ValueError:
            pass
    t = ask_sale_time(w.get("start") if old is not None else None, old_span)   # 新配置不用示例里的时间当默认值
    lead_min = ask_int("  提前几分钟开始高频查询（卖家可能提前上架）", round(float(w.get("lead_seconds", 600)) / 60), 1, 60)
    while True:
        span = ask_int("  开售后最多等多少分钟（实际上架可能晚很多）", old_span, 5, 600)
        if t + timedelta(minutes=span) > datetime.now(JST):
            break
        print("  ⚠ 这样窗口已经结束了，请填大一点")
    w.update(start=t.isoformat(), end=(t + timedelta(minutes=span)).isoformat(), lead_seconds=int(lead_min * 60))

    print("\n【付款】")
    pay = choose("  付款方式", ["coban（pixiv 钱包，推荐：提交就锁单）", "银行卡（3D 验证在手机 App 确认）"],
                 1 if co.get("payment_type", "pixivcoban") == "pixivcoban" else 2)
    co["payment_type"] = "pixivcoban" if pay == 1 else "ucc"
    if pay == 1:
        co["coban_auto_pay"] = ask_yn("  锁单后程序自动点「支払う」（核对金额和余额后点一次）",
                                      True if old is None else bool(co.get("coban_auto_pay", True)))

    print("\n【运费 / 订单模板】（用来「加购一返回就提交」，比先取确认页快约 0.7 秒；填错只会慢回普通速度，不会买错）")
    hints = [SHIP_HINTS.get(it["id"]) for it in items if SHIP_HINTS.get(it["id"])]
    ship = ask_int("  运费（日元；商品页不显示运费，只有确认页才有。卖家后台的价目：ネコポス 270 / 宅急便コンパクト 440 / "
                   "ゆうパケット 270 / 60 サイズ 740 …；送料込み = 0。"
                   + (f"说明里认出 {hints[0][0]} 円，回车 = 用它" if hints else "不知道就回车") + "）",
                   co.get("shipping_yen") if co.get("shipping_yen") is not None else (hints[0][0] if hints else None),
                   0, 100000, allow_empty=True)
    co["shipping_yen"] = ship
    tmpl, tdesc = templates_summary(co["payment_type"])
    print(f"  {'本机已有模板：' + tdesc if tdesc else '本机还没有模板'}")
    ti = ask_int("  取订单字段用的商品 ID（任意一件现在能加购的商品；只加进购物车读一次字段就移出，不下单；"
                 "回车 = " + ("用本机模板" if tmpl else "不填") + "）", co.get("template_item") or None, 1, 10 ** 10,
                 allow_empty=True)
    co["template_item"] = ti or 0
    if not ti and not tmpl:
        print("  ⚠ 没有模板时这次走普通路线（慢约 0.7 秒）；普通路线锁单一次后会自动保存模板，以后就不用填了")

    print("\n【其它】（直接回车 = 默认）")
    poll["max_rps"] = ask_int("  每秒查询几次（实测 8 次持续不限流，16 次会被限流）", poll.get("max_rps", 8), 1, 10)
    poll["interval"] = round(1 / poll["max_rps"], 4)     # 只买 1 件时就是这个频率（多件时平分）
    poll["cancel_watch_minutes"] = ask_int("  卖完后继续盯几分钟（别人锁单不付款 15 分钟后会放回）",
                                           poll.get("cancel_watch_minutes", 20), 0, 120)
    mode = ["live", "lock", "dry"][choose("  默认运行方式", [MODES["live"], MODES["lock"], MODES["dry"]],
                                          ["live", "lock", "dry"].index(d.get("mode", "live")) + 1) - 1]
    first = items[0]
    default_name = (old or {}).get("name") or f"{first.get('label') or first['id']}-{t:%m%d-%H%M}"
    name = ask("  配置名称", default_name)
    d.update(name=name, items=items, window=w, checkout=co, polling=poll, mode=mode, dry_run=True,
             _saved_at=time.time())
    return d


def save_profile(d: dict, old_path: Path | None = None) -> Path:
    PROFILES.mkdir(parents=True, exist_ok=True)
    p = PROFILES / f"{safe_name(d['name'])}.yaml"
    if p.exists() and p != old_path:
        if not ask_yn(f"  已经有叫「{d['name']}」的配置，覆盖吗", False):
            d["name"] = d["name"] + datetime.now().strftime("-%H%M%S")
            p = PROFILES / f"{safe_name(d['name'])}.yaml"
    tmp = p.with_suffix(".yaml.new")
    tmp.write_text("# 由 booth.bat 菜单生成（第 21 轮）。固定参数用程序默认值；要改高级参数可以直接编辑这个文件\n"
                   + yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")
    try:
        load_config(tmp)           # 写之前确认程序读得懂
    except (SystemExit, Exception) as e:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"生成的配置有问题，没有保存：{e}")
    os.replace(tmp, p)
    if old_path and old_path != p and old_path.exists() and ask_yn(f"  删除原来的「{old_path.stem}」", False):
        old_path.unlink()
    print(f"\n✔ 已保存：{d['name']}（{p}）")
    return p


def save_quiet(d: dict, p: Path) -> None:
    try:
        p.write_text("# 由 booth.bat 菜单生成。固定参数用程序默认值；要改高级参数可以直接编辑这个文件\n"
                     + yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")
    except OSError:
        pass


def pick_profile(title: str) -> Path | None:
    fs = profile_files()
    if not fs:
        print("\n还没有配置：先选 2 新增配置")
        return None
    print(f"\n{title}（新的在前）：")
    for i, p in enumerate(fs, 1):
        try:
            d = read_profile(p)
            print(f"  {i}. {d.get('name') or p.stem}\n       {describe(d)}")
        except Exception as e:
            print(f"  {i}. {p.stem}（读不了：{e}）")
    print("  0. 返回")
    v = ask("选择", 1)
    if not v.isdigit() or int(v) == 0 or int(v) > len(fs):
        return None
    return fs[int(v) - 1]


# ------------------------------------------------------------------ 菜单项
def buy_now() -> None:
    p = pick_profile("选择配置")
    if not p:
        return
    d = read_profile(p)
    if migrate(d):
        save_quiet(d, p)
    cfg = load_config(p)
    if cfg.window_end and cfg.window_end < datetime.now(JST):
        print(f"\n⚠ 这个配置的开售窗口已经结束（开售 {both(cfg.window_start)}）：现在开始只会低频查")
        if choose("  怎么办", ["改开售时间（推荐）", "仍然开始"], 1) == 1:
            nd = edit_profile(d)
            if not nd:
                return
            p = save_profile(nd, old_path=p)
            d = read_profile(p)
            cfg = load_config(p)
    print("\n" + "=" * 56)
    print(f"配置：{d.get('name')}")
    for it in cfg.items:
        print(f"  商品 {it.id} {it.label} {'店铺 ' + it.shop if it.shop else ''}"
              + (f" 购买项 {' → '.join(it.variation_names or map(str, it.variation_ids))}" if it.variation_ids else ""))
    if cfg.window_start:
        print(f"  开售 {cfg.window_start.astimezone(JST):%Y-%m-%d %H:%M} 日本时间"
              f"（本机 {cfg.window_start.astimezone():%H:%M}），提前 {cfg.lead_seconds / 60:.0f} 分钟高频，"
              f"之后最多等 {(cfg.window_end - cfg.window_start).total_seconds() / 60:.0f} 分钟" if cfg.window_end else "")
    tm, tdesc = templates_summary(cfg.payment_type)
    tnote = (f"本机已有 {tdesc} → 同类商品加购一返回就提交（数字商品没有数字模板时用实体模板试）" if tm else
             (tdesc + "；" if tdesc else "") + "本机还没有能用的 → 这次走普通路线（慢约 0.7 秒），锁单后自动保存（实体 / 数字分开存）")
    if cfg.template_item:
        tnote = f"预检时用商品 {cfg.template_item} 重新取一次（不下单）；" + tnote
    print(f"  付款 {cfg.payment_type}{'，自动点「支払う」' if cfg.coban_auto_pay else ''}；运费 "
          f"{cfg.shipping_yen if cfg.shipping_yen is not None else '不知道（从商品说明猜，猜不到按 0）'}")
    print(f"  订单模板：{tnote}")
    print(f"  推送：{'已设置' if (cfg.serverchan_sendkey or cfg.discord_webhook or cfg.telegram_bot_token) else '没有（菜单 4 设置）'}")
    print("=" * 56)
    default = ["live", "lock", "dry"].index(d.get("mode", "live")) + 1
    mode = ["live", "lock", "dry"][choose("运行方式", [MODES["live"], MODES["lock"], MODES["dry"]], default) - 1]
    if mode == "live" and not ask_yn("⚠ 正式抢购会真实下单" + ("并自动付款" if cfg.coban_auto_pay else "") + "，确定开始", True):
        return
    try:
        from start import ensure_chrome
        ready = ensure_chrome(cfg.cdp_url)
    except Exception as e:
        print(f"（检查 Chrome 时出错：{e!r}，继续）")
        ready = True
    if not ready:
        input("Chrome 没有就绪，按回车回到菜单")
        return
    flags = {"live": ["--live"], "lock": ["--lock-only"], "dry": []}[mode]
    print(f"\n开始：{MODES[mode]}。Ctrl+C 可以随时停止。\n")
    try:
        subprocess.call([sys.executable, str(ROOT / "bot.py"), "--config", str(p), *flags], cwd=str(ROOT))
    except KeyboardInterrupt:
        pass
    input("\n已结束。按回车回到菜单")


def new_profile() -> None:
    d = edit_profile(None)
    if d:
        save_profile(d)


def modify_profile() -> None:
    p = pick_profile("修改哪个配置")
    if not p:
        return
    d = edit_profile(read_profile(p))
    if d:
        save_profile(d, old_path=p)


def settings() -> None:
    c = choose("\n设置（所有配置共用）", ["推送（Server酱³）", "开售时间按哪个时区输入（现在：" + input_zone()[1] + "）", "返回"], 1)
    if c == 1:
        notify_settings()
    elif c == 2:
        ms = menu_settings()
        lo = datetime.now().astimezone()
        z = choose("  开售时间按", [f"日本时间（推荐：画师公告用的；现在 {datetime.now(JST):%H:%M}）",
                                  f"本机时间（现在 {lo:%H:%M}）"], 2 if ms.get("time_zone") == "local" else 1)
        ms["time_zone"] = "local" if z == 2 else "jst"
        save_menu_settings(ms)
        print(f"  ✔ 以后按{input_zone()[1]}输入；保存时会同时显示两边的时间")


def notify_settings() -> None:
    g = load_global_notify()
    key = str(g.get("serverchan_sendkey") or "")
    print("\n【推送设置】所有配置共用（配置文件里单独写了推送的，以配置文件为准）")
    print(f"  现在：Server酱 SendKey {'已设置（' + key[:6] + '…）' if key else '没有'}；"
          f"推送 {'全部事件' if 'all' in (g.get('events') or ['all']) else '只推重要的'}；"
          f"付款链接 {'推送' if g.get('pay_link', True) else '只打印'}")
    v = ask("  Server酱³ SendKey（回车 = 不改；输入 - 清除）", "", show_default=False)
    if v == "-":
        key = ""
    elif v:
        key = v
    ev = choose("  推送哪些", ["全部（启动、发现有货、锁单、付款、需要你操作、出错…）",
                            "只推重要的（发现有货、锁单、付款完成、需要你操作、出错、结果）"],
                1 if "all" in (g.get("events") or ["all"]) else 2)
    pl = ask_yn("  锁单后推送 coban 付款页链接（手机登录同一个 pixiv 账号就能打开付款；命令行里总会打印）",
                bool(g.get("pay_link", True)))
    g.update(serverchan_sendkey=key, events=["all"] if ev == 1 else IMPORTANT_EVENTS, pay_link=pl)
    GLOBAL_NOTIFY.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_NOTIFY.write_text(yaml.safe_dump(g, allow_unicode=True, sort_keys=False), encoding="utf-8")
    print(f"✔ 已保存 {GLOBAL_NOTIFY}")
    if key and ask_yn("  发一条测试推送", True):
        try:
            r = httpx.post(serverchan_url(key), json={"title": "BOOTH bot 测试推送", "desp": "收到这条说明推送设置正确",
                                                      "tags": "BOOTH"}, timeout=10)
            print(f"  {'✔ 已发送' if r.status_code < 400 else '✘ 失败 HTTP ' + str(r.status_code)}")
        except Exception as e:
            print(f"  ✘ 发送失败：{e!r}")


def tools() -> None:
    c = choose("\n工具", ["节点测速（node_test）", "测运费 + 核对订单模板（别的店现在能买的商品；加购→读确认页→移出，不下单）", "删除配置",
                         "打开日志文件夹", "返回"], 5)
    if c == 1:
        subprocess.call([sys.executable, str(ROOT / "node_test.py")], cwd=str(ROOT))
    elif c == 2:
        ids = ask("  现在能买的商品 ID（空格分隔；最好是实体、あんしんBOOTHパック、和目标同类的）", "", show_default=False)
        fs = profile_files()
        if ids:
            extra = ["--config", str(fs[0])] if fs else []      # 用最新的配置（Chrome 地址、代理、付款方式）
            subprocess.call([sys.executable, str(ROOT / "probe_shipping.py"), *re.findall(r"\d+", ids), *extra],
                            cwd=str(ROOT))
    elif c == 3:
        p = pick_profile("删除哪个配置")
        if p and ask_yn(f"  确定删除「{p.stem}」", False):
            p.unlink()
            print("  已删除")
    elif c == 4:
        if os.name == "nt":
            os.startfile(str(LOG_DIR))        # noqa: S606
        else:
            print(f"  {LOG_DIR}")


def main() -> None:
    while True:
        print("\n" + "=" * 20 + " BOOTH 抢购 " + "=" * 20)
        fs = profile_files()
        if fs:
            try:
                print(f"  最新的配置：{read_profile(fs[0]).get('name') or fs[0].stem}")
            except Exception:
                pass
        c = choose("选择", ["立即抢购（选择已保存的配置）", "新增配置", "修改配置", "设置（推送 / 时区）", "工具", "退出"],
                   1 if fs else 2)
        try:
            if c == 1:
                buy_now()
            elif c == 2:
                new_profile()
            elif c == 3:
                modify_profile()
            elif c == 4:
                settings()
            elif c == 5:
                tools()
            else:
                return
        except KeyboardInterrupt:
            print("\n（已取消，回到菜单）")
        except SystemExit as e:
            print(f"\n{e}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\n再见")
