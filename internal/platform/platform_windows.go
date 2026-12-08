//go:build windows

package platform

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"unsafe"

	"fyne.io/systray"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const runKey = `Software\Microsoft\Windows\CurrentVersion\Run`
const appValue = "XMonitor"

var (
	kernel32           = windows.NewLazySystemDLL("kernel32.dll")
	procSetProcessInfo = kernel32.NewProc("SetProcessInformation")
	procAttachConsole  = kernel32.NewProc("AttachConsole")
)

// LowerPriority makes the process yield to interactive apps: BELOW_NORMAL
// priority class and, when eco is true, Windows 11 "Efficiency mode"
// (EcoQoS power throttling). Both are best effort.
func LowerPriority(eco bool) string {
	h := windows.CurrentProcess()
	notes := ""
	if err := windows.SetPriorityClass(h, windows.BELOW_NORMAL_PRIORITY_CLASS); err == nil {
		notes = "进程优先级：低于正常"
	}
	if eco && procSetProcessInfo.Find() == nil {
		// PROCESS_POWER_THROTTLING_STATE { Version, ControlMask, StateMask }
		type throttle struct{ Version, ControlMask, StateMask uint32 }
		st := throttle{Version: 1, ControlMask: 0x1, StateMask: 0x1} // EXECUTION_SPEED
		const processPowerThrottling = 4
		r, _, _ := procSetProcessInfo.Call(uintptr(h), processPowerThrottling, uintptr(unsafe.Pointer(&st)), unsafe.Sizeof(st))
		if r != 0 {
			notes += "；效率模式（EcoQoS）已启用"
		}
	}
	return notes
}

// AttachParentConsole lets CLI subcommands print when the binary is built as
// a GUI app (-H windowsgui) but started from a terminal.
func AttachParentConsole() {
	const attachParent = ^uintptr(0) // (DWORD)-1
	if r, _, _ := procAttachConsole.Call(attachParent); r == 0 {
		return
	}
	if f, err := os.OpenFile("CONOUT$", os.O_WRONLY, 0); err == nil {
		os.Stdout, os.Stderr = f, f
	}
}

// AutostartSupported reports whether autostart can be managed.
func AutostartSupported() bool { return true }

// AutostartEnabled reports whether the per-user Run entry exists.
func AutostartEnabled() (bool, string) {
	k, err := registry.OpenKey(registry.CURRENT_USER, runKey, registry.QUERY_VALUE)
	if err != nil {
		return false, ""
	}
	defer k.Close()
	v, _, err := k.GetStringValue(appValue)
	return err == nil && v != "", v
}

// AutostartTargetMissing reports whether the login entry exists but points
// at an executable that is no longer there (the folder was moved).
func AutostartTargetMissing() bool {
	on, cmd := AutostartEnabled()
	if !on {
		return false
	}
	exe := cmd
	if strings.HasPrefix(exe, `"`) {
		if i := strings.Index(exe[1:], `"`); i >= 0 {
			exe = exe[1 : i+1]
		}
	} else if i := strings.Index(exe, " "); i >= 0 {
		exe = exe[:i]
	}
	_, err := os.Stat(exe)
	return os.IsNotExist(err)
}

// SetAutostart adds/removes a per-user (no admin) login entry.
func SetAutostart(on bool, exe string, args []string) error {
	k, _, err := registry.CreateKey(registry.CURRENT_USER, runKey, registry.SET_VALUE)
	if err != nil {
		return err
	}
	defer k.Close()
	if !on {
		if err := k.DeleteValue(appValue); err != nil && err != registry.ErrNotExist {
			return err
		}
		return nil
	}
	cmd := syscall.EscapeArg(exe)
	for _, a := range args {
		cmd += " " + syscall.EscapeArg(a)
	}
	return k.SetStringValue(appValue, cmd)
}

// OpenBrowser opens url in the default browser.
func OpenBrowser(url string) error {
	cmd := exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd.Start()
}

// HideChild configures a child process to not open a console window.
func HideChild(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: 0x08000000} // CREATE_NO_WINDOW
}

// TraySupported reports whether a tray icon is available.
func TraySupported() bool { return true }

// RunTray runs the tray icon; it blocks until Quit. Must be called from the
// main goroutine.
func RunTray(title string, a TrayActions) {
	systray.Run(func() {
		systray.SetIcon(IconICO())
		systray.SetTitle(title)
		systray.SetTooltip(title + " · 后台运行中")
		open := systray.AddMenuItem("打开管理界面", "在浏览器中打开")
		pause := systray.AddMenuItemCheckbox("暂停全部任务", "暂停/恢复", a.IsPaused())
		systray.AddSeparator()
		quit := systray.AddMenuItem("退出", "停止后台服务")
		systray.SetOnTapped(func() { a.Open() })
		go func() {
			for {
				select {
				case <-open.ClickedCh:
					a.Open()
				case <-pause.ClickedCh:
					if a.TogglePause() {
						pause.Check()
						systray.SetTooltip(title + " · 已暂停")
					} else {
						pause.Uncheck()
						systray.SetTooltip(title + " · 后台运行中")
					}
				case <-quit.ClickedCh:
					systray.Quit()
					return
				}
			}
		}()
	}, func() { a.Quit() })
}

// QuitTray stops the tray loop (e.g. when the service exits on its own).
func QuitTray() { systray.Quit() }

// Describe returns a short platform note.
func Describe() string { return fmt.Sprintf("windows/%s", os.Getenv("PROCESSOR_ARCHITECTURE")) }
