package platform

import (
	"path/filepath"
	"strings"
)

// LoadSample is one reading of how busy the computer is.
//
// The approach follows BOINC's "suspend when non-BOINC CPU usage is above X",
// "exclusive applications" and "computer in use" preferences: cheap
// system-wide readings (GetSystemTimes / GlobalMemoryStatusEx on Windows,
// /proc on Linux), polled at a low rate, with the decision to pause or resume
// made by a hysteresis state machine in the engine, not here.
type LoadSample struct {
	CPUPct      float64 `json:"cpu_pct"`       // whole-system CPU busy % since the previous sample
	MemAvailPct float64 `json:"mem_avail_pct"` // available physical memory %
	MemAvailMB  int     `json:"mem_avail_mb"`
	// Fullscreen: a full-screen game (Direct3D exclusive), any full-screen
	// app, or presentation mode is active (SHQueryUserNotificationState).
	// Always false where the OS gives no such signal.
	Fullscreen   bool   `json:"fullscreen"`
	FullscreenOK bool   `json:"fullscreen_supported"`
	App          string `json:"app,omitempty"` // first running "exclusive" process, if any
}

// LoadSampler keeps the previous CPU counters (CPU % is a delta).
type LoadSampler struct {
	prevIdle, prevTotal uint64
	primed              bool
}

// NewLoadSampler returns a sampler; the first CPU reading is 0.
func NewLoadSampler() *LoadSampler { return &LoadSampler{} }

func (s *LoadSampler) cpu(idle, total uint64) float64 {
	defer func() { s.prevIdle, s.prevTotal, s.primed = idle, total, true }()
	if !s.primed || total <= s.prevTotal {
		return 0
	}
	dt := float64(total - s.prevTotal)
	di := float64(idle - s.prevIdle)
	if di > dt {
		di = dt
	}
	return 100 * (dt - di) / dt
}

// normalizeProc turns "C:\Games\Foo.EXE" or "foo" into "foo.exe"-style keys
// comparable across user input and process snapshots.
func normalizeProc(name string) string {
	n := strings.ToLower(strings.TrimSpace(filepath.Base(strings.ReplaceAll(name, `\`, "/"))))
	return strings.TrimSuffix(n, ".exe")
}

// matchApp returns the first running process whose name is in want.
func matchApp(running []string, want []string) string {
	if len(want) == 0 {
		return ""
	}
	set := map[string]string{}
	for _, w := range want {
		if k := normalizeProc(w); k != "" {
			set[k] = w
		}
	}
	for _, r := range running {
		if w, ok := set[normalizeProc(r)]; ok {
			return w
		}
	}
	return ""
}
