package rsshub

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
)

const feed = `<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>色紙の通販</title><link>https://x.com/Foo/status/2130272474734657538</link><pubDate>Tue, 08 Dec 2026 12:00:00 GMT</pubDate>
<description><![CDATA[色紙の通販<br>開始 <img src="https://pbs.twimg.com/a.jpg">]]></description></item>
<item><title>RT bar: hello</title><link>https://x.com/bar/status/2130272474734657000</link><pubDate>Tue, 08 Dec 2026 11:00:00 GMT</pubDate><description>hello</description></item>
<item><title>not a status</title><link>https://example.com/evil</link><description>x</description></item>
</channel></rss>`

func TestFetch(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/twitter/user/foo" {
			w.WriteHeader(404)
			return
		}
		w.Write([]byte(feed))
	}))
	defer srv.Close()
	p := &Provider{Client: srv.Client()}
	p.SetBase(srv.URL)
	page, err := p.Fetch(context.Background(), provider.Request{Query: "foo"})
	if err != nil {
		t.Fatal(err)
	}
	if len(page.Posts) != 2 {
		t.Fatalf("untrusted links must be skipped: %d", len(page.Posts))
	}
	a := page.Posts[0]
	if a.ID != "2130272474734657538" || a.Screen != "foo" || a.Text != "色紙の通販\n開始" || len(a.Media) != 1 || a.CreatedAt.Hour() != 12 {
		t.Fatalf("%+v", a)
	}
	if page.Posts[1].Kind != model.KindRepost {
		t.Fatalf("RT kind: %s", page.Posts[1].Kind)
	}
}

func TestValidateBase(t *testing.T) {
	for _, bad := range []string{"ftp://x", "http://user:pw@host", "http://h/?a=1", "javascript:alert(1)"} {
		if _, err := ValidateBase(bad); err == nil {
			t.Errorf("accepted %s", bad)
		}
	}
	if u, err := ValidateBase(" http://127.0.0.1:1200/ "); err != nil || u != "http://127.0.0.1:1200" {
		t.Errorf("%s %v", u, err)
	}
}
