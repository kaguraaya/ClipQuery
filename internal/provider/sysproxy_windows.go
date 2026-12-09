//go:build windows

package provider

import "golang.org/x/sys/windows/registry"

// readSystemProxy reads the per-user "system proxy" that tools such as
// Clash or v2rayN set (Settings → Network → Proxy → manual proxy).
// PAC scripts (AutoConfigURL) are not evaluated.
func readSystemProxy() (server, override string, ok bool) {
	k, err := registry.OpenKey(registry.CURRENT_USER, `Software\Microsoft\Windows\CurrentVersion\Internet Settings`, registry.QUERY_VALUE)
	if err != nil {
		return "", "", false
	}
	defer k.Close()
	if en, _, err := k.GetIntegerValue("ProxyEnable"); err != nil || en == 0 {
		return "", "", false
	}
	server, _, err = k.GetStringValue("ProxyServer")
	if err != nil || server == "" {
		return "", "", false
	}
	override, _, _ = k.GetStringValue("ProxyOverride")
	return server, override, true
}
