package store

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"xmonitor/internal/model"
)

func open(t *testing.T) *Store {
	t.Helper()
	s, err := Open(filepath.Join(t.TempDir(), "t.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	return s
}

func post(id string) model.Post {
	return model.Post{ID: id, Screen: "foo", ScreenRaw: "Foo", Text: "色紙", URL: "https://x.com/Foo/status/" + id, CreatedAt: time.Now(), Kind: model.KindOriginal}
}

func TestIngestDedupAndMerge(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tg := &model.Target{Name: "phone", Enabled: true}
	if err := s.SaveTarget(ctx, tg, []byte("k")); err != nil {
		t.Fatal(err)
	}
	t1 := &model.Task{Name: "A", Enabled: true, IntervalSec: 30}
	t2 := &model.Task{Name: "B", Enabled: true, IntervalSec: 30}
	s.CreateTask(ctx, t1)
	s.CreateTask(ctx, t2)
	pm := func(task int64, tags string) PendingMatch {
		return PendingMatch{TaskID: task, PostID: "100", RuleVersion: 1, Notify: true, Targets: []int64{tg.ID}, Tags: tags, Mode: model.PushInstant, MaxPerRound: 5}
	}
	r, err := s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("100")}, Matches: []PendingMatch{pm(t1.ID, "色纸")}})
	if err != nil || r.NewPosts != 1 || r.NewMatches != 1 || r.Queued != 1 {
		t.Fatalf("first ingest: %+v %v", r, err)
	}
	// Same post, same task again: nothing new.
	r, _ = s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("100")}, Matches: []PendingMatch{pm(t1.ID, "色纸")}})
	if r.NewPosts != 0 || r.NewMatches != 0 || r.Queued != 0 {
		t.Fatalf("re-ingest should be idempotent: %+v", r)
	}
	// Other task, same target: merged into the pending item, no second push.
	r, _ = s.Ingest(ctx, IngestInput{Source: model.SourceRSSHub, Posts: []model.Post{post("100")}, Matches: []PendingMatch{pm(t2.ID, "通贩")}})
	if r.NewMatches != 1 || r.Queued != 0 {
		t.Fatalf("merge: %+v", r)
	}
	items, _ := s.DueOutbox(ctx, time.Now().Add(time.Second), 10)
	if len(items) != 1 || items[0].Tags != "色纸|通贩" || items[0].TaskIDs != "1,2" {
		t.Fatalf("outbox: %+v", items)
	}
	// Both sources observed.
	k, _ := s.KnownIDs(ctx, model.SourceRSSHub, []string{"100"})
	if !k["100"] {
		t.Fatal("rsshub observation missing")
	}
	// After sending, a later match from a third task must not re-queue.
	s.MarkOutbox(ctx, []int64{items[0].ID}, "sent", 1, time.Now(), "", "0")
	t3 := &model.Task{Name: "C", Enabled: true, IntervalSec: 30}
	s.CreateTask(ctx, t3)
	r, _ = s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("100")}, Matches: []PendingMatch{pm(t3.ID, "x")}})
	if r.Queued != 0 {
		t.Fatalf("already sent post re-queued: %+v", r)
	}
}

func TestPerRoundCapFoldsIntoDigest(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tg := &model.Target{Name: "p", Enabled: true}
	s.SaveTarget(ctx, tg, []byte("k"))
	tk := &model.Task{Name: "A", Enabled: true, IntervalSec: 30}
	s.CreateTask(ctx, tk)
	var posts []model.Post
	var ms []PendingMatch
	for _, id := range []string{"1", "2", "3", "4"} {
		posts = append(posts, post(id))
		ms = append(ms, PendingMatch{TaskID: tk.ID, PostID: id, Notify: true, Targets: []int64{tg.ID}, Mode: model.PushInstant, MaxPerRound: 2})
	}
	if _, err := s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: posts, Matches: ms}); err != nil {
		t.Fatal(err)
	}
	items, _ := s.DueOutbox(ctx, time.Now().Add(time.Second), 10)
	modes := map[string]int{}
	for _, it := range items {
		modes[it.Mode]++
	}
	if modes[model.PushInstant] != 2 || modes[model.PushDigest] != 2 {
		t.Fatalf("modes: %v", modes)
	}
}

func TestHistoryNotQueuedAndRuleChange(t *testing.T) {
	s := open(t)
	ctx := context.Background()
	tk := &model.Task{Name: "A", Enabled: true, IntervalSec: 30, AnyWords: []string{"a"}}
	s.CreateTask(ctx, tk)
	r, _ := s.Ingest(ctx, IngestInput{Source: model.SourceYahoo, Posts: []model.Post{post("1")},
		Matches: []PendingMatch{{TaskID: tk.ID, PostID: "1", Notify: false, OffState: NotifyHistory}}})
	if r.NewMatches != 1 || r.Queued != 0 {
		t.Fatalf("%+v", r)
	}
	before, _ := s.GetTask(ctx, tk.ID)
	time.Sleep(1100 * time.Millisecond)
	tk.AnyWords = []string{"b"}
	changed, err := s.UpdateTask(ctx, tk)
	if err != nil || !changed {
		t.Fatalf("rule change not detected: %v", err)
	}
	after, _ := s.GetTask(ctx, tk.ID)
	if after.RuleVersion != before.RuleVersion+1 || !after.NotifySince.After(before.NotifySince) {
		t.Fatalf("version/notify_since not bumped: %+v", after)
	}
	tk.Name = "renamed"
	if changed, _ := s.UpdateTask(ctx, tk); changed {
		t.Fatal("rename should not count as rule change")
	}
}

func TestBackup(t *testing.T) {
	s := open(t)
	dest := filepath.Join(t.TempDir(), "b", "backup.db")
	if err := s.Backup(context.Background(), dest); err != nil {
		t.Fatal(err)
	}
	b, err := Open(dest)
	if err != nil {
		t.Fatal(err)
	}
	b.Close()
	if err := s.Backup(context.Background(), dest); err == nil {
		t.Fatal("overwrite should fail")
	}
}
