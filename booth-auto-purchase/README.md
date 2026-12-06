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
#    报告：logs/probe-*.json（加入购物车耗时、各步耗时、能否跳过 step2、可用支付方式）

# 3) （可选）真实提交一次，看 coban 支付确认页，然后你手动完成或取消
python probe_checkout.py --item <测试商品ID> --payment pixivcoban --create
```

## 正式使用

1. 编辑 `config.yaml`：商品 ID、开售时间窗口（写宽一点，覆盖可能的偏移）、支付方式。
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
