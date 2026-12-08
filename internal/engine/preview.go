package engine

import (
	"context"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
	"xmonitor/internal/query"
)

// PreviewPost is a post with the local match verdict.
type PreviewPost struct {
	model.Post
	Matched bool   `json:"matched"`
	Query   string `json:"query"`
}

// PreviewResult is returned by a dry-run search (nothing is stored).
type PreviewResult struct {
	Queries   []string      `json:"queries"`
	Posts     []PreviewPost `json:"posts"`
	Matched   int           `json:"matched"`
	Errors    []string      `json:"errors"`
	LoadYahoo float64       `json:"load_yahoo_per_min"`
	LoadRSS   float64       `json:"load_rss_per_min"`
	Budget    int           `json:"budget_yahoo"`
	BudgetRSS int           `json:"budget_rss"`
	Describe  string        `json:"describe"`
}

// Preview runs the first page of each query (max 3) and applies the local
// matcher, so the user sees exactly what the task would catch.
func (e *Engine) Preview(ctx context.Context, t *model.Task, fetch bool) PreviewResult {
	res := PreviewResult{Queries: query.YahooQueries(t), Describe: query.Describe(t)}
	if t.SourceMode == model.ModeRSSHub {
		res.Queries = nil
		for _, a := range t.Accounts {
			res.Queries = append(res.Queries, "RSSHub: /twitter/user/"+a)
		}
	}
	res.LoadYahoo, res.LoadRSS = e.EstimateLoad(t)
	s := e.Settings()
	res.Budget, res.BudgetRSS = s.YahooPerMin, s.RSSHubPerMin
	if !fetch {
		return res
	}
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	m := query.NewMatcher(t)
	now := time.Now()
	seen := map[string]bool{}
	add := func(q string, posts []model.Post) {
		for _, p := range posts {
			if seen[p.ID] {
				continue
			}
			seen[p.ID] = true
			ok := m.Match(&p, now)
			if ok {
				res.Matched++
			}
			res.Posts = append(res.Posts, PreviewPost{Post: p, Matched: ok, Query: q})
		}
	}
	if t.SourceMode != model.ModeRSSHub {
		for i, q := range query.YahooQueries(t) {
			if i >= 3 {
				res.Errors = append(res.Errors, "预览只试检索前 3 个查询")
				break
			}
			page, err := e.yahoo.Fetch(ctx, provider.Request{Query: q, Limit: 40})
			if err != nil {
				e.health.recordErr(model.SourceYahoo, err)
				res.Errors = append(res.Errors, q+": "+friendly(err))
				continue
			}
			e.health.recordOK(model.SourceYahoo, page.Meta)
			add(q, page.Posts)
		}
	} else if s.RSSHubURL != "" {
		for i, a := range t.Accounts {
			if i >= 3 {
				break
			}
			r := e.fetchRSS(ctx, a)
			if r.err != nil {
				res.Errors = append(res.Errors, "RSSHub @"+a+": "+friendly(r.err))
				continue
			}
			add("rsshub:"+a, r.posts)
		}
	} else {
		res.Errors = append(res.Errors, "未配置 RSSHub 地址")
	}
	if len(res.Posts) > 60 {
		res.Posts = res.Posts[:60]
	}
	return res
}
