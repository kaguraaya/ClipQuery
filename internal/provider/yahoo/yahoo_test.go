package yahoo

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
)

const fixture = `{"timeline":{"head":{"totalResultsAvailable":2,"totalResultsReturned":2},"entry":[
 {"id":"2130272474734657538","url":"https://x.com/Foo/status/2130272474734657538?utm_source=yjrealtime","screenName":"Foo","name":"ふー",
  "displayText":"\tSTART\t色紙\tEND\tの通販 https://t.co/abc","displayTextBody":"\tSTART\t色紙\tEND\tの通販 https://t.co/abc","createdAt":1796731511,"inReplyTo":"",
  "hashtags":[{"text":"色紙","indices":[0,2]}],"urls":[{"url":"https://t.co/abc","expandedUrl":"https://foo.booth.pm/items/1"}],
  "media":[{"type":"image","item":{"mediaUrl":"https://img/1","thumbnailImageUrl":"https://img/1t"}}]},
 {"id":"2130272452131672279","url":"https://x.com/bar/status/2130272452131672279","screenName":"bar","name":"bar",
  "displayTextBody":"reply","createdAt":1796731505,"inReplyTo":"123","quotedTweet":{"id":"9","displayTextBody":"q"}}
]}}`

func TestFetchJSON(t *testing.T) {
	var gotQuery string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotQuery = r.URL.RawQuery
		w.Write([]byte(fixture))
	}))
	defer srv.Close()
	p := New(srv.Client(), nil)
	p.SetEndpoints(srv.URL, srv.URL)
	page, err := p.Fetch(context.Background(), provider.Request{Query: "id:foo 色紙", Cursor: "99"})
	if err != nil {
		t.Fatal(err)
	}
	if gotQuery == "" || !contains(gotQuery, "oldestTweetId=99") || !contains(gotQuery, "md=t") {
		t.Fatalf("query params: %s", gotQuery)
	}
	if len(page.Posts) != 2 {
		t.Fatalf("posts: %d", len(page.Posts))
	}
	a := page.Posts[0]
	if a.Text != "色紙の通販 https://foo.booth.pm/items/1" || !a.Highlight {
		t.Errorf("text/highlight: %q %v", a.Text, a.Highlight)
	}
	if a.Screen != "foo" || a.URL != "https://x.com/Foo/status/2130272474734657538" || a.ID != "2130272474734657538" {
		t.Errorf("fields: %+v", a)
	}
	if len(a.Media) != 1 || len(a.Hashtags) != 1 || a.Kind != model.KindOriginal {
		t.Errorf("media/tags/kind: %+v", a)
	}
	if page.Posts[1].Kind != model.KindReply || page.Posts[1].QuoteText != "q" {
		t.Errorf("reply kind: %+v", page.Posts[1])
	}
	if page.NextCursor != "2130272452131672279" {
		t.Errorf("cursor: %s", page.NextCursor)
	}
}

func TestErrorsAreNotEmptyResults(t *testing.T) {
	cases := []struct {
		status int
		body   string
		hdr    map[string]string
		kind   error
	}{
		{429, "", map[string]string{"Retry-After": "120"}, provider.ErrRateLimited},
		{403, "", nil, provider.ErrBlocked},
		{200, "<html>captcha required</html>", nil, provider.ErrBlocked},
		{200, `{"foo":1}`, nil, provider.ErrStructure},
		{200, `not json`, nil, provider.ErrStructure},
		{503, "", nil, provider.ErrTransient},
	}
	for _, c := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			for k, v := range c.hdr {
				w.Header().Set(k, v)
			}
			w.WriteHeader(c.status)
			w.Write([]byte(c.body))
		}))
		p := New(srv.Client(), nil)
		p.SetHTMLFallback(false)
		p.SetEndpoints(srv.URL, srv.URL)
		_, err := p.Fetch(context.Background(), provider.Request{Query: "x"})
		if !errors.Is(err, c.kind) {
			t.Errorf("status %d body %q: got %v want %v", c.status, c.body, err, c.kind)
		}
		var fe *provider.FetchError
		if c.status == 429 && (!errors.As(err, &fe) || fe.RetryAfter.Seconds() != 120) {
			t.Errorf("retry-after not parsed: %v", err)
		}
		srv.Close()
	}
}

func TestHTMLFallback(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/json", func(w http.ResponseWriter, r *http.Request) { w.Write([]byte(`{"unexpected":true}`)) })
	mux.HandleFunc("/html", func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`<html><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"pageData":` + fixture + `}}}</script></html>`))
	})
	srv := httptest.NewServer(mux)
	defer srv.Close()
	p := New(srv.Client(), nil)
	p.SetEndpoints(srv.URL+"/json", srv.URL+"/html")
	page, err := p.Fetch(context.Background(), provider.Request{Query: "x"})
	if err != nil || len(page.Posts) != 2 || page.Meta.Via != "html" {
		t.Fatalf("fallback: %v %+v", err, page)
	}
}

func contains(s, sub string) bool {
	return len(s) >= len(sub) && (func() bool {
		for i := 0; i+len(sub) <= len(s); i++ {
			if s[i:i+len(sub)] == sub {
				return true
			}
		}
		return false
	})()
}

// Waiting for the request budget longer than the per-request timeout must
// not turn into a timeout error: the timeout starts after the limiter.
func TestBudgetWaitIsNotATimeout(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"timeline":{"head":{},"entry":[]}}`))
	}))
	defer srv.Close()
	lim := provider.NewLimiter(600) // one token per 100 ms once drained
	for lim.Available() {
		lim.Wait(context.Background())
	}
	p := New(srv.Client(), lim)
	p.SetEndpoints(srv.URL, srv.URL)
	ctx := provider.WithRequestTimeout(context.Background(), 30*time.Millisecond)
	for i := 0; i < 3; i++ { // each waits ~100 ms for a token, > 30 ms timeout
		if _, err := p.Fetch(ctx, provider.Request{Query: "x", Limit: 40}); err != nil {
			t.Fatalf("fetch %d: %v", i, err)
		}
	}
}
