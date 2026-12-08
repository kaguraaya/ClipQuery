package store

import (
	"context"
	"database/sql"
	"strings"
	"sync"
	"time"
)

// Data management: scoped deletion with preview, orphan sweeping, storage
// breakdown and compaction. Every delete runs in small batches (one short
// transaction each) so the engine's ingest never waits more than a few
// milliseconds for the single write connection, however large the scope.
//
// Nothing here touches files: it only deletes rows of this database.

const deleteBatch = 2000

// RefetchHorizon is how far back the engine can ever re-read a query (the
// fetch boundary is capped at 31 days). A deleted match for a post younger
// than this leaves a tombstone so a later deep pass cannot re-add it (and
// re-push it); older posts can never come back, so they need none.
const RefetchHorizon = 35 * 24 * time.Hour

// batchDelete repeats a DELETE whose last placeholder is a LIMIT until it
// removes fewer rows than the batch size.
func (s *Store) batchDelete(ctx context.Context, q string, args ...any) error {
	_, err := s.batchDeleteN(ctx, q, args...)
	return err
}

func (s *Store) batchDeleteN(ctx context.Context, q string, args ...any) (int, error) {
	total := 0
	for {
		if err := ctx.Err(); err != nil {
			return total, err
		}
		r, err := s.DB.ExecContext(ctx, q, append(args, deleteBatch)...)
		if err != nil {
			return total, err
		}
		n, _ := r.RowsAffected()
		total += int(n)
		if n < deleteBatch {
			return total, nil
		}
	}
}

// SweepOrphans removes posts that no task matches any more (left behind by
// deleted tasks or scoped deletes, or stored by versions that kept every
// fetched post), plus observations of posts that are neither stored nor
// recent enough to matter for incremental fetching. minAge protects posts
// that a running ingest may be about to match.
func (s *Store) SweepOrphans(ctx context.Context, minAge time.Duration) (int, error) {
	cut := time.Now().Add(-minAge).Unix()
	// Walk the table in key ranges (each range one short statement), so the
	// cost is one pass however many orphans there are, and ingest can run
	// between chunks.
	removed := 0
	var lo int64
	for {
		if err := ctx.Err(); err != nil {
			return removed, err
		}
		var hi sql.NullInt64
		s.DB.QueryRowContext(ctx, `SELECT MAX(rowid) FROM (SELECT rowid FROM posts WHERE rowid > ? ORDER BY rowid LIMIT ?)`, lo, sweepChunk).Scan(&hi)
		if !hi.Valid {
			break
		}
		r, err := s.DB.ExecContext(ctx, `DELETE FROM posts WHERE rowid > ? AND rowid <= ? AND last_seen <= ?
			AND NOT EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=posts.post_id)`, lo, hi.Int64, cut)
		if err != nil {
			return removed, err
		}
		n, _ := r.RowsAffected()
		removed += int(n)
		lo = hi.Int64
	}
	obsCut := time.Now().Add(-RefetchHorizon).Unix()
	key := ""
	for {
		if err := ctx.Err(); err != nil {
			return removed, err
		}
		var hi sql.NullString
		s.DB.QueryRowContext(ctx, `SELECT MAX(post_id) FROM (SELECT post_id FROM observations WHERE post_id > ? ORDER BY post_id LIMIT ?)`, key, sweepChunk).Scan(&hi)
		if !hi.Valid {
			break
		}
		if _, err := s.DB.ExecContext(ctx, `DELETE FROM observations WHERE post_id > ? AND post_id <= ? AND last_seen < ?
			AND NOT EXISTS(SELECT 1 FROM posts p WHERE p.post_id=observations.post_id)`, key, hi.String, obsCut); err != nil {
			return removed, err
		}
		key = hi.String
	}
	_, err := s.DB.ExecContext(ctx, `DELETE FROM tombstones WHERE deleted_at < ?`, obsCut)
	return removed, err
}

const sweepChunk = 5000

// DeleteScope selects task matches to delete. Empty fields do not filter;
// at least one field must be set (see Empty).
type DeleteScope struct {
	TaskIDs  []int64  `json:"task_ids"`
	Accounts []string `json:"accounts"`
	Kinds    []string `json:"kinds"`
	Source   string   `json:"source"` // "rsshub_only": posts only RSSHub saw
	Q        string   `json:"q"`
	From     int64    `json:"from"` // post created_at >= From (unix)
	To       int64    `json:"to"`   // post created_at < To (unix)
}

// Empty reports whether the scope would select everything.
func (d DeleteScope) Empty() bool {
	return len(d.TaskIDs) == 0 && len(d.Accounts) == 0 && len(d.Kinds) == 0 && d.Source == "" && d.Q == "" && d.From == 0 && d.To == 0
}

func inList(col string, n int) string {
	return col + " IN (" + strings.TrimSuffix(strings.Repeat("?,", n), ",") + ")"
}

// postWhere builds the conditions on the post (posts p) alone.
func (d DeleteScope) postWhere() (string, []any) {
	var w []string
	var a []any
	if len(d.Accounts) > 0 {
		w = append(w, inList("p.screen", len(d.Accounts)))
		for _, s := range d.Accounts {
			a = append(a, strings.ToLower(strings.TrimPrefix(strings.TrimSpace(s), "@")))
		}
	}
	if len(d.Kinds) > 0 {
		w = append(w, inList("p.kind", len(d.Kinds)))
		for _, s := range d.Kinds {
			a = append(a, s)
		}
	}
	if d.Source == "rsshub_only" {
		w = append(w, `NOT EXISTS(SELECT 1 FROM observations o WHERE o.post_id=p.post_id AND o.source='yahoo')`)
	}
	if d.Q != "" {
		like := "%" + escapeLike(d.Q) + "%"
		w = append(w, `(p.text LIKE ? ESCAPE '\' OR p.name LIKE ? ESCAPE '\' OR p.hashtags LIKE ? ESCAPE '\')`)
		a = append(a, like, like, like)
	}
	if d.From > 0 {
		w = append(w, `p.created_at >= ?`)
		a = append(a, d.From)
	}
	if d.To > 0 {
		w = append(w, `p.created_at < ?`)
		a = append(a, d.To)
	}
	if len(w) == 0 {
		return "1", nil
	}
	return strings.Join(w, " AND "), a
}

// where builds the full condition on task_matches m joined with posts p.
func (d DeleteScope) where() (string, []any) {
	if d.Empty() {
		return "0", nil // never "everything" by accident
	}
	w, a := d.postWhere()
	if len(d.TaskIDs) > 0 {
		w = inList("m.task_id", len(d.TaskIDs)) + " AND " + w
		var ta []any
		for _, id := range d.TaskIDs {
			ta = append(ta, id)
		}
		a = append(ta, a...)
	}
	return w, a
}

// orphanQuery selects the post ids that would have no match left.
func (d DeleteScope) orphanQuery() (string, []any) {
	pw, pa := d.postWhere()
	q := `SELECT p.post_id FROM posts p WHERE ` + pw + ` AND EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=p.post_id`
	args := append([]any{}, pa...)
	if len(d.TaskIDs) == 0 {
		return q + `)`, args
	}
	q += ` AND ` + inList("m.task_id", len(d.TaskIDs)) + `) AND NOT EXISTS(SELECT 1 FROM task_matches k WHERE k.post_id=p.post_id AND NOT ` + inList("k.task_id", len(d.TaskIDs)) + `)`
	for i := 0; i < 2; i++ {
		for _, id := range d.TaskIDs {
			args = append(args, id)
		}
	}
	return q, args
}

// DeletePreview describes what a scope would remove.
type DeletePreview struct {
	Matches   int   `json:"matches"`   // task-match rows
	Posts     int   `json:"posts"`     // posts that no other task keeps
	Bytes     int64 `json:"bytes"`     // approximate text payload of those posts
	Pending   int   `json:"pending"`   // queued pushes that would be dropped
	OldestAt  int64 `json:"oldest_at"` // created_at range of affected posts
	NewestAt  int64 `json:"newest_at"`
	Truncated bool  `json:"truncated"` // counting stopped at previewCap
}

const previewCap = 2_000_000

// PreviewDelete counts what DeleteMatches(scope) would remove, without
// changing anything.
func (s *Store) PreviewDelete(ctx context.Context, d DeleteScope) (DeletePreview, error) {
	var p DeletePreview
	if d.Empty() {
		return p, nil
	}
	w, a := d.where()
	var oldest, newest sql.NullInt64
	err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*), MIN(p.created_at), MAX(p.created_at) FROM (SELECT m.post_id FROM task_matches m JOIN posts p ON p.post_id=m.post_id WHERE `+w+` LIMIT ?) x JOIN posts p ON p.post_id=x.post_id`,
		append(a, previewCap+1)...).Scan(&p.Matches, &oldest, &newest)
	if err != nil {
		return p, err
	}
	if p.Matches > previewCap {
		p.Matches, p.Truncated = previewCap, true
	}
	p.OldestAt, p.NewestAt = oldest.Int64, newest.Int64
	// Posts left with no match at all: every non-task condition is about the
	// post itself, so a post in scope is orphaned unless some task outside
	// TaskIDs also matches it.
	orphans, oargs := d.orphanQuery()
	var bytes sql.NullInt64
	if err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*), SUM(length(p.text)+length(p.media)+length(p.url)+length(p.quote_text)+length(p.avatar)+120)
		FROM posts p WHERE p.post_id IN (`+orphans+`)`, oargs...).Scan(&p.Posts, &bytes); err != nil {
		return p, err
	}
	p.Bytes = bytes.Int64
	err = s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM outbox WHERE status IN ('pending','retry') AND post_id IN (`+orphans+`)`, oargs...).Scan(&p.Pending)
	return p, err
}

// DeleteMatches removes the matches selected by scope, then posts nobody
// matches any more, and drops their queued pushes. Returns matches removed.
func (s *Store) DeleteMatches(ctx context.Context, d DeleteScope) (int, error) {
	if d.Empty() {
		return 0, nil
	}
	w, a := d.where()
	now := time.Now().Unix()
	horizon := time.Now().Add(-RefetchHorizon).Unix()
	total := 0
	for {
		if err := ctx.Err(); err != nil {
			return total, err
		}
		n, err := s.deleteMatchBatch(ctx, w, a, now, horizon)
		total += n
		if err != nil || n < deleteBatch {
			if err == nil {
				s.invalidate()
			}
			return total, err
		}
	}
}

func (s *Store) deleteMatchBatch(ctx context.Context, w string, a []any, now, horizon int64) (int, error) {
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	if _, err := tx.ExecContext(ctx, `CREATE TEMP TABLE IF NOT EXISTS del_batch(task_id INTEGER, post_id TEXT, created_at INTEGER)`); err != nil {
		return 0, err
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM del_batch`); err != nil {
		return 0, err
	}
	r, err := tx.ExecContext(ctx, `INSERT INTO del_batch SELECT m.task_id, m.post_id, p.created_at FROM task_matches m JOIN posts p ON p.post_id=m.post_id WHERE `+w+` LIMIT ?`,
		append(append([]any{}, a...), deleteBatch)...)
	if err != nil {
		return 0, err
	}
	n, _ := r.RowsAffected()
	if n == 0 {
		return 0, tx.Commit()
	}
	stmts := []struct {
		q string
		a []any
	}{
		{`INSERT OR IGNORE INTO tombstones(task_id,post_id,deleted_at) SELECT task_id, post_id, ? FROM del_batch WHERE created_at >= ?`, []any{now, horizon}},
		{`DELETE FROM task_matches WHERE (task_id, post_id) IN (SELECT task_id, post_id FROM del_batch)`, nil},
		{`UPDATE tasks SET match_total = MAX(0, match_total - (SELECT COUNT(*) FROM del_batch b WHERE b.task_id = tasks.id)) WHERE id IN (SELECT task_id FROM del_batch)`, nil},
		{`UPDATE outbox SET status='dropped', last_error='数据已删除' WHERE status IN ('pending','retry') AND post_id IN (SELECT post_id FROM del_batch)
			AND NOT EXISTS(SELECT 1 FROM task_matches k WHERE k.post_id=outbox.post_id)`, nil},
		{`DELETE FROM posts WHERE post_id IN (SELECT post_id FROM del_batch) AND NOT EXISTS(SELECT 1 FROM task_matches k WHERE k.post_id=posts.post_id)`, nil},
	}
	for _, st := range stmts {
		if _, err := tx.ExecContext(ctx, st.q, st.a...); err != nil {
			return 0, err
		}
	}
	return int(n), tx.Commit()
}

// RecountTasks recomputes tasks.match_total (repair tool; normally the
// counter is maintained incrementally).
func (s *Store) RecountTasks(ctx context.Context) error {
	_, err := s.DB.ExecContext(ctx, `UPDATE tasks SET match_total = (SELECT COUNT(*) FROM task_matches m WHERE m.task_id = tasks.id)`)
	s.invalidate()
	return err
}

// PurgeKind clears one kind of auxiliary history older than a cut-off.
// kind: runs | events | outbox (only finished pushes: sent/failed/dropped).
func (s *Store) PurgeKind(ctx context.Context, kind string, before time.Time) (int, error) {
	switch kind {
	case "runs":
		return s.batchDeleteN(ctx, `DELETE FROM runs WHERE id IN (SELECT id FROM runs WHERE started_at < ? LIMIT ?)`, before.UnixMilli())
	case "events":
		return s.batchDeleteN(ctx, `DELETE FROM events WHERE id IN (SELECT id FROM events WHERE at < ? LIMIT ?)`, before.Unix())
	case "outbox":
		return s.batchDeleteN(ctx, `DELETE FROM outbox WHERE id IN (SELECT id FROM outbox WHERE status IN ('sent','failed','dropped') AND created_at < ? LIMIT ?)`, before.Unix())
	}
	return 0, nil
}

// CountPurge counts what PurgeKind(kind, before) would delete.
func (s *Store) CountPurge(ctx context.Context, kind string, before time.Time) int {
	var n int
	switch kind {
	case "runs":
		s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM runs WHERE started_at < ?`, before.UnixMilli()).Scan(&n)
	case "events":
		s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM events WHERE at < ?`, before.Unix()).Scan(&n)
	case "outbox":
		s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM outbox WHERE status IN ('sent','failed','dropped') AND created_at < ?`, before.Unix()).Scan(&n)
	}
	return n
}

// CountOrphans counts stored posts that no task matches.
func (s *Store) CountOrphans(ctx context.Context) int {
	var n int
	s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM posts p WHERE NOT EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=p.post_id)`).Scan(&n)
	return n
}

// TableStat is one row of the storage breakdown.
type TableStat struct {
	Name  string `json:"name"`
	Rows  int    `json:"rows"`
	Bytes int64  `json:"bytes"` // on-disk bytes incl. indexes (dbstat), 0 if unavailable
}

// Storage summarizes what occupies the database.
type Storage struct {
	FileBytes int64       `json:"file_bytes"`
	WALBytes  int64       `json:"wal_bytes"`
	FreeBytes int64       `json:"free_bytes"` // reusable pages; VACUUM returns them to the OS
	Tables    []TableStat `json:"tables"`
	Orphans   int         `json:"orphans"` // stored posts no task matches
}

// StorageStats measures table sizes (dbstat when compiled in, row counts
// always). It reads every page once, so it is meant for the data page, not
// for polling.
func (s *Store) StorageStats(ctx context.Context) Storage {
	var st Storage
	var pages, free, psize int64
	s.DB.QueryRowContext(ctx, `PRAGMA page_count`).Scan(&pages)
	s.DB.QueryRowContext(ctx, `PRAGMA freelist_count`).Scan(&free)
	s.DB.QueryRowContext(ctx, `PRAGMA page_size`).Scan(&psize)
	st.FileBytes, st.FreeBytes = pages*psize, free*psize
	st.WALBytes = fileSize(s.Path + "-wal")
	sizes := map[string]int64{}
	if rows, err := s.DB.QueryContext(ctx, `SELECT COALESCE(t.tbl_name, d.name), SUM(d.pgsize) FROM dbstat d LEFT JOIN sqlite_schema t ON t.name=d.name GROUP BY 1`); err == nil {
		for rows.Next() {
			var n string
			var b int64
			rows.Scan(&n, &b)
			sizes[n] = b
		}
		rows.Close()
	}
	for _, t := range []string{"posts", "task_matches", "observations", "outbox", "runs", "events", "tombstones", "checkpoints"} {
		ts := TableStat{Name: t, Bytes: sizes[t]}
		s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM `+t).Scan(&ts.Rows)
		st.Tables = append(st.Tables, ts)
	}
	s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM posts p WHERE NOT EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=p.post_id)`).Scan(&st.Orphans)
	return st
}

// UsedBytes is the database size minus reusable free pages.
func (s *Store) UsedBytes(ctx context.Context) int64 {
	var pages, free, psize int64
	s.DB.QueryRowContext(ctx, `PRAGMA page_count`).Scan(&pages)
	s.DB.QueryRowContext(ctx, `PRAGMA freelist_count`).Scan(&free)
	s.DB.QueryRowContext(ctx, `PRAGMA page_size`).Scan(&psize)
	return (pages - free) * psize
}

// OldestPostAt returns the created_at of the oldest stored post (0 if none).
func (s *Store) OldestPostAt(ctx context.Context) int64 {
	var t sql.NullInt64
	s.DB.QueryRowContext(ctx, `SELECT MIN(created_at) FROM posts`).Scan(&t)
	return t.Int64
}

// Compact rewrites the database file without free pages (VACUUM). It needs
// free disk space of about the database size and blocks writes while it
// runs, so it is only ever started by the user.
func (s *Store) Compact(ctx context.Context) error {
	if _, err := s.DB.ExecContext(ctx, `VACUUM`); err != nil {
		return err
	}
	_, err := s.DB.ExecContext(ctx, `PRAGMA wal_checkpoint(TRUNCATE)`)
	return err
}

// ---------- short-lived caches for polled aggregates ----------

type cached struct {
	mu      sync.Mutex
	at      time.Time
	counts  map[string]int
	missAt  time.Time
	missGr  time.Duration
	missing map[int64]int
}

const cacheTTL = 30 * time.Second

func (s *Store) invalidate() {
	s.cache.mu.Lock()
	s.cache.at, s.cache.missAt = time.Time{}, time.Time{}
	s.cache.mu.Unlock()
}
