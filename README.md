# X 监控（xmonitor）

面向 Windows 的低占用常驻程序：按你设定的周期检索 X 的公开动态（指定账号 / 关键词 / 两者组合），把命中的帖子存进本地数据库，并通过 **Server酱³** 推送到手机。典型用途是盯画师的色纸、BOOTH 通贩、抽选、Skeb 开放之类的公告。

- 单个 EXE，约 12 MB，**不需要**浏览器常驻、Electron、Docker、Node 或数据库服务
- 主数据源：Yahoo! JAPAN 实时搜索；可选辅助源：自建 RSSHub（只用于账号交叉校验）
- 管理界面是内嵌的本地网页（`http://127.0.0.1:18765`），只在你打开时占用浏览器；关掉页面后监控继续在后台运行
- 不做自动购买、自动登录、验证码处理；遇到限流会退避，不换 IP 绕过

> 前身仓库名为 ClipQuery，原 README 只有两行描述，已替换为本项目。

## 快速开始（Windows）

1. 运行 `build.ps1`（或在 Linux/macOS 上运行 `./build.sh`）得到 `dist\xmonitor.exe`
2. 把 `xmonitor.exe` 放到任意文件夹，双击运行。浏览器会自动打开管理界面，托盘里出现图标
3. **设置 → 推送目标**：填入 Server酱³ 的 SendKey（[sc3.ft07.com](https://sc3.ft07.com/) 获取，`sctp` 开头），点“测试推送”
4. **任务 → 新建任务**：按 4 步向导填写，右侧可以“试检索”预览实际会抓到什么
5. **设置 → 系统**：打开“登录 Windows 时自动在后台启动”

数据都在 EXE 旁边的 `data\` 目录（数据库、日志、备份），整个文件夹可直接拷走。SendKey 用 Windows DPAPI 加密，只有当前 Windows 用户能解密；换电脑后需要重新录入。

### 命令行

```
xmonitor run [--data-dir DIR] [--listen 127.0.0.1:18765] [--background] [--no-supervise] [--no-tray]
xmonitor doctor      # 检查数据库、Yahoo 连通性、RSSHub、SendKey 格式
xmonitor backup      # 在线一致性备份（VACUUM INTO，不直接复制正在写入的 WAL）
xmonitor autostart on|off
xmonitor version
```

EXE 用 `-H windowsgui` 构建，没有黑色控制台窗口；从终端运行子命令时会把输出接回当前终端。

## 功能一览

| 模块 | 说明 |
|---|---|
| 任务 | 账号（多个按 OR）/ 关键词（包含任一、必须全部、排除）/ 账号+关键词 / 高级原始查询；**没有有效账号或正向关键词的任务会被拒绝** |
| 时间筛选 | 按帖子 `created_at` 过滤：不限 / 最近 N 分钟·小时·天 / 固定区间；与执行频率相互独立 |
| 执行频率 | 每 N 秒/分钟/小时（最少 5 秒，可手动填写）；可选每日生效时段（支持跨午夜）和到期自动停用 |
| 推送 | 开/关、即时或合并摘要、标签、每轮上限（超出自动合并为摘要）、是否推送历史；同一帖子被多个任务命中时，同一目标只推一次并合并标签 |
| 可靠性 | 帖子、匹配、待推送事件**在同一个事务里提交**；重启后恢复未发送的推送；失败有界重试，可手动重发 |
| 增量检索 | 每轮先取最新一页，遇到已知边界 + 重叠窗口才停；预算不足时记录“覆盖缺口”并在后续轮次有界补查，不会虚报完成 |
| 健康监控 | 数据源状态、P50/P95 延迟、退避、负载与预算、推送积压、事件日志；`/healthz`、`/readyz`；连续失败告警 + 恢复通知 + 冷却 |
| 交叉校验 | 账号任务可加 RSSHub：RSSHub 抓到而 Yahoo 没收录的帖子会正常入库/推送，并计为“疑似漏帖” |
| 历史 | 本地消息历史，可按任务/来源/账号/关键词/时间筛选，导出 CSV（Excel 友好）/ JSON |

## 低占用是怎么做到的

开发环境实测（Linux，10 个热门关键词任务、每 30 秒一次，约 3 分钟）：常驻内存（RSS）约 28 MB，Go 堆约 7 MB；CPU 共约 2 秒，主要花在首轮 24 小时回填上，之后每轮只需 1 次请求。Windows 实机数据尚未测量。具体手段：

- **Go + 纯 Go SQLite（modernc）**：无 CGO、无外部进程；单连接写入，`cache_size` 2 MB
- 运行时限制：`GOMAXPROCS=2`、`GOGC=50`、软内存上限 40 MB
- **Windows 效率模式**：进程优先级设为“低于正常”，并开启 Windows 11 的 EcoQoS 节能调度（设置里可关），前台应用始终优先
- 调度器只在下一个任务到期时醒来（最长 30 秒检查一次休眠/时钟跳变），没有忙循环；固定大小的 worker（默认 2 个），不会无限创建协程
- **相同查询自动合并**：多个任务的同一查询共享一次请求；多账号任务拆成独立查询后也能和别的任务共享
- 不下载图片/视频（只存 URL）；HTTP 连接复用、响应体限 4 MB
- 网页在后台标签页时停止轮询；日志 10 MB × 5 份轮转并清理 7 天前的旧文件，运行记录默认保留 30 天

## 默认参数（均为设计建议，可在“设置”里改）

| 参数 | 默认 |
|---|---|
| 任务检索间隔 | 30 秒 |
| Yahoo 请求预算 | 60 次/分钟（超出则排队，不会偷偷改你的任务设置） |
| 全局并发 / HTTP 超时 | 2 / 10 秒 |
| 每轮翻页 / 补查翻页 | 3 页 / 10 页（每页 40 条） |
| 重叠窗口 / 初次回填 | 10 分钟 / 24 小时（历史默认不推送） |
| 深度复查 | 每 15 分钟复查最近 24 小时 |
| RSSHub 周期 | 120 秒（应与实例的 `CACHE_EXPIRE` 匹配） |
| 告警 | 连续 3 次失败，或超过 max(3×周期, 120 秒) 无成功；冷却 30 分钟 |

## 安全

- 管理界面默认只监听 `127.0.0.1`；校验 Host 头（防 DNS 重绑定）、Origin，所有写操作需要每次启动随机生成的 CSRF token
- 监听非本机地址时必须设置环境变量 `XMONITOR_PASSWORD`（HTTP Basic 认证）；更推荐 SSH 隧道
- RSSHub 地址只能由管理员在设置中填写，仅接受 http(s)，拒绝带凭据/查询参数的 URL
- SendKey 加密存储，界面、日志、错误信息里一律遮蔽；Server酱³ 的 API 地址只接受官方 `*.ft07.com` 域名
- 网页正文一律按纯文本转义显示；HTML 备用解析只读取页面内嵌的 JSON，从不执行网页脚本
- CSV 导出会中和以 `= + - @` 开头的单元格，防公式注入

## Linux / 云服务器

```bash
./build.sh
sudo install -m 755 dist/xmonitor-linux-amd64 /opt/xmonitor/xmonitor
```

systemd 示例（`/etc/systemd/system/xmonitor.service`）：

```ini
[Unit]
Description=X monitor
After=network-online.target

[Service]
User=xmonitor
ExecStart=/opt/xmonitor/xmonitor run --data-dir /var/lib/xmonitor --background --no-supervise
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

仍然只监听本机；通过 `ssh -L 18765:127.0.0.1:18765 server` 访问管理界面。Linux 上 SendKey 用 AES-GCM 加密，密钥在 `data/secret.key`（权限 0600）。

## 项目结构

```
cmd/xmonitor/          入口：CLI、守护进程（崩溃自动重启）、日志轮转
internal/query/        任务校验、Yahoo 查询构建、本地二次匹配（NFKC + 大小写归一）
internal/provider/     统一的 Provider 接口、限流器
  yahoo/               JSON 接口 + __NEXT_DATA__ 备用解析，错误分类（限流/拦截/结构异常/网络）
  rsshub/              账号时间线 RSS（只信任真实 X 状态链接）
internal/store/        SQLite 表结构与迁移、原子入库、Outbox、查询与导出
internal/engine/       调度器、增量分页/缺口补查、推送分发、健康检测与告警、试检索
internal/notify/       Server酱³ 客户端（状态码 + 业务码判定、密钥遮蔽）
internal/secret/       DPAPI（Windows）/ AES-GCM（其他）
internal/platform/     优先级与效率模式、开机启动（HKCU Run，无需管理员）、托盘、打开浏览器
internal/web/          JSON API + 内嵌管理界面（原生 HTML/CSS/JS，无构建步骤、无外部依赖）
```

## 验证

`go test ./...` 覆盖：任务校验（含所有“无条件检索”变体）、查询构建与本地匹配、Yahoo 解析与错误分类（429/403/验证页/结构变化不会被当成空结果）、HTML 备用解析、RSSHub 解析与 SSRF 校验、原子入库与多任务去重合并、每轮上限折叠为摘要、规则修改不重推历史、初次回填→增量只需 1 次请求、预算耗尽时记录缺口并在后续轮次补齐、相同查询跨任务共享、新帖经 Outbox 推送到（模拟的）Server酱³、429 后进入退避不再请求。

另外在开发环境里对真实 Yahoo 接口跑过端到端流程，并确认 Server酱³ 真实接口对无效 SendKey 返回的错误被正确识别为认证失败。

**尚未验证**：Windows 实机运行（托盘、DPAPI、开机启动、效率模式都只完成了交叉编译和代码审查）、真实 SendKey 的手机送达、72 小时 / 7 天长稳测试、RSSHub 实例联调。Yahoo 接口是社区逆向的非官方接口，可能随时变化；本程序不承诺无限频率、全量历史或零漏帖。
