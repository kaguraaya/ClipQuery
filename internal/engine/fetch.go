package engine

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
	"xmonitor/internal/query"
	"xmonitor/internal/store"
)

// fetchResult is the outcome of fetching one query key.
type fetchResult struct {
	at         time.Time
	posts      []model.Post
	requests   int
	pages      int
	complete   bool
	gap        bool
	deep       bool
	checkpoint *store.Checkpoint // to persist with the ingest that consumes it
	err        error
	note       string
	via        string
}

// fetchCache coalesces identical queries: concurrent callers share one
// in-flight fetch, and a fresh result is reused by other tasks within the
// same period instead of hitting the upstream again.
type fetchCache struct {
	mu       sync.Mutex
	inflight map[string]*call
	recent   map[string]*fetchResult
}

type call struct {
	done chan struct{}
	res  *fetchResult
}

func newFetchCache() *fetchCache {
	return &fetchCache{inflight: map[string]*call{}, recent: map[string]*fetchResult{}}
}

func (c *fetchCache) dropTask(int64) {}

// fresh reports whether a reusable result for key exists (or is in flight).
func (c *fetchCache) fresh(key string, maxAge time.Duration) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, ok := c.inflight[key]; ok {
		return true
	}
	r, ok := c.recent[key]
	return ok && r.err == nil && time.Since(r.at) < maxAge
}

// do returns (result, shared). shared results must not persist the
// checkpoint again.
func (c *fetchCache) do(key string, maxAge time.Duration, fn func() *fetchResult) (*fetchResult, bool) {
	c.mu.Lock()
	if r, ok := c.recent[key]; ok && r.err == nil && time.Since(r.at) < maxAge {
		c.mu.Unlock()
		return r, true
	}
	if cl, ok := c.inflight[key]; ok {
		c.mu.Unlock()
		<-cl.done
		return cl.res, true
	}
	cl := &call{done: make(chan struct{})}
	c.inflight[key] = cl
	c.mu.Unlock()

	res := fn()

	c.mu.Lock()
	cl.res = res
	delete(c.inflight, key)
	c.recent[key] = res
	// Keep the cache small: drop stale entries.
	for k, r := range c.recent {
		if time.Since(r.at) > 15*time.Minute {
			delete(c.recent, k)
		}
	}
	c.mu.Unlock()
	close(cl.done)
	return res, false
}

func qkeyYahoo(q string) string { return "yahoo:" + q }
func qkeyRSS(a string) string   { return "rsshub:" + a }

// fetchYahoo performs incremental, checkpoint-guided pagination for one
// query. It never stops at the first already-known post (the index can be
// delayed or out of order); it keeps paging while a page still contains
// unseen posts or the overlap window has not been reached, within budget.
func (e *Engine) fetchYahoo(ctx context.Context, q string, t *model.Task, forceDeep bool) *fetchResult {
	s := e.Settings()
	res := &fetchResult{at: time.Now()}
	if until := e.health.backoffUntil(model.SourceYahoo); time.Now().Before(until) {
		res.err = &provider.FetchError{Kind: provider.ErrRateLimited, Detail: "退避中，约 " + time.Until(until).Round(time.Second).String() + " 后重试"}
		return res
	}
	key := qkeyYahoo(q)
	cp, err := e.Store.GetCheckpoint(ctx, key)
	if err != nil {
		res.err = err
		return res
	}
	cp.QKey, cp.Source, cp.Query = key, model.SourceYahoo, q
	now := time.Now()
	overlap := time.Duration(s.OverlapMin) * time.Minute

	var boundary time.Time
	budget := t.MaxPages
	first := cp.LastOKAt.IsZero()
	deepDue := s.DeepEveryMin > 0 && now.Sub(cp.DeepAt) >= time.Duration(s.DeepEveryMin)*time.Minute
	switch {
	case first:
		boundary = now.Add(-time.Duration(s.InitialBackfillHours) * time.Hour)
		budget = t.BackfillPages
		res.deep = true
		res.note = "初次回填"
	case forceDeep || deepDue:
		boundary = now.Add(-time.Duration(s.DeepHours) * time.Hour)
		// After a long outage, reach back to the last confirmed checkpoint
		// (bounded by the backfill page budget).
		if b := cp.BoundaryAt.Add(-overlap); b.Before(boundary) {
			boundary = b
		}
		budget = t.BackfillPages
		res.deep = true
		res.note = "深度复查"
	default:
		boundary = cp.BoundaryAt.Add(-overlap)
	}
	// Do not reach further back than this task can use or Yahoo covers.
	if from, _ := query.Window(t, now); !from.IsZero() && from.After(boundary) && res.deep {
		boundary = from
	}
	if lim := now.Add(-31 * 24 * time.Hour); boundary.Before(lim) {
		boundary = lim
	}

	cursor := ""
	seenCursor := map[string]bool{}
	newest := cp.BoundaryAt
	var oldest time.Time
	reachedEnd := false
	for res.pages < budget {
		rctx, cancel := e.reqCtx(ctx)
		page, err := e.yahoo.Fetch(rctx, provider.Request{Query: q, Cursor: cursor, Limit: 40})
		cancel()
		res.requests++
		if err != nil {
			e.health.recordErr(model.SourceYahoo, err)
			if res.pages == 0 {
				res.err = err
				return res
			}
			res.gap = true
			res.note = joinNote(res.note, "翻页失败: "+err.Error())
			break
		}
		e.health.recordOK(model.SourceYahoo, page.Meta)
		res.via = page.Meta.Via
		res.pages++
		if len(page.Posts) == 0 {
			reachedEnd = true
			break
		}
		ids := make([]string, len(page.Posts))
		for i, p := range page.Posts {
			ids[i] = p.ID
		}
		known, err := e.Store.KnownIDs(ctx, model.SourceYahoo, ids)
		if err != nil {
			res.err = err
			return res
		}
		unknown := 0
		pageOldest := page.Posts[0].CreatedAt
		for _, p := range page.Posts {
			if !known[p.ID] {
				unknown++
			}
			if p.CreatedAt.Before(pageOldest) {
				pageOldest = p.CreatedAt
			}
			if p.CreatedAt.After(newest) {
				newest = p.CreatedAt
			}
		}
		res.posts = append(res.posts, page.Posts...)
		oldest = pageOldest
		if len(page.Posts) < 40 && !res.deep {
			// Short page: the upstream has nothing older for this query.
			// (Deep passes still confirm with one more request, since the
			// upstream may filter items out of a page.)
			reachedEnd = true
			break
		}
		crossed := !pageOldest.After(boundary)
		if crossed && (unknown == 0 || res.deep) {
			reachedEnd = true
			break
		}
		next := page.NextCursor
		if next == "" || next == cursor || seenCursor[next] {
			res.gap = true
			res.note = joinNote(res.note, "游标无进展，已终止翻页")
			e.Store.AddEvent(ctx, "warn", "yahoo", "分页游标重复或缺失: "+q)
			break
		}
		seenCursor[next] = true
		cursor = next
	}
	if !reachedEnd && !res.gap {
		res.gap = true
		res.note = joinNote(res.note, fmt.Sprintf("分页预算 %d 页已用尽，未覆盖到边界", budget))
	}
	res.complete = !res.gap

	nc := cp
	nc.LastOKAt = now
	nc.BoundaryAt = newest
	if res.deep && res.complete {
		nc.DeepAt = now
	} else if res.deep {
		// Avoid hammering: even an incomplete deep pass counts; the gap is
		// tracked separately and repaired incrementally.
		nc.DeepAt = now
	}
	if res.gap && !oldest.IsZero() && oldest.After(boundary) {
		gf := boundary
		if !nc.GapFrom.IsZero() && nc.GapUntil.After(nc.GapFrom) && nc.GapFrom.Before(gf) {
			gf = nc.GapFrom
		}
		nc.GapFrom, nc.GapUntil, nc.GapCursor = gf, oldest, cursorOf(res.posts)
	}

	// Bounded gap repair: continue from the stored cursor with whatever page
	// budget is left this round.
	if !res.gap && nc.GapUntil.After(nc.GapFrom) && !nc.GapFrom.IsZero() && nc.GapCursor != "" {
		left := t.BackfillPages - res.pages
		if left > 3 {
			left = 3
		}
		if nc.GapFrom.Before(now.Add(-30 * 24 * time.Hour)) {
			e.Store.AddEvent(ctx, "warn", "yahoo", "覆盖缺口已超出 Yahoo 约一个月的检索范围，标记为不可恢复: "+q)
			nc.GapFrom, nc.GapUntil, nc.GapCursor = time.Time{}, time.Time{}, ""
			left = 0
		}
		gc := nc.GapCursor
		for i := 0; i < left; i++ {
			rctx, cancel := e.reqCtx(ctx)
			page, err := e.yahoo.Fetch(rctx, provider.Request{Query: q, Cursor: gc, Limit: 40})
			cancel()
			res.requests++
			if err != nil {
				e.health.recordErr(model.SourceYahoo, err)
				res.note = joinNote(res.note, "补查失败")
				break
			}
			e.health.recordOK(model.SourceYahoo, page.Meta)
			res.pages++
			res.posts = append(res.posts, page.Posts...)
			if len(page.Posts) == 0 || page.NextCursor == "" || page.NextCursor == gc {
				nc.GapFrom, nc.GapUntil, nc.GapCursor = time.Time{}, time.Time{}, ""
				res.note = joinNote(res.note, "缺口已补齐（已到达上游末尾）")
				break
			}
			po := page.Posts[len(page.Posts)-1].CreatedAt
			for _, p := range page.Posts {
				if p.CreatedAt.Before(po) {
					po = p.CreatedAt
				}
			}
			if !po.After(nc.GapFrom) {
				nc.GapFrom, nc.GapUntil, nc.GapCursor = time.Time{}, time.Time{}, ""
				res.note = joinNote(res.note, "覆盖缺口已补齐")
				break
			}
			gc = page.NextCursor
			nc.GapCursor, nc.GapUntil = gc, po
		}
	}
	res.checkpoint = &nc
	return res
}

func cursorOf(posts []model.Post) string {
	if len(posts) == 0 {
		return ""
	}
	return posts[len(posts)-1].ID
}

func joinNote(a, b string) string {
	if a == "" {
		return b
	}
	return a + "；" + b
}

// fetchRSS fetches one account feed through RSSHub. The feed is shared by all
// tasks watching that account and refreshed at the RSSHub interval only.
func (e *Engine) fetchRSS(ctx context.Context, account string) *fetchResult {
	res := &fetchResult{at: time.Now()}
	if until := e.health.backoffUntil(model.SourceRSSHub); time.Now().Before(until) {
		res.err = &provider.FetchError{Kind: provider.ErrRateLimited, Detail: "RSSHub 退避中"}
		return res
	}
	rctx, cancel := e.reqCtx(ctx)
	defer cancel()
	page, err := e.rss.Fetch(rctx, provider.Request{Query: account})
	res.requests = 1
	if err != nil {
		e.health.recordErr(model.SourceRSSHub, err)
		res.err = err
		return res
	}
	e.health.recordOK(model.SourceRSSHub, page.Meta)
	res.posts, res.pages, res.complete, res.via = page.Posts, 1, true, "rss"
	return res
}

// estimate computes requests/minute for a set of tasks.
func estimate(tasks []*model.Task, s Settings) (y, r float64) {
	rssAccounts := map[string]bool{}
	yq := map[string]float64{} // query -> highest frequency (shared queries count once)
	for _, t := range tasks {
		if t.IntervalSec <= 0 {
			continue
		}
		perMin := 60 / float64(t.IntervalSec)
		if t.SourceMode != model.ModeRSSHub {
			for _, q := range query.YahooQueries(t) {
				f := perMin
				if s.DeepEveryMin > 0 {
					// amortized deep pass: ~BackfillPages/2 extra pages per period
					f += float64(t.BackfillPages) / 2 / float64(s.DeepEveryMin)
				}
				if f > yq[q] {
					yq[q] = f
				}
			}
		}
		if t.SourceMode != model.ModeYahoo {
			for _, a := range t.Accounts {
				rssAccounts[a] = true
			}
		}
	}
	for _, f := range yq {
		y += f
	}
	if s.RSSHubIntervalSec > 0 {
		r = float64(len(rssAccounts)) * 60 / float64(s.RSSHubIntervalSec)
	}
	return
}

var errSkipped = errors.New("skipped")
