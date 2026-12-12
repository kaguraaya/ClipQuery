# 试验计划：每个想法单独测、统一条件、得到一份「速度合集」

离开售还早，先把每个优化想法拆成可以单独测的试验，用 `probe_lab.py`（试验模式）一次跑完、整理成报告，
再决定正式流程用哪一套。链路各步的现状见 [chain-breakdown.md](chain-breakdown.md)。

## 1. 试验模式怎么保证公平

| 问题 | 做法 |
|---|---|
| 排在前面的项目给后面的项目「预热」，后面的看起来更快 | 每个项目开始前：关掉旧标签页、重新打开自己用的页面和连接，再按同样的方法预热（每种做法先跑一次，不计入） |
| 项目顺序本身的影响 | 每一段（block）轮换项目顺序，每个项目轮流排第一；报告里有「位置影响」：排第一时的耗时 / 平时，接近 1 = 没影响 |
| 同一项目内做法之间的先后 | 每一轮随机打乱做法顺序，逐轮配对比较（同一轮里相邻运行，网络状况接近）+ 符号检验 |
| 数据突变（某段时间网络或服务器异常） | 分 3 段跑、段间休息 60 秒；报告每段的中位数，差别 >25% 且 >20ms 标「不稳定」；结论要求各段一致 |
| 某几次网络特别慢 | 每次试验前测一次网络基线，基线异常高的单独标出，报告同时给「去掉网络异常」的 P50 |
| 偶发极端值 | 偏离中位数 3 倍 MAD 以上标为离群（不删除，数量写在报告里） |
| 改默认值的标准 | 成功率相同、逐轮对比 p<0.1 且各段一致、P95 不变差、额外请求每次购买 ≤1 个 |

还要你配合保持一致的：同一台电脑、同一个 Chrome、同一条网络；跑的时候不下载、不看视频、不开别的抢购；
不同的试验排队跑，不要同时开两个。

## 2. 全部想法清单（速度 + 稳定性）→ 由哪个试验回答

状态：✅ 已在正式流程 ｜🧪 已实现、默认关、等数据 ｜🔬 试验模式已覆盖 ｜📋 待实现 ｜✘ 测过不做

### S0 发现有货

| 想法 | 类型 | 状态 | 由谁回答 |
|---|---|---|---|
| 哪个接口最快（店铺域名 / booth.pm / 带随机参数 / 店铺页内 fetch） | 速度 | 🔬 | L1（平时的延迟）+ probe_watch（上架那一刻谁先变） |
| 接口有没有缓存延迟（cf-cache-status / age / 服务器处理时间 x-runtime） | 速度 | 🔬 | L1、probe_watch |
| 轮询频率上限（被限流前最多每秒几次） | 稳定 | ✅（8 次/秒） | probe_ratelimit（离开售远时重测一次） |
| 开售时刻对照：开售后仍显示无货多久 | 速度 | ✅ 记录 | 正式日志「距计划开售时刻」 |
| 到点直接加购（不等发现） | 速度 | 📋 | 先看 probe_watch：接口变化明显晚于开售时刻才值得做 |

### S2 加购 / S3 购物车核对

| 想法 | 类型 | 状态 | 由谁回答 |
|---|---|---|---|
| 不跟随跳转 | 速度 | ✅ | 已测（差别不显著，保留） |
| 连接保活（标签页内定时极小请求） | 速度 | ✅ | L2：新建连接比复用慢多少 = 保活省下的时间 |
| 提前请求会不会拖慢加购 | 稳定 | 🔬 | L5：「加购完成」逐轮对比、>400ms 次数 |
| 写请求连续多次后的 Cloudflare 验证 | 稳定 | 🔬 | L5 记录 cf_challenge 次数（连续 2 次就停止该段加购） |

### S4 确认页 / S5 令牌

| 想法 | 类型 | 状态 | 由谁回答 |
|---|---|---|---|
| 提前取确认页的时刻（关 / 30+90 / 10+40+90 / 60+120） | 速度 | ✅ 30+90 | 第 1 轮 L5：P50/P95 424/693 vs 541/903，p=0.04 |
| 提前确认按「返回先后」核对（第一份金额相符的立即采用） | 速度 | ✅ 新 | 不需要 A/B：取到结果的时刻不会晚于按发出顺序等（见 chain-breakdown.md「提前确认的核对顺序」）；L5 用同一轮的试探记录算出实际早了多少 |
| 只提前一次（30）vs 两次（30+90） | 速度 | 🔬 | L5 `early-warm@30`；第 1 轮 15 轮里 90 那次只救回 1 轮 |
| 读正文偶发很慢：网络还是页面忙 | 稳定 | 🔬 | L5 的「网络收正文 / 页面晚拿到」 |
| 结算服务器处理时间、往返 | 了解 | 🔬 | L3（边缘 / 穿透 / 目标店铺空购物车确认页）+ 对话记录的 x-runtime |
| 首个令牌很慢（10s 级）、闲置后令牌会不会变慢 | 稳定 | 🔬 | L4 |
| 确认页请求放到一个干净的标签页（避开 reCAPTCHA 占主线程） | 速度 | 📋 | 等 L5「页面晚拿到」的数据 |
| 400ms 补发 | 速度 | ✘ | 已分析：几乎帮不上，还加重负担 |

### S6 提交 → S7 pixiv 确认 → S8 3D（库存在这里才被占住）

| 想法 | 类型 | 状态 | 由谁回答 |
|---|---|---|---|
| 每一跳的耗时 | 了解 | ✅ 已拆清 | 2026-12-08 对话记录，见 chain-breakdown.md 第 1 节 |
| 预算字段提前提交（spec） | 速度 | 🧪 | 提速上限：L5 每一轮的 gain_max（可以提交 − 除确认页外都好了，不多发请求）；L5 `spec-warm` 核对模板是否每次一致（不下单）；L7 page `spec` 先核对一致再提交，只验证能用、pixiv 页金额正确，不测提速 |
| pixiv 页显示的金额是否等于确认页金额 | 稳定 | 🔬 | L7 page 模式每次都读；正式流程默认只提醒（`pay_amount_check: warn`） |
| 直接鼠标点击（`pay_click: mouse`） | 速度 | 🧪 | 2 对样本不显著；点击本身省 25~90ms |
| 结算标签页切到前台（`front_on_buy`） | 速度 | 🧪 | 看不出差别 |
| PayPal 连接保活（paypal.com 顶级页） | 速度 | ✅ 新 | 下次对话记录：helios 那一跳 reused |
| reCAPTCHA 带 / 不带 Cookie 两种连接 + 跨站框架连接保活 | 速度 | ✅ 新 | 下次对话记录（现在也记录跨站框架里的请求） |
| 浏览器连接空闲多久被断开 → 保活间隔 | 速度 | 🔬 | L8 `idle-*` |
| 保活开着时，开售那一刻的「第一次」是否和后面一样快 | 速度 | 🔬 | L8 `ka-40`（空闲 40 秒、期间照常保活） |
| 保活请求刚好撞上开抢会不会拖慢 | 速度 | 🔬 | L8 `collide-3` / `collide-40` vs 同样空闲的 `idle-*` |
| 开售时刻附近的保活安排（开售前 2 秒补一次，前 0.5 秒 ~ 后 8 秒不发）、发现有货时唤醒支付段连接 | 速度 | ✅ 新 | 单元测试；效果看 L7 / 正式运行的对话记录 |
| 3D 验证失败 / 取消后 PayPal 再弹一次 | 稳定 | ✅ 已弄清 | 日志提示第 2 次 3D 验证；最终失败推送通知 |
| 库存到底在哪一步被占住 | 了解 | 🔬 | L9：自己店铺里 1 个库存的商品，每一步读一次「别人看到的」状态（chain-breakdown.md 第 5 节） |
| 真实「放货 → 发现 → 提交 → pixiv → 3D」全程耗时 | 速度 | 🔬 | probe_release + bot + release_report（chain-breakdown.md 第 6 节） |
| 用同店另一件商品的确认页字段当模板（开售前备好） | 速度 | 🔬 | L5 `--spec-item`（spec-xitem） |
| 代理断连接 / 出口 IP 中途变化 | 稳定 | ✅ 新 | bot 运行中检测并报警；L8 发现所有域名同时断开 |
| 提交结果不明时不重复提交、先看原页面结果 | 稳定 | ✅ | test_contention |

### 准备阶段 / 整体

| 想法 | 类型 | 状态 | 由谁回答 |
|---|---|---|---|
| 开售前多早开始准备（新开店铺页、起跳页、首个令牌要多久） | 稳定 | 🔬 | L6、L4 的 first-token |
| 浏览器和 Python 走同一个出口（Cloudflare 放行凭证和 IP 绑定） | 稳定 | ✅ | 预检对比出口 IP |
| HTTP/3 是否可用（alt-svc）、走的是哪个 Cloudflare 机房 | 了解 | 🔬 | 对话记录的 proto / colo |
| 一键启动：填好链接、时间后自动等待并抢购 | 稳定 | ✅ | setup_wizard + start |

## 3. 推荐的运行顺序（第 3 轮：自己的店铺）

准备：用**另一个 pixiv 账号**开一个 BOOTH 店铺（BOOTH 一般不能买自己店铺的商品），上架 2 件便宜的实体商品：
A 库存 1（锁单测试 / 放货计时用），B 库存若干（跨商品模板用）。运费设置成一样。

```
# A. 库存在哪一步被占住（停在 pixiv 支付页、不点确认，App 不会收到请求）：1~2 次
run.bat probe_lab --target-item <A> --test-item <A> --payment ucc --only L9 --lockpoint-reps 2
#    想确认「进入 3D 时才占」：加 --lock-mode 3ds 再跑 1 次（要在 App 里取消）
run.bat probe_lab --target-item <A> --test-item <A> --payment ucc --only L9 --lock-mode 3ds --lockpoint-reps 1

# B. 同店另一件商品的字段能不能当模板（不下单）：用 B 当测试商品、A 当模板来源，或者反过来
run.bat probe_lab --target-item <A> --test-item <B> --spec-item <A> --payment ucc --only L5

# C. 真实放货计时：A 的库存先改成 0
#    1) start_chrome_seller_windows.bat → 在新开的 Chrome 里登录开店的账号
#    2) run.bat probe_release            （保持运行）
#    3) config.yaml 里 items 填 A，dry_run: false，payment ucc；run.bat bot   （买家 Chrome）
#    4) 在卖家后台把 A 的库存改成 1 并保存 → bot 发现、下单，停在 pixiv / 3D 页（照常处理或取消）
#    5) run.bat release_report
#    可以重复几次（每次把库存改回 0 → 等 bot 回到监控 → 再改成 1），报告会给 P50 / P95
#    同时另开一个窗口跑 run.bat probe_watch <A>，可以看出哪个接口先变成有货
```

真实下单次数：A ≈ 2 次（page 模式，不付款）+ 可选 1 次 3D；C 每次 1 次。都是你自己的店铺，不涉及别人的库存。

报告里每种做法都有：样本数 / 成功数、P50、P95、P95−P50（尾部有多长）、确认页请求数 / 轮、超时、退回正常取的次数。

每次结果在 `logs/lab-<时间>/`：`report.txt`、`trials.jsonl`、`netlog-*.jsonl`，整个文件夹打包发我。

## 3b. 第 4 轮运行顺序（2026-12-09 之后）

第 3 轮的结论：到 3D 验证页库存都没被占住（BOOTH：付款完成、订单确定时才确保库存）。所以比赛的终点是**付款完成**，
不是「进入 3D」。这一轮回答三件事，真实下单都在你自己的店铺、100 円商品上：

```
# A. 归属实验（1 次，最多一笔 100 円预授权）：你已经进 3D、还没付款时库存被「别人」拿走，你再付款会怎样
#    进 3D 后程序会提示：先到卖家后台把库存改成 0 → 再在 App 里【确认】付款 → 程序记下 BOOTH 怎么处理
run.bat probe_lab --target-item <A> --test-item <A> --payment ucc --only L9 --lock-mode 3ds --lock-race
#    之后看银行 App：这笔是自动撤销，还是「待入账」再退款。BOOTH 的购买记录里有没有这笔订单。

# B. coban vs 银行卡：放货 → 付款完成（BOOTH 订单确定）。正式抢购本来就要真实付款，这里各做 1~2 次
#    1) start_chrome_seller_windows.bat、run.bat probe_release（同第 3 轮）
#    2) config.yaml：items 填 A，dry_run: false，checkout.payment_type: pixivcoban（coban 先充值好）
#    3) run.bat bot → 卖家后台把 A 的库存改成 1 → bot 下单、打开 coban 支付页 → 你马上点确认付款
#       （coban 页还没自动点击：这次程序会把页面上的按钮记到日志「coban 支付页结构」，下一轮据此加自动点击）
#    4) 换成 payment_type: ucc 再来一次（进 3D 后马上在 App 里确认）
#    5) run.bat release_report → 每次都有「放货 → … → 支付完成（订单确认）」
#    卖家那边收到的钱扣掉手续费后回到你自己手里；记得把订单按正常流程处理（取消 / 发货给自己）。

# C. 只测速度（不下单，dry_run: true）：再做 6~8 次放货，交替 run.bat bot --route http 和 run.bat bot --route early
#    （http = 现在的 HTTP 取确认页；early = 浏览器起跳页提前取确认页）。release_report 按路线分开汇总 P50 / P95，
#    也看令牌 iframe 保活后「令牌是最后一步」有没有消失（第 3 轮令牌最后完成 3/4 次）

# D. 可选：备用令牌（checkout.token_premint: true，window.start 填计划开售时刻）。只有真实提交才能确认 BOOTH
#    接受提前几十秒生成的令牌，所以放在 B 的某一次里一起试；被拒时程序会自动停用并现场生成，日志里有提示。
```

报告要看：每种做法的样本数、P50、P95、P95−P50、失败 / 超时 / 退回 / 结果不明确的次数；线路稳定性三项
（出口 IP 不一致、轮询超时卡顿、保活时连接同时重建）在日志末尾「线路稳定性」里单独列出。

## 3c. 第 4 轮：一次综合测试（第 9、10 轮的改动一起验证）

第 9 轮的修复（令牌 iframe 保活、路线记录、出口 IP 分类、线路稳定性汇总、支付结果写进时间线、release_report 按路线汇总）
和第 10 轮的新东西（滚动备用令牌、开售安排打印、probe_egress、probe_shipping、probe_ratelimit --hold）还没有真实验证，
这一轮一次做完。按顺序跑，每一步的日志都在 logs/：

```
# 0. 线路（5 分钟）：V2RayN 每种用法各跑一次（只读、不登录）
run.bat probe_egress --label tun-节点1 --browser
run.bat probe_egress --label 系统代理-节点1
run.bat probe_egress --label tun-节点2
#    可选：V2RayN 打开 / 关闭 Mux 各一次（--label tun-节点1-mux开 / ...-mux关），再各跑一次短 L8：
run.bat probe_lab --target-item <A> --only L8 --blocks 1

# 1. 持续高频不被限流（15 分钟，用开售时同一个 IP，不要在别人的开售前几分钟跑）
run.bat probe_ratelimit --item <目标店铺任意商品ID> --hold 8 --hold-minutes 15

# 2. 运费（目标店铺如果有任何有货的商品；没有就跳过，用你自己店铺的商品验证工具本身）
run.bat probe_shipping <有货的商品ID1> <ID2>

# 3. 备用令牌（不付款）：页面模式 L7，在 pixiv 支付页之前停住，看 BOOTH 接不接受 60 秒前生成的令牌
run.bat probe_lab --target-item <A> --test-item <A> --only L7 --blocks 1 --lock-reps 3 --lock-variants normal premint --premint-age 60
#    （3 次 × 2 种 = 6 个订单，都停在 pixiv 支付页并自动取消，不付款）
#    报告里「[备用令牌] … BOOTH 接受（到了 pixiv 支付页）✔」= 可以开 token_premint；被拒会写出原因

# 4. 归属实验（1 次，银行卡，最多一笔 100 円预授权）：同 3b-A
run.bat probe_lab --target-item <A> --test-item <A> --payment ucc --only L9 --lock-mode 3ds --lock-race

# 5. coban 真实购买 1 次（只买你自己店铺里便宜的数字商品 / 无需地址的商品，coban 不能取消）
#    config.yaml：items = 那件商品，payment_type: pixivcoban，token_premint: true，window.start = 几分钟后
#    run.bat bot --live → 卖家后台放货 → coban 页打开后你点确认 → 程序记下「coban 支付页结构」（下一轮据此加自动点击）
#    → 时间线里应该有「coban 支付页」「支付完成（订单确认）」，启动时应打印「开售当天的安排」

# 6. 速度（不下单，dry_run: true）：放货 6~8 次，交替 --route http / --route early
#    看：令牌还是不是最后一步（第 9 轮加了 iframe 保活）、两条路线的 P50 / P95
run.bat release_report
```

要检查的第 9 轮修复：
- L9 取消后的说明写「取消操作后首次查询仍有货」，不再说「恢复」；
- 时间线第一行写实际结算路线（HTTP 结算时注明提前取确认页不参与）；
- 预检出口 IP 写「同一个 / 同网段不同 IP / 不同」，IP 打码 + #标记；
- 运行结束 / Ctrl+C 时打印「线路稳定性」（卡顿次数、两条连接同时出错的次数和时刻），没有 Event loop is closed 噪音；
- release_report 按路线分开汇总，有「支付完成（订单确认）」节点。

coban 链路以后只在「改了结算 / 支付相关的代码」或「测试流程有更新」时才再真实验证一次。

## 3d. 第 5 轮：coban 完整一单 + 备用令牌 + 选节点复核

第 4 轮已完成：线路体检（24 次）、持续高频 2 × 15 分钟、运费工具、放货 10 次（两条路线）、coban 真实购买 2 次。
还没做的 / 这一轮要验证的：

```
# 1. coban 完整一单（只买 1 笔 100 円，coban_auto_pay 保持 false，你自己点）
#    开始前：Chrome 里打开 coban.pixiv.net 确认已登录；启动日志里「预开 coban 页 + 登录 / 余额检查」应为 登录 ✔
#    run.bat bot --live → coban 页切到前台 → 看到「支払う」就点一次 → 等 BOOTH 显示订单结果 → 再等 10 秒 Ctrl+C
#    时间线里应该依次有：浏览器打开支付页（预开的 coban 页）→ coban 付款页打开 → coban「支払う」可点 →
#    coban：付款请求发出（你点了「支払う」）→ coban：付款请求返回 → 支付页跳转 … → 支付完成
#    之后：run.bat release_report --timeline logs/timeline-<这一单>.json → 「coban 分段」一行就是
#    程序耗时 / 你的反应时间 / coban 处理时间；最后到 coban 使用记录核对扣了 100 コバン
#    不需要另外抓包：对话记录会一直记到付款完成（netlog-buy_*.jsonl，不含 Cookie 和参数值）

# 2. 备用令牌（不付款，第 4 轮没跑到）：
run.bat probe_lab --target-item <A> --test-item <A> --only L7 --lock-reps 3 --lock-variants normal premint --premint-age 60

# 3. 选节点复核（只读）：JP03 和最快的两个香港节点各一次，看「★ BOOTH 服务器」那一行
run.bat probe_egress --label MESL-JP03
run.bat probe_egress --label MESL-HK02
run.bat probe_egress --label MESL-HK06
```

确认 1 里「支払う」可点到你点击之间的时间后，再决定开不开 `coban_auto_pay`（开了就用同样的方法再买一笔 100 円确认）。

## 3e. 第 5 轮（第 12 轮更新）：先选节点，再 coban 一单

- 选节点改用 `node_test_windows.bat`（取代 3d 里的第 3 步 probe_egress）：每个候选节点约 2 分钟，最后看排行。
- coban 一单同 3d 第 1 步；新增：付款页白屏 / 按钮 6 秒没出来会自动刷新一次（只是重新打开这一页，不会重复下单或扣款），
  时间线里记「coban：页面卡住，刷新一次」。
- HTTP 结算的「确认页数据」「提交订单 create」两步现在写「服务器 X ms / 网络 Y ms」，可以直接看出慢在 BOOTH 还是慢在节点。

## 3f. 第 6 轮（第 13 轮更新）

```
# 0. 每次测试前：start_chrome_windows.bat → Chrome 里打开 booth.pm，右上角是你的头像（不是「ログイン」）；
#    程序启动时也会查，过期会响铃并打开登录页 → 点「Sign in by pixiv」→ 选账号

# 1. 选节点复测（Chrome 开着才有令牌数据）：JP10、TW08、MC、JP03 各 2 次（换个时间段，其中一次在晚上 7 点左右）
node_test_windows.bat
#    排行第一的再测一次，确认页输入 L 回车 → 10 分钟长时间

# 2. 预算字段 spec 提速多少（不下单）+ 能不能用（停在 pixiv 支付页，不付款）
run.bat probe_lab --target-item <目标店铺里售罄的商品> --test-item <有货的便宜商品> --payment ucc --only L5
run.bat probe_lab --target-item <目标店铺里售罄的商品> --test-item <有货的便宜商品> --payment ucc --only L7 --lock-reps 2 --lock-variants normal spec premint --premint-age 60
#    L7 每一笔都会问「按回车开始，输入 s 跳过」：要测就直接按回车（第 5 轮 6 笔都被跳过了）

# 3. coban 全自动一单（100 円免运费的商品；config.yaml 里 coban_auto_pay: true）
run.bat bot --live
#    完成后：run.bat release_report --timeline logs\timeline-<这一单>.json
```

## 3g. 第 7 轮（第 14 轮更新）：coban 授权、运费估错、单段计时

```
# 0. 每次测试前：Chrome 里 booth.pm 右上角是头像；coban.pixiv.net 打开能看到余额。
#    程序启动时两个都会查：过期就响铃、推送、打开登录页，你点完程序自动继续（不用重启）。
#    coban 点「ログイン」后如果出现「本人確認 / 続ける」就点一下。程序不会替你点登录。
#    这次如果你抓 coban 授权的包：从打开 coban.pixiv.net 开始，到回到 coban 首页看到余额为止（抓完关掉 Reqable 的系统代理）

# 1. 运费估错（只用便宜的测试商品，coban 余额要够）：提交时金额多写 100 円，停在 coban 付款页读要付多少，不付款
run.bat probe_amount <测试商品ID> --delta 100 --page-reps 4 --payment pixivcoban
#    结论是「服务器重新算了金额」时，再跑一次加 --allow-pay：付款页金额正确的前提下，由你自己点「支払う」，
#    看订单能不能正常完成（会真实扣款；金额不对时程序根本不会问你）
run.bat probe_amount <测试商品ID> --delta 100 --allow-pay --payment pixivcoban
#    想同时看银行卡：--payment ucc（停在 pixiv 支付页，程序会点页面上的取消）

# 2. 单段计时（不下单）：加购 / 读购物车 / 确认页 / 令牌 / coban 接口 / 移出，每段分开测，报告关键路径估算
run.bat probe_lab --target-item <目标店铺里售罄的商品> --test-item <有货的便宜商品> --payment pixivcoban --only L10 --blocks 2 --reps 8

# 3. 节点：只需要把前两三名各再测 1~2 次（结算 403 已经不扣分，旧记录排行时自动重算）
node_test_windows.bat
```

## 3h. 第 8 轮（第 15 轮更新）：金额对照、coban 版 L7、选节点

```
# 0. 和以前一样：booth.pm 右上角是头像；coban.pixiv.net 能看到余额。
#    第 16 轮：coban 授权失效时程序会自动授权（点「ログイン」→ 选择你的 pixiv 账号），不用你点；
#    coban 余额要 ≥ 测试商品 + 运费（这次 500 < 1270，付款页没有「支払う」）。余额不够实验也能读金额，但测不了打开速度和 --allow-pay

# 1. 金额对照（同一次运行里：0 = 对照，100 = 多写，-1 = 少写；都不付款）
run.bat probe_amount <测试商品ID> --delta 0 100 -1 --payment pixivcoban
#    期望：0 → 停在 coban 付款页（control）；100 / -1 → 被退回购物车（rejected）
#    0 那一次会生成一张没付的 coban 付款单（15 分钟自动失效），BOOTH 订单列表里可能有一条「未付款」，不用管

# 2. coban 版 L7：普通 / 预算字段 / 预算字段+备用令牌，停在 coban 付款页，不付款
run.bat probe_lab --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants normal spec premint --lock-reps 2
#    第一次跑完先去 BOOTH 订单列表看一眼有没有未付款订单，再决定要不要继续

# 3. 选节点（不用一次测完，每天晚上 19~21 点测）
#    候选：JP04、JP05、JP02、JP11（JP10 排除；JP03、JP09 有空再测）
#    每个节点交替测 3 轮（A B C D A B C D ...），启动时填测试商品 ID（会做 G 链路测试，记在 logs/node_test_item.txt）
node_test_windows.bat
#    前 2 名再各跑一次 10 分钟长测（看后半段会不会变慢）

# 4. 选定节点后：L10 再跑一次，和第 7 轮对比
run.bat probe_lab --target-item <售罄商品> --test-item <测试商品ID> --payment pixivcoban --only L10 --blocks 2 --reps 8

# 5. （可选，会真实扣 100 円左右）coban 自动点「支払う」：开 coban_auto_pay: true，用测试商品正常跑一遍 bot
```

## 3i. 第 9 轮（第 16 轮更新）：coban 在提交时锁单 → 测「不等确认页」的几种提交

coban 的终点是 create 返回（已锁单），所以 L7 的成绩现在算到这里，不再等「支払う」（余额不够也能测）。
**每跑一次 L7 就会锁住测试商品 1 个库存 15 分钟、留下一笔未付款订单**：测试商品库存先调到 10 左右，次数尽量少。

```
# 1. 猜运费：猜对 1 次 + 故意猜错 1 次（+100 円 → 被退回 → 马上用并行取到的确认页普通提交），各锁单 1 次
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants spechedge --lock-reps 1
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants spechedge --lock-reps 1 --spec-delta 100
#    看报告里的「猜金额对 / 错」「被退回 → 改走普通提交」的时间，和锁单时间

# 2. 不等购物车核对 + 对照（各 1 次）
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants specfast normal --lock-reps 1

# 3. 不下单的速度对比（可以多跑几轮，不会产生订单）：L5 看「加购发出 → 可以提交」各做法差多少
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L5 --blocks 3 --reps 5

# 4. 目标店铺的运费：如果目标店铺现在有任何有货的商品，用它读运费（只到确认页，不提交）
run.bat probe_shipping <目标店铺里有货的商品ID>
```

通过标准（接进主链路之前）：spechedge 猜对时比 normal 快、猜错时比 normal 慢不超过约 0.2s；被退回后没有残留订单；
L5 里 spec 的「可以提交」时刻比 normal 早（逐轮配对、3 段一致）。

第 18 轮结果（12-12 22:47~22:58，各 1 次）：normal 2098 / spechedge 猜对 1505 / specfast 1191 / spechedge 猜错 2669（比 normal 慢 570，
没达到「≤0.2s」）→ 原因是猜错后要等第一页被退回、/cart 页加载完才能提交（约 400ms，见 chain-breakdown §17.3）→ 新做法 spechedge2。

## 3j. 第 10 轮（第 18 轮更新）：spechedge2（第二个起跳页）+ 每种做法多几次

主节点用 JP02（§17.1）。关掉直播。仍然是**每次 L7 锁住测试商品 1 个库存 15 分钟、留下一笔未付款订单**，测试商品库存先调到 10 左右。
测试商品放在你自己的店里（价格 100 円）。**跑 L7 时不要手动点 coban 的「支払う」**（上一轮就是这样误付了一单）。

```
# 1. spechedge2：猜对 2 次 + 故意猜错 2 次（确认页一到就比金额，不一样马上在第二个起跳页提交，不等退回）
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants spechedge2 --lock-reps 2
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants spechedge2 --lock-reps 2 --spec-delta 100
#    报告里猜错的一行应该写「错（确认页先到，马上改提交）」；如果写「错（被退回）」说明那次退回比确认页先到

# 2. 对照：specfast / normal 再各 2 次（上一轮各只有 1 次）
run.bat probe_lab --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --only L7 --lock-variants specfast normal --lock-reps 2
```

一共 8 笔未付款订单（15 分钟后自动取消）；库存不够就分两次、中间等 15 分钟。
通过标准：spechedge2 猜错时比 normal 慢不超过约 0.2s（或更快）；猜对时和 spechedge 一样快；任何一次报告里出现
「⚠⚠ 第一笔没有被退回」就立刻停（理论上不会发生）。


## 3k. 第 10 轮（第 19 轮更新）：一条命令跑完所有优化项 + 对照组（代替 3j）

```
# 先看一眼会跑什么、会留下几笔未付款订单（不运行）
run.bat probe_suite --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban --dry
# 正式跑（约 40~50 分钟，按一次回车后全自动；每一步结束响一次提示音）
run.bat probe_suite --target-item <目标店铺的商品> --test-item <测试商品ID> --payment pixivcoban
```

顺序：L5（不下单）→ L7 8 种做法 × 2 笔，交替跑（normal / specfast / spechedge / spechedge-wrong / spechedge2 / spechedge2-wrong /
specpipe@0 / specpipe@60）→ 整点加密轮询（只读）。最后写 logs/suite-时间.txt（各步的速度合集、和 normal 的逐轮对比、
L7 分段、理论下限、加密结果），把整个 logs 文件夹打包发我。

准备：节点 JP02，关掉直播；测试商品（你自己店里 100 円）库存调到 ≥16；跑的时候不要点 coban 的「支払う」。
16 笔未付款订单 15 分钟后自动取消。库存不够可以 `--lock-reps 1`（8 笔），或者 `--skip L7` 先跑不下单的部分。


## 4. 之后的路线

1. ~~A、B 第 1 轮~~（2026-12-08 已完成）：提前取确认页 30+90 改为默认；S6~S8 拆清；找到连接冷热问题并修复；
2. 第 2 轮：L8 定保活间隔、确认「保活中的第一次」和后面一样快；L5 看预算字段最多能省多少（gain_max）、只提前一次够不够；L7 看 pixiv 页金额是否每次都等于确认页金额（是 → `pay_amount_check` 改成 stop）；
3. 如果 spec 每次都一致且明显更快：正式流程接入（开售时第一次取到目标商品的确认页后，同一件商品的重试 / 第二件
   直接用模板；或者开售前你确认运费后填进配置），仍然保留「核对一致才点 pixiv 确认」；
4. 开售前用 probe_watch 盯目标店铺；把选定的做法写进默认配置，用 setup_wizard 填好链接和时间，start 一键运行。
