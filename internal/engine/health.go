package engine

import (
	"context"
	"errors"
	"fmt"
	"runtime"
	"sort"
	"sync"
	"time"
	"xmonitor/internal/store"

	"xmonitor/internal/model"
	"xmonitor/internal/provider"
)

// Health keeps in-memory source statistics (bounded ring buffers).
type Health struct {
	mu         sync.Mutex
	sources    map[string]*sourceStat
	pushOK     int
	pushErr    int
	lastPushOK time.Time
}

type sourceStat struct {
	LastOK      time.Time
	LastErr     time.Time
	LastErrMsg  string
	ConsecFail  int
	ConsecBlock int
	Requests    int
	Errors      int
	lat         [64]time.Duration
	latN        int
	BackoffTill time.Time
	Via         string
	FreshUntil  time.Time
}

func newHealth() *Health { return &Health{sources: map[string]*sourceStat{}} }

func (h *Health) src(name string) *sourceStat {
	s, ok := h.sources[name]
	if !ok {
		s = &sourceStat{}
		h.sources[name] = s
	}
	return s
}

func (h *Health) recordOK(name string, m provider.Meta) {
	h.mu.Lock()
	defer h.mu.Unlock()
	s := h.src(name)
	s.LastOK, s.ConsecFail, s.ConsecBlock = time.Now(), 0, 0
	s.Requests++
	s.lat[s.latN%len(s.lat)] = m.Latency
	s.latN++
	s.Via, s.FreshUntil = m.Via, m.FreshUntil
	s.BackoffTill = time.Time{}
}

// recordErr updates counters and computes exponential backoff with jitter,
// honouring Retry-After. Persistent blocks pause the source for longer.
func (h *Health) recordErr(name string, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	s := h.src(name)
	s.Requests++
	s.Errors++
	s.ConsecFail++
	s.LastErr, s.LastErrMsg = time.Now(), friendly(err)
	var fe *provider.FetchError
	if !errors.As(err, &fe) {
		return
	}
	var backoff time.Duration
	switch {
	case errors.Is(fe.Kind, provider.ErrRateLimited), errors.Is(fe.Kind, provider.ErrBlocked):
		s.ConsecBlock++
		backoff = 30 * time.Second << min(s.ConsecBlock-1, 5) // 30s .. 16m
		if s.ConsecBlock >= 5 {
			backoff = 30 * time.Minute
		}
	case errors.Is(fe.Kind, provider.ErrTransient):
		if s.ConsecFail >= 3 {
			backoff = 10 * time.Second << min(s.ConsecFail-3, 5) // 10s .. 5m
		}
	case errors.Is(fe.Kind, provider.ErrStructure):
		if s.ConsecFail >= 3 {
			backoff = 5 * time.Minute
		}
	}
	if fe.RetryAfter > backoff {
		backoff = fe.RetryAfter
	}
	if backoff > 0 {
		backoff += time.Duration(time.Now().UnixNano() % int64(backoff/5+1)) // jitter
		s.BackoffTill = time.Now().Add(backoff)
	}
}

func (h *Health) backoffUntil(name string) time.Time {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.src(name).BackoffTill
}

func (h *Health) recordPush(ok bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if ok {
		h.pushOK++
		h.lastPushOK = time.Now()
	} else {
		h.pushErr++
	}
}

// SourceHealth is the UI view of one source.
type SourceHealth struct {
	Name       string     `json:"name"`
	State      string     `json:"state"` // ok / degraded / failing / idle / backoff
	LastOK     *time.Time `json:"last_ok,omitempty"`
	LastErr    *time.Time `json:"last_err,omitempty"`
	LastErrMsg string     `json:"last_err_msg,omitempty"`
	ConsecFail int        `json:"consecutive_fail"`
	Requests   int        `json:"requests"`
	Errors     int        `json:"errors"`
	P50ms      int64      `json:"p50_ms"`
	P95ms      int64      `json:"p95_ms"`
	Backoff    *time.Time `json:"backoff_until,omitempty"`
	Via        string     `json:"via,omitempty"`
}

func tp(t time.Time) *time.Time {
	if t.IsZero() {
		return nil
	}
	return &t
}

// Sources returns the health view of all sources.
func (h *Health) Sources() []SourceHealth {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []SourceHealth
	for _, name := range []string{model.SourceYahoo, model.SourceRSSHub} {
		s := h.src(name)
		sh := SourceHealth{Name: name, LastOK: tp(s.LastOK), LastErr: tp(s.LastErr), LastErrMsg: s.LastErrMsg,
			ConsecFail: s.ConsecFail, Requests: s.Requests, Errors: s.Errors, Via: s.Via}
		n := min(s.latN, len(s.lat))
		if n > 0 {
			l := append([]time.Duration(nil), s.lat[:n]...)
			sort.Slice(l, func(i, j int) bool { return l[i] < l[j] })
			sh.P50ms = l[n/2].Milliseconds()
			sh.P95ms = l[min(n-1, n*95/100)].Milliseconds()
		}
		switch {
		case time.Now().Before(s.BackoffTill):
			sh.State, sh.Backoff = "backoff", tp(s.BackoffTill)
		case s.Requests == 0:
			sh.State = "idle"
		case s.ConsecFail >= 3:
			sh.State = "failing"
		case s.ConsecFail > 0:
			sh.State = "degraded"
		default:
			sh.State = "ok"
		}
		out = append(out, sh)
	}
	return out
}

// ---------- health loop & alerts ----------

type alertState struct {
	active   bool
	lastSent time.Time
}

func (e *Engine) healthLoop() {
	defer e.wg.Done()
	tick := time.NewTicker(60 * time.Second)
	defer tick.Stop()
	alerts := map[string]*alertState{}
	lastCleanup := time.Time{}
	lastPolicy := time.Time{}
	lastNetSave := time.Now()
	lastReport := ""
	for {
		select {
		case <-e.ctx.Done():
			return
		case <-tick.C:
		}
		e.safe("alerts", func() { e.checkAlerts(alerts) })
		e.safe("alerts-prune", func() { e.pruneAlerts(alerts) })
		// Housekeeping waits while the computer is busy.
		if time.Since(lastNetSave) > time.Hour {
			e.safe("net-save", e.saveNetGood)
			lastNetSave = time.Now()
		}
		if time.Since(lastCleanup) > 6*time.Hour && !e.AutoPaused() {
			e.safe("cleanup", e.housekeeping)
			lastCleanup = time.Now()
			runtime.GC()
		}
		// User-defined cleanup policies run hourly, also not while busy.
		if time.Since(lastPolicy) > policyInterval && !e.AutoPaused() {
			e.safe("clean-policies", func() {
				if _, err := e.RunCleanPolicies(e.ctx, 0); err != nil {
					e.Log.Warn("clean policies", "err", err)
				}
			})
			lastPolicy = time.Now()
		}
		if s := e.Settings(); s.DailyReport {
			now := time.Now()
			day := now.Format("2006-01-02")
			if now.Format("15:04") >= s.DailyReportAt && lastReport != day && e.Store.GetSetting(e.ctx, "last_report", "") != day {
				lastReport = day
				e.Store.SetSetting(e.ctx, "last_report", day)
				e.sendAlert("daily:"+day, "X 监控 · 每日运行报告", e.dailyReport())
			}
		}
	}
}

func (e *Engine) checkAlerts(alerts map[string]*alertState) {
	ctx := e.ctx
	s := e.Settings()
	cool := time.Duration(s.AlertCooldownMin) * time.Minute
	type cond struct {
		key, title, body string
		bad              bool
	}
	var conds []cond

	if err := e.Store.Ping(ctx); err != nil {
		conds = append(conds, cond{"db", "数据库读写失败", err.Error(), true})
	} else {
		conds = append(conds, cond{key: "db", title: "数据库读写"})
	}

	e.mu.Lock()
	paused := e.settings.Paused || e.gov.busy
	activeSince := e.activeSince
	if e.gov.resumedAt.After(activeSince) {
		activeSince = e.gov.resumedAt
	}
	var rows []struct {
		id       int64
		name     string
		interval int
		fail     int
		lastOK   *time.Time
		lastErr  string
		created  time.Time
		lastRun  *time.Time
	}
	for _, st := range e.tasks {
		if !st.row.Enabled {
			continue
		}
		r := st.row
		rows = append(rows, struct {
			id       int64
			name     string
			interval int
			fail     int
			lastOK   *time.Time
			lastErr  string
			created  time.Time
			lastRun  *time.Time
		}{r.ID, r.Name, r.IntervalSec, r.ConsecutiveFail, r.LastOKAt, r.LastError, r.UpdatedAt, r.LastRunAt})
	}
	e.mu.Unlock()
	// Right after start (e.g. autostart at login, before the network is up)
	// or a resume, early failures are expected: give tasks and sources a
	// grace period before alerting.
	grace := time.Since(activeSince) < 2*time.Minute
	if !paused && !grace {
		for _, r := range rows {
			window := max(3*time.Duration(r.interval)*time.Second, 120*time.Second)
			key := fmt.Sprintf("task:%d", r.id)
			bad := r.fail >= s.AlertFailures
			if !bad && r.lastRun != nil {
				ref := r.created
				if r.lastOK != nil {
					ref = *r.lastOK
				}
				bad = time.Since(ref) > window && time.Since(activeSince) > window
			}
			conds = append(conds, cond{key, "任务异常：" + r.name, fmt.Sprintf("连续失败 %d 次。最近错误：%s", r.fail, r.lastErr), bad})
		}
	}
	for _, sh := range e.health.Sources() {
		bad := !grace && (sh.State == "failing" || (sh.State == "backoff" && sh.ConsecFail >= s.AlertFailures))
		conds = append(conds, cond{"src:" + sh.Name, "数据源异常：" + sh.Name, fmt.Sprintf("状态 %s，连续失败 %d 次。%s", sh.State, sh.ConsecFail, sh.LastErrMsg), bad})
	}
	ob := e.Store.GetOutboxStats(ctx)
	stuck := ob.Oldest != nil && time.Since(*ob.Oldest) > 15*time.Minute
	conds = append(conds, cond{"outbox", "推送积压", fmt.Sprintf("待发送 %d 条，失败 %d 条，最早积压于 %s", ob.Pending, ob.Failed, fmtTime(ob.Oldest)), stuck})

	for _, c := range conds {
		a, ok := alerts[c.key]
		if !ok {
			a = &alertState{}
			alerts[c.key] = a
		}
		switch {
		case c.bad && !a.active:
			a.active = true
			e.Store.AddEvent(ctx, "error", "alert", c.title+"："+c.body)
			if time.Since(a.lastSent) > cool {
				a.lastSent = time.Now()
				e.sendAlert(c.key+":"+time.Now().Format("0102150405"), "⚠ "+c.title, c.body)
			}
		case !c.bad && a.active:
			a.active = false
			e.Store.AddEvent(ctx, "info", "alert", c.title+" 已恢复")
			e.sendAlert(c.key+":ok:"+time.Now().Format("0102150405"), "✅ 已恢复："+trimPrefix(c.title), "状态已恢复正常。")
		}
	}
}

// pruneAlerts forgets inactive alert state of tasks that no longer exist.
func (e *Engine) pruneAlerts(alerts map[string]*alertState) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for k, a := range alerts {
		var id int64
		if _, err := fmt.Sscanf(k, "task:%d", &id); err == nil && !a.active {
			if _, ok := e.tasks[id]; !ok {
				delete(alerts, k)
			}
		}
	}
}

// housekeeping trims auxiliary history (always) and, only when the user
// enabled automatic cleanup, old posts by age and an optional size cap. It
// only deletes rows inside the database, never files.
func (e *Engine) housekeeping() {
	s := e.Settings()
	ctx := e.ctx
	if err := e.Store.Cleanup(ctx, s.RetentionDays, 0); err != nil {
		e.Log.Warn("cleanup", "err", err)
		return
	}
	if !s.AutoClean {
		return
	}
	removed := 0
	if s.PostRetentionDays > 0 {
		n, err := e.Store.DeleteMatches(ctx, store.DeleteScope{To: time.Now().AddDate(0, 0, -s.PostRetentionDays).Unix()})
		if err != nil {
			e.Log.Warn("auto clean", "err", err)
			return
		}
		removed += n
	}
	if s.AutoCleanMaxMB > 0 {
		limit := int64(s.AutoCleanMaxMB) << 20
		// Drop the oldest day of history at a time until the live data fits,
		// never touching the most recent 7 days.
		floor := time.Now().AddDate(0, 0, -7).Unix()
		for i := 0; i < 400 && e.Store.UsedBytes(ctx) > limit; i++ {
			oldest := e.Store.OldestPostAt(ctx)
			if oldest == 0 || oldest >= floor {
				e.Store.AddEvent(ctx, "warn", "data", "数据库仍超过大小上限，但剩余数据都在最近 7 天内，未继续清理")
				break
			}
			n, err := e.Store.DeleteMatches(ctx, store.DeleteScope{To: min(oldest+86400, floor)})
			if err != nil {
				e.Log.Warn("auto clean", "err", err)
				return
			}
			removed += n
		}
	}
	if removed > 0 {
		e.Store.AddEvent(ctx, "info", "data", fmt.Sprintf("自动清理：删除了 %d 条过期命中记录（按你在“数据管理”中授权的规则）", removed))
	}
}

func trimPrefix(s string) string {
	for _, p := range []string{"任务异常：", "数据源异常："} {
		if len(s) > len(p) && s[:len(p)] == p {
			return s[len(p):]
		}
	}
	return s
}

func fmtTime(t *time.Time) string {
	if t == nil {
		return "-"
	}
	return t.Local().Format("01-02 15:04")
}

// sendAlert queues an alert to every enabled alert target.
func (e *Engine) sendAlert(dedup, title, body string) {
	targets, err := e.Store.ListTargets(e.ctx)
	if err != nil {
		return
	}
	n := 0
	for _, t := range targets {
		if t.Enabled && t.IsAlert {
			e.Store.EnqueueMessage(e.ctx, t.ID, "alert:"+dedup, title, body, "监控告警")
			n++
		}
	}
	if n > 0 {
		e.pokeOutbox()
	}
}

func (e *Engine) dailyReport() string {
	c := e.Store.Counts(e.ctx)
	ob := e.Store.GetOutboxStats(e.ctx)
	req := e.Store.RequestsSince(e.ctx, time.Now().Add(-24*time.Hour))
	return fmt.Sprintf("过去 24 小时：命中 %d 条，推送成功 %d 条，失败 %d 条，上游请求 %d 次。\n\n累计帖子 %d 条。服务已运行 %s。",
		c["matches_24h"], ob.Sent24h, ob.Failed, req, c["posts"], time.Since(e.started).Round(time.Minute))
}

// Overview is the dashboard/health payload.
type Overview struct {
	Uptime     string         `json:"uptime"`
	StartedAt  time.Time      `json:"started_at"`
	Sources    []SourceHealth `json:"sources"`
	Outbox     any            `json:"outbox"`
	Counts     map[string]int `json:"counts"`
	MemHeapMB  float64        `json:"mem_heap_mb"`
	MemSysMB   float64        `json:"mem_sys_mb"`
	Goroutines int            `json:"goroutines"`
	DBSizeMB   float64        `json:"db_size_mb"`
	Running    int            `json:"running"`
	Tasks      int            `json:"tasks"`
	Enabled    int            `json:"enabled"`
	Paused     bool           `json:"paused"`
	LoadYahoo  float64        `json:"load_yahoo_per_min"`
	LoadRSS    float64        `json:"load_rss_per_min"`
	Budget     map[string]int `json:"budget"`
	Req1h      int            `json:"requests_1h"`
	PushOK     int            `json:"push_ok"`
	PushErr    int            `json:"push_err"`
	SecretKind string         `json:"secret_kind"`
	Governor   GovernorState  `json:"governor"`
	// CapacityPerMin approximates how many Yahoo requests per minute the
	// workers can complete at the observed median latency.
	CapacityPerMin float64 `json:"capacity_per_min"`
}

// Overview gathers health data for the UI and /readyz.
func (e *Engine) Overview(ctx context.Context) Overview {
	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)
	e.mu.Lock()
	tasks, enabled := len(e.tasks), 0
	for _, st := range e.tasks {
		if st.row.Enabled {
			enabled++
		}
	}
	running, paused := e.running, e.settings.Paused
	s := e.settings
	e.mu.Unlock()
	y, r := e.EstimateLoad(nil)
	srcs := e.health.Sources()
	lat := 1.0 // seconds; conservative default before any sample
	for _, sh := range srcs {
		if sh.Name == model.SourceYahoo && sh.P50ms > 0 {
			lat = max(float64(sh.P50ms)/1000, 0.2)
		}
	}
	capacity := float64(s.Concurrency) * 60 / lat
	e.health.mu.Lock()
	pok, perr := e.health.pushOK, e.health.pushErr
	e.health.mu.Unlock()
	return Overview{
		Uptime:         time.Since(e.started).Round(time.Second).String(),
		StartedAt:      e.started,
		Sources:        srcs,
		Outbox:         e.Store.GetOutboxStats(ctx),
		Counts:         e.Store.Counts(ctx),
		MemHeapMB:      float64(ms.HeapInuse) / (1 << 20),
		MemSysMB:       float64(ms.Sys-ms.HeapReleased) / (1 << 20),
		Goroutines:     runtime.NumGoroutine(),
		DBSizeMB:       float64(e.Store.DBSize(ctx)) / (1 << 20),
		Running:        running,
		Tasks:          tasks,
		Enabled:        enabled,
		Paused:         paused,
		LoadYahoo:      y,
		LoadRSS:        r,
		Budget:         map[string]int{"yahoo": s.YahooPerMin, "rsshub": s.RSSHubPerMin},
		Req1h:          e.Store.RequestsSince(ctx, time.Now().Add(-time.Hour)),
		PushOK:         pok,
		PushErr:        perr,
		SecretKind:     e.Box.Kind(),
		Governor:       e.Governor(),
		CapacityPerMin: capacity,
	}
}

// Ready reports whether the service can do useful work.
// Alive reports whether the scheduler loop is still ticking (it wakes at
// least every maxIdle). Unlike Ready it does not touch the database, so a
// long user-started VACUUM never makes the watchdog restart the process.
func (e *Engine) Alive() bool {
	e.mu.Lock()
	last := e.lastTick
	e.mu.Unlock()
	return e.cancel == nil || time.Since(last) < 6*maxIdle
}

func (e *Engine) Ready(ctx context.Context) error {
	if err := e.Store.Ping(ctx); err != nil {
		return fmt.Errorf("database: %w", err)
	}
	e.mu.Lock()
	last := e.lastTick
	e.mu.Unlock()
	if time.Since(last) > 3*maxIdle {
		return errors.New("scheduler stalled")
	}
	return nil
}
