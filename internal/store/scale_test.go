package store

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"xmonitor/internal/model"
)

// TestScale builds a large database and times the queries the UI and the
// engine run on every poll. It is skipped unless XM_SCALE is set, e.g.
//
//	XM_SCALE=1000000 go test ./internal/store -run TestScale -v -timeout 30m
//
// XM_SCALE_DB keeps (and reuses) the generated file.
func TestScale(t *testing.T) {
	nStr := os.Getenv("XM_SCALE")
	if nStr == "" {
		t.Skip("set XM_SCALE=<posts> to run")
	}
	n, _ := strconv.Atoi(nStr)
	path := os.Getenv("XM_SCALE_DB")
	if path == "" {
		path = filepath.Join(t.TempDir(), "scale.db")
	}
	_, statErr := os.Stat(path)
	s, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	ctx := context.Background()
	const tasks = 100
	if statErr != nil {
		t0 := time.Now()
		for i := 1; i <= tasks; i++ {
			tk := &model.Task{Name: "task" + strconv.Itoa(i), Enabled: true, AnyWords: []string{"w" + strconv.Itoa(i)}}
			tk.Fill()
			if err := s.CreateTask(ctx, tk); err != nil {
				t.Fatal(err)
			}
		}
		now := time.Now().Unix()
		span := int64(90 * 86400) // posts spread over 90 days
		gen := []string{
			// posts: ids are increasing, created_at spread over the span
			`WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM c WHERE i < ?)
			 INSERT INTO posts(post_id,screen,screen_raw,name,text,url,created_at,kind,first_seen,last_seen)
			 SELECT printf('%019d', 1800000000000000000+i), 'user'||(i%5000), 'User'||(i%5000), 'name', 'text '||i||' 色紙 BOOTH 通販 イラスト',
			  'https://x.com/u/status/'||i, ?-?+i*?/?, 'original', ?-?+i*?/?, ?-?+i*?/? FROM c`,
			// every post seen by yahoo; 5% also by rsshub, 0.2% rsshub-only
			`INSERT INTO observations(post_id,source,first_seen,last_seen) SELECT post_id,'yahoo',first_seen,last_seen FROM posts WHERE CAST(substr(post_id,-3) AS INT) >= 2`,
			`INSERT INTO observations(post_id,source,first_seen,last_seen) SELECT post_id,'rsshub',first_seen,last_seen FROM posts WHERE CAST(substr(post_id,-2) AS INT) < 5`,
			// 70% of posts match one task, 20% of those a second task
			`INSERT INTO task_matches(task_id,post_id,matched_at,rule_version,notify_state)
			 SELECT 1+CAST(substr(post_id,-4) AS INT)%?, post_id, first_seen, 1, 'queued' FROM posts WHERE CAST(substr(post_id,-1) AS INT) < 7`,
			`INSERT OR IGNORE INTO task_matches(task_id,post_id,matched_at,rule_version,notify_state)
			 SELECT 1+(CAST(substr(post_id,-4) AS INT)+7)%?, post_id, first_seen, 1, 'queued' FROM posts WHERE CAST(substr(post_id,-2) AS INT) < 14`,
		}
		args := [][]any{
			{n, now, span, span, n, now, span, span, n, now, span, span, n},
			nil, nil, {tasks}, {tasks},
		}
		for i, q := range gen {
			if _, err := s.DB.ExecContext(ctx, q, args[i]...); err != nil {
				t.Fatalf("gen %d: %v", i, err)
			}
		}
		// runs: 100 tasks every 30 s for 30 days = 8.6M; cap to n/2 rows spread over 30 days
		rn := n / 2
		if _, err := s.DB.ExecContext(ctx, `WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM c WHERE i < ?)
			INSERT INTO runs(task_id,started_at,finished_at,status,requests,fetched) SELECT 1+i%?, (?-30*86400+i*30*86400/?)*1000, (?-30*86400+i*30*86400/?)*1000+500, 'ok', 1, 40 FROM c`,
			rn, tasks, now, rn, now, rn); err != nil {
			t.Fatal(err)
		}
		if err := s.RecountTasks(ctx); err != nil {
			t.Fatal(err)
		}
		if _, err := s.DB.ExecContext(ctx, `PRAGMA wal_checkpoint(TRUNCATE)`); err != nil {
			t.Fatal(err)
		}
		t.Logf("generated in %v", time.Since(t0).Round(time.Millisecond))
	}
	if _, err := s.DB.ExecContext(ctx, `ANALYZE`); err != nil {
		t.Fatal(err)
	}
	c := s.Counts(ctx)
	t.Logf("rows: %v, db size %.1f MB", c, float64(s.DBSize(ctx))/1e6)
	timeit := func(name string, fn func() error) {
		best := time.Hour
		for i := 0; i < 3; i++ {
			t0 := time.Now()
			if err := fn(); err != nil {
				t.Errorf("%s: %v", name, err)
				return
			}
			if d := time.Since(t0); d < best {
				best = d
			}
		}
		t.Logf("%-34s %8.1f ms", name, float64(best.Microseconds())/1000)
	}
	t0 := time.Now()
	n0, err := s.SweepOrphans(ctx, 0)
	t.Logf("%-34s %8.1f ms (%d removed)", "SweepOrphans(first)", float64(time.Since(t0).Microseconds())/1000, n0)
	if err != nil {
		t.Fatal(err)
	}
	timeit("ListTasks", func() error { _, err := s.ListTasks(ctx); return err })
	timeit("GetTask", func() error { _, err := s.GetTask(ctx, 7); return err })
	timeit("Counts", func() error { s.Counts(ctx); return nil })
	timeit("MissingCounts", func() error { s.MissingCounts(ctx, 15*time.Minute); return nil })
	timeit("RequestsSince(1m)", func() error { s.RequestsSince(ctx, time.Now().Add(-time.Minute)); return nil })
	timeit("Counts(cached)", func() error { s.Counts(ctx); return nil })
	timeit("ListPosts(all,page1)", func() error { _, _, err := s.ListPosts(ctx, PostFilter{Limit: 50}); return err })
	timeit("ListPosts(all,page200)", func() error {
		_, _, err := s.ListPosts(ctx, PostFilter{Limit: 50, Offset: 10000})
		return err
	})
	timeit("ListPosts(task)", func() error { _, _, err := s.ListPosts(ctx, PostFilter{TaskID: 7, Limit: 50}); return err })
	timeit("ListPosts(account)", func() error {
		_, _, err := s.ListPosts(ctx, PostFilter{Account: "user42", Limit: 50})
		return err
	})
	timeit("ListPosts(keyword)", func() error { _, _, err := s.ListPosts(ctx, PostFilter{Q: "12345", Limit: 50}); return err })
	timeit("ListPosts(missing)", func() error { _, _, err := s.ListPosts(ctx, PostFilter{Missing: true, Limit: 50}); return err })
	timeit("ListRuns(task)", func() error { _, err := s.ListRuns(ctx, 7, 50); return err })
	ids := make([]string, 40)
	for i := range ids {
		ids[i] = "18000000000000" + strconv.Itoa(10000+i*7)
	}
	timeit("KnownIDs(40)", func() error { _, err := s.KnownIDs(ctx, "yahoo", ids); return err })
	timeit("Ingest(40 posts,1 match)", func() error {
		var ps []model.Post
		base := time.Now().UnixNano()
		for i := 0; i < 40; i++ {
			ps = append(ps, model.Post{ID: strconv.FormatInt(base+int64(i), 10), Screen: "x", ScreenRaw: "x", URL: "u", CreatedAt: time.Now(), Kind: "original"})
		}
		_, err := s.Ingest(ctx, IngestInput{Source: "yahoo", Posts: ps, Matches: []PendingMatch{{TaskID: 3, PostID: ps[0].ID, RuleVersion: 1, OffState: NotifyOff}}})
		return err
	})
	week := DeleteScope{TaskIDs: []int64{7}, From: time.Now().Add(-7 * 24 * time.Hour).Unix()}
	timeit("PreviewDelete(task,7d)", func() error { _, err := s.PreviewDelete(ctx, week); return err })
	timeit("PreviewDelete(older 60d)", func() error {
		_, err := s.PreviewDelete(ctx, DeleteScope{To: time.Now().Add(-60 * 24 * time.Hour).Unix()})
		return err
	})
	pv, _ := s.PreviewDelete(ctx, week)
	t0 = time.Now()
	nd, err := s.DeleteMatches(ctx, week)
	t.Logf("%-34s %8.1f ms (preview %+v, deleted %d)", "DeleteMatches(task,7d)", float64(time.Since(t0).Microseconds())/1000, pv, nd)
	if err != nil || nd != pv.Matches {
		t.Errorf("delete: %v, %d vs preview %d", err, nd, pv.Matches)
	}
	t0 = time.Now()
	st := s.StorageStats(ctx)
	t.Logf("%-34s %8.1f ms %+v", "StorageStats", float64(time.Since(t0).Microseconds())/1000, st)
}
