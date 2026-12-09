// Package engine runs the scheduler, fetch pipeline, notification outbox and
// health monitoring. Concurrency is bounded: one scheduler goroutine, one
// dispatcher, one health loop and at most Settings.Concurrency task workers.
package engine

import (
	"context"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"sort"
	"sync"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/notify"
	"xmonitor/internal/platform"
	"xmonitor/internal/provider"
	"xmonitor/internal/provider/rsshub"
	"xmonitor/internal/provider/yahoo"
	"xmonitor/internal/secret"
	"xmonitor/internal/store"
)

// Engine is the long-running service core.
type Engine struct {
	Store *store.Store
	Box   secret.Box
	Log   *slog.Logger

	mu       sync.Mutex
	policyMu sync.Mutex // serializes clean-policy edits and runs
	settings Settings
	tasks    map[int64]*taskState
	running  int
	wake     chan struct{}
	outWake  chan struct{}

	httpc     *http.Client
	yahoo     *yahoo.Provider
	rss       *rsshub.Provider
	yLimit    *provider.Limiter
	rLimit    *provider.Limiter
	notifier  *notify.Client
	cache     *fetchCache
	health    *Health
	started   time.Time
	lastTick  time.Time
	resumeGen int
	gov       governor
	// activeSince is when scheduling last (re)started: process start, manual
	// un-pause or governor resume. Staleness alerts measure from here.
	activeSince time.Time

	ctx    context.Context
	cancel context.CancelFunc
	wg     sync.WaitGroup
}

type taskState struct {
	row       *store.TaskRow
	next      time.Time
	running   bool
	forceDeep bool
	manual    bool
	pending   bool // a run became due while this one was running (merged)
	scheduled time.Time
}

// New builds an engine.
func New(st *store.Store, box secret.Box, log *slog.Logger) *Engine {
	ctx := context.Background()
	s := loadSettings(ctx, st)
	// The per-request timeout is applied via context (see reqCtx) so it can
	// change at runtime; the client timeout is only a hard upper bound.
	httpc := provider.NewHTTPClient(65 * time.Second)
	e := &Engine{
		Store:    st,
		Box:      box,
		Log:      log,
		settings: s,
		tasks:    map[int64]*taskState{},
		wake:     make(chan struct{}, 1),
		outWake:  make(chan struct{}, 1),
		httpc:    httpc,
		yLimit:   provider.NewLimiter(s.YahooPerMin),
		rLimit:   provider.NewLimiter(s.RSSHubPerMin),
		notifier: &notify.Client{HTTP: provider.NewHTTPClient(15 * time.Second)},
		cache:    newFetchCache(),
		health:   newHealth(),
	}
	e.yahoo = yahoo.New(httpc, e.yLimit)
	e.yahoo.SetHTMLFallback(s.HTMLFallback)
	e.rss = &rsshub.Provider{Client: httpc, Limiter: e.rLimit}
	e.rss.SetBase(s.RSSHubURL)
	e.gov.sampler = platform.NewLoadSampler().Sample
	e.applyNetwork(s)
	provider.Net.ImportGood(st.GetSetting(ctx, netGoodKey, ""))
	provider.Net.OnFallback = e.onNetFallback
	return e
}

// SetYahooEndpoints overrides the Yahoo URLs (tests only).
func (e *Engine) SetYahooEndpoints(j, h string) { e.yahoo.SetEndpoints(j, h) }

// Settings returns a copy of the current settings.
func (e *Engine) Settings() Settings {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.settings
}

// UpdateSettings validates, persists and applies settings.
func (e *Engine) UpdateSettings(ctx context.Context, s Settings) error {
	if err := s.Validate(); err != nil {
		return err
	}
	if err := saveSettings(ctx, e.Store, s); err != nil {
		return err
	}
	e.mu.Lock()
	old := e.settings
	e.settings = s
	if old.Paused && !s.Paused {
		e.activeSince = time.Now()
	}
	e.mu.Unlock()
	e.yLimit.SetRate(s.YahooPerMin)
	e.rLimit.SetRate(s.RSSHubPerMin)
	e.yahoo.SetHTMLFallback(s.HTMLFallback)
	e.rss.SetBase(s.RSSHubURL)
	e.applyNetwork(s)
	if old.Paused != s.Paused {
		msg := "已恢复全部任务"
		if s.Paused {
			msg = "已暂停全部任务"
		}
		e.Store.AddEvent(ctx, "info", "system", msg)
	}
	e.poke()
	return nil
}

// Start loads tasks and launches background loops.
func (e *Engine) Start(parent context.Context) error {
	e.ctx, e.cancel = context.WithCancel(parent)
	e.started = time.Now()
	e.activeSince = e.started
	e.lastTick = time.Now()
	rows, err := e.Store.ListTasks(e.ctx)
	if err != nil {
		return err
	}
	now := time.Now()
	e.mu.Lock()
	for i, r := range rows {
		// Stagger first runs so tasks do not fire together after a restart.
		stagger := time.Duration(i)*1500*time.Millisecond + time.Duration(rand.IntN(1000))*time.Millisecond
		if lim := time.Duration(r.IntervalSec) * time.Second; stagger > lim {
			stagger = time.Duration(rand.Int64N(int64(lim)))
		}
		st := &taskState{row: r, next: now.Add(2*time.Second + stagger)}
		// After downtime longer than the overlap window, bounded catch-up is
		// handled by the checkpoint logic; force a deep pass once.
		if r.LastOKAt != nil && now.Sub(*r.LastOKAt) > time.Duration(e.settings.OverlapMin)*time.Minute {
			st.forceDeep = true
		}
		e.tasks[r.ID] = st
	}
	e.mu.Unlock()
	e.Store.AddEvent(e.ctx, "info", "system", "服务已启动")
	e.wg.Add(4)
	go e.schedulerLoop()
	go e.dispatchLoop()
	go e.healthLoop()
	go e.governorLoop()
	return nil
}

// Stop shuts down and waits for workers (bounded by the caller's context).
func (e *Engine) Stop(ctx context.Context) {
	if e.cancel == nil {
		return
	}
	e.saveNetGood()
	e.cancel()
	done := make(chan struct{})
	go func() { e.wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-ctx.Done():
	}
}

func (e *Engine) poke() {
	select {
	case e.wake <- struct{}{}:
	default:
	}
}

func (e *Engine) pokeOutbox() {
	select {
	case e.outWake <- struct{}{}:
	default:
	}
}

// Reload refreshes one task from the database (after create/edit/toggle).
func (e *Engine) Reload(ctx context.Context, id int64, runSoon bool) {
	row, err := e.Store.GetTask(ctx, id)
	e.mu.Lock()
	defer e.mu.Unlock()
	if err != nil {
		delete(e.tasks, id)
		e.cache.dropTask(id)
		return
	}
	st, ok := e.tasks[id]
	if !ok {
		st = &taskState{next: time.Now().Add(time.Second)}
		e.tasks[id] = st
	}
	st.row = row
	if runSoon {
		st.next = time.Now()
		st.manual = true
	}
	e.poke()
}

// Remove drops a task from the scheduler.
func (e *Engine) Remove(id int64) {
	e.mu.Lock()
	delete(e.tasks, id)
	e.mu.Unlock()
}

// RunNow triggers an immediate run (optionally a deep catch-up pass).
func (e *Engine) RunNow(id int64, deep bool) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	st, ok := e.tasks[id]
	if !ok {
		return false
	}
	if deep {
		st.forceDeep = true
	}
	st.manual = true
	if st.running {
		st.pending = true
	} else {
		st.next = time.Now()
	}
	e.poke()
	return true
}

// TaskRuntime is scheduler state exposed to the UI.
type TaskRuntime struct {
	NextAt  *time.Time `json:"next_at,omitempty"`
	Running bool       `json:"running"`
}

// Runtime returns scheduler state for all tasks.
func (e *Engine) Runtime() map[int64]TaskRuntime {
	e.mu.Lock()
	defer e.mu.Unlock()
	out := map[int64]TaskRuntime{}
	for id, st := range e.tasks {
		tr := TaskRuntime{Running: st.running}
		if st.row.Enabled && !e.settings.Paused {
			n := st.next
			tr.NextAt = &n
		}
		out[id] = tr
	}
	return out
}

const maxIdle = 30 * time.Second

func (e *Engine) schedulerLoop() {
	defer e.wg.Done()
	timer := time.NewTimer(time.Second)
	defer timer.Stop()
	for {
		select {
		case <-e.ctx.Done():
			return
		case <-timer.C:
		case <-e.wake:
		}
		now := time.Now()
		e.detectResume(now)
		wait := e.dispatchDue(now)
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timer.Reset(wait)
	}
}

// detectResume notices wall-clock jumps (sleep/hibernate). Instead of
// replaying every missed tick, each task gets one bounded deep pass.
func (e *Engine) detectResume(now time.Time) {
	e.mu.Lock()
	gap := now.Round(0).Sub(e.lastTick.Round(0))
	e.lastTick = now
	if gap < maxIdle+90*time.Second {
		e.mu.Unlock()
		return
	}
	e.resumeGen++
	for _, st := range e.tasks {
		st.forceDeep = true
		if st.next.Before(now) {
			st.next = now.Add(time.Duration(rand.IntN(5000)) * time.Millisecond)
		}
	}
	e.mu.Unlock()
	e.Store.AddEvent(e.ctx, "warn", "system", "检测到系统休眠或时钟跳变（约 "+gap.Round(time.Second).String()+"），已安排有限补查")
}

// dispatchDue starts due tasks within the worker limit and returns how long
// to sleep until the next one is due.
func (e *Engine) dispatchDue(now time.Time) time.Duration {
	e.mu.Lock()
	defer e.mu.Unlock()
	wait := maxIdle
	if e.settings.Paused {
		return wait
	}
	var due []*taskState
	for _, st := range e.tasks {
		if !st.row.Enabled || st.running {
			continue
		}
		if e.gov.busy && !st.manual {
			continue // held by the governor; resume reschedules everything
		}
		if !st.next.After(now) {
			due = append(due, st)
		} else if d := st.next.Sub(now); d < wait {
			wait = d
		}
	}
	sort.Slice(due, func(i, j int) bool { return due[i].next.Before(due[j].next) })
	for _, st := range due {
		if e.running >= e.settings.Concurrency {
			// Workers busy: the task stays due and will start when a worker
			// frees up (finishing workers poke the scheduler).
			break
		}
		st.running = true
		st.scheduled = st.next
		e.running++
		deep, manual := st.forceDeep, st.manual
		st.forceDeep, st.manual = false, false
		row := st.row
		e.wg.Add(1)
		go e.worker(st, row, deep, manual, now)
	}
	if wait < 50*time.Millisecond {
		wait = 50 * time.Millisecond
	}
	return wait
}

func (e *Engine) worker(st *taskState, row *store.TaskRow, deep, manual bool, started time.Time) {
	defer e.wg.Done()
	defer func() {
		if r := recover(); r != nil {
			e.Log.Error("task panic", "task", row.ID, "panic", r)
			e.Store.AddEvent(context.Background(), "error", "task", "任务执行异常（已恢复）: "+row.Name)
		}
		e.mu.Lock()
		st.running = false
		e.running--
		interval := time.Duration(st.row.IntervalSec) * time.Second
		// Fixed-rate schedule anchored at the planned time; if we fell behind,
		// the missed rounds are merged into a single immediate run.
		next := st.scheduled.Add(interval)
		now := time.Now()
		if st.pending {
			next = now
			st.pending = false
		} else if next.Before(now) {
			next = now.Add(time.Duration(rand.IntN(500)) * time.Millisecond)
		}
		st.next = next
		e.mu.Unlock()
		e.poke()
	}()
	lag := started.Sub(st.scheduled)
	if manual {
		lag = 0
	}
	e.runTask(e.ctx, row, deep, lag)
}

// EstimateLoad computes the expected upstream requests per minute:
// Σ(60/interval × queries × expected pages) plus amortized deep passes.
func (e *Engine) EstimateLoad(extra *model.Task) (yahooPerMin, rssPerMin float64) {
	e.mu.Lock()
	s := e.settings
	var tasks []*model.Task
	for _, st := range e.tasks {
		if st.row.Enabled && (extra == nil || st.row.ID != extra.ID) {
			t := st.row.Task
			tasks = append(tasks, &t)
		}
	}
	e.mu.Unlock()
	if extra != nil && extra.Enabled {
		tasks = append(tasks, extra)
	}
	return estimate(tasks, s)
}

// reqCtx attaches the configured per-request timeout; providers apply it
// after waiting for the rate limiter (see provider.WithRequestTimeout).
func (e *Engine) reqCtx(ctx context.Context) (context.Context, context.CancelFunc) {
	return provider.WithRequestTimeout(ctx, time.Duration(e.Settings().HTTPTimeoutSec)*time.Second), func() {}
}
