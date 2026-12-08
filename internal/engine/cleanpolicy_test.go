package engine

import (
	"context"
	"net/http"
	"testing"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/store"
)

// A policy on task A deletes only A's old matches; B and recent posts stay.
func TestCleanPolicyPerTask(t *testing.T) {
	e, st := newTestEngine(t, http.NotFoundHandler())
	ctx := context.Background()
	a := accountTask(st, t, func(tk *model.Task) { tk.Name = "画师A" })
	b := accountTask(st, t, func(tk *model.Task) { tk.Name = "画师B" })
	now := time.Now()
	mk := func(id string, age time.Duration) model.Post {
		return model.Post{ID: id, Screen: "foo", ScreenRaw: "Foo", Text: "x", URL: "https://x.com/Foo/status/" + id, CreatedAt: now.Add(-age), Kind: model.KindOriginal}
	}
	m := func(task int64, id string) store.PendingMatch {
		return store.PendingMatch{TaskID: task, PostID: id, RuleVersion: 1, OffState: store.NotifyOff}
	}
	// a-old: 5 days, a-new: 1 day, b-old: 5 days, shared: 5 days in A and B.
	_, err := st.Ingest(ctx, store.IngestInput{Source: model.SourceYahoo,
		Posts:   []model.Post{mk("1", 120*time.Hour), mk("2", 24*time.Hour), mk("3", 120*time.Hour), mk("4", 120*time.Hour)},
		Matches: []store.PendingMatch{m(a.ID, "1"), m(a.ID, "2"), m(b.ID, "3"), m(a.ID, "4"), m(b.ID, "4")}})
	if err != nil {
		t.Fatal(err)
	}

	// Validation.
	for _, bad := range []CleanPolicy{
		{Name: "", Days: 3, TaskIDs: []int64{a.ID}},
		{Name: "x", Days: 0, TaskIDs: []int64{a.ID}},
		{Name: "x", Days: 3},
	} {
		if _, err := e.SaveCleanPolicy(ctx, bad); err == nil {
			t.Fatalf("accepted %+v", bad)
		}
	}
	p, err := e.SaveCleanPolicy(ctx, CleanPolicy{Name: "画师A只留3天", Enabled: true, Days: 3, TaskIDs: []int64{a.ID, a.ID}})
	if err != nil || p.ID == 0 || len(p.TaskIDs) != 1 {
		t.Fatalf("save: %+v %v", p, err)
	}
	if _, err := e.SaveCleanPolicy(ctx, CleanPolicy{Name: "画师a只留3天", Days: 3, AllTasks: true}); err == nil {
		t.Fatal("duplicate name accepted")
	}
	pv, err := e.PreviewCleanPolicy(ctx, p)
	if err != nil || pv.Matches != 2 {
		t.Fatalf("preview: %+v %v", pv, err)
	}
	n, err := e.RunCleanPolicies(ctx, 0)
	if err != nil || n != 2 {
		t.Fatalf("run: %d %v", n, err)
	}
	ra, _ := st.GetTask(ctx, a.ID)
	rb, _ := st.GetTask(ctx, b.ID)
	if ra.MatchCount != 1 || rb.MatchCount != 2 {
		t.Fatalf("counts a=%d b=%d, want 1 and 2", ra.MatchCount, rb.MatchCount)
	}
	ps := e.CleanPolicies(ctx)
	if len(ps) != 1 || ps[0].LastDeleted != 2 || ps[0].TotalDeleted != 2 || ps[0].LastRun == 0 {
		t.Fatalf("stats: %+v", ps)
	}
	// Disabled policies do not run automatically, but can be run manually.
	p.Enabled = false
	p.Days = 2
	p.TotalDeleted = 999 // client cannot overwrite stats
	if p, err = e.SaveCleanPolicy(ctx, p); err != nil || p.TotalDeleted != 2 {
		t.Fatalf("update: %+v %v", p, err)
	}
	if n, _ := e.RunCleanPolicies(ctx, 0); n != 0 {
		t.Fatalf("disabled policy ran: %d", n)
	}
	// Manual run of a disabled policy works; the 1-day-old post is kept.
	if n, err := e.RunCleanPolicies(ctx, p.ID); err != nil || n != 0 {
		t.Fatalf("manual run: %d %v", n, err)
	}
	if err := e.DeleteCleanPolicy(ctx, p.ID); err != nil || len(e.CleanPolicies(ctx)) != 0 {
		t.Fatal("delete policy")
	}
}
