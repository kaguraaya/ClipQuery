package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/secret"
	"xmonitor/internal/store"
)

// fakeYahoo serves a synthetic timeline of n posts, one per minute, newest
// first, honouring results/oldestTweetId like the real endpoint.
type fakeYahoo struct {
	mu       sync.Mutex
	posts    []int64 // ids, newest first
	created  map[int64]int64
	requests int32
	status   int
}

func newFakeYahoo(n int) *fakeYahoo {
	f := &fakeYahoo{created: map[int64]int64{}}
	now := time.Now().Unix()
	for i := 0; i < n; i++ {
		id := int64(1_000_000 - i)
		f.posts = append(f.posts, id)
		f.created[id] = now - 60 - int64(i*60)
	}
	return f
}

func (f *fakeYahoo) addNewest(id int64) {
	f.mu.Lock()
	f.posts = append([]int64{id}, f.posts...)
	f.created[id] = time.Now().Unix()
	f.mu.Unlock()
}

func (f *fakeYahoo) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	atomic.AddInt32(&f.requests, 1)
	if f.status != 0 {
		w.WriteHeader(f.status)
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	limit, _ := strconv.Atoi(r.URL.Query().Get("results"))
	start := 0
	if c := r.URL.Query().Get("oldestTweetId"); c != "" {
		cid, _ := strconv.ParseInt(c, 10, 64)
		for i, id := range f.posts {
			if id < cid {
				start = i
				break
			}
			start = len(f.posts)
		}
	}
	end := min(start+limit, len(f.posts))
	type e struct {
		ID         string `json:"id"`
		URL        string `json:"url"`
		ScreenName string `json:"screenName"`
		Name       string `json:"name"`
		Body       string `json:"displayTextBody"`
		CreatedAt  int64  `json:"createdAt"`
	}
	var es []e
	for _, id := range f.posts[start:end] {
		es = append(es, e{ID: fmt.Sprint(id), URL: fmt.Sprintf("https://x.com/foo/status/%d", id), ScreenName: "foo", Name: "Foo", Body: "色紙 通販 " + fmt.Sprint(id), CreatedAt: f.created[id]})
	}
	json.NewEncoder(w).Encode(map[string]any{"timeline": map[string]any{"head": map[string]any{"totalResultsAvailable": len(f.posts)}, "entry": es}})
}

func newTestEngine(t *testing.T, y http.Handler) (*Engine, *store.Store) {
	t.Helper()
	dir := t.TempDir()
	st, err := store.Open(filepath.Join(dir, "t.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { st.Close() })
	box, _ := secret.New(dir)
	e := New(st, box, slog.New(slog.NewTextHandler(io.Discard, nil)))
	srv := httptest.NewServer(y)
	t.Cleanup(srv.Close)
	e.SetYahooEndpoints(srv.URL, srv.URL)
	e.yahoo.SetHTMLFallback(false)
	e.yLimit.SetRate(0)
	e.ctx = context.Background()
	return e, st
}

func accountTask(st *store.Store, t *testing.T, mod func(*model.Task)) *store.TaskRow {
	tk := &model.Task{Name: "foo", Enabled: true, Accounts: []string{"foo"}, IntervalSec: 30, SourceMode: model.ModeYahoo,
		RangeKind: model.RangeRelative, RangeValue: 24, RangeUnit: "h", MaxPages: 3, BackfillPages: 10, MaxPerRound: 5, PushMode: model.PushInstant}
	if mod != nil {
		mod(tk)
	}
	if err := st.CreateTask(context.Background(), tk); err != nil {
		t.Fatal(err)
	}
	row, _ := st.GetTask(context.Background(), tk.ID)
	return row
}

func lastRun(t *testing.T, st *store.Store, id int64) *store.Run {
	runs, _ := st.ListRuns(context.Background(), id, 1)
	if len(runs) == 0 {
		t.Fatal("no run recorded")
	}
	return runs[0]
}

func TestInitialBackfillThenIncremental(t *testing.T) {
	fy := newFakeYahoo(200) // 200 minutes of history
	e, st := newTestEngine(t, fy)
	s := e.Settings()
	s.InitialBackfillHours = 2 // 120 posts -> 3 pages + boundary page
	s.DeepEveryMin = 0
	e.settings = s
	row := accountTask(st, t, nil)

	e.runTask(context.Background(), row, false, 0)
	r := lastRun(t, st, row.ID)
	if r.Status != "ok" || !r.Deep || r.Gap {
		t.Fatalf("backfill run: %+v", r)
	}
	if r.Requests < 3 || r.Requests > 4 {
		t.Fatalf("backfill should page down to the 2h boundary, got %d requests", r.Requests)
	}
	if r.Matches < 120 || r.Queued != 0 {
		t.Fatalf("backfill matches %d queued %d (history must not be pushed by default)", r.Matches, r.Queued)
	}

	// Next round with nothing new: a single page is enough.
	e.cache = newFetchCache()
	row, _ = st.GetTask(context.Background(), row.ID)
	e.runTask(context.Background(), row, false, 0)
	r = lastRun(t, st, row.ID)
	if r.Requests != 1 || r.NewPosts != 0 || r.Deep {
		t.Fatalf("incremental: %+v", r)
	}
}

func TestBudgetExhaustedRecordsGapAndRepairs(t *testing.T) {
	fy := newFakeYahoo(600)
	e, st := newTestEngine(t, fy)
	s := e.Settings()
	s.InitialBackfillHours = 8 // 480 posts = 12 pages, budget is 4
	s.DeepEveryMin = 0
	e.settings = s
	row := accountTask(st, t, func(tk *model.Task) { tk.BackfillPages = 4 })

	e.runTask(context.Background(), row, false, 0)
	r := lastRun(t, st, row.ID)
	if !r.Gap || r.Status != "degraded" {
		t.Fatalf("expected coverage gap: %+v", r)
	}
	gaps, _ := st.OpenGaps(context.Background())
	if len(gaps) != 1 {
		t.Fatalf("gap not persisted: %v", gaps)
	}
	// Subsequent rounds repair the gap within the remaining budget.
	for i := 0; i < 10; i++ {
		e.cache = newFetchCache()
		row, _ = st.GetTask(context.Background(), row.ID)
		e.runTask(context.Background(), row, false, 0)
		if g, _ := st.OpenGaps(context.Background()); len(g) == 0 {
			return
		}
	}
	t.Fatal("gap never repaired")
}

func TestNewPostPushedAndSharedQuery(t *testing.T) {
	fy := newFakeYahoo(30)
	var pushes []map[string]string
	var mu sync.Mutex
	sc := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var m map[string]string
		json.NewDecoder(r.Body).Decode(&m)
		mu.Lock()
		pushes = append(pushes, m)
		mu.Unlock()
		if !strings.HasSuffix(r.URL.Path, ".send") {
			w.WriteHeader(404)
			return
		}
		w.Write([]byte(`{"code":0,"message":"ok"}`))
	}))
	defer sc.Close()
	e, st := newTestEngine(t, fy)
	e.settings.DeepEveryMin = 0
	// Route the official endpoint to the fake server.
	scURL, _ := url.Parse(sc.URL)
	e.notifier.HTTP = &http.Client{Transport: rewrite{to: scURL}}
	ctx := context.Background()
	key, _ := e.Box.Seal([]byte("sctp123tABCDEFGHIJ"))
	tg := &model.Target{Name: "phone", Enabled: true}
	st.SaveTarget(ctx, tg, key)
	a := accountTask(st, t, func(tk *model.Task) { tk.NotifyEnabled = true; tk.Targets = []int64{tg.ID}; tk.Tags = "色纸" })
	b := accountTask(st, t, func(tk *model.Task) {
		tk.Name = "foo2"
		tk.NotifyEnabled = true
		tk.Targets = []int64{tg.ID}
		tk.Tags = "通贩"
	})

	e.runTask(ctx, a, false, 0)
	afterA := atomic.LoadInt32(&fy.requests)
	e.runTask(ctx, b, false, 0)
	if n := atomic.LoadInt32(&fy.requests); n != afterA {
		t.Fatalf("identical query should be shared within the period, got %d extra upstream requests", n-afterA)
	}
	time.Sleep(1100 * time.Millisecond) // notify_since has 1s resolution
	fy.addNewest(2_000_000)
	e.cache = newFetchCache()
	a, _ = st.GetTask(ctx, a.ID)
	b, _ = st.GetTask(ctx, b.ID)
	e.runTask(ctx, a, false, 0)
	e.runTask(ctx, b, false, 0)
	e.dispatchOnce(ctx)
	mu.Lock()
	defer mu.Unlock()
	if len(pushes) != 1 {
		t.Fatalf("expected exactly one push for the new post, got %d: %v", len(pushes), pushes)
	}
	p := pushes[0]
	if !strings.Contains(p["title"], "@foo") || !strings.Contains(p["desp"], "https://x.com/foo/status/2000000") || p["tags"] != "色纸|通贩" {
		t.Fatalf("push content: %v", p)
	}
	items, _ := st.ListOutbox(ctx, "sent", 10)
	if len(items) != 1 {
		t.Fatalf("outbox not marked sent: %d", len(items))
	}
}

func TestRateLimitBackoff(t *testing.T) {
	fy := newFakeYahoo(10)
	fy.status = 429
	e, st := newTestEngine(t, fy)
	row := accountTask(st, t, nil)
	e.runTask(context.Background(), row, false, 0)
	r := lastRun(t, st, row.ID)
	if r.Status != "error" || !strings.Contains(r.Error, "限流") {
		t.Fatalf("429 should be an error, not an empty result: %+v", r)
	}
	before := atomic.LoadInt32(&fy.requests)
	e.cache = newFetchCache()
	e.runTask(context.Background(), row, false, 0)
	if atomic.LoadInt32(&fy.requests) != before {
		t.Fatal("source should be in backoff and not be requested again immediately")
	}
}

type rewrite struct{ to *url.URL }

func (r rewrite) RoundTrip(req *http.Request) (*http.Response, error) {
	req.URL.Scheme, req.URL.Host = r.to.Scheme, r.to.Host
	return http.DefaultTransport.RoundTrip(req)
}
