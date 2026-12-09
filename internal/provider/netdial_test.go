package provider

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func testDialer(t *testing.T) (*resilientDialer, string) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			c.Write([]byte("ok"))
			c.Close()
		}
	}()
	_, port, _ := net.SplitHostPort(ln.Addr().String())
	d := newResilientDialer()
	d.usable = func(ip string) bool { return net.ParseIP(ip) != nil }
	return d, port
}

// The system answer hangs (like a hijacked DNS address); a DoH answer works.
func TestDialFallsBackToDoH(t *testing.T) {
	d, port := testDialer(t)
	d.primary = func(ctx context.Context, _, _ string) (net.Conn, error) { <-ctx.Done(); return nil, ctx.Err() }
	d.sysLookup = func(context.Context, string) ([]string, error) { return []string{"211.104.160.39"}, nil }
	var dohCalls int32
	d.dohLookup = func(context.Context, string) ([]string, error) {
		atomic.AddInt32(&dohCalls, 1)
		return []string{"211.104.160.39", "127.0.0.1"}, nil // the bad one is skipped
	}
	var ev FallbackEvent
	d.OnFallback = func(e FallbackEvent) { ev = e }
	start := time.Now()
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	c, err := d.DialContext(ctx, "tcp", "search.yahoo.co.jp:"+port)
	if err != nil {
		t.Fatal(err)
	}
	c.Close()
	if el := time.Since(start); el < headStart || el > headStart+2*time.Second {
		t.Fatalf("took %v", el)
	}
	if ev.UsedIP != "127.0.0.1" || ev.Source != "doh" || ev.SystemIPs[0] != "211.104.160.39" || ev.Host != "search.yahoo.co.jp" {
		t.Fatalf("event: %+v", ev)
	}
}

// A fast failure (DNS error) starts the fallback immediately; a remembered
// verified address is used before asking DoH.
func TestDialUsesVerifiedAddressFirst(t *testing.T) {
	d, port := testDialer(t)
	d.primary = func(context.Context, string, string) (net.Conn, error) { return nil, errors.New("no such host") }
	d.sysLookup = func(context.Context, string) ([]string, error) { return nil, errors.New("no such host") }
	d.dohLookup = func(context.Context, string) ([]string, error) { t.Fatal("DoH not needed"); return nil, nil }
	d.remember("Search.Yahoo.co.jp", "127.0.0.1")
	var ev FallbackEvent
	d.OnFallback = func(e FallbackEvent) { ev = e }
	start := time.Now()
	c, err := d.DialContext(context.Background(), "tcp", "search.yahoo.co.jp:"+port)
	if err != nil {
		t.Fatal(err)
	}
	c.Close()
	if time.Since(start) > time.Second || ev.Source != "cache" || ev.SystemErr == "" {
		t.Fatalf("event %+v after %v", ev, time.Since(start))
	}
}

// Healthy networks never touch the fallback.
func TestDialPrimaryOK(t *testing.T) {
	d, port := testDialer(t)
	d.sysLookup = func(context.Context, string) ([]string, error) { t.Fatal("fallback used"); return nil, nil }
	d.primary = func(ctx context.Context, n, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, n, "127.0.0.1:"+port)
	}
	c, err := d.DialContext(context.Background(), "tcp", "search.yahoo.co.jp:"+port)
	if err != nil {
		t.Fatal(err)
	}
	c.Close()
}

// Both paths failing keeps the original error (for error classification).
func TestDialAllFail(t *testing.T) {
	d, _ := testDialer(t)
	d.primary = func(context.Context, string, string) (net.Conn, error) {
		return nil, errors.New("dial tcp 211.104.160.39:443: i/o timeout")
	}
	d.sysLookup = func(context.Context, string) ([]string, error) { return []string{"211.104.160.39"}, nil }
	d.dohLookup = func(context.Context, string) ([]string, error) { return nil, errors.New("blocked") }
	_, err := d.DialContext(context.Background(), "tcp", "search.yahoo.co.jp:443")
	if err == nil || !strings.Contains(err.Error(), "i/o timeout") {
		t.Fatalf("err = %v", err)
	}
}

func TestGoodIPsPersist(t *testing.T) {
	d := newResilientDialer()
	d.remember("search.yahoo.co.jp", "124.83.187.124")
	d.remember("search.yahoo.co.jp", "10.0.0.1") // private: ignored
	e := newResilientDialer()
	e.ImportGood(d.ExportGood())
	if got := e.goodIPs("search.yahoo.co.jp"); len(got) != 1 || got[0] != "124.83.187.124" {
		t.Fatalf("got %v", got)
	}
}

func TestVerifyingTransportRemembers(t *testing.T) {
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("x")) }))
	defer srv.Close()
	old := Net
	Net = newResilientDialer()
	Net.usable = func(string) bool { return true }
	defer func() { Net = old }()
	SetProxy(ProxyNone, "")
	defer SetProxy(ProxySystem, "")
	c := &http.Client{Transport: &verifyingTransport{rt: srv.Client().Transport, proxy: proxyFor}}
	resp, err := c.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if got := Net.goodIPs("127.0.0.1"); len(got) != 1 || got[0] != "127.0.0.1" {
		t.Fatalf("remembered %v", got)
	}
}

func TestParseWinProxyServer(t *testing.T) {
	for in, want := range map[string]string{
		"127.0.0.1:7890":                           "http://127.0.0.1:7890",
		"http://127.0.0.1:10809":                   "http://127.0.0.1:10809",
		"http=127.0.0.1:7890;https=127.0.0.1:7891": "http://127.0.0.1:7891",
		"socks=127.0.0.1:1080":                     "socks5://127.0.0.1:1080",
		"ftp=1.2.3.4:21":                           "",
		"":                                         "",
		"garbage":                                  "",
	} {
		u := parseWinProxyServer(in)
		got := ""
		if u != nil {
			got = u.String()
		}
		if got != want {
			t.Errorf("%q -> %q, want %q", in, got, want)
		}
	}
}

func TestProxyModes(t *testing.T) {
	defer SetProxy(ProxySystem, "")
	for _, k := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"} {
		t.Setenv(k, "")
	}
	req := func(u string) *http.Request { r, _ := http.NewRequest("GET", u, nil); return r }
	if err := SetProxy(ProxyManual, "127.0.0.1:7890"); err != nil {
		t.Fatal(err)
	}
	if u, _ := proxyFor(req("https://search.yahoo.co.jp/x")); u == nil || u.String() != "http://127.0.0.1:7890" {
		t.Fatalf("manual: %v", u)
	}
	// Local services stay direct even with a proxy.
	for _, h := range []string{"http://127.0.0.1:1200/x", "http://192.168.1.10:1200/x", "http://localhost:1200/x", "http://nas:1200/x"} {
		if u, _ := proxyFor(req(h)); u != nil {
			t.Fatalf("%s proxied", h)
		}
	}
	SetProxy(ProxyNone, "")
	if u, _ := proxyFor(req("https://search.yahoo.co.jp/x")); u != nil {
		t.Fatal("none mode proxied")
	}
	for _, bad := range []string{"", "ftp://1.2.3.4:21", "127.0.0.1", "http://h:1/path"} {
		if err := SetProxy(ProxyManual, bad); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	if !bypassed("intranet", []string{"<local>"}) || !bypassed("a.corp.example", []string{"*.corp.example"}) || bypassed("search.yahoo.co.jp", []string{"*.corp.example", "<local>"}) {
		t.Fatal("bypass rules")
	}
}
