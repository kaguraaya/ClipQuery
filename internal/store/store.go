// Package store persists everything in a single SQLite file (pure Go driver,
// no CGO). All writes go through one connection, so they are naturally
// serialized; transactions are short.
package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite"

	"xmonitor/internal/model"
)

// Store wraps the database.
type Store struct {
	DB    *sql.DB
	Path  string
	cache cached
}

var migrations = []string{
	// v1
	`CREATE TABLE tasks (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		name TEXT NOT NULL,
		enabled INTEGER NOT NULL DEFAULT 1,
		config TEXT NOT NULL,
		rule_version INTEGER NOT NULL DEFAULT 1,
		notify_since INTEGER NOT NULL,
		created_at INTEGER NOT NULL,
		updated_at INTEGER NOT NULL,
		last_run_at INTEGER,
		last_ok_at INTEGER,
		last_status TEXT NOT NULL DEFAULT 'new',
		last_error TEXT NOT NULL DEFAULT '',
		last_new_at INTEGER,
		consecutive_fail INTEGER NOT NULL DEFAULT 0,
		sort_order INTEGER NOT NULL DEFAULT 0
	);
	CREATE TABLE posts (
		post_id TEXT PRIMARY KEY,
		screen TEXT NOT NULL,
		screen_raw TEXT NOT NULL,
		name TEXT NOT NULL DEFAULT '',
		text TEXT NOT NULL DEFAULT '',
		url TEXT NOT NULL,
		created_at INTEGER NOT NULL,
		kind TEXT NOT NULL DEFAULT 'unknown',
		media TEXT NOT NULL DEFAULT '',
		hashtags TEXT NOT NULL DEFAULT '',
		quote_text TEXT NOT NULL DEFAULT '',
		avatar TEXT NOT NULL DEFAULT '',
		first_seen INTEGER NOT NULL,
		last_seen INTEGER NOT NULL
	);
	CREATE INDEX posts_created ON posts(created_at);
	CREATE INDEX posts_screen ON posts(screen, created_at);
	CREATE TABLE observations (
		post_id TEXT NOT NULL,
		source TEXT NOT NULL,
		first_seen INTEGER NOT NULL,
		last_seen INTEGER NOT NULL,
		PRIMARY KEY (post_id, source)
	) WITHOUT ROWID;
	CREATE TABLE task_matches (
		task_id INTEGER NOT NULL,
		post_id TEXT NOT NULL,
		matched_at INTEGER NOT NULL,
		rule_version INTEGER NOT NULL,
		notify_state TEXT NOT NULL,
		PRIMARY KEY (task_id, post_id)
	) WITHOUT ROWID;
	CREATE INDEX matches_time ON task_matches(matched_at);
	CREATE INDEX matches_post ON task_matches(post_id);
	CREATE TABLE checkpoints (
		qkey TEXT PRIMARY KEY,
		source TEXT NOT NULL,
		query TEXT NOT NULL,
		boundary_at INTEGER NOT NULL DEFAULT 0,
		last_ok_at INTEGER NOT NULL DEFAULT 0,
		deep_at INTEGER NOT NULL DEFAULT 0,
		gap_cursor TEXT NOT NULL DEFAULT '',
		gap_from INTEGER NOT NULL DEFAULT 0,
		gap_until INTEGER NOT NULL DEFAULT 0,
		updated_at INTEGER NOT NULL DEFAULT 0
	);
	CREATE TABLE targets (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		name TEXT NOT NULL,
		kind TEXT NOT NULL DEFAULT 'serverchan',
		key_enc BLOB,
		key_hint TEXT NOT NULL DEFAULT '',
		api_url TEXT NOT NULL DEFAULT '',
		enabled INTEGER NOT NULL DEFAULT 1,
		is_alert INTEGER NOT NULL DEFAULT 0,
		created_at INTEGER NOT NULL,
		last_ok INTEGER,
		last_err TEXT NOT NULL DEFAULT ''
	);
	CREATE TABLE outbox (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		target_id INTEGER NOT NULL,
		dedup TEXT NOT NULL,
		post_id TEXT NOT NULL DEFAULT '',
		task_ids TEXT NOT NULL DEFAULT '',
		tags TEXT NOT NULL DEFAULT '',
		mode TEXT NOT NULL DEFAULT 'instant',
		title TEXT NOT NULL DEFAULT '',
		body TEXT NOT NULL DEFAULT '',
		status TEXT NOT NULL DEFAULT 'pending',
		attempts INTEGER NOT NULL DEFAULT 0,
		next_at INTEGER NOT NULL,
		last_error TEXT NOT NULL DEFAULT '',
		resp_code TEXT NOT NULL DEFAULT '',
		created_at INTEGER NOT NULL,
		sent_at INTEGER,
		UNIQUE (target_id, dedup)
	);
	CREATE INDEX outbox_due ON outbox(status, next_at);
	CREATE TABLE runs (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		task_id INTEGER NOT NULL,
		started_at INTEGER NOT NULL,
		finished_at INTEGER NOT NULL,
		status TEXT NOT NULL,
		requests INTEGER NOT NULL DEFAULT 0,
		fetched INTEGER NOT NULL DEFAULT 0,
		new_posts INTEGER NOT NULL DEFAULT 0,
		matches INTEGER NOT NULL DEFAULT 0,
		queued INTEGER NOT NULL DEFAULT 0,
		gap INTEGER NOT NULL DEFAULT 0,
		deep INTEGER NOT NULL DEFAULT 0,
		lag_ms INTEGER NOT NULL DEFAULT 0,
		error TEXT NOT NULL DEFAULT '',
		note TEXT NOT NULL DEFAULT ''
	);
	CREATE INDEX runs_task ON runs(task_id, started_at);
	CREATE TABLE events (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		at INTEGER NOT NULL,
		level TEXT NOT NULL,
		scope TEXT NOT NULL,
		message TEXT NOT NULL
	);
	CREATE INDEX events_at ON events(at);
	CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);`,
	// v2: keep per-poll queries independent of database size.
	//  - tasks.match_total is maintained on ingest/delete instead of a
	//    COUNT over task_matches on every list.
	//  - runs.repeats lets consecutive quiet runs share one row.
	//  - obs_source drives "missing" queries from the (small) RSSHub set.
	//  - runs_at serves the request-budget sums.
	`ALTER TABLE tasks ADD COLUMN match_total INTEGER NOT NULL DEFAULT 0;
	UPDATE tasks SET match_total = (SELECT COUNT(*) FROM task_matches m WHERE m.task_id = tasks.id);
	ALTER TABLE runs ADD COLUMN repeats INTEGER NOT NULL DEFAULT 1;
	CREATE INDEX obs_source ON observations(source);
	CREATE INDEX runs_at ON runs(started_at);
	CREATE TABLE tombstones (
		task_id INTEGER NOT NULL,
		post_id TEXT NOT NULL,
		deleted_at INTEGER NOT NULL,
		PRIMARY KEY (task_id, post_id)
	) WITHOUT ROWID;`,
}

// Open opens (and migrates) the database at path.
func Open(path string) (*Store, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, err
	}
	dsn := "file:" + filepath.ToSlash(path) +
		"?_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)&_pragma=synchronous(NORMAL)" +
		"&_pragma=foreign_keys(ON)&_pragma=cache_size(-2000)&_pragma=temp_store(FILE)&_txlock=immediate"
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	db.SetConnMaxIdleTime(0)
	s := &Store{DB: db, Path: path}
	if err := s.migrate(); err != nil {
		db.Close()
		return nil, err
	}
	return s, nil
}

func fileSize(p string) int64 {
	if fi, err := os.Stat(p); err == nil {
		return fi.Size()
	}
	return 0
}

// Close closes the database.
func (s *Store) Close() error { return s.DB.Close() }

func (s *Store) migrate() error {
	var v int
	if err := s.DB.QueryRow(`PRAGMA user_version`).Scan(&v); err != nil {
		return err
	}
	for i := v; i < len(migrations); i++ {
		tx, err := s.DB.Begin()
		if err != nil {
			return err
		}
		if _, err := tx.Exec(migrations[i]); err != nil {
			tx.Rollback()
			return fmt.Errorf("migration %d: %w", i+1, err)
		}
		if _, err := tx.Exec(fmt.Sprintf(`PRAGMA user_version = %d`, i+1)); err != nil {
			tx.Rollback()
			return err
		}
		if err := tx.Commit(); err != nil {
			return err
		}
	}
	return nil
}

// Ping verifies the database can be read and written.
func (s *Store) Ping(ctx context.Context) error {
	_, err := s.DB.ExecContext(ctx, `INSERT INTO settings(key,value) VALUES('_ping',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value`, time.Now().Unix())
	return err
}

// Backup writes a consistent online copy using VACUUM INTO (never copies the
// live WAL files directly).
func (s *Store) Backup(ctx context.Context, dest string) error {
	if _, err := os.Stat(dest); err == nil {
		return fmt.Errorf("目标文件已存在: %s", dest)
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o700); err != nil {
		return err
	}
	_, err := s.DB.ExecContext(ctx, `VACUUM INTO ?`, dest)
	return err
}

func unix(t time.Time) int64 {
	if t.IsZero() {
		return 0
	}
	return t.Unix()
}

func fromUnix(n sql.NullInt64) *time.Time {
	if !n.Valid || n.Int64 == 0 {
		return nil
	}
	t := time.Unix(n.Int64, 0).UTC()
	return &t
}

// ---------- settings ----------

// GetSetting returns a setting or def.
func (s *Store) GetSetting(ctx context.Context, key, def string) string {
	var v string
	if err := s.DB.QueryRowContext(ctx, `SELECT value FROM settings WHERE key=?`, key).Scan(&v); err != nil {
		return def
	}
	return v
}

// SetSetting upserts a setting.
func (s *Store) SetSetting(ctx context.Context, key, value string) error {
	_, err := s.DB.ExecContext(ctx, `INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value`, key, value)
	return err
}

// ---------- tasks ----------

// TaskRow is a task plus runtime status.
type TaskRow struct {
	model.Task
	LastRunAt       *time.Time `json:"last_run_at,omitempty"`
	LastOKAt        *time.Time `json:"last_ok_at,omitempty"`
	LastNewAt       *time.Time `json:"last_new_at,omitempty"`
	LastStatus      string     `json:"last_status"`
	LastError       string     `json:"last_error"`
	ConsecutiveFail int        `json:"consecutive_fail"`
	MatchCount      int        `json:"match_count"`
	Matches24h      int        `json:"matches_24h"`
	MissingCount    int        `json:"missing_count"`
	OpenGaps        int        `json:"open_gaps"`
}

const taskCols = `t.id,t.name,t.enabled,t.config,t.rule_version,t.notify_since,t.created_at,t.updated_at,t.last_run_at,t.last_ok_at,t.last_new_at,t.last_status,t.last_error,t.consecutive_fail,t.match_total`

func scanTask(sc interface{ Scan(...any) error }) (*TaskRow, error) {
	var r TaskRow
	var cfg string
	var en int
	var ns, ca, ua int64
	var lr, lo, ln sql.NullInt64
	if err := sc.Scan(&r.ID, &r.Name, &en, &cfg, &r.RuleVersion, &ns, &ca, &ua, &lr, &lo, &ln, &r.LastStatus, &r.LastError, &r.ConsecutiveFail, &r.MatchCount); err != nil {
		return nil, err
	}
	id, name, rv, mc := r.ID, r.Name, r.RuleVersion, r.MatchCount
	if err := json.Unmarshal([]byte(cfg), &r.Task); err != nil {
		return nil, fmt.Errorf("task %d config: %w", id, err)
	}
	r.ID, r.Name, r.RuleVersion, r.Enabled, r.MatchCount = id, name, rv, en == 1, mc
	r.Task.Fill()
	// A damaged or hand-edited config must never make the scheduler spin
	// (interval 0) or panic; clamp to the UI minimum.
	if r.IntervalSec < model.MinIntervalSec {
		r.IntervalSec = model.MinIntervalSec
	}
	r.NotifySince = time.Unix(ns, 0).UTC()
	r.CreatedAt = time.Unix(ca, 0).UTC()
	r.UpdatedAt = time.Unix(ua, 0).UTC()
	r.LastRunAt, r.LastOKAt, r.LastNewAt = fromUnix(lr), fromUnix(lo), fromUnix(ln)
	return &r, nil
}

// ListTasks returns all tasks with match counters.
func (s *Store) ListTasks(ctx context.Context) ([]*TaskRow, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+taskCols+` FROM tasks t ORDER BY t.sort_order, t.id`)
	if err != nil {
		return nil, err
	}
	var out []*TaskRow
	for rows.Next() {
		r, err := scanTask(rows)
		if err != nil {
			rows.Close()
			return nil, err
		}
		out = append(out, r)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}
	// Totals come from tasks.match_total; the 24 h figure is a range scan
	// of the matched_at index, so its cost follows recent volume, not
	// database size.
	cnt, err := s.DB.QueryContext(ctx, `SELECT task_id, COUNT(*) FROM task_matches INDEXED BY matches_time WHERE matched_at >= ? GROUP BY task_id`,
		time.Now().Add(-24*time.Hour).Unix())
	if err != nil {
		return nil, err
	}
	m := map[int64]int{}
	for cnt.Next() {
		var id int64
		var n int
		cnt.Scan(&id, &n)
		m[id] = n
	}
	cnt.Close()
	for _, r := range out {
		r.Matches24h = m[r.ID]
	}
	return out, nil
}

// GetTask returns one task with its match counters.
func (s *Store) GetTask(ctx context.Context, id int64) (*TaskRow, error) {
	r, err := scanTask(s.DB.QueryRowContext(ctx, `SELECT `+taskCols+` FROM tasks t WHERE t.id=?`, id))
	if err != nil {
		return nil, err
	}
	s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM task_matches INDEXED BY matches_time WHERE matched_at >= ? AND task_id=?`,
		time.Now().Add(-24*time.Hour).Unix(), id).Scan(&r.Matches24h)
	return r, nil
}

func taskConfig(t *model.Task) (string, error) {
	c := *t
	c.ID, c.CreatedAt, c.UpdatedAt = 0, time.Time{}, time.Time{}
	b, err := json.Marshal(c)
	return string(b), err
}

// CreateTask inserts a task.
func (s *Store) CreateTask(ctx context.Context, t *model.Task) error {
	now := time.Now().UTC()
	t.CreatedAt, t.UpdatedAt, t.RuleVersion = now, now, 1
	if t.NotifySince.IsZero() {
		t.NotifySince = now
	}
	cfg, err := taskConfig(t)
	if err != nil {
		return err
	}
	res, err := s.DB.ExecContext(ctx, `INSERT INTO tasks(name,enabled,config,rule_version,notify_since,created_at,updated_at,sort_order)
		VALUES(?,?,?,?,?,?,?,(SELECT COALESCE(MAX(sort_order),0)+1 FROM tasks))`,
		t.Name, b2i(t.Enabled), cfg, t.RuleVersion, t.NotifySince.Unix(), now.Unix(), now.Unix())
	if err != nil {
		return err
	}
	t.ID, _ = res.LastInsertId()
	return nil
}

// RuleKey summarizes the parts of a task that change what it matches.
func RuleKey(in *model.Task) string {
	c := *in
	c.Fill()
	t := &c
	b, _ := json.Marshal([]any{t.Accounts, t.AllWords, t.AnyWords, t.NoneWords, t.RawQuery, t.Kinds, t.MediaOnly, t.SourceMode, t.RangeKind, t.RangeValue, t.RangeUnit, t.RangeStart, t.RangeEnd})
	return string(b)
}

// UpdateTask saves a task. When matching rules change the rule version is
// bumped and notify_since moves to now, so history is not re-pushed.
func (s *Store) UpdateTask(ctx context.Context, t *model.Task) (ruleChanged bool, err error) {
	old, err := s.GetTask(ctx, t.ID)
	if err != nil {
		return false, err
	}
	now := time.Now().UTC()
	t.CreatedAt, t.UpdatedAt = old.CreatedAt, now
	t.RuleVersion, t.NotifySince = old.RuleVersion, old.NotifySince
	if RuleKey(&old.Task) != RuleKey(t) {
		ruleChanged = true
		t.RuleVersion++
		t.NotifySince = now
	}
	if t.Enabled && !old.Enabled && now.Sub(t.NotifySince) > 0 {
		// Re-enabling after a pause: posts created while paused are still
		// within the user's intent, so notify_since stays unchanged.
	}
	cfg, err := taskConfig(t)
	if err != nil {
		return false, err
	}
	_, err = s.DB.ExecContext(ctx, `UPDATE tasks SET name=?,enabled=?,config=?,rule_version=?,notify_since=?,updated_at=? WHERE id=?`,
		t.Name, b2i(t.Enabled), cfg, t.RuleVersion, t.NotifySince.Unix(), now.Unix(), t.ID)
	return ruleChanged, err
}

// SetTaskEnabled toggles a task.
func (s *Store) SetTaskEnabled(ctx context.Context, id int64, en bool) error {
	row, err := s.GetTask(ctx, id)
	if err != nil {
		return err
	}
	row.Enabled = en
	cfg, _ := taskConfig(&row.Task)
	_, err = s.DB.ExecContext(ctx, `UPDATE tasks SET enabled=?, config=?, updated_at=? WHERE id=?`, b2i(en), cfg, time.Now().Unix(), id)
	return err
}

// DeleteTask removes a task, its runs and its matches, and the posts no
// other task matches. Deletion runs in small batches, so a large task never
// holds the write lock for long.
func (s *Store) DeleteTask(ctx context.Context, id int64) error {
	if _, err := s.DeleteMatches(ctx, DeleteScope{TaskIDs: []int64{id}}); err != nil {
		return err
	}
	if err := s.batchDelete(ctx, `DELETE FROM runs WHERE id IN (SELECT id FROM runs WHERE task_id=? LIMIT ?)`, id); err != nil {
		return err
	}
	for _, q := range []string{`DELETE FROM tombstones WHERE task_id=?`, `DELETE FROM tasks WHERE id=?`} {
		if _, err := s.DB.ExecContext(ctx, q, id); err != nil {
			return err
		}
	}
	s.invalidate()
	return nil
}

// ReorderTasks sets the display order.
func (s *Store) ReorderTasks(ctx context.Context, ids []int64) error {
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for i, id := range ids {
		if _, err := tx.ExecContext(ctx, `UPDATE tasks SET sort_order=? WHERE id=?`, i+1, id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// TaskStatus records the outcome of a run on the task row.
func (s *Store) TaskStatus(ctx context.Context, id int64, at time.Time, ok bool, status, errMsg string, hadNew bool) error {
	q := `UPDATE tasks SET last_run_at=?, last_status=?, last_error=?, consecutive_fail=CASE WHEN ? THEN 0 ELSE consecutive_fail+1 END`
	args := []any{at.Unix(), status, errMsg, ok}
	if ok {
		q += `, last_ok_at=?`
		args = append(args, at.Unix())
	}
	if hadNew {
		q += `, last_new_at=?`
		args = append(args, at.Unix())
	}
	q += ` WHERE id=?`
	args = append(args, id)
	_, err := s.DB.ExecContext(ctx, q, args...)
	return err
}

func b2i(b bool) int {
	if b {
		return 1
	}
	return 0
}

// ---------- checkpoints ----------

// Checkpoint tracks how far a query has been covered.
type Checkpoint struct {
	QKey       string
	Source     string
	Query      string
	BoundaryAt time.Time // newest created_at known to be fully covered up to the head
	LastOKAt   time.Time
	DeepAt     time.Time
	GapCursor  string
	GapFrom    time.Time // gap covers (GapFrom, GapUntil]: older posts not yet scanned
	GapUntil   time.Time
}

// GetCheckpoint loads a checkpoint (zero value when missing).
func (s *Store) GetCheckpoint(ctx context.Context, qkey string) (Checkpoint, error) {
	var c Checkpoint
	var b, l, d, gf, gu int64
	err := s.DB.QueryRowContext(ctx, `SELECT qkey,source,query,boundary_at,last_ok_at,deep_at,gap_cursor,gap_from,gap_until FROM checkpoints WHERE qkey=?`, qkey).
		Scan(&c.QKey, &c.Source, &c.Query, &b, &l, &d, &c.GapCursor, &gf, &gu)
	if errors.Is(err, sql.ErrNoRows) {
		return Checkpoint{QKey: qkey}, nil
	}
	if err != nil {
		return c, err
	}
	conv := func(n int64) time.Time {
		if n == 0 {
			return time.Time{}
		}
		return time.Unix(n, 0).UTC()
	}
	c.BoundaryAt, c.LastOKAt, c.DeepAt, c.GapFrom, c.GapUntil = conv(b), conv(l), conv(d), conv(gf), conv(gu)
	return c, nil
}

func saveCheckpoint(ctx context.Context, tx *sql.Tx, c Checkpoint) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO checkpoints(qkey,source,query,boundary_at,last_ok_at,deep_at,gap_cursor,gap_from,gap_until,updated_at)
		VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(qkey) DO UPDATE SET boundary_at=excluded.boundary_at,last_ok_at=excluded.last_ok_at,
		deep_at=excluded.deep_at,gap_cursor=excluded.gap_cursor,gap_from=excluded.gap_from,gap_until=excluded.gap_until,updated_at=excluded.updated_at`,
		c.QKey, c.Source, c.Query, unix(c.BoundaryAt), unix(c.LastOKAt), unix(c.DeepAt), c.GapCursor, unix(c.GapFrom), unix(c.GapUntil), time.Now().Unix())
	return err
}

// OpenGaps counts checkpoints with unscanned ranges, keyed by qkey.
func (s *Store) OpenGaps(ctx context.Context) (map[string]Checkpoint, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT qkey FROM checkpoints WHERE gap_until > 0`)
	if err != nil {
		return nil, err
	}
	var keys []string
	for rows.Next() {
		var k string
		rows.Scan(&k)
		keys = append(keys, k)
	}
	rows.Close()
	out := map[string]Checkpoint{}
	for _, k := range keys {
		c, err := s.GetCheckpoint(ctx, k)
		if err == nil {
			out[k] = c
		}
	}
	return out, nil
}

// KnownIDs returns which of ids already have an observation from source.
func (s *Store) KnownIDs(ctx context.Context, source string, ids []string) (map[string]bool, error) {
	out := map[string]bool{}
	if len(ids) == 0 {
		return out, nil
	}
	ph := strings.TrimSuffix(strings.Repeat("?,", len(ids)), ",")
	args := []any{source}
	for _, id := range ids {
		args = append(args, id)
	}
	rows, err := s.DB.QueryContext(ctx, `SELECT post_id FROM observations WHERE source=? AND post_id IN (`+ph+`)`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var id string
		rows.Scan(&id)
		out[id] = true
	}
	return out, rows.Err()
}

// RenameTask changes only the display name (rules, schedule and history are
// untouched, so nothing is re-pushed).
func (s *Store) RenameTask(ctx context.Context, id int64, name string) error {
	row, err := s.GetTask(ctx, id)
	if err != nil {
		return err
	}
	row.Name = name
	cfg, _ := taskConfig(&row.Task)
	_, err = s.DB.ExecContext(ctx, `UPDATE tasks SET name=?, config=?, updated_at=? WHERE id=?`, name, cfg, time.Now().Unix(), id)
	s.invalidate()
	return err
}
