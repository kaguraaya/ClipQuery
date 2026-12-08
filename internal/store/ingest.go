package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"sort"
	"strconv"
	"strings"
	"time"

	"xmonitor/internal/model"
)

// Notify states stored on task_matches.
const (
	NotifyQueued  = "queued"  // pushed into outbox
	NotifyDigest  = "digest"  // queued but folded into a digest (over per-round cap)
	NotifyHistory = "history" // created before notify_since and push_history off
	NotifyOff     = "off"     // task push disabled
	NotifyDup     = "merged"  // same target already had this post
)

// PendingMatch is a match decided by the engine, to be stored atomically.
type PendingMatch struct {
	TaskID      int64
	TaskName    string
	PostID      string
	RuleVersion int
	Notify      bool   // false -> state recorded as history/off
	OffState    string // NotifyHistory or NotifyOff when !Notify
	Targets     []int64
	Tags        string
	Mode        string // instant / digest
	MaxPerRound int
}

// IngestInput is everything one fetch round persists in a single transaction:
// posts, observations, task matches, outbox events and the checkpoint. If the
// process dies before commit nothing is recorded, so a recorded match always
// has its notification queued.
type IngestInput struct {
	Source     string
	Posts      []model.Post
	Matches    []PendingMatch
	Checkpoint *Checkpoint
}

// IngestResult reports what was new.
type IngestResult struct {
	NewPosts    int
	NewMatches  int
	Queued      int
	NewMatchIDs map[int64][]string
}

// Ingest stores a batch atomically.
func (s *Store) Ingest(ctx context.Context, in IngestInput) (IngestResult, error) {
	res := IngestResult{NewMatchIDs: map[int64][]string{}}
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return res, err
	}
	defer tx.Rollback()
	now := time.Now().Unix()
	// Matches the user deleted stay deleted even when a deep pass re-reads
	// the post (see RefetchHorizon).
	if len(in.Matches) > 0 {
		keep := in.Matches[:0:0]
		for _, m := range in.Matches {
			var one int
			err := tx.QueryRowContext(ctx, `SELECT 1 FROM tombstones WHERE task_id=? AND post_id=?`, m.TaskID, m.PostID).Scan(&one)
			if errors.Is(err, sql.ErrNoRows) {
				keep = append(keep, m)
			} else if err != nil {
				return res, err
			}
		}
		in.Matches = keep
	}
	// Only posts that some task matched are stored in full; everything that
	// was fetched still gets an observation row (post id + source + times),
	// which is all the incremental boundary logic needs. Unmatched posts
	// used to be the bulk of the database.
	matched := make(map[string]bool, len(in.Matches))
	for _, m := range in.Matches {
		matched[m.PostID] = true
	}
	for i := range in.Posts {
		p := &in.Posts[i]
		if matched[p.ID] {
			media, _ := json.Marshal(p.Media)
			if len(p.Media) == 0 {
				media = nil
			}
			tags := strings.Join(p.Hashtags, " ")
			r, err := tx.ExecContext(ctx, `INSERT INTO posts(post_id,screen,screen_raw,name,text,url,created_at,kind,media,hashtags,quote_text,avatar,first_seen,last_seen)
				VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(post_id) DO NOTHING`,
				p.ID, p.Screen, p.ScreenRaw, p.Name, p.Text, p.URL, p.CreatedAt.Unix(), p.Kind, string(media), tags, p.QuoteText, p.Avatar, now, now)
			if err != nil {
				return res, err
			}
			if n, _ := r.RowsAffected(); n == 1 {
				res.NewPosts++
			} else if in.Source == model.SourceYahoo {
				// Prefer richer data from Yahoo over RSS (kind known, media, etc).
				// The WHERE keeps steady-state rounds free of page writes.
				if _, err := tx.ExecContext(ctx, `UPDATE posts SET last_seen=?, kind=CASE WHEN kind='unknown' THEN ? ELSE kind END,
					name=CASE WHEN name='' THEN ? ELSE name END, avatar=CASE WHEN avatar='' THEN ? ELSE avatar END
					WHERE post_id=? AND (kind='unknown' OR name='' OR avatar='' OR last_seen < ?)`,
					now, p.Kind, p.Name, p.Avatar, p.ID, now-staleSeen); err != nil {
					return res, err
				}
			}
		}
		// last_seen is refreshed at most hourly, so re-reading the same head
		// page every 30 s does not rewrite the same pages every 30 s.
		if _, err := tx.ExecContext(ctx, `INSERT INTO observations(post_id,source,first_seen,last_seen) VALUES(?,?,?,?)
			ON CONFLICT(post_id,source) DO UPDATE SET last_seen=excluded.last_seen WHERE last_seen < excluded.last_seen - ?`,
			p.ID, in.Source, now, now, staleSeen); err != nil {
			return res, err
		}
	}
	instantCount := map[int64]int{}
	for _, m := range in.Matches {
		state := NotifyQueued
		if !m.Notify {
			state = m.OffState
		}
		mode := m.Mode
		if m.Notify && mode == model.PushInstant {
			instantCount[m.TaskID]++
			if m.MaxPerRound > 0 && instantCount[m.TaskID] > m.MaxPerRound {
				mode = model.PushDigest
				state = NotifyDigest
			}
		}
		r, err := tx.ExecContext(ctx, `INSERT INTO task_matches(task_id,post_id,matched_at,rule_version,notify_state) VALUES(?,?,?,?,?)
			ON CONFLICT(task_id,post_id) DO NOTHING`, m.TaskID, m.PostID, now, m.RuleVersion, state)
		if err != nil {
			return res, err
		}
		if n, _ := r.RowsAffected(); n == 0 {
			continue
		}
		res.NewMatches++
		res.NewMatchIDs[m.TaskID] = append(res.NewMatchIDs[m.TaskID], m.PostID)
		if !m.Notify {
			continue
		}
		taskID := strconv.FormatInt(m.TaskID, 10)
		for _, tid := range m.Targets {
			var id int64
			var status, taskIDs, tags string
			err := tx.QueryRowContext(ctx, `SELECT id,status,task_ids,tags FROM outbox WHERE target_id=? AND dedup=?`, tid, "post:"+m.PostID).Scan(&id, &status, &taskIDs, &tags)
			switch {
			case errors.Is(err, sql.ErrNoRows):
				if _, err := tx.ExecContext(ctx, `INSERT INTO outbox(target_id,dedup,post_id,task_ids,tags,mode,status,next_at,created_at) VALUES(?,?,?,?,?,?, 'pending', ?, ?)`,
					tid, "post:"+m.PostID, m.PostID, taskID, m.Tags, mode, now, now); err != nil {
					return res, err
				}
				res.Queued++
			case err != nil:
				return res, err
			case status == "pending" || status == "retry":
				// Same target, same post from another task: merge tags, one push.
				if _, err := tx.ExecContext(ctx, `UPDATE outbox SET task_ids=?, tags=? WHERE id=?`,
					mergeList(taskIDs, taskID, ","), mergeList(tags, m.Tags, "|"), id); err != nil {
					return res, err
				}
			default:
				// already sent / failed: do not notify twice for the same post
			}
		}
	}
	for id, ids := range res.NewMatchIDs {
		if _, err := tx.ExecContext(ctx, `UPDATE tasks SET match_total=match_total+? WHERE id=?`, len(ids), id); err != nil {
			return res, err
		}
	}
	if in.Checkpoint != nil {
		if err := saveCheckpoint(ctx, tx, *in.Checkpoint); err != nil {
			return res, err
		}
	}
	if err := tx.Commit(); err != nil {
		return res, err
	}
	if res.NewMatches > 0 {
		s.invalidate()
	}
	return res, nil
}

// staleSeen is how old last_seen may get before a re-observation rewrites it.
const staleSeen = 3600

func mergeList(a, b, sep string) string {
	set := map[string]bool{}
	var out []string
	for _, s := range append(strings.Split(a, sep), strings.Split(b, sep)...) {
		s = strings.TrimSpace(s)
		if s != "" && !set[s] {
			set[s] = true
			out = append(out, s)
		}
	}
	sort.Strings(out)
	return strings.Join(out, sep)
}

// SaveCheckpoint persists a checkpoint outside of an ingest.
func (s *Store) SaveCheckpoint(ctx context.Context, c Checkpoint) error {
	tx, err := s.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := saveCheckpoint(ctx, tx, c); err != nil {
		return err
	}
	return tx.Commit()
}
