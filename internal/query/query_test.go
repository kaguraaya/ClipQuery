package query

import (
	"errors"
	"reflect"
	"testing"
	"time"

	"xmonitor/internal/model"
)

func base() *model.Task {
	return &model.Task{Name: "t", IntervalSec: 30, RangeKind: model.RangeRelative, RangeValue: 24, RangeUnit: "h"}
}

func TestValidateRejectsUnconditional(t *testing.T) {
	cases := []struct {
		name  string
		mod   func(*model.Task)
		field string
	}{
		{"blank", func(t *model.Task) {}, "accounts"},
		{"exclude only", func(t *model.Task) { t.NoneWords = []string{"交換"} }, "keywords"},
		{"raw exclude only", func(t *model.Task) { t.RawQuery = "-RT -交換" }, "raw_query"},
		{"raw operators only", func(t *model.Task) { t.RawQuery = "( OR )" }, "raw_query"},
		{"bad account", func(t *model.Task) { t.Accounts = []string{"bad-name!"} }, "accounts"},
		{"interval too small", func(t *model.Task) { t.Accounts = []string{"a"}; t.IntervalSec = 2 }, "interval"},
		{"rsshub without account", func(t *model.Task) { t.AnyWords = []string{"x"}; t.SourceMode = model.ModeRSSHub }, "source_mode"},
		{"notify without targets", func(t *model.Task) { t.Accounts = []string{"a"}; t.NotifyEnabled = true }, "targets"},
		{"fixed end before start", func(t *model.Task) {
			t.Accounts = []string{"a"}
			t.RangeKind = model.RangeFixed
			a, b := time.Now(), time.Now().Add(-time.Hour)
			t.RangeStart, t.RangeEnd = &a, &b
		}, "range"},
	}
	for _, c := range cases {
		tk := base()
		c.mod(tk)
		Clean(tk)
		err := Validate(tk)
		var fe *FieldError
		if !errors.As(err, &fe) || fe.Field != c.field {
			t.Errorf("%s: got %v, want field %s", c.name, err, c.field)
		}
	}
}

func TestValidateAccepts(t *testing.T) {
	for _, mod := range []func(*model.Task){
		func(t *model.Task) { t.Accounts = []string{"@Konpe0217"} },
		func(t *model.Task) { t.AnyWords = []string{"色紙"} },
		func(t *model.Task) { t.Accounts = []string{"konpe0217"}; t.AllWords = []string{"色紙"} },
		func(t *model.Task) { t.RawQuery = "id:konpe0217 (色紙 OR 通販)" },
	} {
		tk := base()
		mod(tk)
		Clean(tk)
		if err := Validate(tk); err != nil {
			t.Errorf("unexpected error: %v (%+v)", err, tk)
		}
	}
}

func TestCleanNormalizesAccounts(t *testing.T) {
	tk := base()
	tk.Accounts = []string{"@Konpe0217, https://x.com/Foo_Bar/status/1", "twitter.com/baz", "@konpe0217"}
	Clean(tk)
	want := []string{"konpe0217", "foo_bar", "baz"}
	if !reflect.DeepEqual(tk.Accounts, want) {
		t.Fatalf("got %v want %v", tk.Accounts, want)
	}
}

func TestYahooQueries(t *testing.T) {
	tk := base()
	tk.Accounts = []string{"b", "a"}
	tk.AllWords = []string{"直筆"}
	tk.AnyWords = []string{"色紙", "BOOTH 通販"}
	got := YahooQueries(tk)
	want := []string{`(id:a OR id:b) 直筆 (色紙 OR "BOOTH 通販")`}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q want %q", got, want)
	}
	tk.Accounts = []string{"z"}
	if got := YahooQueries(tk); got[0] != `id:z 直筆 (色紙 OR "BOOTH 通販")` {
		t.Fatalf("single account: %q", got)
	}
	tk.AllWords, tk.AnyWords = nil, nil
	tk.Accounts = []string{"a1", "a2", "a3", "a4", "a5", "a6", "a7", "a8", "a9", "b1"}
	got = YahooQueries(tk)
	if len(got) != 2 || got[1] != "(id:a9 OR id:b1)" {
		t.Fatalf("batches: %q", got)
	}
	tk2 := base()
	tk2.AnyWords = []string{"色紙"}
	if q := YahooQueries(tk2); len(q) != 1 || q[0] != "色紙" {
		t.Fatalf("keyword only: %q", q)
	}
}

func TestMatcher(t *testing.T) {
	now := time.Now()
	tk := base()
	tk.Accounts = []string{"konpe0217"}
	tk.AnyWords = []string{"色紙", "ＢＯＯＴＨ"} // full-width should match via NFKC
	tk.NoneWords = []string{"交換"}
	Clean(tk)
	m := NewMatcher(tk)
	p := func(screen, text string, age time.Duration) *model.Post {
		return &model.Post{ID: "1", Screen: screen, Text: text, CreatedAt: now.Add(-age), Kind: model.KindOriginal}
	}
	if !m.Match(p("konpe0217", "booth で通販開始", time.Hour), now) {
		t.Error("NFKC/case match failed")
	}
	if m.Match(p("other", "色紙", time.Hour), now) {
		t.Error("wrong account matched")
	}
	if m.Match(p("konpe0217", "色紙 交換 募集", time.Hour), now) {
		t.Error("exclude ignored")
	}
	if m.Match(p("konpe0217", "色紙", 25*time.Hour), now) {
		t.Error("outside time window matched")
	}
	if m.Match(p("konpe0217", "新刊", time.Hour), now) {
		t.Error("no keyword matched")
	}
	tk.Kinds = []string{model.KindOriginal}
	m = NewMatcher(tk)
	r := p("konpe0217", "色紙", time.Hour)
	r.Kind = model.KindReply
	if m.Match(r, now) {
		t.Error("reply matched original-only task")
	}
	r.Kind = model.KindUnknown
	if !m.Match(r, now) {
		t.Error("unknown kind should be kept")
	}
}

func TestInActiveHours(t *testing.T) {
	tk := base()
	tk.ActiveFrom, tk.ActiveTo = "22:00", "06:00"
	at := func(h, m int) time.Time { return time.Date(2026, 1, 1, h, m, 0, 0, time.Local) }
	if !InActiveHours(tk, at(23, 0)) || !InActiveHours(tk, at(5, 59)) || InActiveHours(tk, at(12, 0)) {
		t.Fatal("overnight window wrong")
	}
	tk.ActiveFrom, tk.ActiveTo = "09:00", "18:00"
	if !InActiveHours(tk, at(9, 0)) || InActiveHours(tk, at(18, 0)) {
		t.Fatal("day window wrong")
	}
}
