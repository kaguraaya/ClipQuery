package engine

import (
	"context"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/platform"
)

func TestBusyReasonHysteresis(t *testing.T) {
	s := DefaultSettings()
	if r, _ := busyReason(platform.LoadSample{CPUPct: 85, MemAvailPct: 40}, s, false); r != "" {
		t.Fatalf("85%% CPU should not pause at threshold 90: %q", r)
	}
	if r, fast := busyReason(platform.LoadSample{CPUPct: 95, MemAvailPct: 40}, s, false); r == "" || fast {
		t.Fatalf("95%% CPU: %q fast=%v", r, fast)
	}
	// Once paused, 85% still counts as busy (10-point margin) ...
	if r, _ := busyReason(platform.LoadSample{CPUPct: 85, MemAvailPct: 40}, s, true); r == "" {
		t.Fatal("hysteresis margin not applied")
	}
	// ... 75% does not.
	if r, _ := busyReason(platform.LoadSample{CPUPct: 75, MemAvailPct: 40}, s, true); r != "" {
		t.Fatalf("75%% should be calm: %q", r)
	}
	if r, fast := busyReason(platform.LoadSample{Fullscreen: true}, s, false); r == "" || !fast {
		t.Fatal("fullscreen should pause quickly")
	}
	s.BusyFullscreen = false
	if r, _ := busyReason(platform.LoadSample{Fullscreen: true, MemAvailPct: 40}, s, false); r != "" {
		t.Fatal("fullscreen ignored when disabled")
	}
	if r, _ := busyReason(platform.LoadSample{MemAvailPct: 3, MemAvailMB: 250}, s, false); !strings.Contains(r, "内存") {
		t.Fatalf("low memory: %q", r)
	}
	if r, _ := busyReason(platform.LoadSample{App: "game.exe", MemAvailPct: 40}, s, false); !strings.Contains(r, "game.exe") {
		t.Fatalf("exclusive app: %q", r)
	}
}

// TestGovernorPausesAndResumes runs the real scheduler: checks stop while
// the (fake) system is busy, pushes are unaffected, and checks resume with a
// catch-up run once it is calm again.
func TestGovernorPausesAndResumes(t *testing.T) {
	oldTick, oldFast := govTick, govFastHold
	govTick, govFastHold = 20*time.Millisecond, 0
	defer func() { govTick, govFastHold = oldTick, oldFast }()

	y := newFakeYahoo(10)
	e, st := newTestEngine(t, y)
	var busy atomic.Bool
	e.gov.sampler = func([]string) platform.LoadSample {
		return platform.LoadSample{Fullscreen: busy.Load(), MemAvailPct: 50, CPUPct: 5}
	}
	e.settings.BusyHoldSec, e.settings.CalmSec = 0, 0
	accountTask(st, t, func(tk *model.Task) { tk.IntervalSec = 1 })
	ctx, cancel := context.WithCancel(context.Background())
	defer func() { cancel(); e.Stop(context.Background()) }()
	if err := e.Start(ctx); err != nil {
		t.Fatal(err)
	}
	waitUntil(t, 5*time.Second, func() bool { return atomic.LoadInt32(&y.requests) >= 2 }, "first runs")

	busy.Store(true)
	waitUntil(t, 2*time.Second, e.AutoPaused, "auto pause")
	time.Sleep(300 * time.Millisecond) // let an in-flight run finish
	before := atomic.LoadInt32(&y.requests)
	time.Sleep(2500 * time.Millisecond) // > 2 intervals
	if got := atomic.LoadInt32(&y.requests); got != before {
		t.Fatalf("requests while busy: %d -> %d", before, got)
	}
	if g := e.Governor(); !g.Busy || !strings.Contains(g.Reason, "全屏") || g.Pauses != 1 {
		t.Fatalf("state: %+v", g)
	}

	busy.Store(false)
	waitUntil(t, 2*time.Second, func() bool { return !e.AutoPaused() }, "resume")
	waitUntil(t, 3*time.Second, func() bool { return atomic.LoadInt32(&y.requests) > before }, "catch-up run")
	evs, _ := st.ListEvents(context.Background(), "", 20)
	var paused, resumed bool
	for _, ev := range evs {
		paused = paused || strings.Contains(ev.Message, "自动暂停定时检索")
		resumed = resumed || strings.Contains(ev.Message, "继续检索")
	}
	if !paused || !resumed {
		t.Fatalf("events missing: paused=%v resumed=%v", paused, resumed)
	}
}

func waitUntil(t *testing.T, d time.Duration, cond func() bool, what string) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timeout waiting for %s", what)
}
