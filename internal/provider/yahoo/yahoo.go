// Package yahoo implements the Yahoo! JAPAN realtime search provider.
// The JSON endpoint is a community-documented, unofficial interface; the
// HTML page (__NEXT_DATA__) is used as a fallback. Neither is guaranteed.
package yahoo

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
)

const (
	jsonEndpoint = "https://search.yahoo.co.jp/realtime/api/v1/pagination"
	htmlEndpoint = "https://search.yahoo.co.jp/realtime/search"
)

// Provider fetches Yahoo realtime search results.
type Provider struct {
	Client  *http.Client
	Limiter *provider.Limiter
	// fallback enables parsing the public search page when the JSON
	// endpoint fails structurally (atomic: changed at runtime from settings).
	fallback atomic.Bool

	jsonURL, htmlURL string // overridable for tests
}

// New creates a provider.
func New(c *http.Client, l *provider.Limiter) *Provider {
	p := &Provider{Client: c, Limiter: l, jsonURL: jsonEndpoint, htmlURL: htmlEndpoint}
	p.fallback.Store(true)
	return p
}

// SetHTMLFallback toggles the HTML fallback parser.
func (p *Provider) SetHTMLFallback(on bool) { p.fallback.Store(on) }

// SetEndpoints overrides URLs (tests only).
func (p *Provider) SetEndpoints(jsonURL, htmlURL string) { p.jsonURL, p.htmlURL = jsonURL, htmlURL }

// Name implements provider.Provider.
func (p *Provider) Name() string { return model.SourceYahoo }

// Fetch implements provider.Provider.
func (p *Provider) Fetch(ctx context.Context, r provider.Request) (*provider.Page, error) {
	page, err := p.fetchJSON(ctx, r)
	if err == nil {
		return page, nil
	}
	if p.fallback.Load() && errors.Is(err, provider.ErrStructure) && r.Cursor == "" {
		if hp, herr := p.fetchHTML(ctx, r); herr == nil {
			return hp, nil
		}
	}
	return nil, err
}

func (p *Provider) do(ctx context.Context, u string, accept string) ([]byte, int, time.Duration, error) {
	if p.Limiter != nil {
		if err := p.Limiter.Wait(ctx); err != nil {
			return nil, 0, 0, err
		}
	}
	ctx, cancel := provider.RequestContext(ctx)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, 0, 0, err
	}
	req.Header.Set("User-Agent", provider.UserAgent)
	req.Header.Set("Accept", accept)
	req.Header.Set("Accept-Language", "ja,en;q=0.8")
	start := time.Now()
	resp, err := p.Client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, 0, 0, ctx.Err()
		}
		return nil, 0, time.Since(start), &provider.FetchError{Kind: provider.ErrTransient, Detail: shortErr(err)}
	}
	defer resp.Body.Close()
	body, err := provider.ReadBody(resp.Body)
	lat := time.Since(start)
	if err != nil {
		return nil, resp.StatusCode, lat, &provider.FetchError{Kind: provider.ErrTransient, Status: resp.StatusCode, Detail: shortErr(err)}
	}
	switch {
	case resp.StatusCode == 429:
		return nil, 429, lat, &provider.FetchError{Kind: provider.ErrRateLimited, Status: 429, RetryAfter: provider.ParseRetryAfter(resp.Header.Get("Retry-After"))}
	case resp.StatusCode == 403 || resp.StatusCode == 401:
		return nil, resp.StatusCode, lat, &provider.FetchError{Kind: provider.ErrBlocked, Status: resp.StatusCode, RetryAfter: provider.ParseRetryAfter(resp.Header.Get("Retry-After"))}
	case resp.StatusCode >= 500:
		return nil, resp.StatusCode, lat, &provider.FetchError{Kind: provider.ErrTransient, Status: resp.StatusCode, RetryAfter: provider.ParseRetryAfter(resp.Header.Get("Retry-After"))}
	case resp.StatusCode != 200:
		return nil, resp.StatusCode, lat, &provider.FetchError{Kind: provider.ErrStructure, Status: resp.StatusCode}
	}
	if looksLikeChallenge(body) {
		return nil, resp.StatusCode, lat, &provider.FetchError{Kind: provider.ErrBlocked, Status: resp.StatusCode, Detail: "login/challenge page"}
	}
	return body, resp.StatusCode, lat, nil
}

func shortErr(err error) string {
	s := err.Error()
	if len(s) > 160 {
		s = s[:160]
	}
	return s
}

func looksLikeChallenge(b []byte) bool {
	head := b
	if len(head) > 4096 {
		head = head[:4096]
	}
	l := bytes.ToLower(head)
	return bytes.Contains(l, []byte("captcha")) || bytes.Contains(l, []byte("login.yahoo.co.jp/config/login")) ||
		bytes.Contains(l, []byte("access denied")) || bytes.Contains(l, []byte("unusual traffic"))
}

func (p *Provider) fetchJSON(ctx context.Context, r provider.Request) (*provider.Page, error) {
	limit := r.Limit
	if limit <= 0 || limit > 40 {
		limit = 40
	}
	v := url.Values{}
	v.Set("p", r.Query)
	v.Set("md", "t")
	v.Set("results", strconv.Itoa(limit))
	if r.Cursor != "" {
		v.Set("oldestTweetId", r.Cursor)
	}
	body, status, lat, err := p.do(ctx, p.jsonURL+"?"+v.Encode(), "application/json")
	if err != nil {
		return nil, err
	}
	var doc struct {
		Timeline *timeline `json:"timeline"`
	}
	if err := json.Unmarshal(body, &doc); err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "json: " + shortErr(err)}
	}
	if doc.Timeline == nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "missing timeline"}
	}
	page, err := convert(doc.Timeline)
	if err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: err.Error()}
	}
	page.Meta = provider.Meta{Source: model.SourceYahoo, Via: "json", Status: status, Latency: lat, Bytes: len(body), FetchedAt: time.Now(), TotalHint: doc.Timeline.Head.Total}
	return page, nil
}

func (p *Provider) fetchHTML(ctx context.Context, r provider.Request) (*provider.Page, error) {
	v := url.Values{}
	v.Set("p", r.Query)
	v.Set("md", "t")
	body, status, lat, err := p.do(ctx, p.htmlURL+"?"+v.Encode(), "text/html")
	if err != nil {
		return nil, err
	}
	const marker = `<script id="__NEXT_DATA__" type="application/json">`
	i := bytes.Index(body, []byte(marker))
	if i < 0 {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "no __NEXT_DATA__"}
	}
	rest := body[i+len(marker):]
	j := bytes.Index(rest, []byte("</script>"))
	if j < 0 {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "unterminated __NEXT_DATA__"}
	}
	// The payload is parsed strictly as data; nothing from the page is executed.
	var doc struct {
		Props struct {
			PageProps struct {
				PageData struct {
					Timeline *timeline `json:"timeline"`
				} `json:"pageData"`
			} `json:"pageProps"`
		} `json:"props"`
	}
	if err := json.Unmarshal(rest[:j], &doc); err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "next data: " + shortErr(err)}
	}
	tl := doc.Props.PageProps.PageData.Timeline
	if tl == nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: "next data without timeline"}
	}
	page, err := convert(tl)
	if err != nil {
		return nil, &provider.FetchError{Kind: provider.ErrStructure, Status: status, Detail: err.Error()}
	}
	page.Meta = provider.Meta{Source: model.SourceYahoo, Via: "html", Status: status, Latency: lat, Bytes: len(body), FetchedAt: time.Now(), TotalHint: tl.Head.Total}
	return page, nil
}

type timeline struct {
	Head struct {
		Total    int         `json:"totalResultsAvailable"`
		Returned int         `json:"totalResultsReturned"`
		Oldest   json.Number `json:"oldestTweetId"`
	} `json:"head"`
	Entry []entry `json:"entry"`
}

type entry struct {
	ID              json.Number `json:"id"`
	URL             string      `json:"url"`
	ScreenName      string      `json:"screenName"`
	Name            string      `json:"name"`
	DisplayText     string      `json:"displayText"`
	DisplayTextBody string      `json:"displayTextBody"`
	CreatedAt       int64       `json:"createdAt"`
	InReplyTo       string      `json:"inReplyTo"`
	ProfileImage    string      `json:"profileImage"`
	Hashtags        []any       `json:"hashtags"`
	Media           []struct {
		Type string `json:"type"`
		Item struct {
			MediaURL     string `json:"mediaUrl"`
			ThumbnailURL string `json:"thumbnailImageUrl"`
		} `json:"item"`
	} `json:"media"`
	QuotedTweet *struct {
		ID              json.Number `json:"id"`
		DisplayTextBody string      `json:"displayTextBody"`
		ScreenName      string      `json:"screenName"`
	} `json:"quotedTweet"`
	Urls []struct {
		URL         string `json:"url"`
		ExpandedURL string `json:"expandedUrl"`
	} `json:"urls"`
}

// StripHighlight removes Yahoo's keyword highlight markers ("\tSTART\t" /
// "\tEND\t") and reports whether any were present.
func StripHighlight(s string) (string, bool) {
	if !strings.Contains(s, "\tSTART\t") && !strings.Contains(s, "\tEND\t") {
		return s, false
	}
	s = strings.ReplaceAll(s, "\tSTART\t", "")
	s = strings.ReplaceAll(s, "\tEND\t", "")
	return s, true
}

func convert(tl *timeline) (*provider.Page, error) {
	page := &provider.Page{}
	for _, e := range tl.Entry {
		id := e.ID.String()
		if id == "" || strings.Trim(id, "0123456789") != "" {
			return nil, fmt.Errorf("entry without numeric id")
		}
		if e.ScreenName == "" || e.CreatedAt <= 0 {
			return nil, fmt.Errorf("entry %s missing screenName/createdAt", id)
		}
		text := e.DisplayTextBody
		if text == "" {
			text = e.DisplayText
		}
		text, hl := StripHighlight(text)
		if _, hl2 := StripHighlight(e.DisplayText); hl2 {
			hl = true
		}
		p := model.Post{
			ID:        id,
			Screen:    strings.ToLower(e.ScreenName),
			ScreenRaw: e.ScreenName,
			Name:      e.Name,
			Text:      text,
			URL:       cleanURL(e.URL, e.ScreenName, id),
			CreatedAt: time.Unix(e.CreatedAt, 0).UTC(),
			Avatar:    e.ProfileImage,
			Highlight: hl,
			Kind:      model.KindOriginal,
		}
		if e.InReplyTo != "" {
			p.Kind = model.KindReply
		} else if e.QuotedTweet != nil {
			p.Kind = model.KindQuote
		}
		if e.QuotedTweet != nil {
			q, _ := StripHighlight(e.QuotedTweet.DisplayTextBody)
			p.QuoteText = q
		}
		for _, h := range e.Hashtags {
			switch v := h.(type) {
			case string:
				p.Hashtags = append(p.Hashtags, v)
			case map[string]any:
				if t, ok := v["text"].(string); ok {
					p.Hashtags = append(p.Hashtags, t)
				}
			}
		}
		for _, u := range e.Urls {
			if u.ExpandedURL == "" {
				continue
			}
			if u.URL != "" && strings.Contains(p.Text, u.URL) {
				p.Text = strings.ReplaceAll(p.Text, u.URL, u.ExpandedURL)
			} else if !strings.Contains(p.Text, u.ExpandedURL) {
				p.Text += "\n" + u.ExpandedURL
			}
		}
		for _, m := range e.Media {
			if m.Item.MediaURL == "" && m.Item.ThumbnailURL == "" {
				continue
			}
			p.Media = append(p.Media, model.Media{Type: m.Type, URL: m.Item.MediaURL, Thumb: m.Item.ThumbnailURL})
		}
		page.Posts = append(page.Posts, p)
	}
	if o := tl.Head.Oldest.String(); o != "" {
		page.NextCursor = o
	} else if n := len(page.Posts); n > 0 {
		page.NextCursor = page.Posts[n-1].ID
	}
	return page, nil
}

// cleanURL drops tracking parameters and normalizes to x.com.
func cleanURL(raw, screen, id string) string {
	if u, err := url.Parse(raw); err == nil && (u.Host == "x.com" || u.Host == "twitter.com") {
		return "https://x.com" + u.Path
	}
	return "https://x.com/" + screen + "/status/" + id
}
