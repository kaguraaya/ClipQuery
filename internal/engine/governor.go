package engine

import (
	"fmt"
	"math/rand/v2"
	"time"

	"xmonitor/internal/platform"
)

// The governor pauses scheduled checks while the computer is busy (a
// full-screen game, an "exclusive" app, sustained very high CPU, or nearly
// no free memory) and resumes them once it has been calm for a while.
//
// Design, modeled on BOINC's suspend preferences ("suspend when non-BOINC
// CPU usage is above X", "exclusive applications", "computer in use"):
//   - cheap system-wide readings every govTick (a few syscalls, no
//     per-process accounting unless an exclusive-app list is configured);
//   - hysteresis: a condition must hold for BusyHoldSec before pausing
//     (fullscreen/app: govFastHold, since those are unambiguous) and be gone
//     for CalmSec before resuming, with a 10-point CPU margin, so brief spikes
//     neither pause nor flap the scheduler;
//   - pushes already queued keep going out (they are a few tiny HTTPS
//     requests), manual "run now" still works, and on resume every task gets
//     a staggered run with a bounded deep pass if the pause outlasted the
//     overlap window, so nothing published meanwhile is missed.

var (
	govTick     = 5 * time.Second
	govFastHold = 10 * time.Second
)

// GovernorState is exposed to the UI.
type GovernorState struct {
	Enabled bool                 `json:"enabled"`
	Busy    bool                 `json:"busy"`
	Reason  string               `json:"reason,omitempty"`
	Since   *time.Time           `json:"since,omitempty"`
	Sample  *platform.LoadSample `json:"sample,omitempty"`
	Pending string               `json:"pending,omitempty"` // condition seen, waiting for hold/calm period
	Pauses  int                  `json:"pauses"`            // since start
}

type governor struct {
	sampler   func(apps []string) platform.LoadSample
	busy      bool
	reason    string
	since     time.Time
	resumedAt time.Time
	last      platform.LoadSample
	sampled   bool
	pending   string
	pauses    int
}

// busyReason returns why the system counts as busy now ("" when not). When
// already busy, the CPU threshold is lowered by a margin (hysteresis).
func busyReason(sm platform.LoadSample, s Settings, busy bool) (reason string, fast bool) {
	if s.BusyFullscreen && sm.Fullscreen {
		return "全屏游戏/全屏应用", true
	}
	if sm.App != "" {
		return "正在运行 " + sm.App, true
	}
	if s.BusyCPU > 0 {
		lim := float64(s.BusyCPU)
		if busy {
			lim -= 10
		}
		if sm.CPUPct >= lim {
			return fmt.Sprintf("CPU 占用 %.0f%%", sm.CPUPct), false
		}
	}
	if s.BusyMemPct > 0 && sm.MemAvailPct > 0 && sm.MemAvailPct < float64(s.BusyMemPct) {
		return fmt.Sprintf("可用内存仅 %.0f%%（%d MB）", sm.MemAvailPct, sm.MemAvailMB), false
	}
	return "", false
}

func (e *Engine) governorLoop() {
	defer e.wg.Done()
	tick := time.NewTicker(govTick)
	defer tick.Stop()
	var overSince, calmSince time.Time
	for {
		select {
		case <-e.ctx.Done():
			return
		case <-tick.C:
		}
		e.safe("governor", func() {
			s := e.Settings()
			if !s.AutoPause {
				overSince, calmSince = time.Time{}, time.Time{}
				e.mu.Lock()
				wasBusy := e.gov.busy
				e.gov.pending = ""
				e.mu.Unlock()
				if wasBusy {
					e.setBusy(false, "已关闭自动暂停")
				}
				return
			}
			sm := e.gov.sampler(s.BusyApps)
			e.mu.Lock()
			busy := e.gov.busy
			e.gov.last, e.gov.sampled = sm, true
			e.mu.Unlock()
			reason, fast := busyReason(sm, s, busy)
			now := time.Now()
			hold := time.Duration(s.BusyHoldSec) * time.Second
			if fast {
				hold = min(hold, govFastHold)
			}
			pending := ""
			switch {
			case reason != "" && !busy:
				calmSince = time.Time{}
				if overSince.IsZero() {
					overSince = now
				}
				if now.Sub(overSince) >= hold {
					e.setBusy(true, reason)
					overSince = time.Time{}
				} else {
					pending = reason + "，持续观察中"
				}
			case reason != "" && busy:
				calmSince = time.Time{}
				e.mu.Lock()
				e.gov.reason = reason
				e.mu.Unlock()
			case reason == "" && busy:
				overSince = time.Time{}
				if calmSince.IsZero() {
					calmSince = now
				}
				if now.Sub(calmSince) >= time.Duration(s.CalmSec)*time.Second {
					e.setBusy(false, "")
					calmSince = time.Time{}
				} else {
					pending = "系统已空闲，等待稳定后恢复"
				}
			default:
				overSince = time.Time{}
			}
			e.mu.Lock()
			e.gov.pending = pending
			e.mu.Unlock()
		})
	}
}

func (e *Engine) setBusy(busy bool, reason string) {
	now := time.Now()
	e.mu.Lock()
	if e.gov.busy == busy {
		e.mu.Unlock()
		return
	}
	e.gov.busy = busy
	paused := now.Sub(e.gov.since)
	if busy {
		e.gov.reason, e.gov.since = reason, now
		e.gov.pauses++
		e.mu.Unlock()
		e.Store.AddEvent(e.ctx, "warn", "system", "系统繁忙（"+reason+"），已自动暂停定时检索；推送照常发送")
		e.Log.Info("auto pause", "reason", reason)
		return
	}
	e.gov.reason, e.gov.resumedAt = "", now
	// Catch up: every enabled task runs soon, spread out so they do not all
	// start at once; a pause longer than the overlap window gets one bounded
	// deep pass (the same mechanism as resume-from-sleep).
	overlap := time.Duration(e.settings.OverlapMin) * time.Minute
	i := 0
	for _, st := range e.tasks {
		if !st.row.Enabled {
			continue
		}
		if paused > overlap {
			st.forceDeep = true
		}
		if st.next.Before(now.Add(time.Duration(st.row.IntervalSec) * time.Second)) {
			st.next = now.Add(time.Duration(i)*700*time.Millisecond + time.Duration(rand.IntN(500))*time.Millisecond)
		}
		i++
	}
	e.mu.Unlock()
	msg := "系统已恢复空闲，继续检索（暂停了 " + paused.Round(time.Second).String() + "）"
	if reason != "" {
		msg = "自动暂停结束：" + reason
	}
	e.Store.AddEvent(e.ctx, "info", "system", msg)
	e.Log.Info("auto resume", "paused", paused.Round(time.Second))
	e.poke()
}

// Governor reports the busy-system state.
func (e *Engine) Governor() GovernorState {
	e.mu.Lock()
	defer e.mu.Unlock()
	g := GovernorState{Enabled: e.settings.AutoPause, Busy: e.gov.busy, Reason: e.gov.reason, Pending: e.gov.pending, Pauses: e.gov.pauses}
	if e.gov.busy {
		t := e.gov.since
		g.Since = &t
	}
	if e.gov.sampled {
		sm := e.gov.last
		g.Sample = &sm
	}
	return g
}

// AutoPaused reports whether scheduled checks are held by the governor.
func (e *Engine) AutoPaused() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.gov.busy
}

// safe runs fn and turns a panic into a logged event, so one bad iteration
// cannot take down a background loop (or the process).
func (e *Engine) safe(name string, fn func()) {
	defer func() {
		if r := recover(); r != nil {
			e.Log.Error("loop panic", "loop", name, "panic", r)
			e.Store.AddEvent(e.ctx, "error", "system", fmt.Sprintf("%s 出现异常（已恢复）: %v", name, r))
		}
	}()
	fn()
}
