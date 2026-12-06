# BOOTH 自动下单（个人使用）

驱动你自己的 Chrome 完成：监控开售 → 加入购物车 → 结算 → 支付确认通知。
链路分析见 [docs/flow-analysis.md](docs/flow-analysis.md)。

## 边界

- 只用于个人账号的正常购买。
- 不破解、不绕过 Cloudflare 验证、reCAPTCHA 和 3D Secure：需要验证时程序会把窗口切到前台并通知你。
- 「确认订单」只点一次，不会自动重试，避免重复下单。

## 安装

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS: source .venv/bin/activate
pip install -r requirements.txt
# 不需要 playwright install：程序连接你自己的 Chrome
copy config.example.yaml config.yaml   # macOS: cp ...
```

## 关于 Cloudflare：让它像正常浏览器一样通过

- 程序连接的是**你自己正常启动的 Chrome**（有界面、真实用户目录、你自己的登录），不是自动化专用的无头浏览器。
- 验证通过后的放行凭证 `cf_clearance` 作用于整个 booth.pm，有效期约 1 年。
  配置 `warmup_item` 后，程序启动时会先加一次购物车，如果要验证，就在开售前完成，开售时不会再弹。
- 尽量保持同一个网络/IP、同一个 Chrome 用户目录；换网络后建议重新预热。
- 轮询间隔不要太激进（默认 1.5 秒），过于频繁的请求本身就会引来验证或限流，反而更慢。
- 万一开售时仍弹出验证：窗口会切到前台并发出提示音，点一下即可，程序会自动继续。

## 速度设计

开售后的关键路径：

```
商品轮询（在店铺子域名上请求 → 加入购物车用的连接始终是热的）
  → 发现可购买 → 加入购物车（页面内请求，实测 110~290ms）
  → [并行] 购物车检查 / 移除同店铺多余商品
  → [并行] 在预先打开的结算起跳页直接 POST step3（只需 uuid + 支付方式，实测 0.6~0.9s）
  → 金额校验 → 确认订单（只提交一次）
```

- **连接预热**：开售窗口内每 `keepalive` 秒给结算域名发一个极小请求，开售时不用重新握手。
- **快速下单（`fast_create`，默认关闭）**：不加载确认页，「取确认页数据」和「生成 reCAPTCHA 令牌」同时进行，
  然后直接提交订单。令牌由起跳页上预先加载的官方 reCAPTCHA 脚本生成。
  准备阶段失败、或服务器明确拒绝（未成交）时自动退回普通路线。
  **打开前请先**：跑 `probe_checkout.py` 看 E6 是否全部 ✔、字段差异为空；再用 `--create --fast` 真实下一单。
- 购物车检查与进入确认页同时进行；移除了多余商品会重新取一次确认页刷新金额；金额超过 `max_extra_yen` 时中止。

## 一次性准备（在开售前做完）

1. 运行 `start_chrome_windows.bat`（或 `start_chrome_mac.sh`），会打开一个带调试端口、使用独立用户目录的 Chrome。
2. 在这个 Chrome 里：
   - 登录 BOOTH / pixiv；
   - 随便把一件商品加入购物车，**完成一次 Cloudflare 验证**，然后走到结算页（完成结算登录），再清空购物车；
   - 确认已保存收货地址；
   - 如果用 coban：先充值足够的余额。
3. 以后每次都用这个脚本启动 Chrome，登录状态会保留。

## 连通性测试（请按顺序跑，把 logs/ 里的结果发给我）

```bash
# 1) 监控接口：延迟、时钟偏差、当前状态（不需要 Chrome）
python probe_monitor.py <商品ID> [<商品ID> ...]
#    在一个即将开售的商品上低频记录状态变化：
python probe_monitor.py <商品ID> --watch --interval 30

# 2) 结算链路：用一件「有货的、便宜的实体商品」测试，默认不下单，结束后自动移出购物车
python probe_checkout.py --item <测试商品ID>
#    同时测试购物车清理（再给一件同店铺有货商品）：
python probe_checkout.py --item <测试商品ID> --extra-item <同店铺另一商品ID>
#    报告：logs/probe-*.json
#      E3 四条路线（standard / skip_step2 / direct_step3 / cross_origin）是否可行、各自耗时
#      E4 字段矩阵：去掉/修改哪些字段服务器仍然接受

# 3) （可选）真实提交一次，看 coban 支付确认页，然后你手动完成或取消
python probe_checkout.py --item <测试商品ID> --payment pixivcoban --create
```

## 正式使用

0. 查看商品下的购买项及其 ID：`python list_variations.py <商品ID或链接>`，
   输出最后会给出可以直接粘贴到 `config.yaml` 的配置。
1. 编辑 `config.yaml`：商品 ID / 购买项（`variation_ids` + `buy: all|first`）、开售时间窗口（写宽一点，覆盖可能的偏移）、支付方式。
2. 先 dry-run（默认），确认能停在最终确认页：
   ```bash
   python bot.py --config config.yaml
   ```
3. 正式抢购：
   ```bash
   python bot.py --config config.yaml --live
   ```
4. 出现「请完成 coban 支付确认 / 3D 验证 / Cloudflare 验证」的通知时，到 Chrome 里操作。

## 离线测试

```bash
python tests/test_mock_flow.py   # 用模拟页面跑通全流程，不访问真实网站
```

## 抓包分享前

```bash
python tools/har_sanitize.py 抓包.har      # 生成 抓包.clean.har（去掉 Cookie、密码、地址、令牌）
python tools/har_flow.py 抓包.clean.har    # 查看关键链路
```
