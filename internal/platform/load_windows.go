//go:build windows

package platform

import (
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	procGetSystemTimes       = kernel32.NewProc("GetSystemTimes")
	procGlobalMemoryStatusEx = kernel32.NewProc("GlobalMemoryStatusEx")
	shell32                  = windows.NewLazySystemDLL("shell32.dll")
	procQueryUserNotifState  = shell32.NewProc("SHQueryUserNotificationState")
)

type memoryStatusEx struct {
	Length               uint32
	MemoryLoad           uint32
	TotalPhys            uint64
	AvailPhys            uint64
	TotalPageFile        uint64
	AvailPageFile        uint64
	TotalVirtual         uint64
	AvailVirtual         uint64
	AvailExtendedVirtual uint64
}

func ft(f windows.Filetime) uint64 { return uint64(f.HighDateTime)<<32 | uint64(f.LowDateTime) }

// Sample reads CPU, memory, full-screen state and (when apps is non-empty)
// scans the process list for exclusive apps. Each part is best effort.
func (s *LoadSampler) Sample(apps []string) LoadSample {
	var out LoadSample
	var idle, kernel, user windows.Filetime
	if r, _, _ := procGetSystemTimes.Call(uintptr(unsafe.Pointer(&idle)), uintptr(unsafe.Pointer(&kernel)), uintptr(unsafe.Pointer(&user))); r != 0 {
		// Kernel time includes idle time.
		out.CPUPct = s.cpu(ft(idle), ft(kernel)+ft(user))
	}
	m := memoryStatusEx{Length: uint32(unsafe.Sizeof(memoryStatusEx{}))}
	if r, _, _ := procGlobalMemoryStatusEx.Call(uintptr(unsafe.Pointer(&m))); r != 0 && m.TotalPhys > 0 {
		out.MemAvailPct = 100 * float64(m.AvailPhys) / float64(m.TotalPhys)
		out.MemAvailMB = int(m.AvailPhys >> 20)
	}
	if procQueryUserNotifState.Find() == nil {
		var state int32
		if hr, _, _ := procQueryUserNotifState.Call(uintptr(unsafe.Pointer(&state))); hr == 0 {
			out.FullscreenOK = true
			// QUNS_BUSY (2): full-screen app; QUNS_RUNNING_D3D_FULL_SCREEN (3):
			// exclusive-mode game; QUNS_PRESENTATION_MODE (4).
			out.Fullscreen = state == 2 || state == 3 || state == 4
		}
	}
	if len(apps) > 0 {
		out.App = matchApp(processNames(), apps)
	}
	return out
}

func processNames() []string {
	snap, err := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	if err != nil {
		return nil
	}
	defer windows.CloseHandle(snap)
	var e windows.ProcessEntry32
	e.Size = uint32(unsafe.Sizeof(e))
	var names []string
	for err = windows.Process32First(snap, &e); err == nil; err = windows.Process32Next(snap, &e) {
		names = append(names, windows.UTF16ToString(e.ExeFile[:]))
	}
	return names
}
