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

结论：**纯 HTTP 走不通最后一步**，也不应该去伪造这两种令牌。
方案：reCAPTCHA 令牌始终由你自己 Chrome 里的官方脚本生成；其它请求可以用同一份 Cookie 走 HTTP（见 4.2），
需要验证时把窗口切到前台并通知你。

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

## 4.2 不用浏览器页面（HTTP 引擎）

| 步骤 | 必须用浏览器吗 | HTTP 引擎做法 |
|---|---|---|
| 商品状态 JSON | 否（无需登录） | HTTP/2 长连接高频轮询，`cf-cache-status: DYNAMIC`（实测不走 CDN 缓存） |
| 加入购物车 / 购物车检查 | 否 | 带 Chrome 导出的 Cookie + 店铺页 CSRF 直接 POST/PUT |
| step3 确认页 | 否 | POST `uuid` + `order[payment_type]`，解析 `form.recaptcha-form` 的全部字段（与真实提交字段一致） |
| reCAPTCHA 令牌 | **是** | 在预先打开的 `checkout.booth.pm/robots.txt` 起跳页上调用官方 `grecaptcha.enterprise.execute`，与加购/取确认页并行 |
| create 提交订单 | 否 | 字段 + 令牌 POST，读 302 的 Location |
| coban / 3D 验证 | **是**（人工） | Cookie 写回浏览器后在浏览器中打开 Location |

已知限制：checkout.booth.pm 对没有 `cf_clearance` 的客户端所有 URL 都返回 Cloudflare challenge（403），
且结算域名设置了 `__cfwaitingroom`（存在 Cloudflare 排队室）。HTTP 引擎带上 Chrome 的 `cf_clearance` 后是否被接受，
取决于 Cloudflare 的规则（凭证与 IP/UA 绑定，也可能检查 TLS 指纹）——用 `probe_http.py` 的 H2 实测；
不接受时 bot 自动改为「HTTP 监控/加购 + 浏览器结算」。不做 TLS 指纹伪装。

预计收益（相对浏览器路线，热连接 RTT≈80ms 时）：

| 段 | 浏览器 | HTTP | 说明 |
|---|---|---|---|
| 监控 | 页面 fetch，受标签页卡顿影响 | 独立长连接，固定节拍并发 | 主要收益是稳定性（不会白屏/卡死漏检） |
| 加购 | 110~290ms | ≈ RTT + 服务器处理 | 差别不大，都受服务器处理时间限制 |
| 到确认 | direct_step3 跳转 0.6~0.9s | step3 POST ≈ 0.4~0.6s（不渲染页面） | 省掉页面加载、脚本执行 |
| 令牌 | 点击后才生成（串行） | 与加购/确认页并行 | 令牌不再在关键路径上 |
| 提交 | 页面跳转 + 等新页面加载 | 一次 POST，拿到 Location 即算完成 | 支付页加载在关键路径之后 |
| 合计（发现 → 订单已提交） | 约 1.8~2.5s | 预计约 0.9~1.4s | 以 probe_http.py H7/H8 和 `--drill` 实测为准 |

## 5. 待确认

- coban 确认支付页面的完整流程（抓一份从 `coban.pixiv.net/clearance` 到支付完成的包）。
- 开售前 `variations[].status` 的取值（用 `probe_monitor.py --watch` 在一个即将开售的商品上记录）。
- 库存是在加入购物车时锁定，还是在 create 时锁定（影响多件商品时的策略）。
- HTTP 引擎在你的网络上能否通过结算域名的 Cloudflare（probe_http.py H2），以及 HTTP 提交订单是否被接受（H8）。
- 轮询频率上限（probe_ratelimit.py）。
