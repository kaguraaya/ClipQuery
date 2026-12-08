package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"strconv"
	"strings"
	"time"

	"xmonitor/internal/model"
)

// ---------- outbox ----------

// OutboxItem is a queued notification.
type OutboxItem struct {
	ID        int64       `json:"id"`
	TargetID  int64       `json:"target_id"`
	Target    string      `json:"target"`
	PostID    string      `json:"post_id"`
	TaskIDs   string      `json:"task_ids"`
	TaskNames string      `json:"task_names"`
	Tags      string      `json:"tags"`
	Mode      string      `json:"mode"`
	Title     string      `json:"title"`
	Body      string      `json:"body"`
	Status    string      `json:"status"`
	Attempts  int         `json:"attempts"`
	NextAt    time.Time   `json:"next_at"`
	LastError string      `json:"last_error"`
	RespCode  string      `json:"resp_code"`
	CreatedAt time.Time   `json:"created_at"`
	SentAt    *time.Time  `json:"sent_at,omitempty"`
	Post      *model.Post `json:"post,omitempty"`
}

const outboxCols = `o.id,o.target_id,COALESCE(tg.name,''),o.post_id,o.task_ids,o.tags,o.mode,o.title,o.body,o.status,o.attempts,o.next_at,o.last_error,o.resp_code,o.created_at,o.sent_at`

func scanOutbox(sc interface{ Scan(...any) error }) (*OutboxItem, error) {
	var o OutboxItem
	var next, created int64
	var sent sql.NullInt64
	if err := sc.Scan(&o.ID, &o.TargetID, &o.Target, &o.PostID, &o.TaskIDs, &o.Tags, &o.Mode, &o.Title, &o.Body, &o.Status, &o.Attempts, &next, &o.LastError, &o.RespCode, &created, &sent); err != nil {
		return nil, err
	}
	o.NextAt, o.CreatedAt, o.SentAt = time.Unix(next, 0).UTC(), time.Unix(created, 0).UTC(), fromUnix(sent)
	return &o, nil
}

// DueOutbox returns pending items whose next attempt is due.
func (s *Store) DueOutbox(ctx context.Context, now time.Time, limit int) ([]*OutboxItem, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT `+outboxCols+` FROM outbox o LEFT JOIN targets tg ON tg.id=o.target_id
		WHERE o.status IN ('pending','retry') AND o.next_at <= ? ORDER BY o.target_id, o.id LIMIT ?`, now.Unix(), limit)
	if err != nil {
		return nil, err
	}
	var out []*OutboxItem
	for rows.Next() {
		o, err := scanOutbox(rows)
		if err != nil {
			rows.Close()
			return nil, err
		}
		out = append(out, o)
	}
	rows.Close()
	return out, s.attachPosts(ctx, out)
}

func (s *Store) attachPosts(ctx context.Context, items []*OutboxItem) error {
	for _, o := range items {
		if o.PostID == "" {
			continue
		}
		p, err := s.GetPost(ctx, o.PostID)
		if err == nil {
			o.Post = p
		}
		names, _ := s.taskNames(ctx, o.TaskIDs)
		o.TaskNames = names
	}
	return nil
}

func (s *Store) taskNames(ctx context.Context, ids string) (string, error) {
	var names []string
	for _, id := range strings.Split(ids, ",") {
		if id == "" {
			continue
		}
		var n string
		if err := s.DB.QueryRowContext(ctx, `SELECT name FROM tasks WHERE id=?`, id).Scan(&n); err == nil {
			names = append(names, n)
		}
	}
	return strings.Join(names, "、"), nil
}

// NextOutboxDue returns when the next pending item is due (zero if none).
func (s *Store) NextOutboxDue(ctx context.Context) time.Time {
	var n sql.NullInt64
	s.DB.QueryRowContext(ctx, `SELECT MIN(next_at) FROM outbox WHERE status IN ('pending','retry')`).Scan(&n)
	if !n.Valid {
		return time.Time{}
	}
	return time.Unix(n.Int64, 0)
}

// MarkOutbox updates delivery state for a set of items.
func (s *Store) MarkOutbox(ctx context.Context, ids []int64, status string, attempts int, next time.Time, lastErr, code string) error {
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	now := time.Now().Unix()
	for _, id := range ids {
		var sent any
		if status == "sent" {
			sent = now
		}
		if _, err := tx.ExecContext(ctx, `UPDATE outbox SET status=?, attempts=?, next_at=?, last_error=?, resp_code=?, sent_at=COALESCE(?, sent_at) WHERE id=?`,
			status, attempts, next.Unix(), lastErr, code, sent, id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// ResendOutbox puts an item back into the queue.
func (s *Store) ResendOutbox(ctx context.Context, id int64) error {
	_, err := s.DB.ExecContext(ctx, `UPDATE outbox SET status='pending', attempts=0, next_at=?, last_error='' WHERE id=?`, time.Now().Unix(), id)
	return err
}

// DropOutbox discards a pending/failed item.
func (s *Store) DropOutbox(ctx context.Context, id int64) error {
	_, err := s.DB.ExecContext(ctx, `UPDATE outbox SET status='dropped' WHERE id=? AND status<>'sent'`, id)
	return err
}

// EnqueueMessage queues a free-form message (alerts, tests).
func (s *Store) EnqueueMessage(ctx context.Context, targetID int64, dedup, title, body, tags string) error {
	now := time.Now().Unix()
	_, err := s.DB.ExecContext(ctx, `INSERT INTO outbox(target_id,dedup,title,body,tags,mode,status,next_at,created_at) VALUES(?,?,?,?,?,'instant','pending',?,?)
		ON CONFLICT(target_id,dedup) DO NOTHING`, targetID, dedup, title, body, tags, now, now)
	return err
}

// ListOutbox lists recent outbox items, optionally filtered by status.
func (s *Store) ListOutbox(ctx context.Context, status string, limit int) ([]*OutboxItem, error) {
	q := `SELECT ` + outboxCols + ` FROM outbox o LEFT JOIN targets tg ON tg.id=o.target_id`
	var args []any
	if status != "" {
		q += ` WHERE o.status=?`
		args = append(args, status)
	}
	q += ` ORDER BY o.id DESC LIMIT ?`
	args = append(args, limit)
	rows, err := s.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	var out []*OutboxItem
	for rows.Next() {
		o, err := scanOutbox(rows)
		if err != nil {
			rows.Close()
			return nil, err
		}
		out = append(out, o)
	}
	rows.Close()
	return out, s.attachPosts(ctx, out)
}

// OutboxStats summarizes the queue.
type OutboxStats struct {
	Pending  int        `json:"pending"`
	Failed   int        `json:"failed"`
	Sent24h  int        `json:"sent_24h"`
	LastSent *time.Time `json:"last_sent,omitempty"`
	Oldest   *time.Time `json:"oldest_pending,omitempty"`
}

// GetOutboxStats returns queue counters.
func (s *Store) GetOutboxStats(ctx context.Context) OutboxStats {
	var st OutboxStats
	var last, oldest sql.NullInt64
	s.DB.QueryRowContext(ctx, `SELECT
		COALESCE(SUM(status IN ('pending','retry')),0), COALESCE(SUM(status='failed'),0),
		COALESCE(SUM(status='sent' AND sent_at >= ?),0), MAX(sent_at),
		MIN(CASE WHEN status IN ('pending','retry') THEN created_at END) FROM outbox`, time.Now().Add(-24*time.Hour).Unix()).
		Scan(&st.Pending, &st.Failed, &st.Sent24h, &last, &oldest)
	st.LastSent, st.Oldest = fromUnix(last), fromUnix(oldest)
	return st
}

// ---------- posts ----------

const postCols = `p.post_id,p.screen,p.screen_raw,p.name,p.text,p.url,p.created_at,p.kind,p.media,p.hashtags,p.quote_text,p.avatar,p.first_seen,p.last_seen`

func scanPost(sc interface{ Scan(...any) error }, extra ...any) (*model.Post, error) {
	var p model.Post
	var created, fs, ls int64
	var media, tags string
	dst := []any{&p.ID, &p.Screen, &p.ScreenRaw, &p.Name, &p.Text, &p.URL, &created, &p.Kind, &media, &tags, &p.QuoteText, &p.Avatar, &fs, &ls}
	if err := sc.Scan(append(dst, extra...)...); err != nil {
		return nil, err
	}
	p.CreatedAt, p.FirstSeen, p.LastSeen = time.Unix(created, 0).UTC(), time.Unix(fs, 0).UTC(), time.Unix(ls, 0).UTC()
	if media != "" {
		json.Unmarshal([]byte(media), &p.Media)
	}
	if tags != "" {
		p.Hashtags = strings.Fields(tags)
	}
	return &p, nil
}

// GetPost returns one post.
func (s *Store) GetPost(ctx context.Context, id string) (*model.Post, error) {
	return scanPost(s.DB.QueryRowContext(ctx, `SELECT `+postCols+` FROM posts p WHERE p.post_id=?`, id))
}

// PostFilter selects posts for the history view.
type PostFilter struct {
	TaskID  int64
	Source  string
	Q       string
	Account string
	From    time.Time
	To      time.Time
	Missing bool // seen by RSSHub but not Yahoo
	Limit   int
	Offset  int
}

// ListPosts returns matched posts (only posts matched by at least one task,
// or by the given task) newest first, plus a total count.
func (s *Store) ListPosts(ctx context.Context, f PostFilter) ([]*model.Post, int, error) {
	var where []string
	var args []any
	from := `posts p`
	if f.TaskID > 0 {
		// Drive from this task's matches (CROSS JOIN fixes the join order),
		// so a small task is fast however many posts other tasks have.
		from = `task_matches m0 CROSS JOIN posts p`
		where = append(where, `m0.task_id=? AND p.post_id=m0.post_id`)
		args = append(args, f.TaskID)
	} else if f.Missing {
		// Drive from the small RSSHub observation set.
		from = `observations ro INDEXED BY obs_source CROSS JOIN posts p`
		where = append(where, `ro.source='rsshub' AND p.post_id=ro.post_id AND EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=p.post_id)`)
	} else {
		where = append(where, `EXISTS(SELECT 1 FROM task_matches m WHERE m.post_id=p.post_id)`)
	}
	if f.Source != "" {
		where = append(where, `EXISTS(SELECT 1 FROM observations o WHERE o.post_id=p.post_id AND o.source=?)`)
		args = append(args, f.Source)
	}
	if f.Missing {
		where = append(where, `EXISTS(SELECT 1 FROM observations o WHERE o.post_id=p.post_id AND o.source='rsshub') AND NOT EXISTS(SELECT 1 FROM observations o WHERE o.post_id=p.post_id AND o.source='yahoo')`)
	}
	if f.Q != "" {
		where = append(where, `(p.text LIKE ? ESCAPE '\' OR p.name LIKE ? ESCAPE '\' OR p.hashtags LIKE ? ESCAPE '\')`)
		like := "%" + escapeLike(f.Q) + "%"
		args = append(args, like, like, like)
	}
	if f.Account != "" {
		where = append(where, `p.screen=?`)
		args = append(args, strings.ToLower(strings.TrimPrefix(f.Account, "@")))
	}
	if !f.From.IsZero() {
		where = append(where, `p.created_at >= ?`)
		args = append(args, f.From.Unix())
	}
	if !f.To.IsZero() {
		where = append(where, `p.created_at < ?`)
		args = append(args, f.To.Unix())
	}
	w := " WHERE " + strings.Join(where, " AND ")
	// The total is counted only up to CountCap (the UI shows "10000+"), so
	// paging through a large history does not re-count it every time.
	var total int
	if err := s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM (SELECT 1 FROM `+from+w+` LIMIT ?)`, append(args, CountCap+1)...).Scan(&total); err != nil {
		return nil, 0, err
	}
	if f.Limit <= 0 || f.Limit > 200 {
		f.Limit = 50
	}
	q := `SELECT ` + postCols + `,
		(SELECT GROUP_CONCAT(source) FROM observations o WHERE o.post_id=p.post_id),
		(SELECT GROUP_CONCAT(t.name, '、') FROM task_matches m JOIN tasks t ON t.id=m.task_id WHERE m.post_id=p.post_id)
		FROM ` + from + w + ` ORDER BY p.created_at DESC, p.post_id DESC LIMIT ? OFFSET ?`
	rows, err := s.DB.QueryContext(ctx, q, append(args, f.Limit, f.Offset)...)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()
	var out []*model.Post
	for rows.Next() {
		var src, tasks sql.NullString
		p, err := scanPost(rows, &src, &tasks)
		if err != nil {
			return nil, 0, err
		}
		p.Sources, p.MatchTasks = src.String, tasks.String
		out = append(out, p)
	}
	return out, total, rows.Err()
}

// CountCap bounds result counting in ListPosts; a total of CountCap+1 means
// "more than CountCap".
const CountCap = 10000

func escapeLike(s string) string {
	r := strings.NewReplacer(`\`, `\\`, `%`, `\%`, `_`, `\_`)
	return r.Replace(s)
}

// MissingCounts returns per-task counts of posts seen by RSSHub but not by
// Yahoo, older than grace (candidates for "Yahoo missed this").
func (s *Store) MissingCounts(ctx context.Context, grace time.Duration) map[int64]int {
	s.cache.mu.Lock()
	if time.Since(s.cache.missAt) < cacheTTL && s.cache.missGr == grace {
		m := s.cache.missing
		s.cache.mu.Unlock()
		return m
	}
	s.cache.mu.Unlock()
	out := map[int64]int{}
	// Driven from the RSSHub observations (a small subset) via obs_source.
	rows, err := s.DB.QueryContext(ctx, `SELECT m.task_id, COUNT(*) FROM observations o INDEXED BY obs_source
		JOIN posts p ON p.post_id=o.post_id JOIN task_matches m ON m.post_id=o.post_id
		WHERE o.source='rsshub' AND p.created_at < ?
		AND NOT EXISTS(SELECT 1 FROM observations y WHERE y.post_id=o.post_id AND y.source='yahoo') GROUP BY m.task_id`,
		time.Now().Add(-grace).Unix())
	if err != nil {
		return out
	}
	defer rows.Close()
	for rows.Next() {
		var id int64
		var n int
		rows.Scan(&id, &n)
		out[id] = n
	}
	s.cache.mu.Lock()
	s.cache.missing, s.cache.missAt, s.cache.missGr = out, time.Now(), grace
	s.cache.mu.Unlock()
	return out
}

// ---------- runs ----------

// Run is one execution record.
type Run struct {
	ID         int64     `json:"id"`
	TaskID     int64     `json:"task_id"`
	StartedAt  time.Time `json:"started_at"`
	FinishedAt time.Time `json:"finished_at"`
	Status     string    `json:"status"`
	Requests   int       `json:"requests"`
	Fetched    int       `json:"fetched"`
	NewPosts   int       `json:"new_posts"`
	Matches    int       `json:"matches"`
	Queued     int       `json:"queued"`
	Gap        bool      `json:"gap"`
	Deep       bool      `json:"deep"`
	LagMS      int64     `json:"lag_ms"`
	Error      string    `json:"error"`
	Note       string    `json:"note"`
	Repeats    int       `json:"repeats"` // >1: consecutive quiet runs merged into this row
}

// InsertRun records a run.
func (s *Store) InsertRun(ctx context.Context, r *Run) error {
	// A quiet run (ok, nothing new, no gap/deep/error) extends the previous
	// quiet row of the same task instead of adding one, as long as that row
	// is younger than quietSpan. 100 tasks at 30 s would otherwise add ~290k
	// rows a day; with merging it is ~15k, and runs that did something are
	// always kept individually.
	if r.quiet() {
		res, err := s.DB.ExecContext(ctx, `UPDATE runs SET finished_at=?, repeats=repeats+1, requests=requests+?, fetched=fetched+?,
			lag_ms=MAX(lag_ms, ?), note=? WHERE id=(SELECT id FROM runs WHERE task_id=? ORDER BY started_at DESC LIMIT 1)
			AND status='ok' AND new_posts=0 AND matches=0 AND queued=0 AND gap=0 AND deep=0 AND error='' AND started_at >= ?`,
			r.FinishedAt.UnixMilli(), r.Requests, r.Fetched, r.LagMS, r.Note, r.TaskID, r.FinishedAt.Add(-quietSpan).UnixMilli())
		if err != nil {
			return err
		}
		if n, _ := res.RowsAffected(); n == 1 {
			return nil
		}
	}
	_, err := s.DB.ExecContext(ctx, `INSERT INTO runs(task_id,started_at,finished_at,status,requests,fetched,new_posts,matches,queued,gap,deep,lag_ms,error,note)
		VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)`, r.TaskID, r.StartedAt.UnixMilli(), r.FinishedAt.UnixMilli(), r.Status, r.Requests, r.Fetched, r.NewPosts, r.Matches, r.Queued, b2i(r.Gap), b2i(r.Deep), r.LagMS, r.Error, r.Note)
	return err
}

// quietSpan bounds how long one merged row of quiet runs may cover, which
// also bounds the error of time-windowed request sums.
const quietSpan = 10 * time.Minute

func (r *Run) quiet() bool {
	return r.Status == "ok" && r.NewPosts == 0 && r.Matches == 0 && r.Queued == 0 && !r.Gap && !r.Deep && r.Error == ""
}

// ListRuns lists recent runs of a task (0 = all tasks).
func (s *Store) ListRuns(ctx context.Context, taskID int64, limit int) ([]*Run, error) {
	q := `SELECT id,task_id,started_at,finished_at,status,requests,fetched,new_posts,matches,queued,gap,deep,lag_ms,error,note,repeats FROM runs`
	var args []any
	if taskID > 0 {
		q += ` WHERE task_id=?`
		args = append(args, taskID)
	}
	q += ` ORDER BY id DESC LIMIT ?`
	args = append(args, limit)
	rows, err := s.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []*Run
	for rows.Next() {
		var r Run
		var st, fi int64
		var gap, deep int
		if err := rows.Scan(&r.ID, &r.TaskID, &st, &fi, &r.Status, &r.Requests, &r.Fetched, &r.NewPosts, &r.Matches, &r.Queued, &gap, &deep, &r.LagMS, &r.Error, &r.Note, &r.Repeats); err != nil {
			return nil, err
		}
		r.StartedAt, r.FinishedAt, r.Gap, r.Deep = time.UnixMilli(st).UTC(), time.UnixMilli(fi).UTC(), gap == 1, deep == 1
		out = append(out, &r)
	}
	return out, rows.Err()
}

// RequestsSince counts upstream requests recorded since t.
func (s *Store) RequestsSince(ctx context.Context, t time.Time) int {
	var n int
	s.DB.QueryRowContext(ctx, `SELECT COALESCE(SUM(requests),0) FROM runs WHERE started_at >= ?`, t.UnixMilli()).Scan(&n)
	return n
}

// ---------- events ----------

// Event is a log/alert entry.
type Event struct {
	ID      int64     `json:"id"`
	At      time.Time `json:"at"`
	Level   string    `json:"level"`
	Scope   string    `json:"scope"`
	Message string    `json:"message"`
}

// AddEvent records an event.
func (s *Store) AddEvent(ctx context.Context, level, scope, msg string) {
	s.DB.ExecContext(ctx, `INSERT INTO events(at,level,scope,message) VALUES(?,?,?,?)`, time.Now().Unix(), level, scope, msg)
}

// ListEvents returns recent events.
func (s *Store) ListEvents(ctx context.Context, level string, limit int) ([]*Event, error) {
	q := `SELECT id,at,level,scope,message FROM events`
	var args []any
	if level != "" {
		q += ` WHERE level=?`
		args = append(args, level)
	}
	q += ` ORDER BY id DESC LIMIT ?`
	args = append(args, limit)
	rows, err := s.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []*Event
	for rows.Next() {
		var e Event
		var at int64
		rows.Scan(&e.ID, &at, &e.Level, &e.Scope, &e.Message)
		e.At = time.Unix(at, 0).UTC()
		out = append(out, &e)
	}
	return out, rows.Err()
}

// ---------- targets ----------

// ListTargets returns notification targets (never the key itself).
func (s *Store) ListTargets(ctx context.Context) ([]*model.Target, error) {
	rows, err := s.DB.QueryContext(ctx, `SELECT id,name,kind,key_hint,length(key_enc)>0,api_url,enabled,is_alert,created_at,last_ok,last_err FROM targets ORDER BY id`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []*model.Target{}
	for rows.Next() {
		var t model.Target
		var en, al, hk int
		var ca int64
		var lo sql.NullInt64
		var hasKey sql.NullInt64
		if err := rows.Scan(&t.ID, &t.Name, &t.Kind, &t.KeyHint, &hasKey, &t.APIURL, &en, &al, &ca, &lo, &t.LastErr); err != nil {
			return nil, err
		}
		_ = hk
		t.HasKey, t.Enabled, t.IsAlert = hasKey.Int64 == 1, en == 1, al == 1
		t.Created, t.LastOK = time.Unix(ca, 0).UTC(), fromUnix(lo)
		out = append(out, &t)
	}
	return out, rows.Err()
}

// TargetKey returns the encrypted key blob of a target.
func (s *Store) TargetKey(ctx context.Context, id int64) ([]byte, string, error) {
	var b []byte
	var api string
	err := s.DB.QueryRowContext(ctx, `SELECT key_enc, api_url FROM targets WHERE id=?`, id).Scan(&b, &api)
	return b, api, err
}

// SaveTarget inserts or updates a target. keyEnc nil keeps the existing key.
func (s *Store) SaveTarget(ctx context.Context, t *model.Target, keyEnc []byte) error {
	if t.ID == 0 {
		res, err := s.DB.ExecContext(ctx, `INSERT INTO targets(name,kind,key_enc,key_hint,api_url,enabled,is_alert,created_at) VALUES(?,?,?,?,?,?,?,?)`,
			t.Name, "serverchan", keyEnc, t.KeyHint, t.APIURL, b2i(t.Enabled), b2i(t.IsAlert), time.Now().Unix())
		if err != nil {
			return err
		}
		t.ID, _ = res.LastInsertId()
		return nil
	}
	if keyEnc != nil {
		_, err := s.DB.ExecContext(ctx, `UPDATE targets SET name=?,key_enc=?,key_hint=?,api_url=?,enabled=?,is_alert=? WHERE id=?`,
			t.Name, keyEnc, t.KeyHint, t.APIURL, b2i(t.Enabled), b2i(t.IsAlert), t.ID)
		return err
	}
	_, err := s.DB.ExecContext(ctx, `UPDATE targets SET name=?,api_url=?,enabled=?,is_alert=? WHERE id=?`,
		t.Name, t.APIURL, b2i(t.Enabled), b2i(t.IsAlert), t.ID)
	return err
}

// DeleteTarget removes a target and its pending items.
func (s *Store) DeleteTarget(ctx context.Context, id int64) error {
	if _, err := s.DB.ExecContext(ctx, `UPDATE outbox SET status='dropped' WHERE target_id=? AND status IN ('pending','retry')`, id); err != nil {
		return err
	}
	_, err := s.DB.ExecContext(ctx, `DELETE FROM targets WHERE id=?`, id)
	return err
}

// TargetResult records delivery result on a target.
func (s *Store) TargetResult(ctx context.Context, id int64, ok bool, msg string) {
	if ok {
		s.DB.ExecContext(ctx, `UPDATE targets SET last_ok=?, last_err='' WHERE id=?`, time.Now().Unix(), id)
	} else {
		s.DB.ExecContext(ctx, `UPDATE targets SET last_err=? WHERE id=?`, msg, id)
	}
}

// ---------- maintenance ----------

// Cleanup applies retention: runs/events/sent outbox older than days.
// Posts are kept long-term unless postDays > 0.
func (s *Store) Cleanup(ctx context.Context, days, postDays int) error {
	cut := time.Now().AddDate(0, 0, -days)
	for _, k := range []string{"runs", "events", "outbox"} {
		if _, err := s.PurgeKind(ctx, k, cut); err != nil {
			return err
		}
	}
	if postDays > 0 {
		if _, err := s.DeleteMatches(ctx, DeleteScope{To: time.Now().AddDate(0, 0, -postDays).Unix()}); err != nil {
			return err
		}
	}
	if _, err := s.SweepOrphans(ctx, time.Hour); err != nil {
		return err
	}
	// Keep planner statistics current as tables grow (cheap; SQLite only
	// re-analyzes tables whose size changed a lot).
	s.DB.ExecContext(ctx, `PRAGMA optimize`)
	_, err := s.DB.ExecContext(ctx, `PRAGMA wal_checkpoint(TRUNCATE)`)
	return err
}

// Counts returns overall counters for the dashboard.
func (s *Store) Counts(ctx context.Context) map[string]int {
	s.cache.mu.Lock()
	if time.Since(s.cache.at) < cacheTTL {
		c := s.cache.counts
		s.cache.mu.Unlock()
		return c
	}
	s.cache.mu.Unlock()
	out := map[string]int{}
	var posts, matches, m24 int
	s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM posts`).Scan(&posts)
	s.DB.QueryRowContext(ctx, `SELECT COALESCE(SUM(match_total),0) FROM tasks`).Scan(&matches)
	s.DB.QueryRowContext(ctx, `SELECT COUNT(*) FROM task_matches INDEXED BY matches_time WHERE matched_at >= ?`, time.Now().Add(-24*time.Hour).Unix()).Scan(&m24)
	out["posts"], out["matches"], out["matches_24h"] = posts, matches, m24
	s.cache.mu.Lock()
	s.cache.counts, s.cache.at = out, time.Now()
	s.cache.mu.Unlock()
	return out
}

// DBSize returns the size in bytes of the db (+wal).
func (s *Store) DBSize(ctx context.Context) int64 {
	var pc, ps int64
	s.DB.QueryRowContext(ctx, `PRAGMA page_count`).Scan(&pc)
	s.DB.QueryRowContext(ctx, `PRAGMA page_size`).Scan(&ps)
	return pc * ps
}

// ExportPosts streams matched posts for export.
func (s *Store) ExportPosts(ctx context.Context, f PostFilter, fn func(*model.Post) error) error {
	f.Limit = 200
	for {
		posts, _, err := s.ListPosts(ctx, f)
		if err != nil {
			return err
		}
		for _, p := range posts {
			if err := fn(p); err != nil {
				return err
			}
		}
		if len(posts) < f.Limit {
			return nil
		}
		f.Offset += f.Limit
	}
}

// Itoa helper for callers.
func Itoa(n int64) string { return strconv.FormatInt(n, 10) }
