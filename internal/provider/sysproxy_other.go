//go:build !windows

package provider

// readSystemProxy: outside Windows the environment variables
// (HTTPS_PROXY / HTTP_PROXY / NO_PROXY) are the system setting.
func readSystemProxy() (server, override string, ok bool) { return "", "", false }
