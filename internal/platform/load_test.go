package platform

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestSampleReal(t *testing.T) {
	s := NewLoadSampler()
	s.Sample(nil)
	end := time.Now().Add(300 * time.Millisecond)
	for time.Now().Before(end) { // burn some CPU so the delta is non-trivial
	}
	sm := s.Sample(nil)
	if sm.CPUPct <= 0 || sm.CPUPct > 100 || sm.MemAvailPct <= 0 || sm.MemAvailPct > 100 || sm.MemAvailMB <= 0 {
		t.Fatalf("implausible sample: %+v", sm)
	}
	t.Logf("%+v", sm)
	// Our own process must be found as an "exclusive app".
	self := filepath.Base(os.Args[0])
	if len(self) > 15 { // Linux comm is truncated to 15 bytes
		self = self[:15]
	}
	if got := s.Sample([]string{"definitely-not-running", self}); got.App != self {
		t.Fatalf("exclusive app not detected: %q (want %q)", got.App, self)
	}
}

func TestMatchApp(t *testing.T) {
	if m := matchApp([]string{"explorer.exe", "EldenRing.exe"}, []string{`C:\Games\eldenring.EXE`}); m == "" {
		t.Fatal("path/case/extension should be ignored")
	}
	if m := matchApp([]string{"explorer.exe"}, []string{"elden"}); m != "" {
		t.Fatal("no substring matches")
	}
}
