// Package provider defines the source-independent fetch contract.
package provider

import (
	"context"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"xmonitor/internal/model"
)

// Request is a single page request.
type Request struct {
	Query  string
	Cursor string // opaque; empty = newest page
	Limit  int
}

// Page is one fetched page.
type Page struct {
	Posts      []model.Post
	NextCursor string
	Meta       Meta
}

// Meta describes how the fetch went.
type Meta struct {
	Source     string
	Via        string // e.g. "json", "html", "rss"
	Status     int
	Latency    time.Duration
	TotalHint  int
	Bytes      int
	FetchedAt  time.Time
	FreshUntil time.Time // for cached upstreams
}

// Provider fetches pages from one upstream.
type Provider interface {
	Name() string
	Fetch(ctx context.Context, r Request) (*Page, error)
}

// Error categories. Login pages, challenge pages, 403/429 and structural
// changes are never treated as an empty result.
var (
	ErrRateLimited = errors.New("rate limited")
	ErrBlocked     = errors.New("blocked or challenge page")
	ErrStructure   = errors.New("unexpected response structure")
	ErrTransient   = errors.New("transient network error")
	ErrConfig      = errors.New("configuration error")
)

// FetchError wraps a categorized error with details.
type FetchError struct {
	Kind       error
	Status     int
	RetryAfter time.Duration
	Detail     string
}

func (e *FetchError) Error() string {
	s := e.Kind.Error()
	if e.Status != 0 {
		s += fmt.Sprintf(" (HTTP %d)", e.Status)
	}
	if e.Detail != "" {
		s += ": " + e.Detail
	}
	return s
}

func (e *FetchError) Unwrap() error { return e.Kind }

// ParseRetryAfter reads a Retry-After header (seconds or HTTP date).
func ParseRetryAfter(h string) time.Duration {
	h = strings.TrimSpace(h)
	if h == "" {
		return 0
	}
	if n, err := strconv.Atoi(h); err == nil && n >= 0 {
		return time.Duration(n) * time.Second
	}
	if t, err := http.ParseTime(h); err == nil {
		if d := time.Until(t); d > 0 {
			return d
		}
	}
	return 0
}

// UserAgent is a generic browser-like UA; no personal details are sent.
const UserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

// MaxBody limits how much of any response is read.
const MaxBody = 4 << 20

// NewHTTPClient builds a small shared client with connection reuse.
func NewHTTPClient(timeout time.Duration) *http.Client {
	tr := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           (&net.Dialer{Timeout: 8 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		MaxIdleConns:          8,
		MaxIdleConnsPerHost:   2,
		MaxConnsPerHost:       4,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   8 * time.Second,
		ExpectContinueTimeout: time.Second,
		ForceAttemptHTTP2:     true,
	}
	return &http.Client{Timeout: timeout, Transport: tr}
}

// ReadBody reads at most MaxBody bytes.
func ReadBody(r io.Reader) ([]byte, error) {
	b, err := io.ReadAll(io.LimitReader(r, MaxBody+1))
	if err != nil {
		return nil, err
	}
	if len(b) > MaxBody {
		return nil, &FetchError{Kind: ErrStructure, Detail: "response too large"}
	}
	return b, nil
}

type timeoutKey struct{}

// WithRequestTimeout records the timeout for each upstream request made with
// ctx. It is applied by RequestContext *after* the rate limiter has granted
// a token, so time spent queuing for the budget is never mistaken for an
// upstream timeout.
func WithRequestTimeout(ctx context.Context, d time.Duration) context.Context {
	return context.WithValue(ctx, timeoutKey{}, d)
}

// RequestContext bounds one request by the timeout set with
// WithRequestTimeout (no-op when none).
func RequestContext(ctx context.Context) (context.Context, context.CancelFunc) {
	if d, ok := ctx.Value(timeoutKey{}).(time.Duration); ok && d > 0 {
		return context.WithTimeout(ctx, d)
	}
	return ctx, func() {}
}

// Limiter is a simple per-host token bucket expressed in requests/minute.
// When the budget is exhausted callers wait (queue) instead of the user's
// configuration being silently changed.
type Limiter struct {
	mu     sync.Mutex
	perMin float64
	tokens float64
	last   time.Time
}

// NewLimiter creates a limiter; perMin <= 0 disables limiting.
func NewLimiter(perMin int) *Limiter {
	return &Limiter{perMin: float64(perMin), tokens: float64(perMin), last: time.Now()}
}

// SetRate updates the budget.
func (l *Limiter) SetRate(perMin int) {
	l.mu.Lock()
	l.perMin = float64(perMin)
	if l.tokens > l.perMin {
		l.tokens = l.perMin
	}
	l.mu.Unlock()
}

// Wait blocks until a token is available or ctx ends.
// Available reports whether a request could start now without waiting
// (it does not consume a token).
func (l *Limiter) Available() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.perMin <= 0 {
		return true
	}
	t := l.tokens + time.Since(l.last).Minutes()*l.perMin
	return t >= 1
}

func (l *Limiter) Wait(ctx context.Context) error {
	for {
		l.mu.Lock()
		if l.perMin <= 0 {
			l.mu.Unlock()
			return nil
		}
		now := time.Now()
		l.tokens += now.Sub(l.last).Minutes() * l.perMin
		l.last = now
		if l.tokens > l.perMin {
			l.tokens = l.perMin
		}
		if l.tokens >= 1 {
			l.tokens--
			l.mu.Unlock()
			return nil
		}
		need := time.Duration((1 - l.tokens) / l.perMin * float64(time.Minute))
		l.mu.Unlock()
		t := time.NewTimer(need + time.Duration(rand.IntN(200))*time.Millisecond)
		select {
		case <-ctx.Done():
			t.Stop()
			return ctx.Err()
		case <-t.C:
		}
	}
}
