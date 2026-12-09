package engine

import (
	"context"
	"fmt"
	"strings"
	"sync"
	"time"

	"xmonitor/internal/provider"
)

const netGoodKey = "net_good_ips"

var netWarn struct {
	sync.Mutex
	last map[string]time.Time
}

func (e *Engine) applyNetwork(s Settings) {
	if err := provider.SetProxy(s.ProxyMode, s.ProxyURL); err != nil {
		e.Log.Warn("proxy", "err", err)
		provider.SetProxy(provider.ProxySystem, "")
	}
}

// onNetFallback is called when a connection only worked through the
// fallback path (the system DNS answer was unreachable). One event per host
// per hour so the log stays readable.
func (e *Engine) onNetFallback(ev provider.FallbackEvent) {
	host := strings.ToLower(ev.Host)
	netWarn.Lock()
	if netWarn.last == nil {
		netWarn.last = map[string]time.Time{}
	}
	if time.Since(netWarn.last[host]) < time.Hour {
		netWarn.Unlock()
		return
	}
	netWarn.last[host] = time.Now()
	netWarn.Unlock()

	sys := "解析失败"
	if len(ev.SystemIPs) > 0 {
		sys = "解析为 " + strings.Join(ev.SystemIPs, ", ") + "，但无法连接"
	} else if ev.SystemErr != "" {
		sys = "解析失败（" + ev.SystemErr + "）"
	}
	src := map[string]string{"cache": "此前验证过的地址", "doh": "加密 DNS（DoH）查询到的地址"}[ev.Source]
	msg := fmt.Sprintf("网络：系统 DNS 对 %s %s，可能是 DNS 被劫持或污染；已自动改用%s %s 连接成功（HTTPS 证书校验通过）。如果经常出现，建议把电脑的 DNS 改为 223.5.5.5 / 119.29.29.29，或在“设置 → 采集与频率 → 网络代理”中使用代理。",
		ev.Host, sys, src, ev.UsedIP)
	e.Log.Warn("dns fallback", "host", ev.Host, "system", ev.SystemIPs, "used", ev.UsedIP, "source", ev.Source)
	ctx := e.ctx
	if ctx == nil {
		ctx = context.Background()
	}
	e.Store.AddEvent(ctx, "warn", "network", msg)
}

func (e *Engine) saveNetGood() {
	e.Store.SetSetting(context.Background(), netGoodKey, provider.Net.ExportGood())
}
