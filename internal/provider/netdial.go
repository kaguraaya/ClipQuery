package provider

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"sort"
	"strings"
	"sync"
	"time"
)

// Resilient connections.
//
// Some home networks occasionally answer DNS queries for foreign sites with
// wrong addresses (ISP hijacking or DNS pollution). The connection then
// times out ("dial tcp <wrong ip>:443: i/o timeout") even though the site is
// up. When the address the system resolver returned cannot be reached in
// time, the dialer also tries
//   1. addresses that recently served a successful HTTPS response for that
//      host (remembered across restarts), and
//   2. addresses from DNS-over-HTTPS resolvers.
// Every request is still HTTPS with full certificate verification against
// the original host name, so an alternative address can only be used if it
// really is that site.

// Net is the process-wide dialer shared by all HTTP clients.
var Net = newResilientDialer()

const (
	headStart     = 2500 * time.Millisecond // primary attempt runs alone this long
	attemptTO     = 3 * time.Second         // per fallback address
	maxFallback   = 4                       // fallback addresses tried per dial
	goodTTL       = 7 * 24 * time.Hour      // how long a verified address is remembered
	maxGoodPerKey = 4
	dohTTL        = 10 * time.Minute
)

// DoHEndpoints are JSON DNS-over-HTTPS resolvers, queried in parallel. Host
// names (not IPs) so they work behind proxies that refuse bare-IP HTTPS.
var DoHEndpoints = []string{
	"https://dns.alidns.com/resolve",
	"https://doh.pub/resolve",
	"https://dns.google/resolve",
	"https://cloudflare-dns.com/dns-query",
}

// FallbackEvent describes a dial that only succeeded through a fallback.
type FallbackEvent struct {
	Host      string
	SystemIPs []string // what the system resolver returned (may be empty)
	SystemErr string
	UsedIP    string
	Source    string // "cache" or "doh"
}

type goodIP struct {
	IP   string    `json:"ip"`
	Seen time.Time `json:"seen"`
}

type dohEntry struct {
	ips []string
	at  time.Time
}

type resilientDialer struct {
	base *net.Dialer

	// Replaceable for tests.
	primary   func(ctx context.Context, network, addr string) (net.Conn, error)
	usable    func(ip string) bool
	sysLookup func(ctx context.Context, host string) ([]string, error)
	dohLookup func(ctx context.Context, host string) ([]string, error)

	mu   sync.Mutex
	good map[string][]goodIP
	doh  map[string]dohEntry

	// OnFallback is called (without locks held) after a fallback succeeded.
	OnFallback func(FallbackEvent)
}

func newResilientDialer() *resilientDialer {
	d := &resilientDialer{
		base: &net.Dialer{Timeout: 8 * time.Second, KeepAlive: 30 * time.Second},
		good: map[string][]goodIP{},
		doh:  map[string]dohEntry{},
	}
	d.sysLookup = func(ctx context.Context, host string) ([]string, error) {
		addrs, err := net.DefaultResolver.LookupIPAddr(ctx, host)
		out := make([]string, 0, len(addrs))
		for _, a := range addrs {
			out = append(out, a.IP.String())
		}
		return out, err
	}
	d.dohLookup = d.queryDoH
	d.primary = d.base.DialContext
	d.usable = usableIP
	return d
}

type dialResult struct {
	fallback bool
	c        net.Conn
	err      error
	ip       string
	source   string
	sysIPs   []string
	sysErr   string
}

// DialContext dials addr, falling back to verified/DoH addresses when the
// system's answer cannot be reached.
func (d *resilientDialer) DialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	if err != nil || net.ParseIP(host) != nil || isLocalName(host) {
		return d.base.DialContext(ctx, network, addr)
	}
	ch := make(chan dialResult, 2)
	pctx, pcancel := context.WithCancel(ctx)
	fctx, fcancel := context.WithCancel(ctx)
	defer fcancel()

	go func() {
		c, err := d.primary(pctx, network, addr)
		ch <- dialResult{c: c, err: err}
	}()

	pending := 1
	var primaryErr error
	timer := time.NewTimer(headStart)
	defer timer.Stop()
	select {
	case r := <-ch:
		pending--
		if r.err == nil {
			pcancel()
			return r.c, nil
		}
		primaryErr = r.err
	case <-timer.C:
	case <-ctx.Done():
		pcancel()
		go drain(ch, pending)
		return nil, ctx.Err()
	}
	if ctx.Err() != nil {
		pcancel()
		return nil, primaryErr
	}

	pending++
	go func() {
		sysIPs, sysErr := d.sysLookup(fctx, host)
		r := d.fallback(fctx, network, host, port, sysIPs)
		r.fallback, r.sysIPs = true, sysIPs
		if sysErr != nil {
			r.sysErr = sysErr.Error()
		}
		ch <- r
	}()

	var fbErr error
	for pending > 0 {
		r := <-ch
		pending--
		if r.err == nil {
			pcancel()
			fcancel()
			go drain(ch, pending)
			if r.fallback && d.OnFallback != nil {
				d.OnFallback(FallbackEvent{Host: host, SystemIPs: r.sysIPs, SystemErr: r.sysErr, UsedIP: r.ip, Source: r.source})
			}
			return r.c, nil
		}
		if r.fallback {
			fbErr = r.err
		} else {
			primaryErr = r.err
		}
	}
	pcancel()
	if primaryErr == nil {
		primaryErr = fbErr
	}
	if fbErr != nil && primaryErr != fbErr {
		return nil, fmt.Errorf("%w (备用线路也失败: %v)", primaryErr, fbErr)
	}
	return nil, primaryErr
}

func drain(ch chan dialResult, n int) {
	for ; n > 0; n-- {
		if r := <-ch; r.c != nil {
			r.c.Close()
		}
	}
}

func (d *resilientDialer) fallback(ctx context.Context, network, host, port string, sysIPs []string) dialResult {
	skip := map[string]bool{}
	for _, ip := range sysIPs {
		skip[ip] = true
	}
	type cand struct{ ip, source string }
	var cands []cand
	add := func(ips []string, src string) {
		for _, ip := range ips {
			if !skip[ip] && d.usable(ip) {
				skip[ip] = true
				cands = append(cands, cand{ip, src})
			}
		}
	}
	add(d.goodIPs(host), "cache")
	try := func() (dialResult, bool) {
		for len(cands) > 0 && ctx.Err() == nil {
			c := cands[0]
			cands = cands[1:]
			actx, cancel := context.WithTimeout(ctx, attemptTO)
			conn, err := d.base.DialContext(actx, network, net.JoinHostPort(c.ip, port))
			cancel()
			if err == nil {
				return dialResult{c: conn, ip: c.ip, source: c.source}, true
			}
		}
		return dialResult{}, false
	}
	tried := len(cands)
	if r, ok := try(); ok {
		return r
	}
	if ips, err := d.dohLookup(ctx, host); err == nil {
		add(ips, "doh")
		if len(cands) > maxFallback {
			cands = cands[:maxFallback]
		}
		tried += len(cands)
		if r, ok := try(); ok {
			return r
		}
	}
	if ctx.Err() != nil {
		return dialResult{err: ctx.Err(), source: "fallback"}
	}
	return dialResult{err: fmt.Errorf("尝试了 %d 个备用地址均无法连接", tried), source: "fallback"}
}

// usableIP filters answers that can never be the public site.
func usableIP(s string) bool {
	ip := net.ParseIP(s)
	return ip != nil && !ip.IsUnspecified() && !ip.IsLoopback() && !ip.IsPrivate() && !ip.IsLinkLocalUnicast() && !ip.IsMulticast()
}

func isLocalName(h string) bool {
	h = strings.ToLower(h)
	return h == "localhost" || strings.HasSuffix(h, ".localhost") || !strings.Contains(h, ".")
}

// ---- verified addresses ----

func (d *resilientDialer) goodIPs(host string) []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	var out []string
	for _, g := range d.good[strings.ToLower(host)] {
		if time.Since(g.Seen) < goodTTL {
			out = append(out, g.IP)
		}
	}
	return out
}

// remember records that ip served a verified HTTPS response for host.
func (d *resilientDialer) remember(host, ip string) {
	if !d.usable(ip) {
		return
	}
	host = strings.ToLower(host)
	now := time.Now()
	d.mu.Lock()
	defer d.mu.Unlock()
	list := d.good[host]
	for i := range list {
		if list[i].IP == ip {
			if now.Sub(list[i].Seen) > time.Minute {
				list[i].Seen = now
			}
			return
		}
	}
	list = append(list, goodIP{IP: ip, Seen: now})
	sort.Slice(list, func(i, j int) bool { return list[i].Seen.After(list[j].Seen) })
	if len(list) > maxGoodPerKey {
		list = list[:maxGoodPerKey]
	}
	d.good[host] = list
}

// ExportGood / ImportGood persist verified addresses across restarts.
func (d *resilientDialer) ExportGood() string {
	d.mu.Lock()
	defer d.mu.Unlock()
	b, _ := json.Marshal(d.good)
	return string(b)
}

func (d *resilientDialer) ImportGood(s string) {
	var m map[string][]goodIP
	if s == "" || json.Unmarshal([]byte(s), &m) != nil {
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	for h, list := range m {
		var keep []goodIP
		for _, g := range list {
			if usableIP(g.IP) && time.Since(g.Seen) < goodTTL {
				keep = append(keep, g)
			}
		}
		if len(keep) > maxGoodPerKey {
			keep = keep[:maxGoodPerKey]
		}
		if len(keep) > 0 {
			d.good[strings.ToLower(h)] = keep
		}
	}
}

// ---- DNS over HTTPS ----

var dohClient = &http.Client{
	Timeout: 4 * time.Second,
	Transport: &http.Transport{
		Proxy:               nil, // resolvers are reached directly
		DialContext:         (&net.Dialer{Timeout: 3 * time.Second}).DialContext,
		TLSHandshakeTimeout: 3 * time.Second,
		MaxIdleConns:        2,
		IdleConnTimeout:     30 * time.Second,
	},
}

func (d *resilientDialer) queryDoH(ctx context.Context, host string) ([]string, error) {
	host = strings.ToLower(host)
	d.mu.Lock()
	if e, ok := d.doh[host]; ok && time.Since(e.at) < dohTTL {
		d.mu.Unlock()
		return e.ips, nil
	}
	d.mu.Unlock()

	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	type res struct {
		ips []string
		err error
	}
	ch := make(chan res, len(DoHEndpoints))
	for _, ep := range DoHEndpoints {
		go func(ep string) {
			ips, err := dohQuery(ctx, ep, host)
			ch <- res{ips, err}
		}(ep)
	}
	seen := map[string]bool{}
	var ips []string
	var lastErr error
	got := 0
	for range DoHEndpoints {
		r := <-ch
		if r.err != nil {
			lastErr = r.err
			continue
		}
		got++
		for _, ip := range r.ips {
			if !seen[ip] && usableIP(ip) {
				seen[ip] = true
				ips = append(ips, ip)
			}
		}
		if got >= 2 && len(ips) > 0 { // two independent answers are enough
			break
		}
	}
	if len(ips) == 0 {
		if lastErr == nil {
			lastErr = errors.New("DoH 没有返回地址")
		}
		return nil, lastErr
	}
	d.mu.Lock()
	d.doh[host] = dohEntry{ips: ips, at: time.Now()}
	d.mu.Unlock()
	return ips, nil
}

func dohQuery(ctx context.Context, endpoint, host string) ([]string, error) {
	u := endpoint + "?name=" + url.QueryEscape(host) + "&type=A"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/dns-json")
	resp, err := dohClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("DoH %s: HTTP %d", endpoint, resp.StatusCode)
	}
	var out struct {
		Status int `json:"Status"`
		Answer []struct {
			Type int    `json:"type"`
			Data string `json:"data"`
		} `json:"Answer"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&out); err != nil {
		return nil, err
	}
	var ips []string
	for _, a := range out.Answer {
		if a.Type == 1 && net.ParseIP(a.Data) != nil {
			ips = append(ips, a.Data)
		}
	}
	return ips, nil
}

// ---- recording verified addresses ----

// verifyingTransport remembers which address served a successful HTTPS
// response for each host (only for direct, non-proxied connections).
type verifyingTransport struct {
	rt    http.RoundTripper
	proxy func(*http.Request) (*url.URL, error)
}

func (t *verifyingTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.URL.Scheme != "https" {
		return t.rt.RoundTrip(req)
	}
	if p, _ := t.proxy(req); p != nil {
		return t.rt.RoundTrip(req)
	}
	var remote string
	trace := &httptrace.ClientTrace{GotConn: func(i httptrace.GotConnInfo) {
		if a, ok := i.Conn.RemoteAddr().(*net.TCPAddr); ok {
			remote = a.IP.String()
		}
	}}
	resp, err := t.rt.RoundTrip(req.WithContext(httptrace.WithClientTrace(req.Context(), trace)))
	if err == nil && remote != "" {
		Net.remember(req.URL.Hostname(), remote)
	}
	return resp, err
}

func (t *verifyingTransport) CloseIdleConnections() {
	if c, ok := t.rt.(interface{ CloseIdleConnections() }); ok {
		c.CloseIdleConnections()
	}
}
