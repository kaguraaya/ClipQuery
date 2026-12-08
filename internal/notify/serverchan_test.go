package notify

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func TestEndpoint(t *testing.T) {
	ep, err := Endpoint("sctp12345tABCDEF", "")
	if err != nil || ep != "https://12345.push.ft07.com/send/sctp12345tABCDEF.send" {
		t.Fatalf("%s %v", ep, err)
	}
	if _, err := Endpoint("SCT12345abc", ""); err == nil || !strings.Contains(err.Error(), "Turbo") {
		t.Fatalf("turbo key should be rejected with hint: %v", err)
	}
	if _, err := Endpoint("sctp1t", "https://evil.example.com"); err == nil {
		t.Fatal("non-official host accepted")
	}
	ep, _ = Endpoint("sctp9tX", "https://9.push.ft07.com/")
	if ep != "https://9.push.ft07.com/send/sctp9tX.send" {
		t.Fatal(ep)
	}
}

func TestRedact(t *testing.T) {
	key := "sctp12345tSECRETSECRET"
	s := Redact(`Post "https://12345.push.ft07.com/send/`+key+`.send": dial tcp`, key)
	if strings.Contains(s, "SECRETSECRET") {
		t.Fatalf("key leaked: %s", s)
	}
}

type rt struct{ to *url.URL }

func (r rt) RoundTrip(req *http.Request) (*http.Response, error) {
	req.URL.Scheme, req.URL.Host = r.to.Scheme, r.to.Host
	return http.DefaultTransport.RoundTrip(req)
}

func TestSendClassification(t *testing.T) {
	cases := []struct {
		status int
		body   string
		kind   error
	}{
		{200, `{"code":0,"message":"","data":{}}`, nil},
		{200, `{"code":40001,"message":"bad sendkey"}`, ErrAuth},
		{200, `{"code":40029,"message":"超过当日发送上限"}`, ErrQuota},
		{500, ``, ErrTemporary},
		{429, ``, ErrQuota},
		{200, `garbage`, ErrTemporary},
	}
	for _, c := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Content-Type") == "" || r.Method != http.MethodPost {
				t.Error("expected JSON POST")
			}
			w.WriteHeader(c.status)
			w.Write([]byte(c.body))
		}))
		u, _ := url.Parse(srv.URL)
		cl := &Client{HTTP: &http.Client{Transport: rt{u}}}
		_, err := cl.Send(context.Background(), "sctp1tKEYKEYKEY", "", Message{Title: "t"})
		if c.kind == nil && err != nil || c.kind != nil && !errors.Is(err, c.kind) {
			t.Errorf("status %d body %s: got %v want %v", c.status, c.body, err, c.kind)
		}
		srv.Close()
	}
}
