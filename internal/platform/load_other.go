//go:build !windows

package platform

import (
	"bufio"
	"os"
	"strconv"
	"strings"
)

// Sample reads /proc/stat and /proc/meminfo (Linux). Full-screen detection
// is not available; exclusive apps are matched against /proc/*/comm.
func (s *LoadSampler) Sample(apps []string) LoadSample {
	var out LoadSample
	if f, err := os.Open("/proc/stat"); err == nil {
		sc := bufio.NewScanner(f)
		if sc.Scan() {
			fields := strings.Fields(sc.Text()) // cpu user nice system idle iowait irq softirq steal ...
			if len(fields) > 5 && fields[0] == "cpu" {
				var total, idle uint64
				for i, v := range fields[1:] {
					n, _ := strconv.ParseUint(v, 10, 64)
					if i >= 8 { // guest time is already included in user/nice
						break
					}
					total += n
					if i == 3 || i == 4 { // idle + iowait
						idle += n
					}
				}
				out.CPUPct = s.cpu(idle, total)
			}
		}
		f.Close()
	}
	if f, err := os.Open("/proc/meminfo"); err == nil {
		var total, avail uint64
		sc := bufio.NewScanner(f)
		for sc.Scan() {
			k, v, ok := strings.Cut(sc.Text(), ":")
			if !ok {
				continue
			}
			n, _ := strconv.ParseUint(strings.TrimSuffix(strings.TrimSpace(v), " kB"), 10, 64)
			switch k {
			case "MemTotal":
				total = n
			case "MemAvailable":
				avail = n
			}
		}
		f.Close()
		if total > 0 {
			out.MemAvailPct = 100 * float64(avail) / float64(total)
			out.MemAvailMB = int(avail >> 10)
		}
	}
	if len(apps) > 0 {
		out.App = matchApp(processNames(), apps)
	}
	return out
}

func processNames() []string {
	ents, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	var names []string
	for _, e := range ents {
		if _, err := strconv.Atoi(e.Name()); err != nil {
			continue
		}
		if b, err := os.ReadFile("/proc/" + e.Name() + "/comm"); err == nil {
			names = append(names, strings.TrimSpace(string(b)))
		}
	}
	return names
}
