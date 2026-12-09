package provider

import (
	"fmt"
	"net"
	"net/http"
	"net/url"
	"path"
	"strings"
	"sync"
	"time"
)

// Proxy modes (settings).
const (
	ProxySystem = "system" // Windows "system proxy" (Clash, v2rayN …), else env vars
	ProxyNone   = "none"
	ProxyManual = "manual"
)

var proxyState struct {
	sync.Mutex
	mode   string
	manual *url.URL

	sysAt     time.Time
	sysURL    *url.URL
	sysBypass []string
}

func init() { proxyState.mode = ProxySystem }

// ParseProxyURL validates a manual proxy address such as
// http://127.0.0.1:7890 or socks5://127.0.0.1:1080 (scheme optional).
func ParseProxyURL(raw string) (*url.URL, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil, fmt.Errorf("请填写代理地址，例如 http://127.0.0.1:7890")
	}
	if !strings.Contains(raw, "://") {
		raw = "http://" + raw
	}
	u, err := url.Parse(raw)
	if err != nil || u.Host == "" || u.Port() == "" || (u.Path != "" && u.Path != "/") || u.RawQuery != "" {
		return nil, fmt.Errorf("代理地址格式应为 http://主机:端口 或 socks5://主机:端口")
	}
	switch u.Scheme {
	case "http", "https", "socks5", "socks5h":
	default:
		return nil, fmt.Errorf("只支持 http、https、socks5 代理")
	}
	u.Path = ""
	return u, nil
}

// SetProxy applies the proxy setting to every client built by NewHTTPClient.
func SetProxy(mode, manual string) error {
	var mu *url.URL
	switch mode {
	case "", ProxySystem:
		mode = ProxySystem
	case ProxyNone:
	case ProxyManual:
		u, err := ParseProxyURL(manual)
		if err != nil {
			return err
		}
		mu = u
	default:
		return fmt.Errorf("未知的代理模式")
	}
	proxyState.Lock()
	proxyState.mode, proxyState.manual = mode, mu
	proxyState.sysAt = time.Time{}
	proxyState.Unlock()
	return nil
}

// proxyFor picks the proxy for one request.
func proxyFor(req *http.Request) (*url.URL, error) {
	host := req.URL.Hostname()
	if alwaysDirect(host) {
		return nil, nil
	}
	proxyState.Lock()
	mode, manual := proxyState.mode, proxyState.manual
	proxyState.Unlock()
	switch mode {
	case ProxyNone:
		return nil, nil
	case ProxyManual:
		return manual, nil
	}
	// System: explicit environment variables win, then the OS setting.
	if u, err := http.ProxyFromEnvironment(req); u != nil || err != nil {
		return u, err
	}
	u, bypass := systemProxyCached()
	if u == nil || bypassed(host, bypass) {
		return nil, nil
	}
	return u, nil
}

// EffectiveProxy describes what a request to host would use (for the UI).
func EffectiveProxy(host string) string {
	req, _ := http.NewRequest(http.MethodGet, "https://"+host+"/", nil)
	u, err := proxyFor(req)
	if err != nil {
		return "代理配置错误: " + err.Error()
	}
	if u == nil {
		return "直连"
	}
	return u.Redacted()
}

func systemProxyCached() (*url.URL, []string) {
	proxyState.Lock()
	defer proxyState.Unlock()
	if time.Since(proxyState.sysAt) > 30*time.Second {
		server, override, ok := readSystemProxy()
		proxyState.sysURL, proxyState.sysBypass = nil, nil
		if ok {
			proxyState.sysURL = parseWinProxyServer(server)
			proxyState.sysBypass = splitOverride(override)
		}
		proxyState.sysAt = time.Now()
	}
	return proxyState.sysURL, proxyState.sysBypass
}

// parseWinProxyServer understands the Internet Settings ProxyServer value:
// "127.0.0.1:7890", "http://127.0.0.1:7890" or
// "http=127.0.0.1:7890;https=127.0.0.1:7890;socks=127.0.0.1:7891".
func parseWinProxyServer(s string) *url.URL {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil
	}
	if strings.Contains(s, "=") {
		per := map[string]string{}
		for _, part := range strings.Split(s, ";") {
			k, v, ok := strings.Cut(strings.TrimSpace(part), "=")
			if ok && v != "" {
				per[strings.ToLower(k)] = strings.TrimSpace(v)
			}
		}
		switch {
		case per["https"] != "":
			s = per["https"]
		case per["http"] != "":
			s = per["http"]
		case per["socks"] != "":
			s = "socks5://" + strings.TrimPrefix(per["socks"], "socks://")
		default:
			return nil
		}
	}
	u, err := ParseProxyURL(s)
	if err != nil {
		return nil
	}
	return u
}

func splitOverride(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ";") {
		if p = strings.ToLower(strings.TrimSpace(p)); p != "" {
			out = append(out, p)
		}
	}
	return out
}

func bypassed(host string, rules []string) bool {
	host = strings.ToLower(host)
	for _, r := range rules {
		if r == "<local>" {
			if !strings.Contains(host, ".") {
				return true
			}
			continue
		}
		if ok, _ := path.Match(r, host); ok || r == host {
			return true
		}
	}
	return false
}

// alwaysDirect keeps local services (e.g. a self-hosted RSSHub) off proxies.
func alwaysDirect(host string) bool {
	if isLocalName(host) {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && (ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast())
}
