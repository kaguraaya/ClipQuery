package engine

import (
	"context"
	"errors"
	"strings"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
	"xmonitor/internal/query"
	"xmonitor/internal/store"
)

// runTask executes one round of a task: fetch each source, re-check locally,
// and persist posts + matches + outbox (+ checkpoint) atomically.
func (e *Engine) runTask(ctx context.Context, row *store.TaskRow, forceDeep bool, lag time.Duration) {
	t := &row.Task
	start := time.Now()
	run := &store.Run{TaskID: t.ID, StartedAt: start, LagMS: lag.Milliseconds()}
	finish := func(status, errMsg string, hadNew bool) {
		if e.ctx.Err() != nil {
			// Shutting down: a run cut short by the stop is not a failure
			// (and must not count towards alerts after the restart).
			return
		}
		run.FinishedAt = time.Now()
		run.Status = status
		run.Error = errMsg
		_ = e.Store.InsertRun(context.Background(), run)
		ok := status == "ok" || status == "degraded" || status == "idle"
		_ = e.Store.TaskStatus(context.Background(), t.ID, start, ok, status, errMsg, hadNew)
		e.refreshRow(t.ID)
		if run.Queued > 0 {
			e.pokeOutbox()
		}
	}

	if t.EndAt != nil && start.After(*t.EndAt) {
		_ = e.Store.SetTaskEnabled(ctx, t.ID, false)
		e.Store.AddEvent(ctx, "info", "task", "任务已到结束日期，自动停用: "+t.Name)
		run.Note = "已到结束日期"
		finish("ended", "", false)
		return
	}
	if !query.InActiveHours(t, start) {
		run.Note = "不在每日生效时段内，跳过"
		run.FinishedAt = time.Now()
		_ = e.Store.TaskStatus(context.Background(), t.ID, start, true, "idle", "", false)
		e.refreshRow(t.ID)
		return
	}

	matcher := query.NewMatcher(t)
	s := e.Settings()
	var errs, warns []string
	okLegs, legs := 0, 0
	interval := time.Duration(t.IntervalSec) * time.Second
	reuse := interval / 2
	if reuse > time.Minute {
		reuse = time.Minute
	}

	ingest := func(source string, res *fetchResult, shared bool) error {
		in := store.IngestInput{Source: source, Posts: res.posts}
		if !shared {
			in.Checkpoint = res.checkpoint
		}
		now := time.Now()
		for i := range res.posts {
			p := &res.posts[i]
			if !matcher.Match(p, now) {
				continue
			}
			pm := store.PendingMatch{TaskID: t.ID, TaskName: t.Name, PostID: p.ID, RuleVersion: t.RuleVersion,
				Targets: t.Targets, Tags: t.Tags, Mode: t.PushMode, MaxPerRound: t.MaxPerRound}
			switch {
			case !t.NotifyEnabled:
				pm.OffState = store.NotifyOff
			case p.CreatedAt.Before(t.NotifySince) && !t.PushHistory:
				pm.OffState = store.NotifyHistory
			default:
				pm.Notify = true
			}
			if pm.Tags == "" {
				pm.Tags = t.Name
			}
			in.Matches = append(in.Matches, pm)
		}
		r, err := e.Store.Ingest(ctx, in)
		if err != nil {
			return err
		}
		run.Fetched += len(res.posts)
		run.NewPosts += r.NewPosts
		run.Matches += r.NewMatches
		run.Queued += r.Queued
		return nil
	}

	// Yahoo leg.
	if t.SourceMode != model.ModeRSSHub {
		for _, q := range query.YahooQueries(t) {
			legs++
			res, shared := e.cache.do(qkeyYahoo(q), reuse, func() *fetchResult {
				return e.fetchYahoo(ctx, q, t, forceDeep)
			})
			if !shared {
				run.Requests += res.requests
			}
			if res.err != nil {
				errs = append(errs, "Yahoo: "+friendly(res.err))
				continue
			}
			if res.gap {
				run.Gap = true
			}
			if res.deep && !shared {
				run.Deep = true
			}
			if res.note != "" && !shared {
				run.Note = joinNote(run.Note, res.note)
			}
			if err := ingest(model.SourceYahoo, res, shared); err != nil {
				errs = append(errs, "数据库写入失败: "+err.Error())
				e.Store.AddEvent(ctx, "error", "store", "写入失败: "+err.Error())
				continue
			}
			okLegs++
		}
	}

	// RSSHub leg (accounts only; never blocks Yahoo).
	if t.SourceMode != model.ModeYahoo && len(t.Accounts) > 0 {
		if s.RSSHubURL == "" {
			warns = append(warns, "未配置 RSSHub 地址")
			if t.SourceMode == model.ModeRSSHub {
				errs = append(errs, "仅 RSSHub 模式但未配置 RSSHub 地址")
			}
		} else {
			rssAge := time.Duration(s.RSSHubIntervalSec) * time.Second
			rssSkipped := 0
			defer func() {
				if rssSkipped > 0 {
					e.Log.Debug("rsshub budget full, skipped", "task", t.ID, "accounts", rssSkipped)
				}
			}()
			for _, a := range t.Accounts {
				if t.SourceMode == model.ModeRSSHub {
					legs++
				} else if !e.rLimit.Available() && !e.cache.fresh(qkeyRSS(a), rssAge) {
					// Auxiliary source over budget: skip this account this
					// round instead of holding a worker (which would delay
					// every other task's Yahoo checks).
					rssSkipped++
					continue
				}
				res, shared := e.cache.do(qkeyRSS(a), rssAge, func() *fetchResult { return e.fetchRSS(ctx, a) })
				if !shared {
					run.Requests += res.requests
				}
				if res.err != nil {
					msg := "RSSHub @" + a + ": " + friendly(res.err)
					if t.SourceMode == model.ModeRSSHub {
						errs = append(errs, msg)
					} else {
						warns = append(warns, msg)
					}
					continue
				}
				if err := ingest(model.SourceRSSHub, res, true); err != nil {
					errs = append(errs, "数据库写入失败: "+err.Error())
					continue
				}
				if t.SourceMode == model.ModeRSSHub {
					okLegs++
				}
			}
		}
	}

	status := "ok"
	switch {
	case legs > 0 && okLegs == 0:
		status = "error"
	case len(errs) > 0 || len(warns) > 0 || run.Gap:
		status = "degraded"
	}
	if run.Gap {
		warns = append(warns, "存在未覆盖区间（coverage gap），将有界补查")
	}
	msg := strings.Join(append(errs, warns...), "；")
	finish(status, msg, run.Matches > 0)
}

func (e *Engine) refreshRow(id int64) {
	row, err := e.Store.GetTask(context.Background(), id)
	if err != nil {
		return
	}
	e.mu.Lock()
	if st, ok := e.tasks[id]; ok {
		st.row = row
	}
	e.mu.Unlock()
}

// friendly turns categorized errors into short Chinese descriptions.
func friendly(err error) string {
	var fe *provider.FetchError
	if errors.As(err, &fe) {
		switch {
		case errors.Is(fe.Kind, provider.ErrRateLimited):
			return "被限流 " + fe.Error()
		case errors.Is(fe.Kind, provider.ErrBlocked):
			return "访问被拒绝/出现验证页 " + fe.Error()
		case errors.Is(fe.Kind, provider.ErrStructure):
			return "响应结构异常（接口可能已变更） " + fe.Error()
		case errors.Is(fe.Kind, provider.ErrTransient):
			return "网络错误 " + fe.Error()
		case errors.Is(fe.Kind, provider.ErrConfig):
			return fe.Error()
		}
	}
	if errors.Is(err, context.Canceled) {
		return "已取消"
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return "超时"
	}
	return err.Error()
}
