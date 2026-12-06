# BOOTH 下单链路分析（基于 4 份抓包，已脱敏）

## 1. 关键请求链路（实体商品）

| # | 请求 | 作用 | 备注 |
|---|---|---|---|
| 1 | `GET booth.pm/{lang}/items/{item_id}.json` | 商品状态 | 无需登录。`variations[].status == "addable_to_cart"` 即可购买；售罄为 `restock_not_requested`。同时给出 `shop.subdomain` 和 `shop.uuid` |
| 2 | `POST {shop}.booth.pm/cart?added_to_cart=true&via=market` | 加入购物车 | 表单：`_method=patch`、`cart_item[variation_id]`、`authenticity_token`（Rails CSRF，页面 `meta[name=csrf-token]` 即可）。**Cloudflare 托管验证点** |
| 3 | `GET {shop}.booth.pm/cart.json` | 校验购物车 | 返回 `checkout_url = checkout.booth.pm/checkout/step1?uuid={shop.uuid}` |
| 4 | `GET checkout.booth.pm/checkout/step1?uuid={shop.uuid}` | 结算第 1 步 | 选择支付方式 `order[payment_type]`；购物车空 → 302 回购物车；结算会话失效 → 302 `customers/sign_in` |
| 5 | `POST checkout.booth.pm/checkout/step2` | 选择收货地址 | 使用已保存地址：提交 `form.new_shipping_address` |
| 6 | `POST checkout.booth.pm/checkout/step3` | 最终确认页 | 页面含 `form.recaptcha-form`（action=`/checkout/create`，`data-action="booth/checkout_order"`） |
| 7 | `POST checkout.booth.pm/checkout/create` | 提交订单 | **需要 `g-recaptcha-response`（reCAPTCHA Enterprise）**，由页面 JS 在点击时生成 |
| 8a | → `302 coban.pixiv.net/clearance?token=…` | coban 支付 | 在 coban 页面确认支付（抓包里没有完成的这一步，待补） |
| 8b | → `302 payment.pixiv.net/paypal/advancedCheckout/v2/confirm` → PayPal 3DS | 银行卡（ucc） | 3D Secure 挑战，必须人工；失败则回到购物车 |

虚拟商品：step1 直接提交到 step3（没有地址步骤）。

## 2. 两道人机校验

1. **Cloudflare 托管验证（Turnstile）**：出现在「加入购物车」的 POST 上（403 + `cf-mitigated: challenge`）。
   通过后下发 `cf_clearance`，`Domain=booth.pm`，有效期约 1 年；抓包中同一浏览器再次加入购物车没有再触发验证。
2. **reCAPTCHA Enterprise**：最后的 `checkout/create` 必须带令牌，只能由真实页面生成。

结论：**纯 HTTP 重放走不通最后一步**，也不应该去伪造这两种令牌。
方案是让程序驱动你自己的 Chrome（同一份 Cookie、同一个 `cf_clearance`），
在真实页面里提交表单；需要验证时把窗口切到前台并通知你。

## 3. 可用支付方式（step1 表单）

`pixivcoban` / `minna_no_ginko` / `pixivpay_paypal` / `ucc`（银行卡）/ `rakutenpay_v2` / `atone` / `atone_lite` / `econtext`（便利店）

- `ucc`：经 PayPal 进行 3DS 验证，每次都需要人工，耗时 30~60s，不适合抢购。
- `pixivcoban`：预先用银行卡充值余额，下单时只需在 coban 页面确认，**推荐**。
- `econtext`：下单即锁单、之后去便利店付款，只适合人在日本的情况。

## 4. 可能可以跳过的步骤（待 probe_checkout.py 实测）

观察：每一步都把前面所有字段作为隐藏字段重新提交，说明结算流程很可能是**无状态**的，
服务器只看当前这一次请求带的字段。因此有机会直接从任意 checkout 页面 POST step3。


- step1 表单本身已含已保存地址的全部字段 → 尝试直接提交到 `/checkout/step3`（`skip_step2`）。
- step1 的 URL 可由商品 JSON 的 `shop.uuid` 直接拼出，不需要先打开购物车页。
- 加入购物车用页面内 `fetch`（约 100~300ms），不需要等整页跳转。
- 商品页、推荐、收藏、统计等请求全部不需要。

## 4.1 实测结果（2026-12-07，probe_checkout.py）

| 路线 | 到确认页耗时 | 结果 |
|---|---|---|
| standard（step1→2→3） | 2.2~2.9s | 可行 |
| skip_step2（step1→3） | 1.5~1.6s | 可行 |
| direct_step3（直接 POST step3） | **0.6~0.9s** | 可行 |

字段矩阵（直接 POST step3）：
- 去掉 `button` / `save_address` / `order[warehouse_shipping_method]` / 全部 `shipping_address[*]` → **仍接受**，金额不变
- **只带 `uuid` + `order[payment_type]` → 接受**（服务器使用已保存的默认地址）
- 去掉 `order[payment_type]` → 拒绝
- `payment_type=ucc` → 接受；`econtext` → 拒绝（需要额外的姓名/电话字段）

加入购物车（页面内请求）：110~290ms，未触发 Cloudflare。购物车清理（移除同店铺多余商品）：约 380ms，与进入确认页并行。

## 5. 待确认

- coban 确认支付页面的完整流程（抓一份从 `coban.pixiv.net/clearance` 到支付完成的包）。
- 开售前 `variations[].status` 的取值（用 `probe_monitor.py --watch` 在一个即将开售的商品上记录）。
- 库存是在加入购物车时锁定，还是在 create 时锁定（影响多件商品时的策略）。
