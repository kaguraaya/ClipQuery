"""从商品说明里猜运费（第 22 轮）。

BOOTH 的商品 JSON / 商品页没有运费金额（只有发货天数、是否あんしんBOOTHパック），运费只在结算确认页出现。
但卖家在后台给每件商品选的配送方式只有固定几种（你在卖家后台看到的价目表，2026-12）：
  あんしんBOOTHパック：ネコポス 270 / 宅急便コンパクト 440 / 宅急便 60~200 サイズ 740~2,860
  ゆうゆうBOOTHパック：ゆうパケットポストmini 200 / ゆうパケットポスト 250 / ゆうパケット 270 / ゆうパケットプラス 400 /
                       ゆうパック 60~170 サイズ 740~2,140
  一般配送（卖家自己定名字和金额，比如 Mail A 140）→ 猜不了
  「送料込み」= 价格里已经含运费 → 0
很多卖家会在说明里写「ネコポスで発送」「送料込み」「送料 370円」这类字样：能认出来就用它当模板提交的猜测金额。
猜错没关系：BOOTH 会退回（不下单），程序马上用确认页的真实金额补交（≈ 普通速度）。只是一个不发请求的猜测。
"""
from __future__ import annotations

import re
import unicodedata

TAKKYUBIN = {60: 740, 80: 940, 100: 1150, 120: 1370, 140: 1590, 160: 1800, 180: 2140, 200: 2860}
YUPACK = {60: 740, 80: 940, 100: 1150, 120: 1370, 140: 1590, 160: 1800, 170: 2140}

# 顺序要紧：长的名字先认（ゆうパケットポストmini 先于 ゆうパケットポスト 先于 ゆうパケット）
FIXED = [
    (r"ゆうパケットポスト\s*mini", 200, "ゆうパケットポストmini"),
    (r"ゆうパケットポスト", 250, "ゆうパケットポスト"),
    (r"ゆうパケットプラス", 400, "ゆうパケットプラス"),
    (r"ゆうパケット", 270, "ゆうパケット"),
    (r"宅急便コンパクト", 440, "宅急便コンパクト"),
    (r"ネコポス", 270, "ネコポス"),
]
FREE = r"送料\s*(?:込み|込|無料|込み価格|は?(?:価格|販売価格)に含)|送料\s*0\s*円|price includes the shipping fee|free shipping"
EXPLICIT = r"送料\s*[:：は]?\s*[¥￥]?\s*(\d{2,4})\s*円?"


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def guess_from_text(text: str) -> tuple[int, str] | None:
    """返回 (运费, 依据)；认不出、或者说明里提到好几种不同的运费时返回 None（不瞎猜）。"""
    s = _norm(text)
    if not s:
        return None
    found: list[tuple[int, str]] = []
    if re.search(FREE, s, re.I):
        found.append((0, "说明里写了送料込み / 送料無料"))
    for m in re.finditer(EXPLICIT, s):
        fee = int(m.group(1))
        if 0 < fee <= 5000:
            found.append((fee, f"说明里写了「{m.group(0).strip()}」"))
    rest = s
    for pat, fee, name in FIXED:
        if re.search(pat, rest, re.I):
            found.append((fee, f"说明里提到 {name}（{fee} 円）"))
            rest = re.sub(pat, " ", rest, flags=re.I)        # 已认出的长名字去掉，免得再被短名字认一次
    for m in re.finditer(r"宅急便\s*(\d{2,3})\s*サイズ", rest):
        fee = TAKKYUBIN.get(int(m.group(1)))
        if fee:
            found.append((fee, f"说明里提到 宅急便{m.group(1)}サイズ（{fee} 円）"))
    for m in re.finditer(r"ゆうパック\s*(\d{2,3})\s*サイズ", rest):
        fee = YUPACK.get(int(m.group(1)))
        if fee:
            found.append((fee, f"说明里提到 ゆうパック{m.group(1)}サイズ（{fee} 円）"))
    fees = {f for f, _ in found}
    if len(fees) != 1:
        return None
    return found[0]


def guess_from_item(d: dict) -> tuple[int, str] | None:
    """商品 JSON（/ja/items/<id>.json）→ 运费猜测。只看说明文字；数字商品 / 没写就 None。"""
    if not isinstance(d, dict):
        return None
    return guess_from_text(d.get("description") or "")
