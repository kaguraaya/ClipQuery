// Package rsshub implements an optional account-timeline provider backed by a
// self-hosted (or administrator-configured) RSSHub instance. It is only used
// for accounts and never blocks the Yahoo pipeline.
package rsshub

import (
	"context"
	"encoding/xml"
	"html"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
)

// Provider fetches /twitter/user/<name> feeds.
type Provider struct {
	Client  *http.Client
	Limiter *provider.Limiter
	mu      sync.RWMutex
	base    string // admin configured, e.g. http://127.0.0.1:1200
}

// SetBase sets the instance URL (validated by the caller).
func (p *Provider) SetBase(u string) { p.mu.Lock(); p.base = u; p.mu.Unlock() }

// Base returns the instance URL.
func (p *Provider) Base() string { p.mu.RLock(); defer p.mu.RUnlock(); return p.base }

// Name implements provider.Provider.
func (p *Provider) Name() string { return model.SourceRSSHub }

var (
	statusRe = regexp.MustCompile(`^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/(\d{5,25})`)
	tagRe    = regexp.MustCompile(`<[^>]*>`)
	brRe     = regexp.MustCompile(`(?i)<br\s*/?>`)
	imgRe    = regexp.MustCompile(`(?i)<img[^>]+src="([^"]+)"`)
)

// ValidateBase checks an administrator-provided base URL (SSRF guard: only
// http/https, no credentials, no query/fragment).
func ValidateBase(raw string) (string, error) {
	raw = strings.TrimRight(strings.TrimSpace(raw), "/")
	if raw == "" {
		return "", nil
	}
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", &provider.FetchError{Kind: provider.ErrConfig, Detail: "RSSHub 地址必须是 http(s)://host[:port][/path]"}
	}
	return raw, nil
}

type rss struct {
	Channel struct {
		Items []struct {
			Title       string `xml:"title"`
			Link        string `xml:"link"`
			GUID        string `xml:"guid"`
			PubDate     string `xml:"pubDate"`
			Description string `xml:"description"`
			Author      string `xml:"author"`
		} `xml:"item"`
	} `xml:"channel"`
}

// Fetch implements provider.Provider. Query must be an account name.
func (p *Provider) Fetch(ctx context.Context, r provider.Request) (*provider.Page, error) {
	base := p.Base()
	if base == "" {
		return nil, &provider.FetchError{Kind: provider.ErrConfig, Detail: "未配置 RSSHub 地址"}
	}
	if p.Limiter != nil {
		if err := p.Limiter.Wait(ctx); err != nil {
			return nil, err
		}
	}
	ctx, cancel := provider.RequestContext(ctx)
	defer cancel()
	u := base + "/twitter/user/" + url.PathEscape(r.Query)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", "xmonitor/1.0")
	req.Header.Set("Accept", "application/rss+xml, application/xml, text/xml")
	start := time.Now()
	resp, err := p.Client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, &provider.FetchError{Kind: provider.ErrTransient, Detail: "RSSHub 无法连接"}
	}
	defer resp.Body.Close()
	body, err := provider.ReadBody(resp.Body)
	lat := time.Since(start)
	if err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrTransient, Status: resp.StatusCode}
	}
	switch {
	case resp.StatusCode == 429:
		return nil, &provider.FetchError{Kind: provider.ErrRateLimited, Status: 429, RetryAfter: provider.ParseRetryAfter(resp.Header.Get("Retry-After"))}
	case resp.StatusCode == 403:
		return nil, &provider.FetchError{Kind: provider.ErrBlocked, Status: 403}
	case resp.StatusCode >= 500:
		return nil, &provider.FetchError{Kind: provider.ErrTransient, Status: resp.StatusCode}
	case resp.StatusCode != 200:
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: resp.StatusCode}
	}
	var doc rss
	if err := xml.Unmarshal(body, &doc); err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: 200, Detail: "rss parse"}
	}
	page := &provider.Page{Meta: provider.Meta{Source: model.SourceRSSHub, Via: "rss", Status: 200, Latency: lat, Bytes: len(body), FetchedAt: time.Now()}}
	if exp := resp.Header.Get("Expires"); exp != "" {
		if t, err := http.ParseTime(exp); err == nil {
			page.Meta.FreshUntil = t
		}
	}
	for _, it := range doc.Channel.Items {
		link := strings.TrimSpace(it.Link)
		m := statusRe.FindStringSubmatch(link)
		if m == nil {
			m = statusRe.FindStringSubmatch(strings.TrimSpace(it.GUID))
		}
		if m == nil {
			continue // only trust items that carry a real X status link
		}
		screen, id := m[1], m[2]
		desc := it.Description
		post := model.Post{
			ID:        id,
			Screen:    strings.ToLower(screen),
			ScreenRaw: screen,
			Name:      strings.TrimSpace(it.Author),
			Text:      htmlToText(desc),
			URL:       "https://x.com/" + screen + "/status/" + id,
			Kind:      model.KindUnknown,
		}
		if post.Text == "" {
			post.Text = strings.TrimSpace(html.UnescapeString(it.Title))
		}
		if t, err := parseDate(it.PubDate); err == nil {
			post.CreatedAt = t.UTC()
		} else {
			post.CreatedAt = snowflakeTime(id)
		}
		title := strings.TrimSpace(it.Title)
		switch {
		case strings.HasPrefix(title, "RT "):
			post.Kind = model.KindRepost
		case strings.HasPrefix(title, "Re "):
			post.Kind = model.KindReply
		}
		if !strings.EqualFold(screen, r.Query) && post.Kind == model.KindUnknown {
			post.Kind = model.KindRepost
		}
		for _, im := range imgRe.FindAllStringSubmatch(desc, 4) {
			post.Media = append(post.Media, model.Media{Type: "image", URL: html.UnescapeString(im[1])})
		}
		page.Posts = append(page.Posts, post)
	}
	return page, nil
}

func htmlToText(s string) string {
	s = brRe.ReplaceAllString(s, "\n")
	s = tagRe.ReplaceAllString(s, "")
	s = html.UnescapeString(s)
	return strings.TrimSpace(s)
}

func parseDate(s string) (time.Time, error) {
	s = strings.TrimSpace(s)
	for _, layout := range []string{time.RFC1123Z, time.RFC1123, time.RFC3339, "Mon, 2 Jan 2006 15:04:05 MST", "Mon, 2 Jan 2006 15:04:05 -0700"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t, nil
		}
	}
	return time.Time{}, &provider.FetchError{Kind: provider.ErrStructure, Detail: "bad pubDate"}
}

// snowflakeTime derives creation time from an X status id.
func snowflakeTime(id string) time.Time {
	var n uint64
	for _, c := range id {
		n = n*10 + uint64(c-'0')
	}
	ms := int64(n>>22) + 1288834974657
	return time.UnixMilli(ms).UTC()
}
