# BOOTH 自动下单（个人使用）

监控开售 → 加入购物车 → 结算 → 支付确认通知，监控和下单在同一个程序里。
默认「混合引擎」：监控走 HTTP/2 长连接；BOOTH 只接受浏览器发出的写请求（加购、结算），这些步骤在预先打开的标签页里完成。
链路分析见 [docs/flow-analysis.md](docs/flow-analysis.md)。

## 边界

- 只用于个人账号的正常购买。
- 不破解、不绕过 Cloudflare 验证、reCAPTCHA 和 3D Secure：需要验证时程序会把窗口切到前台并通知你。
- 「确认订单」只点一次，不会自动重试，避免重复下单。

## 安装（只需一次）

Windows：双击 `setup_windows.bat`。它会：
- 检查 Python 3.10+；
- 在 `%LOCALAPPDATA%\booth-bot\venv` 建虚拟环境并安装依赖（官方源失败自动换清华镜像）；
- 生成共用配置 `%LOCALAPPDATA%\booth-bot\config.yaml`（已有就不动）。

以后在本目录的命令行里用 `run.bat` 运行任何脚本，例如 `run.bat bot --drill 20`。
**换新压缩包后不用重装、不用重新配置**：虚拟环境、配置、Chrome 用户目录都在 `%LOCALAPPDATA%\booth-bot` 里共用。
如果当前目录里有 `config.yaml`，优先用当前目录的。

macOS：`./setup_mac.sh`，然后 `./run.sh bot --drill 20`（共用目录 `~/.local/share/booth-bot`）。

不需要 `playwright install`：程序连接你自己用 `start_chrome_*.bat/.sh` 启动的 Chrome。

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
- **为什么抓包时每次加购都要验证，平时新浏览器只登录就不用？** 抓包工具是中间人代理（HAR 里有 CONNECT 记录），
  Chrome 发出的 HTTPS 会先被代理解开、再由代理用它自己的 TLS 库重新发出。Cloudflare 看到的是
  「UA 说是 Chrome，但 TLS 握手不像 Chrome」，所以每个写请求都要验证。不抓包时是 Chrome 自己握手，指纹正常，就不验证。
  HTTP 引擎（Python httpx）的写请求被 403 也是同一个原因：读（商品 JSON、购物车）放行，写（加购、结算）不放行。
  本程序不伪装 TLS 指纹，所以写操作交给浏览器。
- 万一开售时仍弹出验证：窗口会切到前台并发出提示音，点一下即可，程序会自动继续。

## 速度设计（混合引擎，`engine: http`）

能用 HTTP 的步骤用 HTTP，必须用浏览器的步骤用浏览器。标签页都在启动预检时打开，开售时关键路径上不新开、不加载页面：

```
HTTP 监控（店铺子域名商品 JSON，HTTP/2 长连接，不带 Cookie；固定节拍、不等上一次返回；多商品错开）
  → 发现可购买（记录上一次「无货」和这一次「有货」请求的时刻，算出检测延迟上限）
  → 加入购物车：预检时做一次「空写入」探测，放行就用 HTTP，不放行就在预开的店铺标签页里 fetch（≈ 1 个往返）
  → 预开的结算「起跳页」里并行：购物车检查/清理 ∥ 取确认页数据 ∥ 生成 reCAPTCHA 令牌（起跳页启动时已预热一次令牌）
  → 金额校验 → 一次表单提交订单（只提交一次）
  → coban：切到支付确认页通知你；银行卡：自动点 pixiv 支付确认页的按钮 → 手机发卡行 App 确认
```

你的实测（不加购的部分）：确认页数据 340~881ms ∥ 令牌 235ms；监控单次请求 80~250ms。
模拟测试的混合链路：发现 → 加购 16ms → 确认页数据∥令牌 184ms → 提交 688ms。

- **为什么之前命令行比你手点还慢**：之前每次跳转都等 `domcontentloaded`（要等页面同步脚本跑完），
  每一步还有几次 CDP 往返，而且发现有货后才新开商品页/结算页（每个标签页约 1s）。
  现在：提交订单只等到「服务器开始返回新页面」（commit）就继续；数据用页面内 fetch 取，不做整页跳转；标签页预先开好。
- **网络不稳时**：页面内 fetch 每次 5~8s 超时并重试一次；令牌 10s 超时；监控连续 3 次没响应会重建连接。
- **时间校准**：NTP（多服务器取延迟最低样本的中位数）→ 在 `window.start - lead_seconds` 准时切到高频。
- **全链路计时**：每次下单都输出毫秒级链路表（时刻 / 距发现 / 本步耗时），并保存到 `logs/timeline-*.json`。
- **兜底**：快速路线准备失败或提交被明确拒绝（未成交），退回普通路线（跳到确认页再点按钮）；
  提交后结果不明确（超时/5xx）**不重试**，打开订单列表让你确认。
- 购物车里混入其它商品会被移除并刷新金额；金额超过 `max_extra_yen` 时中止。

## 银行卡（ucc）支付流程

1. BOOTH 提交订单 → 跳到 pixiv 自己的支付确认页（`payment.pixiv.net/.../confirm`）。
2. **程序自动点这一页的确认按钮（只点一次）**。配置 `checkout.auto_confirm_payment: false` 可以关掉，改为自己点。
3. PayPal 3D 验证 → 手机发卡行 App 收到确认请求，**由你本人在约 5 分钟内确认**（程序不会、也不能代替）。
4. 测试时如果不想真付款，在 App 里拒绝即可，不会扣款；未付款的订单会自动失效，可在 BOOTH 订单列表查看。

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
run.bat probe_ratelimit --item <商品ID>

# 2) HTTP 引擎能不能用（需要 Chrome 已登录）：用一件「有货的、便宜的实体商品」，默认不下单，结束后移出购物车
run.bat probe_http --item <测试商品ID>
run.bat probe_http --item <测试商品ID> --extra-item <同店铺另一商品ID>   # 加测购物车清理
#    报告：logs/probe-http-*.json（H1 冷/热连接、H2 Cloudflare/登录、H5 确认页字段对比、H7 全链路表）

# 3) 全链路演练（不下单）：前 20 秒当作未开售，之后当作开售，看「开售 → 发现 → 就绪」每一步的毫秒数
#    config.yaml 里填一件当前有货的商品
run.bat bot --drill 20

# 4) （可选）真实下单一次：快速提交 + 自动点 pixiv 支付确认，手机 App 会收到确认请求（不想付就在 App 里拒绝）
run.bat probe_checkout --item <测试商品ID> --payment ucc --create --fast

# 其它（engine: browser 用 / 单项测试）
run.bat probe_checkout --item <测试商品ID>
run.bat probe_monitor <商品ID> --watch --interval 30
```

## 正式使用

0. 查看商品下的购买项及其 ID：`run.bat list_variations <商品ID或链接>`，
   输出最后会给出可以直接粘贴到 `config.yaml` 的配置。
1. 编辑配置（`%LOCALAPPDATA%\booth-bot\config.yaml`，或当前目录的 `config.yaml`）：商品 ID / 购买项（`variation_ids` + `buy: all|first`）、开售时间窗口（写宽一点，覆盖可能的偏移）、支付方式。
2. 先 dry-run（默认）或演练，确认链路跑通：
   ```bash
   run.bat bot              # dry-run：开售后走到最终确认（不提交），浏览器里显示确认页
   run.bat bot --drill 20   # 演练（商品需有货）
   ```
3. 正式抢购：
   ```bash
   run.bat bot --live
   ```
4. 出现「请完成 coban 支付确认 / 手机 App 确认 / Cloudflare 验证」的通知时，到 Chrome 或手机上操作。

## 离线测试

```bash
run.bat tests\test_mock_flow   # 用模拟页面跑通全流程，不访问真实网站
```

## 抓包分享前

```bash
run.bat tools\har_sanitize.py 抓包.har      # 生成 抓包.clean.har（去掉 Cookie、密码、地址、令牌）
run.bat tools\har_flow.py 抓包.clean.har    # 查看关键链路
```
