package engine

import (
	"context"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/secret"
	"xmonitor/internal/store"
)

// A push queued before the process died is delivered after restart, exactly
// once, by a fresh engine on the same database.
func TestOutboxSurvivesRestart(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "x.db")
	ctx := context.Background()
	box, _ := secret.New(dir)

	st, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	key, _ := box.Seal([]byte("sctp123tABCDEFGHIJ"))
	tg := &model.Target{Name: "phone", Enabled: true}
	st.SaveTarget(ctx, tg, key)
	tk := &model.Task{Name: "A", Enabled: true, IntervalSec: 30}
	st.CreateTask(ctx, tk)
	p := model.Post{ID: "42", Screen: "foo", ScreenRaw: "Foo", Text: "色紙", URL: "https://x.com/Foo/status/42", CreatedAt: time.Now(), Kind: model.KindOriginal}
	if _, err := st.Ingest(ctx, store.IngestInput{Source: model.SourceYahoo, Posts: []model.Post{p},
		Matches: []store.PendingMatch{{TaskID: tk.ID, PostID: "42", RuleVersion: 1, Notify: true, Targets: []int64{tg.ID}, Mode: model.PushInstant}}}); err != nil {
		t.Fatal(err)
	}
	st.Close() // "crash": nothing was dispatched

	var pushes int32
	sc := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&pushes, 1)
		w.Write([]byte(`{"code":0,"message":"ok"}`))
	}))
	defer sc.Close()
	st2, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer st2.Close()
	e := New(st2, box, slog.New(slog.NewTextHandler(io.Discard, nil)))
	u, _ := url.Parse(sc.URL)
	e.notifier.HTTP = &http.Client{Transport: rewrite{to: u}}
	e.ctx = ctx
	e.dispatchOnce(ctx)
	e.dispatchOnce(ctx)
	if n := atomic.LoadInt32(&pushes); n != 1 {
		t.Fatalf("pushes after restart: %d, want 1", n)
	}
	if items, _ := st2.ListOutbox(ctx, "sent", 10); len(items) != 1 {
		t.Fatalf("not marked sent: %d", len(items))
	}
}

// Tasks with a damaged config (interval 0) load clamped instead of making
// the scheduler spin or panic.
func TestZeroIntervalClamped(t *testing.T) {
	_, st := newTestEngine(t, newFakeYahoo(1))
	ctx := context.Background()
	tk := &model.Task{Name: "bad", Enabled: true, Accounts: []string{"foo"}}
	st.CreateTask(ctx, tk)
	row, _ := st.GetTask(ctx, tk.ID)
	if row.IntervalSec != model.MinIntervalSec {
		t.Fatalf("interval %d", row.IntervalSec)
	}
}
