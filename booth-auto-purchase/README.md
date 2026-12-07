# BOOTH 自动下单（个人使用）

监控开售 → 加入购物车 → 结算 → 支付确认通知，监控和下单在同一个程序里。
默认用 HTTP/2 长连接完成监控和下单（借用你 Chrome 的登录状态），浏览器只负责 reCAPTCHA 令牌、支付页和兜底。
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
- 轮询频率先用 `probe_ratelimit.py` 测上限再定，过于频繁的请求本身就会引来验证或限流，反而更慢。
- HTTP 引擎使用 Chrome 的 Cookie 和 User-Agent，**不做 TLS 指纹伪装**。如果 Cloudflare 不接受它的请求
  （返回 403 challenge），对应步骤会自动改回在浏览器里完成，不会尝试绕过。
- 之前「一换压缩包就要重新登录/弹验证」：是因为 Chrome 用户目录放在解压目录里，每个新目录都是空的
  （没有登录和 `cf_clearance`）。现在启动脚本把用户目录固定在 `%LOCALAPPDATA%\booth-bot\chrome-profile`
  （mac：`~/Library/Application Support/booth-bot/chrome-profile`），以后换压缩包不用再登录。
  **这一次**：先关掉 Chrome，把旧解压目录里的 `chrome-profile` 文件夹复制到新目录里，再运行启动脚本，它会自动搬过去。
- 万一开售时仍弹出验证：窗口会切到前台并发出提示音，点一下即可，程序会自动继续。

## 速度设计

开售后的关键路径（engine: http）：

```
HTTP 监控（店铺子域名，HTTP/2 长连接，每个商品固定节拍、不等上一次返回、多商品错开）
  → 发现可购买（记录：上一次无货 / 有货请求的发出和收到时刻 → 检测延迟上限）
  → HTTP 加入购物车（热连接，约 1 个往返 + 服务器处理）
  → [并行] HTTP 购物车检查/清理   [并行] HTTP POST step3 取订单字段   [并行] 浏览器起跳页生成 reCAPTCHA 令牌
  → 金额校验 → HTTP 提交订单（只提交一次）→ 浏览器打开 coban / 3D 验证页
```

- **不开商品页/结算页**：没有页面渲染、没有白屏/卡顿，也没有启动时那个 booth 主页标签页。
- **连接一直是热的**：每 `keepalive` 秒给结算域名和空闲的店铺域名发 HEAD；起跳页同时保持到 google（reCAPTCHA）的连接。
- **时间校准**：NTP（多服务器取延迟最低样本的中位数）→ 在 `window.start - lead_seconds` 准时切到高频。
- **全链路计时**：每次下单都输出毫秒级链路表（时刻 / 距发现 / 本步耗时），并保存到 `logs/timeline-*.json`。
- **兜底**：任何一步被 Cloudflare 拦截、确认页异常、提交被明确拒绝（未成交），都改用浏览器继续；
  提交后结果不明确（超时/5xx）**不重试**，打开订单列表让你确认。
- 购物车检查与取确认页同时进行；移除了多余商品会重新取一次确认页刷新金额；金额超过 `max_extra_yen` 时中止。

engine: browser 时的路径与之前相同（页面内加购 → 起跳页 direct_step3 → 点击确认），`fast_create` 只对它有效。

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
# 1) 轮询频率上限（不需要 Chrome、不需要登录）。阶梯 1→2→3→4→6→8→10 次/秒，被限制立即停。
#    用的是和抢购相同的 IP，请在离开售远的时候跑。报告：logs/ratelimit-*.json
python probe_ratelimit.py --item <商品ID>

# 2) HTTP 引擎能不能用（需要 Chrome 已登录）：用一件「有货的、便宜的实体商品」，默认不下单，结束后移出购物车
python probe_http.py --item <测试商品ID>
python probe_http.py --item <测试商品ID> --extra-item <同店铺另一商品ID>   # 加测购物车清理
#    报告：logs/probe-http-*.json（H1 冷/热连接、H2 Cloudflare/登录、H5 确认页字段对比、H7 全链路表）

# 3) 全链路演练（不下单）：前 20 秒当作未开售，之后当作开售，看「开售 → 发现 → 就绪」每一步的毫秒数
#    config.yaml 里填一件当前有货的商品
python bot.py --config config.yaml --drill 20

# 4) （可选）真实下单一次，验证 HTTP 提交订单和支付页跳转（银行卡：在弹出的页面完成 3D 验证）
python probe_http.py --item <测试商品ID> --payment ucc --create

# 浏览器路线的测试（engine: browser 用）
python probe_checkout.py --item <测试商品ID>
python probe_monitor.py <商品ID> --watch --interval 30
```

## 正式使用

0. 查看商品下的购买项及其 ID：`python list_variations.py <商品ID或链接>`，
   输出最后会给出可以直接粘贴到 `config.yaml` 的配置。
1. 编辑 `config.yaml`：商品 ID / 购买项（`variation_ids` + `buy: all|first`）、开售时间窗口（写宽一点，覆盖可能的偏移）、支付方式。
2. 先 dry-run（默认）或演练，确认链路跑通：
   ```bash
   python bot.py --config config.yaml              # dry-run：开售后走到最终确认（不提交），浏览器里显示确认页
   python bot.py --config config.yaml --drill 20   # 演练（商品需有货）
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
