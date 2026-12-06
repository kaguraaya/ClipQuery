"""查看商品的购买项（规格 / variation）及其 ID，并生成可直接粘贴到 config.yaml 的配置。

    python list_variations.py 8285350
    python list_variations.py https://booth.pm/ja/items/8285350 https://xxx.booth.pm/items/123

不需要登录、不需要 Chrome，只读取公开的商品 JSON。
"""
from __future__ import annotations

import re
import sys

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def item_id(arg: str) -> int:
    m = re.search(r"/items/(\d+)", arg) or re.fullmatch(r"\s*(\d+)\s*", arg)
    if not m:
        raise SystemExit(f"无法识别商品 ID: {arg}")
    return int(m.group(1))


def width(s: str) -> int:
    return sum(2 if ord(c) > 0x2E80 else 1 for c in s)


def pad(s: str, n: int) -> str:
    return s + " " * max(0, n - width(s))


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    snippets = []
    with httpx.Client(headers={"User-Agent": UA, "Accept": "application/json"}, timeout=10) as c:
        for arg in sys.argv[1:]:
            iid = item_id(arg)
            r = c.get(f"https://booth.pm/ja/items/{iid}.json")
            if r.status_code != 200:
                print(f"{iid}: HTTP {r.status_code}")
                continue
            d = r.json()
            print(f"\n商品 {iid}「{d.get('name', '')}」  店铺: {d['shop']['subdomain']}")
            print(f"  {'variation_id':<14}{pad('购买项名称', 32)}{'价格':>8}  状态")
            vs = d.get("variations") or []
            for v in vs:
                st = v.get("status")
                mark = "✔ 可加入购物车" if st == "addable_to_cart" else st
                print(f"  {v['id']:<14}{pad(str(v.get('name') or '-'), 32)}{v.get('price', ''):>8}  {mark}")
            ids = ", ".join(str(v["id"]) for v in vs)
            names = " / ".join(str(v.get("name") or v["id"]) for v in vs)
            snippets.append(f"  - id: {iid}\n"
                            f"    variation_ids: [{ids}]   # {names}\n"
                            f"    buy: all            # all = 每个购买项各买 1 件；first = 只买第一个有货的\n")
    if snippets:
        print("\n# ---- 可粘贴到 config.yaml 的 items 下（删掉不想要的 ID）----")
        print("".join(snippets))


if __name__ == "__main__":
    main()
