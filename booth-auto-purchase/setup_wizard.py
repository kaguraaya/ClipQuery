"""设置向导：粘贴商品链接、选购买项、填开售时间和付款方式，写进 config.yaml。之后用 start 一键开始。

    run.bat setup_wizard          （或双击 wizard_windows.bat）

只改配置里的这几部分：items（要买的商品）、window（开售时间）、dry_run、checkout.payment_type、launcher；
其它设置（轮询频率、通知等）和注释保持原样。改之前把旧文件备份为 config.yaml.bak-<时间>。
不需要 Chrome、不需要登录：只读取公开的商品数据。
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from booth.common import ROOT, SHARED_DIR, load_config

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
JST = timezone(timedelta(hours=9))


def ask(prompt: str, default: str = "") -> str:
    v = input(f"{prompt}{f'（回车 = {default}）' if default else ''}：").strip()
    return v or default


def target_path() -> Path:
    here = Path("config.yaml")
    if here.exists():
        return here
    shared = SHARED_DIR / "config.yaml"
    if shared.exists() or os.name == "nt":
        return shared
    return ROOT / "config.yaml"


def item_id(s: str) -> int | None:
    m = re.search(r"/items/(\d+)", s) or re.fullmatch(r"\s*(\d+)\s*", s)
    return int(m.group(1)) if m else None


def shop_of(s: str) -> str:
    m = re.search(r"https?://([a-z0-9-]+)\.booth\.pm/", s)
    return m.group(1) if m and m.group(1) not in ("www", "accounts", "checkout") else ""


def fetch_item(c: httpx.Client, iid: int) -> dict | None:
    try:
        r = c.get(f"https://booth.pm/ja/items/{iid}.json")
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def choose_items(c: httpx.Client) -> list[dict]:
    print("\n① 粘贴要买的商品链接（一行一个，可以是 booth.pm/ja/items/… 或 xxx.booth.pm/items/…；直接回车结束）")
    out = []
    while True:
        s = input(f"商品 {len(out) + 1}：").strip()
        if not s:
            if out:
                break
            print("至少要填一个商品")
            continue
        iid = item_id(s)
        if not iid:
            print("  认不出商品 ID，请粘贴完整链接或纯数字 ID")
            continue
        d = fetch_item(c, iid)
        if not d:
            sub = shop_of(s) or ask("  这个商品现在打不开（还没公开？）。请填店铺子域名（xxx.booth.pm 的 xxx）", "")
            vids = ask("  知道购买项 ID 的话填上（逗号分隔；不知道就回车 = 任意一个有货的）", "")
            ent = {"id": iid, "variation_ids": [int(x) for x in re.findall(r"\d+", vids)], "buy": "first",
                   "label": f"{iid}", "shop": sub}
            out.append(ent)
            print(f"  已记下（商品公开后程序会自动识别）：{ent}")
            continue
        vs = d.get("variations") or []
        print(f"  「{d.get('name', '')}」 店铺 {d['shop']['subdomain']}")
        for i, v in enumerate(vs, 1):
            print(f"    {i}. {v.get('name') or '-'}  {v.get('price')}円  id={v['id']}  状态 {v.get('status')}"
                  f"{'（显示售罄：上架前是正常的）' if v.get('status') != 'addable_to_cart' else ''}")
        if len(vs) <= 1:
            picked = vs
        else:
            sel = ask("  要哪几个？填序号，逗号分隔", "全部")
            idx = [int(x) for x in re.findall(r"\d+", sel)] if sel != "全部" else list(range(1, len(vs) + 1))
            picked = [vs[i - 1] for i in idx if 1 <= i <= len(vs)]
        buy = "all"
        if len(picked) > 1:
            buy = "all" if ask("  这几个购买项：1 = 每个各买 1 件，2 = 只买第一个有货的", "1") == "1" else "first"
        label = ask("  给它起个名字（日志里显示）", (d.get("name") or str(iid))[:12])
        out.append({"id": iid, "variation_ids": [v["id"] for v in picked], "buy": buy, "label": label})
    return out


def parse_time(s: str) -> datetime | None:
    s = s.strip().replace("/", "-").replace("　", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
            if fmt.startswith("%m"):
                t = t.replace(year=datetime.now(JST).year)
            return t.replace(tzinfo=JST)
        except ValueError:
            continue
    return None


def choose_window(old_start) -> tuple[datetime, int, int]:
    print("\n② 预计开售时间（日本时间）。还不知道就先随便填一个以后的时间，之后再运行向导改")
    d = old_start.astimezone(JST).strftime("%Y-%m-%d %H:%M") if old_start else ""
    while True:
        t = parse_time(ask("  开售时间，格式 2026-12-20 21:00", d))
        if t:
            break
        print("  格式不对，例：2026-12-20 21:00")
    local = t.astimezone()
    print(f"  = 本机时间 {local:%Y-%m-%d %H:%M}（{local.tzname()}）")
    mins = int(ask("  开售后持续抢多少分钟（实际上架可能晚好几分钟，建议 30~40）", "40"))
    lead = int(ask("  提前多少秒开始高频查询（卖家也可能提前上架，建议 300~600）", "600"))
    return t, mins, lead


def render_items(items: list[dict]) -> str:
    lines = ["items:"]
    for it in items:
        lines.append(f"  - id: {it['id']}")
        if it.get("variation_ids"):
            lines.append(f"    variation_ids: [{', '.join(map(str, it['variation_ids']))}]")
        lines.append(f"    buy: {it.get('buy', 'first')}")
        lines.append(f"    label: \"{str(it.get('label', '')).replace(chr(34), '')}\"")
        if it.get("shop"):
            lines.append(f"    shop: {it['shop']}")
    return "\n".join(lines) + "\n\n"


def replace_block(text: str, key: str, new: str) -> str:
    pat = re.compile(rf"(?ms)^{key}:\n.*?(?=^\S|\Z)")
    if pat.search(text):
        return pat.sub(lambda m: new, text, count=1)
    return text.rstrip() + "\n\n" + new


def set_line(text: str, pattern: str, repl: str, append: str | None = None) -> str:
    new, n = re.subn(pattern, repl, text, count=1, flags=re.M)
    if n == 0 and append:
        new = text.rstrip() + "\n" + append + "\n"
    return new


def main() -> None:
    dst = target_path()
    src = dst if dst.exists() else ROOT / "config.example.yaml"
    text = src.read_text(encoding="utf-8")
    old = None
    if dst.exists():
        try:
            old = load_config(dst)
        except SystemExit:
            old = None
    print(f"设置向导：将写入 {dst.resolve()}" + ("（已有配置，改之前会备份）" if dst.exists() else "（新建，其它设置用默认值）"))
    with httpx.Client(headers={"User-Agent": UA, "Accept": "application/json"}, timeout=10) as c:
        items = choose_items(c)
    start, mins, lead = choose_window(old.window_start if old else None)

    print("\n③ 付款方式：1 = 银行卡（ucc，3D 验证在手机 App 里确认）  2 = pixiv 钱包（coban）")
    pay = "ucc" if ask("  选择", "1") == "1" else "pixivcoban"
    print("\n④ 以后打开 start（start_windows.bat）时：")
    print("  1 = 先显示设置、问我要不要开始（推荐）  2 = 直接开始正式抢购（真实下单）  3 = 直接开始 dry-run（不提交订单）")
    launcher = {"1": "ask", "2": "live", "3": "dry"}.get(ask("  选择", "1"), "ask")

    end = start + timedelta(minutes=mins)
    text = replace_block(text, "items", render_items(items))
    text = replace_block(text, "window", "window:\n"
                         f"  start: {start.isoformat()}\n  end:   {end.isoformat()}\n  lead_seconds: {lead}\n\n")
    text = set_line(text, r"^(\s+)payment_type:.*$", rf"\g<1>payment_type: {pay}")
    text = set_line(text, r"^dry_run:.*$", f"dry_run: {'false' if launcher == 'live' else 'true'}")
    text = set_line(text, r"^launcher:.*$", f"launcher: {launcher}",
                    append=f"\n# start 打开时：ask = 先问 / live = 直接正式抢购 / dry = 直接 dry-run（setup_wizard 写入）\n"
                           f"launcher: {launcher}")

    tmp = dst.with_name(dst.name + ".new")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text, encoding="utf-8")
    try:
        cfg = load_config(tmp)           # 写之前先确认新配置能被程序读懂
    except (SystemExit, Exception) as e:
        tmp.unlink(missing_ok=True)
        sys.exit(f"生成的配置有问题，没有保存：{e}")
    if dst.exists():
        bak = dst.with_name(f"{dst.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(dst, bak)
        print(f"旧配置已备份：{bak}")
    os.replace(tmp, dst)
    print(f"\n✔ 已保存 {dst.resolve()}")
    print(f"  商品 {len(items)} 个（展开后 {len(cfg.items)} 个购买目标），开售 {start:%Y-%m-%d %H:%M} 日本时间，"
          f"持续 {mins} 分钟，付款 {pay}，start 打开时 = {launcher}")
    print("  下一步：先双击 start_chrome_windows.bat（Chrome 保持登录），再双击 start_windows.bat")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\n已取消，配置没有改动")
