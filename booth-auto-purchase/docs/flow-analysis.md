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

## 4.3 实测结论（2026-12-07，你的网络）→ 混合引擎

| 测试 | 结果 |
|---|---|
| probe_ratelimit | 1→10 次/秒、每级 20s 均无 403/429；`cf-cache-status: DYNAMIC`（不走 CDN 缓存）。基线 1 次/秒 时 10 次里 5 次没响应（状态 0）→ 本机网络/节点不稳定，不是限流 |
| probe_http H2 | 读请求（商品 JSON、店铺页、cart.json）放行；**写请求（加购 POST/PUT）和 checkout.booth.pm 全部 403 `cf-mitigated: challenge`** |
| probe_checkout | direct_step3 465~496ms；起跳页路线 556~670ms；skip_step2 ≈1.6s；standard ≈2.0s |
| E6 快速准备 | 确认页数据 340~881ms ∥ 令牌 235ms（但起跳页的**首个**令牌要 11s → 现在预检时就预热一次） |
| E5 ucc 真实提交 | create 2266ms，落在 `payment.pixiv.net/paypal/advancedCheckout/v2/confirm`（pixiv 支付确认页，尚未点按钮 → 未发起 3D 验证） |
| drill | 检测延迟 227~573ms；到就绪 2.0~2.5s，其中约 1s 浪费在 HTTP 加购 403 后才去开店铺页（已改为预开） |

结论：Cloudflare 按 TLS 指纹区分浏览器与脚本，读放行、写拦截。所以：
监控 = HTTP；加购/购物车检查 = 预开店铺标签页内 fetch（启动时空写入探测，放行才用 HTTP）；
结算/提交 = 预开起跳页内并行「确认页数据 ∥ 令牌」后一次提交；银行卡 = 自动点 pixiv 支付确认按钮一次，3D 验证由本人在手机完成。

pixiv 支付确认页（`#payment-confirm` 的 `data-props`）：按钮提交 `csrfToken, fraudnet_session_id, g-recaptcha-response`
到 `/paypal/advancedCheckout/authorization3d?token=…`，303 到 `www.paypal.com/webapps/helios?…flow=3ds`。
页面会加载 PayPal 反欺诈脚本（fraudnet）和 reCAPTCHA，所以只能在页面上点按钮，不能用脚本拼请求。

预计（发现 → 订单已提交）：加购 ≈150~300ms → 确认页数据∥令牌 ≈350~900ms → 提交 → 跳转 commit ≈300~600ms，
合计约 0.9~1.8s（之前 drill 到就绪 2.0~2.5s 且未提交）。以新的 `--drill` 链路表为准。

## 4.4 下一步提速：能不能不取确认页（step3）直接提交？

现在关键路径上最慢的是「取确认页数据」（你的实测 340~881ms，比令牌 235ms 慢）。抓包里 create 提交的字段：

| 字段 | 来源 | 能否提前知道 |
|---|---|---|
| `authenticity_token` | 会话 CSRF（页面 meta） | ✔ 起跳页就有 |
| `uuid` | 店铺 uuid（商品 JSON） | ✔ |
| `order[payment_type]`、`order[warehouse_shipping_method]`、`order[save_address]` | 固定 | ✔ |
| `shipping_address[...]` | 已保存地址（step2 表单） | ✔ 预检时读一次 |
| `follow_shop`、`commit` | 固定 | ✔ |
| `g-recaptcha-response` | 官方脚本生成 | ✔ 起跳页预热 |
| **`amount_of_customer_payment`** | **商品价 + 运费** | ⚠ 运费只在确认页上：抓包里 1000→1770（あんしんBOOTHパック），2800→3000 |

**结论（2026-12-07 实测 E7a）：放弃跳过 step3。** 金额故意少 1 円的提交，服务器也返回了 302（接受），
说明不能依赖服务器拦住不一致的订单字段。

> **更正（2026-12-11，第 7 轮 probe_amount）**：E7a 用的是 fetch 的 manual 跳转，浏览器不告诉脚本 302 跳去了哪里，
> 「302 = 接受」是误判。这次用真正的页面提交，金额多写 100 円两次，BOOTH 都 302 **退回购物车**（没有生成付款单，
> 商品还在购物车里）→ 服务器会核对金额，金额不对就不下单。所以「预算字段」路线不会付错钱，
> 风险只是估错时这一次提交白费（约 0.5~0.9 秒）再走正常路线。下一轮用 `--delta 0 100 -1`（带对照组）再确认一次。
程序永远只提交从当次确认页取到的字段，并在提交前核对购物车（购买项 + 数量）和金额。
另外 step3 与令牌本来就是并行的，就算能跳过，实际节省也只是「step3 − 令牌」那一段（约 0.1~0.3s），不是整个 step3。

## 5. 待确认

- coban 确认支付页面的完整流程（抓一份从 `coban.pixiv.net/clearance` 到支付完成的包）。
- 开售前 `variations[].status` 的取值（用 `probe_monitor.py --watch` 在一个即将开售的商品上记录）。
- 库存是在加入购物车时锁定，还是在 create 时锁定（影响多件商品时的策略）。
- 银行卡快速提交 + 自动点 pixiv 支付确认后，手机 App 是否按预期收到确认请求（probe_checkout --create --fast）。
