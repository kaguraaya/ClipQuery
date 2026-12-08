package store

import (
	"context"
	"testing"
	"time"

	"xmonitor/internal/model"
)

func TestOnlyMatchedPostsStored(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tk := &model.Task{Name: "A", Enabled: true}
	s.CreateTask(ctx, tk)
	_, err := s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1"), post("2"), post("3")},
		Matches: []PendingMatch{{TaskID: tk.ID, PostID: "2", RuleVersion: 1, OffState: NotifyOff}}})
	if err != nil {
		t.Fatal(err)
	}
	var posts, obs int
	s.DB.QueryRow(`SELECT COUNT(*) FROM posts`).Scan(&posts)
	s.DB.QueryRow(`SELECT COUNT(*) FROM observations`).Scan(&obs)
	if posts != 1 || obs != 3 {
		t.Fatalf("posts=%d obs=%d, want 1 and 3", posts, obs)
	}
	// Unmatched posts are still "known" for the incremental boundary.
	k, _ := s.KnownIDs(ctx, model.SourceYahoo, []string{"1", "3"})
	if !k["1"] || !k["3"] {
		t.Fatal("unmatched posts must remain known")
	}
	row, _ := s.GetTask(ctx, tk.ID)
	if row.MatchCount != 1 || row.Matches24h != 1 {
		t.Fatalf("counters: %+v", row)
	}
}

func TestDeleteScopeTombstoneAndCounters(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tg := &model.Target{Name: "phone", Enabled: true}
	s.SaveTarget(ctx, tg, []byte("k"))
	a := &model.Task{Name: "A", Enabled: true}
	b := &model.Task{Name: "B", Enabled: true}
	s.CreateTask(ctx, a)
	s.CreateTask(ctx, b)
	m := func(task int64, id string) PendingMatch {
		return PendingMatch{TaskID: task, PostID: id, RuleVersion: 1, Notify: true, Targets: []int64{tg.ID}, Mode: model.PushInstant}
	}
	// p1: only A; p2: A and B; p3: only B.
	in := IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1"), post("2"), post("3")},
		Matches: []PendingMatch{m(a.ID, "1"), m(a.ID, "2"), m(b.ID, "2"), m(b.ID, "3")}}
	if _, err := s.Ingest(ctx, in); err != nil {
		t.Fatal(err)
	}
	scope := DeleteScope{TaskIDs: []int64{a.ID}}
	pv, err := s.PreviewDelete(ctx, scope)
	if err != nil {
		t.Fatal(err)
	}
	// A's 2 matches go; only p1 becomes orphaned (p2 is still B's); p1's
	// queued push is dropped, p2's stays because B still wants it.
	if pv.Matches != 2 || pv.Posts != 1 || pv.Pending != 1 {
		t.Fatalf("preview: %+v", pv)
	}
	n, err := s.DeleteMatches(ctx, scope)
	if err != nil || n != 2 {
		t.Fatalf("delete: %d %v", n, err)
	}
	var posts int
	s.DB.QueryRow(`SELECT COUNT(*) FROM posts`).Scan(&posts)
	if posts != 2 {
		t.Fatalf("posts left %d, want 2", posts)
	}
	ra, _ := s.GetTask(ctx, a.ID)
	rb, _ := s.GetTask(ctx, b.ID)
	if ra.MatchCount != 0 || rb.MatchCount != 2 {
		t.Fatalf("match_total A=%d B=%d", ra.MatchCount, rb.MatchCount)
	}
	due, _ := s.DueOutbox(ctx, time.Now().Add(time.Second), 10)
	if len(due) != 2 || due[0].PostID == "1" || due[1].PostID == "1" {
		t.Fatalf("outbox after delete: %+v", due)
	}
	// A deep pass re-reads p1: the deletion must stick (no match, no push).
	r, err := s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1")}, Matches: []PendingMatch{m(a.ID, "1")}})
	if err != nil || r.NewMatches != 0 || r.Queued != 0 {
		t.Fatalf("tombstone ignored: %+v %v", r, err)
	}
	// Other tasks are unaffected by A's tombstone.
	r, _ = s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1")}, Matches: []PendingMatch{m(b.ID, "1")}})
	if r.NewMatches != 1 {
		t.Fatalf("tombstone leaked to other task: %+v", r)
	}
	// An empty scope never deletes anything.
	if n, _ := s.DeleteMatches(ctx, DeleteScope{}); n != 0 {
		t.Fatal("empty scope deleted rows")
	}
}

func TestQuietRunsMerge(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	now := time.Now()
	ins := func(r Run) {
		if err := s.InsertRun(ctx, &r); err != nil {
			t.Fatal(err)
		}
	}
	for i := 0; i < 5; i++ {
		ins(Run{TaskID: 1, StartedAt: now.Add(time.Duration(i) * time.Second), FinishedAt: now.Add(time.Duration(i) * time.Second), Status: "ok", Requests: 1})
	}
	ins(Run{TaskID: 1, StartedAt: now.Add(6 * time.Second), FinishedAt: now.Add(6 * time.Second), Status: "ok", Requests: 1, Matches: 2})
	ins(Run{TaskID: 1, StartedAt: now.Add(7 * time.Second), FinishedAt: now.Add(7 * time.Second), Status: "ok", Requests: 1})
	ins(Run{TaskID: 2, StartedAt: now.Add(8 * time.Second), FinishedAt: now.Add(8 * time.Second), Status: "error", Error: "x"})
	runs, _ := s.ListRuns(ctx, 1, 10)
	if len(runs) != 3 || runs[2].Repeats != 5 || runs[2].Requests != 5 || runs[1].Matches != 2 || runs[0].Repeats != 1 {
		for _, r := range runs {
			t.Logf("%+v", *r)
		}
		t.Fatalf("got %d rows", len(runs))
	}
	if got := s.RequestsSince(ctx, now.Add(-time.Minute)); got != 7 {
		t.Fatalf("requests since: %d", got)
	}
}

func TestSweepOrphans(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tk := &model.Task{Name: "A", Enabled: true}
	s.CreateTask(ctx, tk)
	s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1"), post("2")},
		Matches: []PendingMatch{{TaskID: tk.ID, PostID: "1", RuleVersion: 1, OffState: NotifyOff}, {TaskID: tk.ID, PostID: "2", RuleVersion: 1, OffState: NotifyOff}}})
	// Simulate a pre-v2 database row: a stored post nobody matched.
	s.DB.Exec(`INSERT INTO posts(post_id,screen,screen_raw,url,created_at,first_seen,last_seen) VALUES('9','a','a','u',0,0,0)`)
	if err := s.DeleteTask(ctx, tk.ID); err != nil {
		t.Fatal(err)
	}
	var posts int
	s.DB.QueryRow(`SELECT COUNT(*) FROM posts`).Scan(&posts)
	if posts != 1 { // the task's own posts went with it; the legacy row stays
		t.Fatalf("after DeleteTask: %d posts", posts)
	}
	if n, err := s.SweepOrphans(ctx, 0); err != nil || n != 1 {
		t.Fatalf("sweep: %d %v", n, err)
	}
	s.DB.QueryRow(`SELECT COUNT(*) FROM posts`).Scan(&posts)
	if posts != 0 {
		t.Fatalf("orphans left: %d", posts)
	}
}
