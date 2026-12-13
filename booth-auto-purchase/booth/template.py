"""订单字段模板（第 21 轮，定型方案的「模板提交」）。

确认页上的订单表单字段（第 18 轮记录的结构）：
    authenticity_token, uuid, order[warehouse_shipping_method], shipping_address[...] ×6, order[save_address],
    order[payment_type], amount_of_customer_payment, commit, g-recaptcha-response
其中随每次变化的只有：authenticity_token（店铺页的 CSRF）、uuid（= 店铺的 uuid，商品接口里公开）、金额、令牌；
地址等是你账号的，和店铺、商品无关（第 8 轮：同店另一件商品当模板 15/15 一致）。
所以只要预先取到一次字段（任意一件能加购的商品，加进购物车读一次确认页就移出，不下单），开售时换上
目标店铺的 uuid、猜的金额（商品价 + 运费）和令牌就能直接提交 —— BOOTH 会核对金额，猜错只会被退回（不下单）。

模板保存在本机（SHARED_DIR/order-template.json，含收货地址，只在你自己的电脑上，不会进代码仓库），下次不用再取。
"""
from __future__ import annotations

import json
import time

from booth.common import SHARED_DIR

TEMPLATE_FILE = SHARED_DIR / "order-template.json"
# 每次都要换掉的字段：存成空值
VOLATILE = ("authenticity_token", "uuid", "amount_of_customer_payment", "g-recaptcha-response")


def strip_template(pairs: list) -> list:
    return [[k, "" if k in VOLATILE else str(v)] for k, v in pairs]


def template_ok(tmpl: list | None) -> bool:
    keys = {k for k, _ in tmpl or []}
    return "amount_of_customer_payment" in keys and "authenticity_token" in keys


def save_template(pairs: list, payment_type: str, *, source: str = "", path=None) -> bool:
    tmpl = strip_template(pairs)
    if not template_ok(tmpl):
        return False
    p = path or TEMPLATE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"payment_type": payment_type, "saved_at": time.time(), "source": source,
                                 "pairs": tmpl}, ensure_ascii=False), encoding="utf-8")
        return True
    except OSError:
        return False


def load_template(payment_type: str, path=None) -> tuple[list | None, dict]:
    """返回 (模板, 信息)。付款方式不一样时不用（字段里有 order[payment_type]）。"""
    p = path or TEMPLATE_FILE
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    info = {"saved_at": d.get("saved_at"), "source": d.get("source", "")}
    tmpl = d.get("pairs")
    if not template_ok(tmpl):
        return None, info
    pt = next((v for k, v in tmpl if k == "order[payment_type]"), None) or d.get("payment_type")
    if pt != payment_type:
        info["why"] = f"模板的付款方式是 {pt}，这次是 {payment_type}"
        return None, info
    return tmpl, info


def build_pairs(tmpl: list, uuid: str, csrf: str | None, token: str, amount: int) -> list:
    """模板 → 这次要提交的字段（顺序和确认页一致）。"""
    out = []
    for k, v in tmpl:
        if k == "authenticity_token":
            v = csrf or ""
        elif k == "uuid":
            v = uuid
        elif k == "amount_of_customer_payment":
            v = str(int(amount))
        elif k == "g-recaptcha-response":
            v = token
        out.append([k, v])
    if not any(k == "g-recaptcha-response" for k, _ in out):
        out.append(["g-recaptcha-response", token])
    return out


def template_age_note(info: dict) -> str:
    t = info.get("saved_at")
    if not t:
        return ""
    days = (time.time() - t) / 86400
    return f"{days:.0f} 天前" if days >= 1 else f"{(time.time() - t) / 3600:.0f} 小时前"


def compare_template(saved: list | None, pairs: list) -> tuple[bool | None, str]:
    """第 23 轮：拿另一家店的确认页字段和本机模板比（只比字段名和「是否相同」，不输出内容——里面是你的地址）。
    一致 = 模板提交到这家店时，除了每次现填的 4 个字段，发出去的内容和普通路线完全一样。"""
    if not saved:
        return None, "本机还没有模板"
    a = {k: str(v) for k, v in saved}
    b = {k: str(v) for k, v in strip_template(pairs)}
    extra = [k for k in b if k not in a]
    miss = [k for k in a if k not in b]
    diff = [k for k in a if k in b and k not in VOLATILE and a[k] != b[k]]
    if not (extra or miss or diff):
        return True, f"和本机模板一致（{len(b)} 个字段，除了每次现填的 4 个，名字和内容都一样）→ 模板可以直接用在这家店"
    parts = []
    if extra:
        parts.append("这家店多了 " + "、".join(extra))
    if miss:
        parts.append("这家店没有 " + "、".join(miss))
    if diff:
        parts.append("内容不同的字段 " + "、".join(diff))
    return False, "和本机模板不一样：" + "；".join(parts) + "（模板提交到这家店大概率被退回 → 普通速度）"

